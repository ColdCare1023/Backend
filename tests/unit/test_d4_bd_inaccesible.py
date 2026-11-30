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
    ],
)
def test_otros_errores_no_cuentan_como_bd_inaccesible(exc):
    assert not es_bd_inaccesible(exc)
