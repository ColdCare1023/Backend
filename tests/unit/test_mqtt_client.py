"""Pruebas del cliente MQTT (RF-05/RF-06, RNF-05).

Este módulo no tenía ninguna prueba: por eso convivió durante meses con una
llamada al constructor de aiomqtt escrita contra la API 1.x, que en la 2.x
lanza TypeError antes de intentar conectarse siquiera.
"""

import asyncio
import itertools
import ssl

import aiomqtt
import pytest

from src.infrastructure.config import Settings
from src.infrastructure.mqtt import mqtt_client


def _settings(**extra) -> Settings:
    base = {
        "environment": "test",
        "mqtt_host": "broker.ejemplo.test",
        "mqtt_port": 8883,
        "mqtt_username": "backend_service",
        "mqtt_password": "clave-de-broker",
        "mqtt_client_id": "backend-pruebas",
    }
    base.update(extra)
    return Settings(**base)


def _sin_jitter(monkeypatch) -> None:
    """Fija el sorteo del jitter en 0: la espera es exactamente la del backoff."""
    monkeypatch.setattr(mqtt_client, "_aleatorio", lambda: 0.0)


@pytest.mark.asyncio
async def test_build_client_construye_un_cliente_aiomqtt_real():
    """S-01: con los nombres de parámetro de aiomqtt 1.x esto lanzaba
    `TypeError: unexpected keyword argument 'ssl_context'`, de modo que la
    ingesta MQTT no funcionaba en ningún despliegue."""
    cliente = mqtt_client.build_client(_settings(mqtt_tls_enabled=True))

    assert isinstance(cliente, aiomqtt.Client)


@pytest.mark.asyncio
async def test_build_client_con_tls_habilitado_pasa_un_contexto_ssl():
    """RNF-05: el transporte ESP32↔broker↔backend debe ir cifrado."""
    cliente = mqtt_client.build_client(_settings(mqtt_tls_enabled=True))

    assert isinstance(cliente._client._ssl_context, ssl.SSLContext)


@pytest.mark.asyncio
async def test_build_client_sin_tls_no_configura_contexto_ssl():
    cliente = mqtt_client.build_client(_settings(mqtt_tls_enabled=False))

    assert cliente._client._ssl_context is None


def test_build_ssl_context_verifica_certificado_y_hostname():
    contexto = mqtt_client.build_ssl_context(True)

    assert contexto.verify_mode == ssl.CERT_REQUIRED
    assert contexto.check_hostname is True
    assert mqtt_client.build_ssl_context(False) is None


class _MensajeFalso:
    topic = "farmacias/ESP32-01/lecturas"
    payload = b"{}"


class _ClienteFalso:
    """Cliente mínimo con `messages` como PROPIEDAD, igual que aiomqtt 2.x."""

    def __init__(self, mensajes):
        self._mensajes = mensajes

    @property
    def messages(self):
        async def generador():
            for mensaje in self._mensajes:
                yield mensaje

        return generador()


@pytest.mark.asyncio
async def test_consumir_mensajes_entrega_cada_mensaje_al_manejador():
    """`client.messages` es propiedad, no método: invocarla como `messages()`
    reventaba el consumidor en el primer mensaje."""
    recibidos = []

    async def manejador(cliente, mensaje):
        recibidos.append(mensaje)

    await mqtt_client.consumir_mensajes(_ClienteFalso([_MensajeFalso(), _MensajeFalso()]), manejador)

    assert len(recibidos) == 2


@pytest.mark.asyncio
async def test_un_mensaje_que_falla_no_detiene_el_consumo_de_los_siguientes():
    procesados = []

    async def manejador(cliente, mensaje):
        procesados.append(mensaje)
        if len(procesados) == 1:
            raise ValueError("payload corrupto")

    await mqtt_client.consumir_mensajes(_ClienteFalso([_MensajeFalso(), _MensajeFalso()]), manejador)

    assert len(procesados) == 2


@pytest.mark.asyncio
async def test_la_ingesta_se_reconecta_tras_una_caida_del_broker(monkeypatch):
    """S-02: antes, la primera MqttError terminaba la tarea consumidora en
    silencio y el backend dejaba de ingerir lecturas indefinidamente."""
    intentos = []

    async def sesion_que_cae(settings, manejador):
        intentos.append(settings)
        raise aiomqtt.MqttError("broker inaccesible")

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion_que_cae)
    monkeypatch.setattr(mqtt_client, "RECONEXION_ESPERA_INICIAL_SEGUNDOS", 0.001)

    async def manejador(mensaje):  # pragma: no cover - nunca llega a llamarse
        return None

    tarea = asyncio.create_task(mqtt_client.consumir_con_reconexion(_settings(), manejador))
    await asyncio.sleep(0.05)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea

    assert len(intentos) > 1, "la ingesta debe reintentar la conexión, no rendirse"


