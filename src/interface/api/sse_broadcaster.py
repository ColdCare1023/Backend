import asyncio
import contextlib
import json
import logging
import secrets
import time
import weakref
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone

logger = logging.getLogger("interface.api.sse_broadcaster")

# N1: lo que recibe un stream en su cola cuando el proceso empieza a apagarse.
FIN_DEL_FLUJO = object()
# HU-32 esc. 3: lo que recibe un stream cuya cola se llenó (cliente que no lee).
CERRADO_POR_COLA_LLENA = object()

# HU-32 esc. 3: eventos pendientes de enviar que admite cada flujo SSE. Con la
# cola llena el cliente ya perdió eventos: se le cierra el flujo (ver
# `publicar`) y el navegador reconecta con un ticket nuevo.
TAM_COLA_SUSCRIPTOR = 100
# Como mucho un WARNING por cola llena en este intervalo; el siguiente resume
# los que se callaron. El total queda en /health/detalle (`sse`).
SEGUNDOS_ENTRE_AVISOS_DESCARTE = 60.0
# HU-19 esc. 1: eventos que se retienen para reenviarlos a un cliente que
# reconecta con Last-Event-ID. Mayor que la cola de un flujo, para que un
# cliente cerrado por cola llena recupere todo lo que se le descartó; 2000
# cubre la ráfaga del banco de HU-12 (20 nodos x 50 lecturas = 1000 eventos).
# Configurable con SSE_TAM_BUFFER_REENVIO.
TAM_BUFFER_REENVIO = 2000
# HU-19 esc. 1 con una sola pestaña: segundos, desde que se va el último
# cliente, durante los que los eventos se siguen reteniendo (sin despacharse)
# para reenviarlos cuando reconecte. Cubre el backoff del frontend (1 s a
# 30 s). Pasado ese tiempo, HU-19 esc. 2: sin clientes ni se serializa.
# Configurable con SSE_RETENCION_SIN_CLIENTES_S (0 = no retener).
SEGUNDOS_RETENCION_SIN_CLIENTES = 60.0
# Evento que pide al cliente recargar por la API REST: lo perdido no puede
# reenviarse (otra instancia, id fuera del buffer o emitido sin clientes).
EVENTO_RESINCRONIZAR = "resincronizar"

# Broadcasters vivos del proceso: el lanzador (scripts.arrancar_api) los cierra
# al iniciarse el apagado sin conocer el `app.state` de la aplicación.
_ACTIVOS: "weakref.WeakSet[SSEBroadcaster]" = weakref.WeakSet()


