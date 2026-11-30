import asyncio
import contextlib
import logging
import random
import ssl
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol

import aiomqtt

from src.infrastructure.config import Settings

logger = logging.getLogger("infrastructure.mqtt.mqtt_client")

TOPIC_LECTURAS = "farmacias/+/lecturas"
TOPIC_EVENTOS = "farmacias/+/eventos"

# Reconexión con espera creciente: un broker gestionado (EMQX Cloud) puede
# quedar inaccesible unos segundos por mantenimiento o corte de red. Reintentar
# en bucle cerrado consumiría CPU y cuota de conexiones del plan; esperar
# minutos retrasaría demasiado la reanudación de la ingesta (RF-05). El tope es
# MQTT_RECONEXION_ESPERA_MAXIMA_S (10 s por defecto). D5: con el tope anterior
# de 60 s, tras 45 s de broker caído el backend tardó 17,8 s en volver (el
# intento de 32 s) y en ese lapso se abrió un SIN_DATOS falso.
RECONEXION_ESPERA_INICIAL_SEGUNDOS = 1.0
# Jitter: cada espera se acorta al azar hasta este porcentaje. Solo acorta, así
# que el tope configurado es de verdad el máximo; y no baja del 80 %, así que
# con el tope por defecto (≥ 8 s entre intentos) quedan menos de 8 conexiones
# por minuto, por debajo del umbral de «flapping» de EMQX (15/min), que
# banearía el client_id.
RECONEXION_JITTER = 0.2
# HU-12 esc. 3: solo una sesión que se sostuvo al menos este tiempo devuelve la
# espera a la inicial. Una que cae enseguida (p. ej. dos instancias con el
# mismo client_id durante el solape de un redeploy: el broker expulsa a una
# para aceptar a la otra) sigue el backoff en vez de reintentar cada segundo.
RECONEXION_SESION_ESTABLE_SEGUNDOS = 30.0

# Reloj monotónico de las sesiones (sustituible en pruebas sin tocar el del
# bucle de eventos).
_monotonic = time.monotonic
# Sorteo del jitter en [0, 1) (sustituible en pruebas). No es criptográfico ni
# necesita serlo: solo desfasa los reintentos.
_aleatorio = random.random

# HU-12: colas por equipo. Topes para que la memoria no crezca sin límite.
MAX_COLAS_DISPOSITIVO = 256
# Lecturas en espera por cola. Pasado el tope se descartan sin acuse: el nodo
# las conserva en LittleFS hasta el ACK lógico y las reenvía.
CAPACIDAD_COLA_DISPOSITIVO = 200
# HU-12 esc. 2: reserva aparte para `/eventos` en cada cola. Un evento no tiene
# acuse lógico: el nodo lo retira con el PUBACK del broker (BitacoraPuerta) y
# el LWT lo publica el broker una sola vez, así que descartarlo es perderlo.
# Cubre lo que el nodo puede tener pendiente (CAPACIDAD_EVENTOS_PUERTA = 200
# en LittleFS más CAPACIDAD_EVENTOS_RAM = 24, firmware `config.h`).
CAPACIDAD_EVENTOS_DISPOSITIVO = 256
# Como LimitadorAuditoria (HU-44): un aviso de descarte por cola y tipo en cada
# ventana, con los suprimidos desde el anterior. Sin tope, una ráfaga de miles
# de mensajes de un equipo eran miles de líneas síncronas en el bucle de
# eventos que también atiende HTTP. El contador de ESTADO_CONEXION los cuenta
# todos. (El limitador de HU-44 vive en `interface` y vuelca sus claves a la
# bitácora de retención, por eso no se reutiliza aquí.)
SEGUNDOS_AVISO_DESCARTE = 60.0
SEGUNDOS_VACIADO_COLAS = 10.0
# HU-54 (D2): tramos de conexión que se recuerdan para medir cuánto escuchó la
# ingesta desde la última lectura de cada nodo. Con más reconexiones que esto,
# lo anterior al tramo más antiguo se cuenta como escuchado (ver
# `EstadoConexionMQTT.segundos_escuchando`).
MAX_TRAMOS_CONEXION = 256
# HU-54 (D2, revisión): tras un corte del broker el NODO también tiene que
# reconectar, y lo hace con su propio backoff de 5 a 60 s
# (IoT/src/network/MQTTManager.h, `_reintento{5000, 60000, 2}`) más el primer
# reintento del drenaje del buffer (DRENAJE_REINTENTO_BASE_MS, 5 s) y el
# handshake TLS. El firmware de campo no se puede actualizar, así que esto es
# un dato, no un ajuste: tras un corte largo, los primeros 70 s escuchando no
# se atribuyen al nodo.
GRACIA_RECONEXION_NODO_SEGUNDOS = 60.0 + 5.0 + 5.0
# Un corte más breve que el primer reintento del nodo (5 s) no lo llega a
# desconectar de forma apreciable (p. ej. el broker expulsa al backend por un
# client_id duplicado, D10): se sigue acumulando, sin gracia, para que una
# conexión inestable no oculte a un nodo mudo.
CORTE_BREVE_SEGUNDOS = 5.0

