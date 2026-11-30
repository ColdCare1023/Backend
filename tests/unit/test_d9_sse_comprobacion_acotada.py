"""D9: la comprobación de sesión de cada vuelta del stream SSE va protegida de la
cancelación (para que un cierre del cliente no corte la consulta a medias),
pero esa protección no puede durar para siempre: con PostgreSQL colgado (acepta
conexiones pero no responde), un stream cuyo cliente ya se fue seguía
reteniendo su cupo de BE-019 y su cola del broadcaster hasta que vencieran los
tiempos de la BD, y un usuario que reabría pestañas recibía 429."""

import logging
import time

import anyio
import pytest

from src.interface.api import sse_router
from src.interface.api.sse_broadcaster import SSEBroadcaster


class _Estado:
    def __init__(self) -> None:
        self.sse_broadcaster = SSEBroadcaster()


class _App:
    def __init__(self) -> None:
        self.state = _Estado()


class _RequestFalso:
    def __init__(self) -> None:
        self.app = _App()

    async def is_disconnected(self) -> bool:
        return False


@pytest.fixture
def tope_corto(monkeypatch):
    monkeypatch.setattr(sse_router, "SEGUNDOS_MAX_COMPROBACION_SESION", 0.2)


def test_el_tope_por_defecto_es_de_unos_segundos():
    assert 1 <= sse_router.SEGUNDOS_MAX_COMPROBACION_SESION <= 10


async def test_con_la_bd_colgada_el_stream_se_cierra_sin_dar_la_sesion_por_valida(tope_corto, caplog, monkeypatch):
    # alembic.fileConfig (pruebas de migraciones) deshabilita los loggers que ya
    # existían: sin esto, en la suite completa no se vería el aviso.
    monkeypatch.setattr(sse_router.logger, "disabled", False)
    caplog.set_level(logging.WARNING, logger=sse_router.logger.name)
    comprobando = anyio.Event()

    async def sesion_colgada() -> bool:
        comprobando.set()
        await anyio.sleep_forever()
        return True  # pragma: no cover

    request = _RequestFalso()
    cerrados = []
    recibido = []
    inicio = time.monotonic()
    with anyio.fail_after(3):
        async for fragmento in sse_router._event_stream(request, sesion_colgada, lambda: cerrados.append(True)):
            recibido.append(fragmento)
    assert time.monotonic() - inicio < 2
    # Sin poder comprobar la sesión no se sigue emitiendo (falla cerrado), y
    # tampoco se avisa «sesión expirada»: el cliente reconecta con un ticket nuevo.
    assert recibido == [": connected\n\n"]
    assert cerrados == [True]
    assert request.app.state.sse_broadcaster._subscribers == set()
    avisos = [r for r in caplog.records if r.name == "interface.api.sse_router" and r.levelno == logging.WARNING]
    assert avisos, "el cierre por BD colgada debe quedar en el log"


async def test_un_cliente_que_se_fue_con_la_bd_colgada_libera_su_cupo_dentro_del_tope(tope_corto):
    comprobando = anyio.Event()

    async def sesion_colgada() -> bool:
        comprobando.set()
        await anyio.sleep_forever()
        return True  # pragma: no cover

    request = _RequestFalso()
    cerrados = []
    generador = sse_router._event_stream(request, sesion_colgada, lambda: cerrados.append(True))
    inicio = time.monotonic()
    try:
        with anyio.fail_after(3):
            with anyio.CancelScope() as alcance:

                async def consumir():
                    async for _ in generador:
                        pass

                async with anyio.create_task_group() as grupo:
                    grupo.start_soon(consumir)
                    await comprobando.wait()
                    # Starlette cancela la tarea: el cliente se fue.
                    alcance.cancel()
    finally:
        await generador.aclose()
    assert time.monotonic() - inicio < 2
    assert cerrados == [True]
    assert request.app.state.sse_broadcaster._subscribers == set()


async def test_una_comprobacion_rapida_sigue_dando_la_sesion_por_valida(tope_corto):
    vueltas = 0

    async def sesion_valida() -> bool:
        nonlocal vueltas
        vueltas += 1
        return True

    request = _RequestFalso()
    generador = sse_router._event_stream(request, sesion_valida)
    try:
        assert await generador.__anext__() == ": connected\n\n"
        await request.app.state.sse_broadcaster.publicar({"n": 1})
        with anyio.fail_after(2):
            fragmento = await generador.__anext__()
        # HU-19 esc. 1: el bloque termina con su `id` (Last-Event-ID).
        assert fragmento.startswith('event: lectura\ndata: {"n": 1}\nid: ') and fragmento.endswith("\n\n")
    finally:
        await generador.aclose()
    assert vueltas == 1