class SSEBroadcaster:
    """Difunde eventos de lecturas térmicas a todos los clientes SSE conectados."""

    def __init__(
        self,
        reloj: Callable[[], float] = time.monotonic,
        tam_buffer_reenvio: int = TAM_BUFFER_REENVIO,
        segundos_retencion_sin_clientes: float = SEGUNDOS_RETENCION_SIN_CLIENTES,
    ) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self.cerrado = False
        # HU-32 esc. 3: descartes desde el arranque del proceso.
        self._eventos_descartados = 0
        self._cerrados_por_cola_llena = 0
        self._ultimo_descarte_en: datetime | None = None
        self._reloj = reloj
        self._max_descartados_por_flujo = 0
        self._ultimo_aviso: float | None = None
        # Cierres (y sus eventos) que no tuvieron WARNING propio por el límite
        # de frecuencia; el siguiente WARNING los resume.
        self._avisos_suprimidos = 0
        self._eventos_suprimidos = 0
        # HU-19 esc. 1: ids `<instancia>-<n>`. La instancia distingue un id de
        # otro proceso (redespliegue) de uno propio; `n` crece por evento.
        self._instancia = secrets.token_hex(4)
        self._ultimo_n = 0
        # (n, mensaje) consecutivos; se vacía si un evento no se retuvo (sin
        # clientes), porque un reenvío con huecos ocultaría la pérdida.
        self._tam_buffer_reenvio = tam_buffer_reenvio
        self._retenidos: deque[tuple[int, str]] = deque(maxlen=tam_buffer_reenvio)
        # Momento (reloj) en que se fue el último cliente; None mientras haya
        # alguno o si nunca hubo ninguno (desde el arranque no se retiene).
        self._segundos_retencion = segundos_retencion_sin_clientes
        self._sin_clientes_desde: float | None = None
        self._eventos_reenviados = 0
        self._reconexiones_con_reenvio = 0
        self._reconexiones_sin_reenvio = 0
        _ACTIVOS.add(self)

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=TAM_COLA_SUSCRIPTOR)
        self._subscribers.add(queue)
        self._sin_clientes_desde = None
        if self.cerrado:
            _avisar_fin(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)
        if not self._subscribers:
            self._sin_clientes_desde = self._reloj()

    def _reteniendo_sin_clientes(self) -> bool:
        return (
            self._sin_clientes_desde is not None
            and self._reloj() - self._sin_clientes_desde < self._segundos_retencion
        )

    def cerrar(self) -> int:
        """N1: apagado del proceso. Cada stream abierto (y el que abra después)
        recibe `FIN_DEL_FLUJO` y termina; el EventSource del navegador reconecta
        solo, ya contra la instancia nueva. Sin esto un tablero abierto retenía
        la conexión para siempre y uvicorn no llegaba al shutdown del lifespan.
        Devuelve cuántos streams había abiertos."""
        self.cerrado = True
        for queue in list(self._subscribers):
            _avisar_fin(queue)
        return len(self._subscribers)

    async def publicar(self, evento: dict, tipo: str = "lectura") -> None:
        """Publica evento SSE tipado. `tipo` permite alertas, recuperación y
        estados IA sin obligar al cliente a inferirlos desde texto.

        HU-19 esc. 2: sin clientes conectados el despacho se omite (ni siquiera
        se serializa); el dato ya quedó en PostgreSQL para consultas históricas.
        Excepción acotada (HU-19 esc. 1): durante SSE_RETENCION_SIN_CLIENTES_S
        desde que se fue el último cliente el evento se serializa y se retiene,
        sin despacharlo, para reenviarlo a la pestaña que está reconectando."""
        if self.cerrado:
            return
        self._ultimo_n += 1
        if not self._subscribers and not self._reteniendo_sin_clientes():
            # El id se consume igual: quien reconecte sabrá que hubo un hueco.
            self._retenidos.clear()
            return
        mensaje = json.dumps(evento, default=str, ensure_ascii=False)
        # HU-19 esc. 1: el `id` va al final del bloque (el orden de los campos
        # no importa en SSE) y el navegador lo guarda como lastEventId.
        mensaje = f"event: {tipo}\ndata: {mensaje}\nid: {self._instancia}-{self._ultimo_n}"
        self._retenidos.append((self._ultimo_n, mensaje))
        for queue in list(self._subscribers):
            if queue.full():
                self._cerrar_por_cola_llena(queue)
                continue
            await queue.put(mensaje)

    def _cerrar_por_cola_llena(self, queue: asyncio.Queue) -> None:
        """HU-32 esc. 3: el cliente dejó de leer y ya perdió eventos. Seguir
        descartando en silencio dejaba la pestaña en «En vivo» con datos
        viejos; cerrarle el flujo lo pone en «Reconectando…» y el navegador
        reconecta. Lo pendiente se vacía (ya no es «en vivo») y cuenta como
        descartado junto con el evento que no cupo; la suscripción sale del
        conjunto para no volver a ofrecerle eventos."""
        pendientes = 0
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            pendientes += 1
        queue.put_nowait(CERRADO_POR_COLA_LLENA)
        self.unsubscribe(queue)
        descartados = pendientes + 1
        self._eventos_descartados += descartados
        self._cerrados_por_cola_llena += 1
        self._max_descartados_por_flujo = max(self._max_descartados_por_flujo, descartados)
        self._ultimo_descarte_en = datetime.now(tz=timezone.utc)
        ahora = self._reloj()
        if self._ultimo_aviso is not None and ahora - self._ultimo_aviso < SEGUNDOS_ENTRE_AVISOS_DESCARTE:
            self._avisos_suprimidos += 1
            self._eventos_suprimidos += descartados
            # La cifra de este cliente no se pierde aunque no tenga WARNING.
            logger.debug(
                "Flujo SSE cerrado por cola llena (tope %d): %d eventos descartados para ese cliente "
                "(WARNING suprimido por el límite de frecuencia).",
                TAM_COLA_SUSCRIPTOR, descartados,
            )
            return
        suprimidos, suprimidos_eventos = self._avisos_suprimidos, self._eventos_suprimidos
        self._avisos_suprimidos, self._eventos_suprimidos, self._ultimo_aviso = 0, 0, ahora
        logger.warning(
            "Flujo SSE cerrado por cola llena (tope %d): %d eventos descartados para ese cliente, que "
            "debe reconectar; %d cierres más (%d eventos) desde el aviso anterior. Desde el arranque: "
            "%d flujos cerrados, %d eventos descartados.",
            TAM_COLA_SUSCRIPTOR, descartados, suprimidos, suprimidos_eventos,
            self._cerrados_por_cola_llena, self._eventos_descartados,
        )

    def reenviar_desde(self, ultimo_id: str | None) -> list[str] | None:
        """HU-19 esc. 1: eventos posteriores a `ultimo_id` (Last-Event-ID) para
        enviarlos al reconectar, en orden. Lista vacía si no se perdió nada o
        no hay id; None si no pueden reenviarse completos (otra instancia, id
        inválido o fuera del buffer, o eventos que no se retuvieron) y el
        cliente debe resincronizar por la API REST.

        Es síncrono a propósito: llamado justo después de `subscribe()`, sin
        `await` entre ambos, ningún evento puede quedar en el reenvío y en la
        cola a la vez, ni en ninguno de los dos."""
        if not ultimo_id:
            return []
        instancia, _, numero = ultimo_id.rpartition("-")
        if instancia != self._instancia or not numero.isdigit():
            self._reconexiones_sin_reenvio += 1
            return None
        desde = int(numero)
        if desde > self._ultimo_n:
            self._reconexiones_sin_reenvio += 1
            return None
        if desde == self._ultimo_n:
            return []
        if not self._retenidos or self._retenidos[0][0] > desde + 1:
            self._reconexiones_sin_reenvio += 1
            return None
        pendientes = [mensaje for n, mensaje in self._retenidos if n > desde]
        self._reconexiones_con_reenvio += 1
        self._eventos_reenviados += len(pendientes)
        return pendientes

    def estado(self) -> dict:
        """HU-32 esc. 3: para /health/detalle (`sse`)."""
        return {
            "suscriptores": len(self._subscribers),
            "tam_cola": TAM_COLA_SUSCRIPTOR,
            "eventos_descartados": self._eventos_descartados,
            "suscriptores_cerrados_por_cola_llena": self._cerrados_por_cola_llena,
            # Por suscriptor: cada flujo se cierra una sola vez, con lo que perdió.
            "max_eventos_descartados_por_flujo": self._max_descartados_por_flujo,
            "ultimo_descarte_en": self._ultimo_descarte_en.isoformat() if self._ultimo_descarte_en else None,
            # HU-19 esc. 1: reenvío tras reconexión (Last-Event-ID).
            "ultimo_id": f"{self._instancia}-{self._ultimo_n}" if self._ultimo_n else None,
            "tam_buffer_reenvio": self._tam_buffer_reenvio,
            "segundos_retencion_sin_clientes": self._segundos_retencion,
            "eventos_reenviados": self._eventos_reenviados,
            "reconexiones_con_reenvio": self._reconexiones_con_reenvio,
            "reconexiones_sin_reenvio": self._reconexiones_sin_reenvio,
        }


def _avisar_fin(queue: asyncio.Queue) -> None:
    # Con la cola llena (cliente lento) se descarta lo más antiguo: el aviso de
    # fin no puede esperar a que el navegador lea 100 mensajes.
    if queue.full():
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    queue.put_nowait(FIN_DEL_FLUJO)


def cerrar_todos() -> int:
    """N1: cierra los flujos SSE de todos los broadcasters del proceso.
    Devuelve cuántos streams había abiertos."""
    abiertos = 0
    for broadcaster in list(_ACTIVOS):
        # Uno de otro bucle de eventos ya cerrado (p. ej. en pruebas) no impide
        # cerrar los demás.
        with contextlib.suppress(RuntimeError):
            abiertos += broadcaster.cerrar()
    return abiertos
