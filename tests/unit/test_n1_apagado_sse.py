"""N1 (banco de integración 2026-11-29): con un tablero abierto (stream SSE), un
SIGTERM dejaba uvicorn en «Waiting for connections to close» para siempre: el
generador SSE solo terminaba cuando el cliente se desconectaba y el lanzador no
fijaba `timeout_graceful_shutdown`. El banco tuvo que matar el proceso a los
10 s, así que el shutdown del lifespan no corrió (sin desconexión MQTT ordenada
ni `despachador.detener`). En Railway equivale a esperar el SIGKILL de la
plataforma en cada redespliegue con tableros abiertos.

Ahora, al iniciarse el apagado, el lanzador cierra los flujos SSE (el navegador
reconecta solo, ya contra el despliegue nuevo) y uvicorn tiene un tope de
gracia, de modo que el lifespan llega a cerrar MQTT de forma ordenada."""

import asyncio
import contextlib

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import StreamingResponse
from starlette.routing import Route

from scripts import arrancar_api
from src.interface.api import sse_broadcaster
from src.interface.api.sse_broadcaster import SSEBroadcaster
from src.interface.api.sse_router import _event_stream


class _RequestFalsa:
    """Un cliente que nunca se desconecta (un tablero abierto)."""

    def __init__(self, broadcaster) -> None:
        estado = type("S", (), {"sse_broadcaster": broadcaster})()
        self.app = type("App", (), {"state": estado})()

    async def is_disconnected(self) -> bool:
        return False


async def test_cerrar_el_broadcaster_termina_un_stream_abierto_sin_esperar_al_keep_alive():
    broadcaster = SSEBroadcaster()
    cerrados = []
    generador = _event_stream(_RequestFalsa(broadcaster), None, lambda: cerrados.append(True))
    assert await generador.__anext__() == ": connected\n\n"
    siguiente = asyncio.ensure_future(generador.__anext__())
    await asyncio.sleep(0.05)  # el stream ya espera en la cola

    broadcaster.cerrar()

    # Sin el cierre, la espera dura 15 s (keep-alive) y luego sigue para siempre.
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(siguiente, timeout=1)
    assert cerrados == [True], "el cupo del usuario (BE-019) se libera"
    assert broadcaster._subscribers == set()


async def test_un_stream_con_la_cola_llena_tambien_termina():
    """Un cliente lento con 100 mensajes pendientes no retrasa el apagado."""
    broadcaster = SSEBroadcaster()
    generador = _event_stream(_RequestFalsa(broadcaster))
    assert await generador.__anext__() == ": connected\n\n"
    (cola,) = broadcaster._subscribers
    while not cola.full():
        cola.put_nowait("event: lectura\ndata: {}")

    broadcaster.cerrar()

    recibidos = []
    async with asyncio.timeout(1):
        async for trozo in generador:
            recibidos.append(trozo)
    # Lo pendiente no se envía: el navegador reconecta y vuelve a consultar.
    assert recibidos == []


async def test_un_stream_que_abre_durante_el_apagado_termina_enseguida():
    broadcaster = SSEBroadcaster()
    broadcaster.cerrar()

    async with asyncio.timeout(1):
        trozos = [trozo async for trozo in _event_stream(_RequestFalsa(broadcaster))]

    assert trozos == [": connected\n\n"]
    assert broadcaster._subscribers == set()


async def test_cerrar_todos_cierra_cada_broadcaster_del_proceso():
    """El lanzador no conoce el `app.state` de la aplicación: cierra todos."""
    uno, otro = SSEBroadcaster(), SSEBroadcaster()
    cola_uno, cola_otro = uno.subscribe(), otro.subscribe()

    abiertos = sse_broadcaster.cerrar_todos()

    assert uno.cerrado and otro.cerrado
    assert abiertos >= 2
    assert cola_uno.get_nowait() is sse_broadcaster.FIN_DEL_FLUJO
    assert cola_otro.get_nowait() is sse_broadcaster.FIN_DEL_FLUJO


async def test_un_broadcaster_cerrado_no_publica_mas():
    broadcaster = SSEBroadcaster()
    cola = broadcaster.subscribe()
    broadcaster.cerrar()
    cola.get_nowait()  # el aviso de fin

    await broadcaster.publicar({"n": 1}, "lectura")

    assert cola.empty()


def _app_con_sse(eventos: list[str]) -> Starlette:
    """Aplicación mínima con el mismo stream y el mismo `app.state` que la real."""

    @contextlib.asynccontextmanager
    async def lifespan(app):
        app.state.sse_broadcaster = SSEBroadcaster()
        yield
        eventos.append("lifespan_shutdown")

    async def lecturas(request):
        return StreamingResponse(_event_stream(request), media_type="text/event-stream")

    return Starlette(routes=[Route("/api/sse/lecturas", lecturas)], lifespan=lifespan)


async def test_con_un_tablero_abierto_el_apagado_termina_y_corre_el_shutdown_del_lifespan():
    eventos: list[str] = []
    config = uvicorn.Config(
        _app_con_sse(eventos), host="127.0.0.1", port=0, log_level="warning",
        # Tope holgado a propósito: el apagado debe terminar porque el stream se
        # cierra, no porque venza el tope.
        timeout_graceful_shutdown=60,
    )
    servidor = arrancar_api.ServidorColdCare(config)
    tarea = asyncio.create_task(servidor.serve())
    try:
        async with asyncio.timeout(5):
            while not servidor.started:
                await asyncio.sleep(0.02)
        puerto = servidor.servers[0].sockets[0].getsockname()[1]

        async with httpx.AsyncClient(timeout=10) as cliente:
            async with cliente.stream("GET", f"http://127.0.0.1:{puerto}/api/sse/lecturas") as respuesta:
                trozos = respuesta.aiter_text()
                assert await anext(trozos) == ": connected\n\n"

                servidor.should_exit = True  # lo que hace el SIGTERM (handle_exit)

                async with asyncio.timeout(5):
                    resto = [t async for t in trozos]
        async with asyncio.timeout(5):
            await tarea
    finally:
        if not tarea.done():
            servidor.force_exit = True
            tarea.cancel()
            with contextlib.suppress(BaseException):
                await tarea

    assert resto == []
    assert eventos == ["lifespan_shutdown"], "el lifespan (MQTT, despachador) cierra de forma ordenada"