# HU-07: el manejador recibe también el cliente activo, no solo el mensaje.
# El buffer offline del ESP32 (LittleFS) solo debe borrar un bloque cuando el
# backend confirma que la lectura hizo COMMIT en PostgreSQL — un PUBACK de
# MQTT QoS1 por sí solo únicamente confirma que el broker recibió el
# paquete, no que la base de datos lo persistió. Sin acceso al cliente aquí,
# el manejador no tendría forma de publicar ese acuse lógico de aplicación.
MensajeHandler = Callable[[aiomqtt.Client, aiomqtt.Message], Awaitable[None]]


@dataclass
class EstadoConexionMQTT:
    """HU-55: estado observable de la ingesta para `/health/detalle`. La tarea
    consumidora puede estar viva y aun así desconectada (reintentando), que es
    justo lo que un operador necesita distinguir."""

    conectado: bool = False
    desde: datetime | None = None
    # Sesiones que llegaron a conectar desde el arranque. La reconexión lo usa
    # para saber si el intento anterior conectó y debe volver a la espera inicial.
    sesiones_establecidas: int = 0
    # Duración (s) de la última sesión que conectó y ya terminó.
    ultima_sesion_s: float | None = None
    # HU-12 esc. 2: mensajes descartados desde el arranque porque la cola de su
    # equipo estaba llena (ver `consumir_mensajes`).
    descartados_cola_llena: int = 0
    # De esos, eventos: no se reenvían, así que son pérdidas reales.
    eventos_perdidos_cola_llena: int = 0
    _conectado_en: float | None = None
    # HU-54 (D2): [inicio, fin] de cada sesión conectada, en hora de pared (fin
    # None mientras sigue abierta). Lo lee el vigilante SIN_DATOS.
    _tramos: deque = field(default_factory=lambda: deque(maxlen=MAX_TRAMOS_CONEXION))
    _tramos_recortados: bool = False
    gracia_reconexion_s: float = GRACIA_RECONEXION_NODO_SEGUNDOS
    corte_breve_s: float = CORTE_BREVE_SEGUNDOS

    def marcar(self, conectado: bool, cuando: datetime | None = None) -> None:
        cuando = cuando or datetime.now(tz=timezone.utc)
        if conectado and not self.conectado:
            self.sesiones_establecidas += 1
            self._conectado_en = _monotonic()
            if len(self._tramos) == self._tramos.maxlen:
                self._tramos_recortados = True
            self._tramos.append([cuando, None])
        elif not conectado and self.conectado:
            if self._conectado_en is not None:
                self.ultima_sesion_s = _monotonic() - self._conectado_en
                self._conectado_en = None
            if self._tramos and self._tramos[-1][1] is None:
                self._tramos[-1][1] = cuando
        if conectado != self.conectado or self.desde is None:
            self.conectado = conectado
            self.desde = cuando

    def segundos_escuchando(self, desde: datetime, hasta: datetime) -> float:
        """HU-54 (D2): segundos entre `desde` y `hasta` con la ingesta conectada
        al broker. Un backend recién arrancado o un broker caído no reciben
        lecturas, y ese silencio no es del nodo.

        Tras un corte de al menos CORTE_BREVE_SEGUNDOS, los primeros
        GRACIA_RECONEXION_NODO_SEGUNDOS desde la vuelta tampoco cuentan (aunque
        la conexión vuelva a caer un instante dentro de ese plazo): es lo que
        tarda el nodo en reconectar y drenar su buffer. Lo escuchado antes del
        corte sí cuenta. El primer tramo desde el arranque no tiene gracia: en
        un reinicio del backend los nodos siguen conectados y la sesión
        persistente entrega lo encolado en cuanto se suscribe.

        Si la historia se recortó (más de MAX_TRAMOS_CONEXION reconexiones), lo
        anterior al tramo más antiguo se cuenta como escuchado: ante la duda se
        detecta el SIN_DATOS en vez de callarlo."""
        total = 0.0
        if self._tramos_recortados and self._tramos and desde < self._tramos[0][0]:
            total += (min(self._tramos[0][0], hasta) - desde).total_seconds()
        gracia_hasta: datetime | None = None
        fin_previo: datetime | None = None
        for inicio, fin in self._tramos:
            # Del tramo más antiguo conservado tras un recorte no se sabe el
            # corte previo: sin gracia (ante la duda, se detecta).
            if fin_previo is not None and (inicio - fin_previo).total_seconds() >= self.corte_breve_s:
                vuelta_mas_gracia = inicio + timedelta(seconds=self.gracia_reconexion_s)
                gracia_hasta = max(gracia_hasta or vuelta_mas_gracia, vuelta_mas_gracia)
            fin_previo = fin
            comienzo = max(inicio, desde, gracia_hasta or inicio)
            tramo = (min(fin or hasta, hasta) - comienzo).total_seconds()
            if tramo > 0:
                total += tramo
        return max(total, 0.0)


