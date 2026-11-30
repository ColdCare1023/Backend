import asyncio
import contextlib
import json
import logging
import time
import weakref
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

# Broadcasters vivos del proceso: el lanzador (scripts.arrancar_api) los cierra
# al iniciarse el apagado sin conocer el `app.state` de la aplicación.
_ACTIVOS: "weakref.WeakSet[SSEBroadcaster]" = weakref.WeakSet()


class SSEBroadcaster:
    """Difunde eventos de lecturas térmicas a todos los clientes SSE conectados."""

    def __init__(self, reloj: Callable[[], float] = time.monotonic) -> None:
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
        _ACTIVOS.add(self)

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=TAM_COLA_SUSCRIPTOR)
        self._subscribers.add(queue)
        if self.cerrado:
            _avisar_fin(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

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
        se serializa); el dato ya quedó en PostgreSQL para consultas históricas."""
        if not self._subscribers or self.cerrado:
            return
        mensaje = json.dumps(evento, default=str, ensure_ascii=False)
        mensaje = f"event: {tipo}\ndata: {mensaje}"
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
        self._subscribers.discard(queue)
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
