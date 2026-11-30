"""Aplicación real (create_app) servida por httpx contra PostgreSQL real.

Patrón común de las pruebas de integración que SQLite no puede representar:
una base migrada por módulo (tests/postgres.base_migrada), el `get_db` de la
API apuntando a ella y usuarios sembrados con su rol."""

import contextlib
from collections.abc import AsyncIterator

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.domain.entities.usuario import PRIVACY_POLICY_VERSION, Usuario
from src.domain.value_objects.rol import Rol
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.infrastructure.security.password_hasher import hash_password
from src.interface.api import deps
from src.interface.main import create_app
from tests.postgres import a_asyncpg

CLAVE = "password123"


@contextlib.asynccontextmanager
async def api_postgres(dsn: str, pool_size: int = 8) -> AsyncIterator[tuple[httpx.AsyncClient, async_sessionmaker]]:
    motor = create_async_engine(a_asyncpg(dsn), pool_size=pool_size)
    fabrica = async_sessionmaker(motor, expire_on_commit=False)
    app = create_app()

    async def get_db_postgres():
        async with fabrica() as session:
            yield session

    app.dependency_overrides[deps.get_db] = get_db_postgres
    app.state.session_factory = fabrica
    try:
        transporte = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transporte, base_url="http://testserver") as cliente:
            yield cliente, fabrica
    finally:
        await motor.dispose()


async def usuario_con_token(cliente: httpx.AsyncClient, fabrica, email: str, rol: Rol) -> dict:
    """Crea el usuario (si no existe) y devuelve su cabecera Authorization."""
    async with fabrica() as session:
        repo = SQLAlchemyUsuarioRepository(session)
        if await repo.obtener_por_email(email) is None:
            await repo.agregar(
                Usuario(
                    nombre=email, email=email, password_hash=hash_password(CLAVE), rol=rol,
                    privacy_accepted=True, privacy_version_accepted=PRIVACY_POLICY_VERSION,
                )
            )
            await session.commit()
    respuesta = await cliente.post("/api/auth/login", data={"username": email, "password": CLAVE})
    assert respuesta.status_code == 200, respuesta.text
    return {"Authorization": f"Bearer {respuesta.json()['access_token']}"}