# Un solo proceso por diseño (README, «Topología»): un estado de módulo basta.
ESTADO_CONEXION = EstadoConexionMQTT()


def build_ssl_context(tls_enabled: bool, ca_file: str = "") -> ssl.SSLContext | None:
    """Contexto TLS 1.2/1.3 con verificación del certificado del broker (RNF-05).

    `create_default_context()` exige certificado válido y comprobación del
    nombre de host. Devolver None deshabilita TLS por completo; solo tiene
    sentido contra un broker local de desarrollo. `ca_file` añade una CA
    privada (banco local) sin relajar la verificación.
    """
    if not tls_enabled:
        return None
    return ssl.create_default_context(cafile=ca_file or None)


def build_client(settings: Settings) -> aiomqtt.Client:
    """Cliente aiomqtt 2.x.

    Los nombres de los parámetros son los de aiomqtt 2 (`tls_context`,
    `keepalive`, `password` como str). Con los nombres de la 1.x el
    constructor lanza TypeError y la ingesta MQTT no llega ni a intentar
    conectarse — ver hallazgo S-01.
    """
    return aiomqtt.Client(
        hostname=settings.mqtt_host,
        port=settings.mqtt_port,
        username=settings.mqtt_username,
        password=settings.mqtt_password,
        identifier=settings.mqtt_client_id,
        tls_context=build_ssl_context(settings.mqtt_tls_enabled, settings.mqtt_ca_file),
        keepalive=60,
        # HU-13 criterio 5 / HU-12: sesión PERSISTENTE. Con sesión limpia (el
        # valor por defecto) el broker descarta la suscripción al caer el
        # backend, y un LWT —o lecturas QoS 1— publicados mientras tanto se
        # pierden: el nodo apagado seguía figurando «online» (probado con el
        # nodo real el 8-oct-2026). Exige `client_id` fijo y una sola instancia
        # (README, «Topología»).
        clean_session=False,
    )


