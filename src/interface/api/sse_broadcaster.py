import asyncio
import contextlib
import json
import weakref

# N1: lo que recibe un stream en su cola cuando el proceso empieza a apagarse.
FIN_DEL_FLUJO = object()

# Broadcasters vivos del proceso: el lanzador (scripts.arrancar_api) los cierra
# al iniciarse el apagado sin conocer el `app.state` de la aplicación.
_ACTIVOS: "weakref.WeakSet[SSEBroadcaster]" = weakref.WeakSet()


class SSEBroadcaster:
    """Difunde eventos de lecturas térmicas a todos los clientes SSE conectados."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self.cerrado = False
        _ACTIVOS.add(self)

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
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
                continue
            await queue.put(mensaje)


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
