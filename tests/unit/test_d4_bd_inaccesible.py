"""D4: qué errores cuentan como «base de datos inaccesible».

/health/detalle responde el estado degradado (503) solo ante estos; cualquier
otro error sigue su curso (500), para no ocultar fallos reales."""

import pytest
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.exc import TimeoutError as TimeoutDelPool

from src.infrastructure.database.session import es_bd_inaccesible


class _ErrorDbapi(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("fallo")
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionRefusedError(61, "Connect call failed ('127.0.0.1', 5432)"),
        TimeoutError("timeout al conectar"),
        OSError("Name or service not known"),
        OperationalError("SELECT 1", {}, Exception("server closed the connection unexpectedly")),
        InterfaceError("SELECT 1", {}, Exception("connection is closed")),
        DBAPIError("SELECT 1", {}, _ErrorDbapi("57P03")),  # the database system is starting up
        DBAPIError("SELECT 1", {}, _ErrorDbapi("57P01")),  # terminating connection due to administrator command
        DBAPIError("SELECT 1", {}, _ErrorDbapi("08006")),  # connection_failure
        DBAPIError("SELECT 1", {}, Exception("x"), connection_invalidated=True),
        # PostgreSQL colgado (acepta TCP pero no responde): las conexiones
        # pendientes llenan el pool y la siguiente espera pool_timeout.
        TimeoutDelPool("QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 30.00"),
        # asyncpg.TooManyConnectionsError: el servidor no admite más conexiones.
        DBAPIError("SELECT 1", {}, _ErrorDbapi("53300")),
        InterfaceError("SELECT 1", {}, _ErrorDbapi("08003")),  # connection_does_not_exist
        InterfaceError("SELECT 1", {}, Exception("x"), connection_invalidated=True),
    ],
)
def test_errores_de_conexion_cuentan_como_bd_inaccesible(exc):
    assert es_bd_inaccesible(exc)


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("fallo de programación"),
        ValueError("dato inválido"),
        IntegrityError("INSERT", {}, _ErrorDbapi("23505")),
        ProgrammingError("SELECT", {}, _ErrorDbapi("42P01")),  # tabla inexistente
        DBAPIError("SELECT 1", {}, _ErrorDbapi(None)),
        # asyncpg.InterfaceError de programación (una sesión compartida entre
        # tareas), con la conexión sana: no es la BD caída, es un 500.
        InterfaceError(
            "SELECT 1", {}, Exception("cannot perform operation: another operation is in progress")
        ),
        OperationalError("SELECT 1", {}, _ErrorDbapi("57014")),  # query_canceled (statement_timeout)
    ],
)
def test_otros_errores_no_cuentan_como_bd_inaccesible(exc):
    assert not es_bd_inaccesible(exc)


# --- Tiempos de espera del motor: con PostgreSQL colgado el 503 llega en segundos


async def test_conectar_a_un_postgres_colgado_falla_dentro_del_connect_timeout():
    """Un servidor que acepta TCP y no responde (PostgreSQL colgado): sin
    timeout de conexión, asyncpg esperaba 60 s por petición."""
    import asyncio
    import time

    from sqlalchemy import text

    from src.infrastructure.config import get_settings
    from src.infrastructure.database.session import build_engine

    async def mudo(lector, escritor):
        await asyncio.sleep(30)

    servidor = await asyncio.start_server(mudo, "127.0.0.1", 0)
    puerto = servidor.sockets[0].getsockname()[1]
    ajustes = get_settings().model_copy(update={"db_connect_timeout_s": 0.3})
    motor = build_engine(f"postgresql+asyncpg://u:p@127.0.0.1:{puerto}/x", settings=ajustes)
    inicio = time.monotonic()
    try:
        with pytest.raises(Exception) as error:
            async with motor.connect() as conexion:
                await conexion.execute(text("SELECT 1"))
    finally:
        await motor.dispose()
        servidor.close()
    assert time.monotonic() - inicio < 3
    assert es_bd_inaccesible(error.value)


def test_el_pool_de_postgres_espera_una_conexion_libre_como_mucho_db_pool_timeout():
    from src.infrastructure.config import get_settings
    from src.infrastructure.database.session import build_engine

    ajustes = get_settings().model_copy(update={"db_pool_timeout_s": 7.0})
    motor = build_engine("postgresql+asyncpg://u:p@127.0.0.1:1/x", settings=ajustes)
    assert motor.pool.timeout() == 7.0


def test_los_tiempos_de_espera_por_defecto_son_cortos():
    from src.infrastructure.config import Settings

    ajustes = Settings()
    assert ajustes.db_connect_timeout_s == 5.0
    assert ajustes.db_pool_timeout_s == 10.0


def test_sqlite_no_recibe_los_argumentos_de_asyncpg():
    """Las pruebas usan SQLite en memoria: el motor se construye igual."""
    from src.infrastructure.database.session import build_engine

    motor = build_engine("sqlite+aiosqlite:///:memory:")
    assert motor.dialect.name == "sqlite"