async def _atender_mensaje(client: aiomqtt.Client, message: aiomqtt.Message, manejador: MensajeHandler) -> None:
    try:
        await manejador(client, message)
    except Exception:
        # No se propaga (un mensaje malformado o un error inesperado del
        # pipeline —incluida la inferencia de IA— no debe tumbar el
        # consumidor MQTT), pero SÍ se audita en logs (corrige el hallazgo
        # AI-02: antes este descarte era completamente silencioso, sin
        # distinguir un fallo de inferencia de un bug de programación).
        logger.exception(
            "Error no controlado procesando mensaje MQTT en topic %s; descartado.",
            message.topic,
        )


def _clave_dispositivo(topic: str) -> str:
    """`farmacias/<device_id>/...`: la clave de la cola por equipo."""
    partes = topic.split("/")
    return partes[1] if len(partes) > 1 else ""


def _es_lectura(topic: str) -> bool:
    """Solo `/lecturas` tiene ACK lógico y reenvío desde LittleFS (HU-07). Todo
    lo demás se trata como evento: no se reenvía si se descarta."""
    return topic.endswith("/lecturas")


@dataclass
class _ColaEquipo:
    """Cola de un equipo (o la compartida). Sin `maxsize`: el tope se lleva por
    tipo, para que las lecturas en espera no le quiten sitio a un evento. En
    total caben CAPACIDAD_COLA_DISPOSITIVO + CAPACIDAD_EVENTOS_DISPOSITIVO."""

    cola: asyncio.Queue
    # En espera; el que se está atendiendo ya no cuenta.
    lecturas: int = 0
    eventos: int = 0
    descartes: int = 0
    # es_lectura -> [instante del último aviso, avisos suprimidos desde entonces]
    avisos: dict[bool, list] = field(default_factory=dict)

    def permitir_aviso(self, es_lectura: bool) -> int | None:
        """Suprimidos desde el aviso anterior si toca avisar; None si no."""
        ahora = _monotonic()
        previo = self.avisos.get(es_lectura)
        if previo is None or ahora - previo[0] >= SEGUNDOS_AVISO_DESCARTE:
            self.avisos[es_lectura] = [ahora, 0]
            return previo[1] if previo else 0
        previo[1] += 1
        return None

    def admite(self, es_lectura: bool) -> bool:
        if es_lectura:
            return self.lecturas < CAPACIDAD_COLA_DISPOSITIVO
        return self.eventos < CAPACIDAD_EVENTOS_DISPOSITIVO

    def encolar(self, message: aiomqtt.Message, es_lectura: bool) -> None:
        if es_lectura:
            self.lecturas += 1
        else:
            self.eventos += 1
        self.cola.put_nowait((message, es_lectura))

    async def sacar(self) -> aiomqtt.Message:
        message, es_lectura = await self.cola.get()
        if es_lectura:
            self.lecturas -= 1
        else:
            self.eventos -= 1
        return message


