"""D9 (banco de integración): cada cierre de un stream SSE dejaba en el log un
`ERROR sqlalchemy.pool … Exception terminating connection` con el traceback
de un `CancelledError`.

Causa: el stream comprueba la sesión con una consulta en CADA vuelta (BE-010).
Cuando el navegador cierra la pestaña, Starlette solo lo descubre al intentar
enviar el siguiente fragmento, justo cuando el generador ya arrancó la consulta
de la vuelta siguiente; el `BaseHTTPMiddleware` cancela entonces la tarea con
la consulta en vuelo, SQLAlchemy invalida la conexión y su cierre, cancelado
también, se registra como ERROR. Una desconexión del cliente es un evento
normal: no debe dejar errores ni conexiones del pool terminadas a la fuerza.

Necesita PostgreSQL real (asyncpg): con SQLite no hay terminación de conexión."""

import asyncio
import logging

import anyio
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.interface.api import sse_router
from src.interface.api.sse_broadcaster import SSEBroadcaster
from tests.postgres import _servidor, a_asyncpg


class _Estado:
    def __init__(self) -> None:
        self.sse_broadcaster = SSEBroadcaster()


class _App:
    def __init__(self) -> None:
        self.state = _Estado()


class _RequestFalso:
    """Lo que `_event_stream` usa de la Request. Detrás del BaseHTTPMiddleware
    la desconexión no se ve en `is_disconnected()`: llega como cancelación."""

    def __init__(self) -> None:
        self.app = _App()

    async def is_disconnected(self) -> bool:
        return False


@pytest.fixture(scope="module")
def dsn_postgres():
    with _servidor() as dsn:
        yield a_asyncpg(dsn)


async def _cerrar_durante_la_consulta(dsn: str, sesion_vigente_factory):
    """Abre el stream, deja que la vuelta arranque su consulta y lo cancela con
    ella en vuelo, como hace Starlette cuando el cliente se fue."""
    motor = create_async_engine(dsn)
    fabrica = async_sessionmaker(motor, expire_on_commit=False)
    consulta_en_vuelo = anyio.Event()
    request = _RequestFalso()

    async def sesion_vigente() -> bool:
        return await sesion_vigente_factory(fabrica, consulta_en_vuelo)

    cerrados = []
    generador = sse_router._event_stream(request, sesion_vigente, lambda: cerrados.append(True))
    try:
        with anyio.CancelScope() as alcance:

            async def consumir():
                async for _ in generador:
                    pass

            async with anyio.create_task_group() as grupo:
                grupo.start_soon(consumir)
                await consulta_en_vuelo.wait()
                await anyio.sleep(0.05)
                alcance.cancel()
        # El generador terminó y liberó su cupo (BE-019).
        assert cerrados == [True]
        assert request.app.state.sse_broadcaster._subscribers == set()
        # Lo que quedara en el pool se termina de cerrar.
        await asyncio.sleep(0.6)
        # La conexión de la consulta volvió sana al pool: no se terminó a la fuerza.
        assert motor.pool.checkedout() == 0
        assert motor.pool.checkedin() == 1
    finally:
        await generador.aclose()
        await motor.dispose()


def _reactivar_loggers(monkeypatch) -> None:
    """alembic.fileConfig (pruebas de migraciones) deshabilita los loggers que ya
    existían; sin esto la prueba no vería ni el ERROR del pool ni el cierre."""
    for nombre, registro in list(logging.root.manager.loggerDict.items()):
        if nombre.startswith(("sqlalchemy", "interface")) and isinstance(registro, logging.Logger):
            monkeypatch.setattr(registro, "disabled", False)


@pytest.mark.asyncio
async def test_d9_cerrar_el_stream_con_la_consulta_en_vuelo_no_deja_error_en_el_log(dsn_postgres, caplog, monkeypatch):
    async def sesion_vigente(fabrica, consulta_en_vuelo):
        async with fabrica() as sesion:
            consulta_en_vuelo.set()
            await sesion.execute(text("SELECT pg_sleep(0.3)"))
        return True

    _reactivar_loggers(monkeypatch)
    caplog.set_level(logging.DEBUG)
    await _cerrar_durante_la_consulta(dsn_postgres, sesion_vigente)

    errores = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errores == [], [f"{r.name}: {r.getMessage()}" for r in errores]
    # La desconexión queda registrada como evento normal, no como error.
    cierres = [r for r in caplog.records if r.name == "interface.api.sse_router" and "desconect" in r.getMessage()]
    assert cierres and all(r.levelno <= logging.INFO for r in cierres)


@pytest.mark.asyncio
async def test_d9_un_error_real_en_la_comprobacion_de_sesion_no_se_oculta(dsn_postgres, caplog):
    async def sesion_vigente(fabrica, consulta_en_vuelo):
        consulta_en_vuelo.set()
        async with fabrica() as sesion:
            await sesion.execute(text("SELECT * FROM tabla_que_no_existe"))
        return True  # pragma: no cover

    from sqlalchemy.exc import ProgrammingError

    motor = create_async_engine(dsn_postgres)
    fabrica = async_sessionmaker(motor, expire_on_commit=False)
    request = _RequestFalso()

    async def vigente() -> bool:
        return await sesion_vigente(fabrica, anyio.Event())

    generador = sse_router._event_stream(request, vigente)
    try:
        assert await generador.__anext__() == ": connected\n\n"
        with pytest.raises(ProgrammingError):
            await generador.__anext__()
    finally:
        await generador.aclose()
        await motor.dispose()
    assert request.app.state.sse_broadcaster._subscribers == set()
