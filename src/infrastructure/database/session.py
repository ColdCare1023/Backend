from collections.abc import AsyncGenerator

from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as TimeoutDelPool
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from src.infrastructure.config import Settings, get_settings


def build_engine(database_url: str | None = None, *, settings: Settings | None = None) -> AsyncEngine:
    ajustes = settings or get_settings()
    url = make_url(database_url or ajustes.database_url)
    opciones: dict = {}
    if url.get_backend_name() == "postgresql":
        # D4: tiempos de espera acotados (ver Settings.db_connect_timeout_s).
        # Solo PostgreSQL: SQLite (pruebas) no usa un pool con espera.
        opciones = {
            "connect_args": {"timeout": ajustes.db_connect_timeout_s},
            "pool_timeout": ajustes.db_pool_timeout_s,
        }
    return create_async_engine(url, pool_pre_ping=True, echo=False, **opciones)


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


_engine: AsyncEngine = build_engine()
_session_factory: async_sessionmaker[AsyncSession] = build_session_factory(_engine)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with _session_factory() as session:
        yield session


# SQLSTATE de PostgreSQL que significan «la base no está disponible»: clase 08
# (excepciones de conexión), el servidor apagándose, caído o arrancando
# (57P01 admin_shutdown, 57P02 crash_shutdown, 57P03 cannot_connect_now) o sin
# admitir más conexiones (53300 too_many_connections).
_SQLSTATE_BD_NO_DISPONIBLE = ("57P01", "57P02", "57P03", "53300")

# Mensajes de los drivers cuando la conexión se perdió y el error no trae
# SQLSTATE (asyncpg: «connection is closed», el mismo indicio que usa
# SQLAlchemy para detectar la desconexión; psycopg: «server closed the
# connection unexpectedly»).
_MENSAJES_CONEXION_PERDIDA = (
    "connection is closed",
    "connection was closed",
    "server closed the connection",
    "could not connect to server",
    "connection refused",
)


def es_bd_inaccesible(exc: BaseException) -> bool:
    """D4: True si `exc` dice que la base de datos no responde (detenida,
    rechazando conexiones, reiniciándose, saturada o con la conexión cortada),
    no que la consulta o el código estén mal.

    Con PostgreSQL detenido, asyncpg lanza `ConnectionRefusedError` sin
    envolver (es un OSError); un corte a mitad de consulta llega como
    DBAPIError con la conexión invalidada, con SQLSTATE 08xxx o como
    `InterfaceError`/`OperationalError` cuyo mensaje dice que la conexión se
    perdió; un servidor que arranca, con SQLSTATE 57P03. Con PostgreSQL
    colgado (acepta TCP pero no responde) las conexiones pendientes agotan el
    pool y la siguiente petición recibe el TimeoutError de SQLAlchemy, que no
    es un OSError ni un DBAPIError."""
    if isinstance(exc, OSError):  # ConnectionRefusedError, TimeoutError, DNS…
        return True
    if isinstance(exc, TimeoutDelPool):  # «QueuePool limit … reached»
        return True
    if isinstance(exc, DBAPIError):
        if exc.connection_invalidated:
            return True
        sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None) or ""
        if sqlstate.startswith("08") or sqlstate in _SQLSTATE_BD_NO_DISPONIBLE:
            return True
        # InterfaceError/OperationalError no bastan por sí solos: asyncpg usa
        # InterfaceError también para errores de programación con la conexión
        # sana («another operation is in progress»), y esos son un 500.
        if isinstance(exc, (OperationalError, InterfaceError)):
            mensaje = str(exc.orig).lower()
            return any(indicio in mensaje for indicio in _MENSAJES_CONEXION_PERDIDA)
    return False