async def consumir_mensajes(client: aiomqtt.Client, manejador: MensajeHandler) -> None:
    """HU-12 esc. 2: una cola por equipo. Los mensajes de un mismo nodo conservan
    su orden (FIFO, HU-07) y un equipo lento no retrasa a los demás.

    Cada cola es acotada y el reparto NUNCA espera. Antes el despachador
    esperaba en `put()` y, con una sola cola llena, dejaba de repartir los
    mensajes de TODOS los equipos (bloqueo de cabeza de línea). Esperar
    tampoco acotaba la memoria: aiomqtt ya envió el PUBACK al broker y sigue
    acumulando lo entrante en su propia cola, que no tiene tope.

    El tope es por tipo de mensaje, porque solo uno tiene reenvío:

    - Lecturas: pasadas CAPACIDAD_COLA_DISPOSITIVO en espera, la nueva se
      descarta sin acuse. No se pierde: el nodo solo libera un registro de
      LittleFS con el ACK lógico `committed`/`duplicate` (HU-07/HU-11), así que
      la reenvía; llega después, como cualquier reintento. Pasa, por ejemplo,
      con la ráfaga de la sesión persistente al reconectar: aiomqtt la reparte
      más rápido de lo que un manejador sano la persiste.
    - Eventos (LWT, puerta, conmutación de respaldo…): tienen su propia
      reserva, CAPACIDAD_EVENTOS_DISPOSITIVO, que las lecturas no ocupan. Solo
      si esa reserva se agota (un nodo que inunda su tópico de eventos) se
      descarta un evento, y eso SÍ es una pérdida: se cuenta aparte.

    Lecturas y eventos de un equipo comparten la cola, así que lo aceptado se
    procesa en su orden de llegada (FIFO, HU-07).

    Pasados MAX_COLAS_DISPOSITIVO equipos en la sesión, los nuevos comparten
    una única cola: se atienden en serie entre ellos (uno lento retrasa al
    resto de ese grupo, no a los equipos con cola propia) y comparten también
    sus topes y su descarte.
    """
    colas: dict[str, _ColaEquipo] = {}
    trabajadores: list[asyncio.Task] = []

    async def trabajar(cola: _ColaEquipo) -> None:
        while True:
            message = await cola.sacar()
            try:
                await _atender_mensaje(client, message, manejador)
            finally:
                cola.cola.task_done()

    try:
        # En aiomqtt 2.x `messages` es una propiedad, no un método.
        async for message in client.messages:
            topic = str(message.topic)
            equipo = _clave_dispositivo(topic)
            clave = equipo
            if clave not in colas and len(colas) >= MAX_COLAS_DISPOSITIVO:
                clave = ""  # topología inesperada: comparten una cola, no crecen sin tope
            if clave not in colas:
                colas[clave] = _ColaEquipo(asyncio.Queue())
                trabajadores.append(asyncio.create_task(trabajar(colas[clave])))
            es_lectura = _es_lectura(topic)
            if colas[clave].admite(es_lectura):
                colas[clave].encolar(message, es_lectura)
            else:
                _registrar_descarte(equipo, clave, message, es_lectura, colas[clave])
        await _vaciar(colas)
    except aiomqtt.MqttError:
        # La sesión cayó: lo ya recibido se termina de persistir antes de reconectar.
        await _vaciar(colas)
        raise
    finally:
        for tarea in trabajadores:
            tarea.cancel()
        await asyncio.gather(*trabajadores, return_exceptions=True)
        _informar_avisos_suprimidos(colas)


def _registrar_descarte(
    equipo: str, clave: str, message: aiomqtt.Message, es_lectura: bool, cola: _ColaEquipo
) -> None:
    """HU-12 esc. 2: deja constancia de cada mensaje descartado por cola llena.
    El contador por cola es de la sesión; el total desde el arranque queda en
    ESTADO_CONEXION, con los eventos (pérdidas reales) aparte."""
    cola.descartes += 1
    ESTADO_CONEXION.descartados_cola_llena += 1
    if es_lectura:
        consecuencia = "lectura descartada sin acuse; el nodo la reenviará desde LittleFS"
        tope = CAPACIDAD_COLA_DISPOSITIVO
    else:
        ESTADO_CONEXION.eventos_perdidos_cola_llena += 1
        consecuencia = "evento PERDIDO: no tiene acuse lógico y el nodo no lo reenvía"
        tope = CAPACIDAD_EVENTOS_DISPOSITIVO
    suprimidos = cola.permitir_aviso(es_lectura)
    if suprimidos is None:
        return
    logger.warning(
        "Cola MQTT %s llena (%d %s en espera); mensaje de %s en topic %s: %s "
        "(avisos suprimidos desde el anterior: %d; descartes de esa cola en la sesión: %d; "
        "total desde el arranque: %d, eventos perdidos: %d).",
        _nombre_cola(clave),
        tope,
        "lecturas" if es_lectura else "eventos",
        equipo or "<sin device_id>",
        message.topic,
        consecuencia,
        suprimidos,
        cola.descartes,
        ESTADO_CONEXION.descartados_cola_llena,
        ESTADO_CONEXION.eventos_perdidos_cola_llena,
    )