@pytest.mark.asyncio
async def test_la_reconexion_tambien_sobrevive_a_errores_no_mqtt(monkeypatch):
    """Un fallo de configuración TLS o de DNS no es un MqttError; tampoco debe
    matar la ingesta de forma permanente."""
    intentos = []

    async def sesion_que_cae(settings, manejador):
        intentos.append(settings)
        raise OSError("no se pudo resolver el host")

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion_que_cae)
    monkeypatch.setattr(mqtt_client, "RECONEXION_ESPERA_INICIAL_SEGUNDOS", 0.001)

    async def manejador(mensaje):  # pragma: no cover
        return None

    tarea = asyncio.create_task(mqtt_client.consumir_con_reconexion(_settings(), manejador))
    await asyncio.sleep(0.05)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea

    assert len(intentos) > 1


@pytest.mark.asyncio
async def test_tras_una_sesion_que_conecto_la_espera_vuelve_a_1_s(monkeypatch):
    """HU-12 esc. 3 / HU-55: tras una sesión que llegó a conectar, la espera de
    reconexión vuelve a 1 s. Antes seguía duplicándose desde el último fallo:
    tras varios cortes, una caída breve del broker dejaba la ingesta parada
    hasta 60 s aunque el broker ya estuviera disponible."""
    # 3 fallos sin conectar, 1 sesión que se sostiene 45 s y cae, 2 fallos más.
    guion = [False, False, False, True, False, False]
    esperas: list[float] = []
    reloj = {"t": 1000.0}
    monkeypatch.setattr(mqtt_client, "_monotonic", lambda: reloj["t"])

    async def sesion(settings, manejador):
        conecta = guion.pop(0)
        if conecta:
            mqtt_client.ESTADO_CONEXION.marcar(True)
            reloj["t"] += 45
            mqtt_client.ESTADO_CONEXION.marcar(False)
        raise aiomqtt.MqttError("broker inaccesible")

    async def dormir(segundos):
        esperas.append(segundos)
        if not guion:
            raise asyncio.CancelledError

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion)
    monkeypatch.setattr(mqtt_client.asyncio, "sleep", dormir)
    _sin_jitter(monkeypatch)

    async def manejador(mensaje):  # pragma: no cover
        return None

    with pytest.raises(asyncio.CancelledError):
        await mqtt_client.consumir_con_reconexion(_settings(), manejador)

    assert esperas == [1.0, 2.0, 4.0, 1.0, 2.0, 4.0]


@pytest.mark.asyncio
async def test_sesiones_que_caen_enseguida_no_reinician_la_espera(monkeypatch):
    """HU-12 (O-1): dos instancias con el mismo client_id (solape de un
    redeploy) se expulsan mutuamente; cada sesión dura un instante. La espera
    sigue el backoff en vez de reintentar cada segundo."""
    guion = [True, True, True, True]
    esperas: list[float] = []
    reloj = {"t": 1000.0}
    monkeypatch.setattr(mqtt_client, "_monotonic", lambda: reloj["t"])

    async def sesion(settings, manejador):
        guion.pop(0)
        mqtt_client.ESTADO_CONEXION.marcar(True)
        reloj["t"] += 2  # el broker la expulsa a los 2 s
        mqtt_client.ESTADO_CONEXION.marcar(False)
        raise aiomqtt.MqttError("sesión tomada por otro cliente")

    async def dormir(segundos):
        esperas.append(segundos)
        if not guion:
            raise asyncio.CancelledError

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion)
    monkeypatch.setattr(mqtt_client.asyncio, "sleep", dormir)
    _sin_jitter(monkeypatch)

    async def manejador(mensaje):  # pragma: no cover
        return None

    with pytest.raises(asyncio.CancelledError):
        await mqtt_client.consumir_con_reconexion(_settings(), manejador)

    assert esperas == [1.0, 2.0, 4.0, 8.0]
    assert mqtt_client.ESTADO_CONEXION.ultima_sesion_s == 2