def _nombre_cola(clave: str) -> str:
    return f"propia de {clave}" if clave else "compartida"


def _informar_avisos_suprimidos(colas: dict[str, _ColaEquipo]) -> None:
    """Al cerrar la sesión, lo que el límite de avisos solo contó."""
    for clave, cola in colas.items():
        for es_lectura, (_, suprimidos) in cola.avisos.items():
            if suprimidos:
                logger.warning(
                    "Cola MQTT %s: %d avisos de %s suprimidos desde el último (fin de la sesión; "
                    "descartes de esa cola en la sesión: %d).",
                    _nombre_cola(clave),
                    suprimidos,
                    "lecturas descartadas" if es_lectura else "eventos perdidos",
                    cola.descartes,
                )


async def _vaciar(colas: dict[str, _ColaEquipo]) -> None:
    pendientes = [cola.cola.join() for cola in colas.values()]
    if not pendientes:
        return
    try:
        await asyncio.wait_for(asyncio.gather(*pendientes), SEGUNDOS_VACIADO_COLAS)
    except TimeoutError:
        # Las lecturas sin acuse vuelven desde LittleFS; los eventos no.
        logger.warning(
            "Quedaron mensajes MQTT sin procesar al cerrar la sesión: %d lecturas en espera (el nodo las "
            "reenviará) y %d eventos en espera (se pierden), además de los que estaban en curso.",
            sum(cola.lecturas for cola in colas.values()),
            sum(cola.eventos for cola in colas.values()),
        )


async def suscribir_o_fallar(client: aiomqtt.Client, topic: str) -> None:
    """Suscribe en QoS 1 y exige que el broker lo conceda.

    Un SUBACK con código de rechazo (>= 0x80) no lanza excepción en aiomqtt:
    el backend quedaba conectado pero sin suscripciones, sin recibir lecturas y
    sin ningún error visible. Pasó al reiniciar EMQX: el backend se reconectó
    antes de que el broker cargara sus reglas de autorización y la
    suscripción se denegó. Al fallar aquí, la reconexión con backoff vuelve a
    intentarlo cuando el broker ya está listo.
    """
    concedidos = await client.subscribe(topic, qos=1)
    # aiomqtt 2.x entrega `ReasonCode` de paho (también en MQTT 3.1.1); el
    # código numérico está en `.value`.
    if any(getattr(codigo, "value", codigo) >= 0x80 for codigo in concedidos):
        raise aiomqtt.MqttError(f"El broker rechazó la suscripción a {topic} (SUBACK {list(concedidos)})")


async def _sesion_una_vez(settings: Settings, manejador: MensajeHandler) -> None:
    """Una conexión completa: conectar, suscribirse y consumir hasta que caiga."""
    async with build_client(settings) as client:
        # QoS 1 (HU-11): el broker entrega a cada suscriptor con el menor QoS
        # entre publicación y suscripción; suscrito en QoS 0, el tramo
        # broker→backend era "como mucho una vez" aunque el nodo publique en 1.
        for topic in (TOPIC_LECTURAS, TOPIC_EVENTOS):
            await suscribir_o_fallar(client, topic)
        logger.info("Conectado al broker MQTT %s:%s", settings.mqtt_host, settings.mqtt_port)
        ESTADO_CONEXION.marcar(True)
        try:
            await consumir_mensajes(client, manejador)
        finally:
            ESTADO_CONEXION.marcar(False)


async def consumir_con_reconexion(settings: Settings, manejador: MensajeHandler) -> None:
    """Mantiene viva la ingesta MQTT reconectando ante caídas del broker.

    Sin este bucle la primera desconexión terminaba la tarea consumidora en
    silencio: el backend seguía respondiendo por HTTP mientras dejaba de
    recibir lecturas de los ESP32 indefinidamente (RF-05/RF-06). Es el peor
    modo de fallo posible aquí, porque no es visible desde fuera.

    HU-12 esc. 3: la espera crece (1, 2, 4, 8 s…) hasta el tope
    MQTT_RECONEXION_ESPERA_MAXIMA_S (10 s por defecto) mientras los intentos
    fallan sin conectar o las sesiones caen enseguida. Una sesión que se
    sostuvo al menos RECONEXION_SESION_ESTABLE_SEGUNDOS reinicia la espera a
    1 s: si no, tras varios cortes una caída breve del broker dejaba la
    ingesta parada hasta el tope aunque el broker ya estuviera disponible.

    D5: el tope acota también lo que tarda la ingesta en volver cuando el
    broker vuelve tras una caída larga: como mucho una espera, porque el
    broker reiniciado no conserva la sesión y lo publicado mientras tanto solo
    se recupera porque el nodo lo reenvía.
    """
    maxima = settings.mqtt_reconexion_espera_maxima_s
    espera = min(RECONEXION_ESPERA_INICIAL_SEGUNDOS, maxima)
    while True:
        sesiones_previas = ESTADO_CONEXION.sesiones_establecidas
        try:
            await _sesion_una_vez(settings, manejador)
            espera = _espera_tras_sesion(espera, sesiones_previas)
            espera_efectiva = _con_jitter(espera)
            # El iterador terminó sin error: el broker cerró la sesión.
            logger.warning(
                "El flujo de mensajes MQTT terminó; se reintentará la conexión en %.1f s.", espera_efectiva
            )
        except asyncio.CancelledError:
            raise
        except aiomqtt.MqttError as exc:
            espera = _espera_tras_sesion(espera, sesiones_previas)
            espera_efectiva = _con_jitter(espera)
            logger.warning("Conexión MQTT perdida (%s). Reintentando en %.1f s.", exc, espera_efectiva)
        except Exception:
            espera = _espera_tras_sesion(espera, sesiones_previas)
            espera_efectiva = _con_jitter(espera)
            logger.exception("Error inesperado en la sesión MQTT. Reintentando en %.1f s.", espera_efectiva)

        await asyncio.sleep(espera_efectiva)
        espera = min(espera * 2, maxima)


def _con_jitter(espera: float) -> float:
    """Acorta la espera al azar hasta RECONEXION_JITTER (nunca la alarga)."""
    return espera * (1.0 - RECONEXION_JITTER * _aleatorio())


class ExclusionDeInstancia(Protocol):
    """D10: candado que impide que dos procesos del backend conecten a la vez
    con el mismo client_id (ver infrastructure/database/exclusion_instancia)."""

    async def adquirir(self) -> bool: ...

    async def vigente(self) -> bool: ...