@pytest.mark.asyncio
async def test_sin_conectar_la_espera_crece_hasta_el_tope(monkeypatch):
    """La espera sigue creciendo (1, 2, 4, 8 s) mientras no se conecte nunca y
    se queda en el tope (MQTT_RECONEXION_ESPERA_MAXIMA_S, 10 s por defecto)."""
    intentos = {"n": 0}
    esperas: list[float] = []

    async def sesion(settings, manejador):
        intentos["n"] += 1
        raise aiomqtt.MqttError("broker inaccesible")

    async def dormir(segundos):
        esperas.append(segundos)
        if len(esperas) >= 9:
            raise asyncio.CancelledError

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion)
    monkeypatch.setattr(mqtt_client.asyncio, "sleep", dormir)
    _sin_jitter(monkeypatch)

    async def manejador(mensaje):  # pragma: no cover
        return None

    with pytest.raises(asyncio.CancelledError):
        await mqtt_client.consumir_con_reconexion(_settings(), manejador)

    assert esperas == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0, 10.0, 10.0, 10.0]


async def _esperas_sin_conectar(monkeypatch, settings, n: int) -> list[float]:
    """Esperas de los `n` primeros reintentos con el broker siempre inaccesible."""
    esperas: list[float] = []

    async def sesion(settings, manejador):
        raise aiomqtt.MqttError("broker inaccesible")

    async def dormir(segundos):
        esperas.append(segundos)
        if len(esperas) >= n:
            raise asyncio.CancelledError

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion)
    monkeypatch.setattr(mqtt_client.asyncio, "sleep", dormir)

    async def manejador(mensaje):  # pragma: no cover
        return None

    with pytest.raises(asyncio.CancelledError):
        await mqtt_client.consumir_con_reconexion(settings, manejador)
    return esperas


@pytest.mark.asyncio
async def test_d5_el_tope_de_la_espera_es_configurable(monkeypatch):
    """D5: MQTT_RECONEXION_ESPERA_MAXIMA_S fija el tope del backoff."""
    _sin_jitter(monkeypatch)
    esperas = await _esperas_sin_conectar(monkeypatch, _settings(mqtt_reconexion_espera_maxima_s=5), 6)
    assert esperas == [1.0, 2.0, 4.0, 5.0, 5.0, 5.0]


@pytest.mark.parametrize("valor", [0, 0.5, 61, 300])
def test_d5_el_tope_fuera_de_rango_se_rechaza_al_arrancar(valor):
    """Un tope menor que la espera inicial (1 s) reintentaría en bucle cerrado; uno
    mayor que 60 s vuelve a dejar la ingesta parada más de un minuto."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _settings(mqtt_reconexion_espera_maxima_s=valor)


@pytest.mark.asyncio
async def test_d5_el_jitter_solo_acorta_la_espera_y_nunca_supera_el_tope(monkeypatch):
    """D5: el jitter resta hasta un 20 % a cada espera (no la alarga): con el
    sorteo en su extremo la espera es el 80 % del backoff y sigue bajo el tope."""
    monkeypatch.setattr(mqtt_client, "_aleatorio", lambda: 1.0)
    esperas = await _esperas_sin_conectar(monkeypatch, _settings(), 7)
    assert esperas == pytest.approx([0.8, 1.6, 3.2, 6.4, 8.0, 8.0, 8.0])

    # Con el sorteo real, cada espera queda en [80 %, 100 %] del backoff.
    monkeypatch.setattr(mqtt_client, "_aleatorio", mqtt_client.random.random)
    esperas = await _esperas_sin_conectar(monkeypatch, _settings(), 50)
    base = [min(2.0**i, 10.0) for i in range(50)]
    assert all(0.8 * b <= e <= b for e, b in zip(esperas, base, strict=True))
    assert max(esperas) <= 10.0
    # Hay jitter de verdad: en el tramo del tope no son todas iguales.
    assert len(set(esperas[10:])) > 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sorteo", [0.0, 1.0])
async def test_d5_tras_volver_el_broker_la_ingesta_reconecta_dentro_del_tope(monkeypatch, sorteo):
    """D5 (banco de integración g1): broker detenido 45 s. Con el tope de 60 s
    los intentos caían en t = 0, 1, 3, 7, 15, 31 y 63 s: el backend reconectaba
    18 s después de volver el broker (17,8 s medidos) y abría SIN_DATOS. Con el
    tope de 10 s la ingesta reconecta, como mucho, 10 s después."""
    monkeypatch.setattr(mqtt_client, "_aleatorio", lambda: sorteo)
    reloj = {"t": 0.0}
    vuelve_en = 45.0
    intentos: list[float] = []

    async def sesion(settings, manejador):
        intentos.append(reloj["t"])
        if reloj["t"] < vuelve_en:
            raise aiomqtt.MqttError("broker inaccesible")
        raise asyncio.CancelledError  # conectó: fin de la simulación

    async def dormir(segundos):
        reloj["t"] += segundos

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion)
    monkeypatch.setattr(mqtt_client.asyncio, "sleep", dormir)

    async def manejador(mensaje):  # pragma: no cover
        return None

    with pytest.raises(asyncio.CancelledError):
        await mqtt_client.consumir_con_reconexion(_settings(), manejador)

    assert intentos[-1] >= vuelve_en
    assert intentos[-1] - vuelve_en <= 10.0
    # Mientras el broker no está, no se reintenta en bucle cerrado.
    assert all(b - a >= 0.8 for a, b in itertools.pairwise(intentos))


@pytest.mark.asyncio
async def test_mqtt_session_cancela_la_tarea_al_salir(monkeypatch):
    """Al apagarse el backend no debe quedar una tarea consumidora huérfana
    reintentando conexiones contra el broker."""

    async def sesion_que_cae(settings, manejador):
        await asyncio.sleep(3600)

    monkeypatch.setattr(mqtt_client, "_sesion_una_vez", sesion_que_cae)

    async def manejador(mensaje):  # pragma: no cover
        return None

    async with mqtt_client.mqtt_session(_settings(), manejador) as tarea:
        assert not tarea.done()

    assert tarea.cancelled() or tarea.done()


class _ClienteSuscripcion:
    def __init__(self, respuesta) -> None:
        self._respuesta = respuesta

    async def subscribe(self, topic, qos=0):
        return self._respuesta


@pytest.mark.asyncio
async def test_una_suscripcion_rechazada_por_el_broker_fuerza_la_reconexion():
    """SUBACK 0x80: sin esta comprobación el backend quedaba conectado y sordo."""
    with pytest.raises(aiomqtt.MqttError, match="rechazó la suscripción"):
        await mqtt_client.suscribir_o_fallar(_ClienteSuscripcion((128,)), mqtt_client.TOPIC_LECTURAS)


@pytest.mark.asyncio
async def test_una_suscripcion_concedida_en_qos_1_no_falla():
    await mqtt_client.suscribir_o_fallar(_ClienteSuscripcion((1,)), mqtt_client.TOPIC_LECTURAS)


@pytest.mark.asyncio
async def test_interpreta_los_reasoncode_que_devuelve_aiomqtt():
    """aiomqtt 2.x no devuelve enteros sino ReasonCode de paho."""
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.reasoncodes import ReasonCode

    concedido = [ReasonCode(PacketTypes.SUBACK, identifier=1)]
    await mqtt_client.suscribir_o_fallar(_ClienteSuscripcion(concedido), mqtt_client.TOPIC_LECTURAS)
    rechazado = [ReasonCode(PacketTypes.SUBACK, identifier=0x80)]
    with pytest.raises(aiomqtt.MqttError):
        await mqtt_client.suscribir_o_fallar(_ClienteSuscripcion(rechazado), mqtt_client.TOPIC_LECTURAS)


def test_hu54_d2_segundos_escuchando_suma_solo_los_tramos_conectados():
    """HU-54 (D2): el vigilante SIN_DATOS solo culpa al nodo del silencio
    ocurrido con la ingesta conectada."""
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    estado = mqtt_client.EstadoConexionMQTT()
    assert estado.segundos_escuchando(t0, t0 + timedelta(minutes=5)) == 0

    estado.marcar(True, cuando=t0)
    estado.marcar(False, cuando=t0 + timedelta(seconds=10))
    # Corte breve (3 s): sin gracia de reconexión del nodo (ver las pruebas siguientes).
    estado.marcar(True, cuando=t0 + timedelta(seconds=13))

    hasta = t0 + timedelta(seconds=28)
    assert estado.segundos_escuchando(t0 - timedelta(minutes=1), hasta) == 25
    # Solo la parte del tramo posterior a `desde`.
    assert estado.segundos_escuchando(t0 + timedelta(seconds=4), hasta) == 21
    assert estado.segundos_escuchando(t0 + timedelta(seconds=10), t0 + timedelta(seconds=13)) == 0
    assert estado.conectado is True and estado.desde == t0 + timedelta(seconds=13)


def test_hu54_d2_con_la_historia_recortada_lo_anterior_cuenta_como_escuchado(monkeypatch):
    """Con cientos de reconexiones se conservan solo los últimos tramos. Lo que
    queda fuera se cuenta como escuchado: ante la duda se detecta el SIN_DATOS
    en vez de callarlo."""
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(mqtt_client, "MAX_TRAMOS_CONEXION", 3)
    t0 = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    estado = mqtt_client.EstadoConexionMQTT()
    for i in range(5):  # 1 s conectado cada 4 s (cortes breves: sin gracia)
        estado.marcar(True, cuando=t0 + timedelta(seconds=4 * i))
        estado.marcar(False, cuando=t0 + timedelta(seconds=4 * i + 1))

    # Se conservan los tramos que empiezan en 8, 12 y 16 s; antes de 8 s, «escuchado».
    assert estado.segundos_escuchando(t0, t0 + timedelta(seconds=20)) == 8 + 3


def test_hu54_d2_tras_un_corte_largo_no_cuenta_la_reconexion_del_nodo():
    """Revisión D2: el nodo también tiene que reconectar al broker, con su
    backoff de 5 a 60 s (IoT/src/network/MQTTManager.h) más el drenaje del
    buffer. Tras un corte largo, los primeros GRACIA_RECONEXION_NODO_SEGUNDOS
    escuchando no se le atribuyen. Lo escuchado antes del corte sí cuenta."""
    from datetime import datetime, timedelta, timezone

    gracia = mqtt_client.GRACIA_RECONEXION_NODO_SEGUNDOS
    assert gracia >= 60 + 5  # backoff máximo del firmware + un reintento de drenaje
    t0 = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    estado = mqtt_client.EstadoConexionMQTT()
    estado.marcar(True, cuando=t0 - timedelta(minutes=5))
    estado.marcar(False, cuando=t0 + timedelta(seconds=5))
    vuelta = t0 + timedelta(seconds=96)
    estado.marcar(True, cuando=vuelta)

    assert estado.segundos_escuchando(t0, vuelta + timedelta(seconds=gracia)) == 5
    assert estado.segundos_escuchando(t0, vuelta + timedelta(seconds=gracia + 10)) == 15


def test_hu54_d2_la_gracia_sigue_aunque_la_conexion_vuelva_a_caer_un_instante():
    from datetime import datetime, timedelta, timezone

    gracia = mqtt_client.GRACIA_RECONEXION_NODO_SEGUNDOS
    t0 = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    estado = mqtt_client.EstadoConexionMQTT()
    estado.marcar(True, cuando=t0)  # vuelta tras un corte largo
    estado.marcar(False, cuando=t0 + timedelta(seconds=20))
    estado.marcar(True, cuando=t0 + timedelta(seconds=21))  # corte breve dentro de la gracia

    estado_previo = mqtt_client.EstadoConexionMQTT()
    estado_previo.marcar(True, cuando=t0 - timedelta(minutes=10))
    estado_previo.marcar(False, cuando=t0 - timedelta(minutes=2))
    estado_previo.marcar(True, cuando=t0)
    estado_previo.marcar(False, cuando=t0 + timedelta(seconds=20))
    estado_previo.marcar(True, cuando=t0 + timedelta(seconds=21))

    hasta = t0 + timedelta(seconds=gracia + 10)
    # Primer tramo desde el arranque: sin gracia (reinicio del backend, nodos conectados).
    assert estado.segundos_escuchando(t0, hasta) == gracia + 10 - 1
    # Tras un corte de 2 min la gracia se mide desde la vuelta y cubre el corte breve.
    assert estado_previo.segundos_escuchando(t0, hasta) == 10


def test_hu54_d2_los_cortes_breves_no_abren_gracia():
    """Expulsiones de pocos segundos (D10: dos instancias con el mismo
    client_id) no desconectan a los nodos: se sigue acumulando."""
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    estado = mqtt_client.EstadoConexionMQTT()
    estado.marcar(True, cuando=t0)
    estado.marcar(False, cuando=t0 + timedelta(seconds=10))
    corte = mqtt_client.CORTE_BREVE_SEGUNDOS
    estado.marcar(True, cuando=t0 + timedelta(seconds=10 + corte - 1))

    assert estado.segundos_escuchando(t0, t0 + timedelta(seconds=40)) == 40 - (corte - 1)