async def consumir_con_exclusion(
    settings: Settings, manejador: MensajeHandler, exclusion: ExclusionDeInstancia
) -> None:
    """D10 (HU-12 esc. 4): conecta al broker solo con el candado de instancia.

    Sin él no hay conexión MQTT: otra instancia está consumiendo con el mismo
    client_id y conectar la expulsaría. Se reintenta cada
    `mqtt_exclusion_reintento_segundos`, de modo que en un redeploy la
    instancia nueva toma el relevo en cuanto la anterior cierra. Mientras
    consume se comprueba el candado con la misma cadencia. Si su conexión se
    cortó, se intenta recuperar (si lo retiene la sesión zombi de este mismo
    proceso, `ExclusionInstancia` la termina); si lo tiene otra instancia o
    PostgreSQL no responde, este proceso deja de consumir: solo se consume con
    el candado comprobado.
    """
    reintento = settings.mqtt_exclusion_reintento_segundos
    # Un WARNING por cambio de estado («ocupado» / «sin_conexion»), no uno por
    # reintento: con PostgreSQL caído no se culpa a otra instancia.
    avisado: str | None = None
    while True:
        try:
            obtenido = await exclusion.adquirir()
            estado = None if obtenido else "ocupado"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Sin poder comprobarlo no se conecta: otra instancia podría tenerlo.
            estado = "sin_conexion"
            if avisado != estado:
                logger.warning(
                    "No se pudo comprobar el candado de instancia: PostgreSQL no responde (%s). Este "
                    "proceso NO se conecta al broker y reintenta cada %g s.", type(exc).__name__, reintento,
                )
        if estado == "ocupado" and avisado != estado:
            logger.warning(
                "El consumidor MQTT lo tiene otra instancia del backend (candado de instancia "
                "ocupado): este proceso NO se conecta al broker y reintenta cada %g s.", reintento
            )
        if estado is not None:
            avisado = estado
            await asyncio.sleep(reintento)
            continue
        if avisado is not None:
            logger.warning("Candado de instancia obtenido: este proceso toma el consumidor MQTT.")
        avisado = None
        consumidor = asyncio.create_task(consumir_con_reconexion(settings, manejador))
        try:
            while True:
                await asyncio.wait({consumidor}, timeout=reintento)
                if consumidor.done():
                    # consumir_con_reconexion no termina por sí sola: propagar.
                    consumidor.result()
                    return
                if await exclusion.vigente():
                    continue
                try:
                    recuperado = await exclusion.adquirir()
                except Exception as exc:
                    # Sin candado comprobado no se consume: en una partición
                    # parcial (solo este proceso pierde PostgreSQL) el servidor
                    # suelta la sesión, otra instancia lo toma y se conecta con
                    # el mismo client_id. Sin base tampoco se pueden persistir
                    # lecturas; la sesión persistente del broker las retiene.
                    logger.warning(
                        "Se perdió el candado de instancia y PostgreSQL no responde (%s): "
                        "se desconecta el consumidor MQTT de este proceso.", type(exc).__name__,
                    )
                    avisado = "sin_conexion"
                    break
                if not recuperado:
                    logger.warning(
                        "Se perdió el candado de instancia y otra instancia lo tomó: "
                        "se desconecta el consumidor MQTT de este proceso."
                    )
                    avisado = "ocupado"
                    break
        finally:
            consumidor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await consumidor


def _espera_tras_sesion(espera: float, sesiones_previas: int) -> float:
    """Espera antes del próximo intento: la inicial si el intento que acaba de
    terminar conectó y se sostuvo; si no, la que tocaba según el backoff."""
    conecto = ESTADO_CONEXION.sesiones_establecidas > sesiones_previas
    duracion = ESTADO_CONEXION.ultima_sesion_s
    if conecto and duracion is not None and duracion >= RECONEXION_SESION_ESTABLE_SEGUNDOS:
        return RECONEXION_ESPERA_INICIAL_SEGUNDOS
    return espera


@contextlib.asynccontextmanager
async def mqtt_session(
    settings: Settings, manejador: MensajeHandler, exclusion: ExclusionDeInstancia | None = None
) -> AsyncIterator[asyncio.Task]:
    """Ciclo de vida de la ingesta MQTT para el lifespan de FastAPI.

    Cede la tarea consumidora y no un cliente: con reconexión automática el
    cliente concreto cambia en cada reintento, así que guardar la referencia a
    uno solo daría una idea falsa de sesión estable. Con `exclusion` (D10) la
    tarea solo conecta mientras tiene el candado de instancia.
    """
    if exclusion is None:
        task = asyncio.create_task(consumir_con_reconexion(settings, manejador))
    else:
        task = asyncio.create_task(consumir_con_exclusion(settings, manejador, exclusion))
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
