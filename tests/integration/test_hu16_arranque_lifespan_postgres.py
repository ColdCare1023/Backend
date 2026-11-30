"""HU-16 esc. 1 con el arranque REAL de FastAPI (lifespan) y PostgreSQL real.

Dado que existe una versión del modelo marcada como activa y aprobada en
`ai_model_versions`, cuando la aplicación arranca por su lifespan, entonces
verifica la integridad del artefacto (SHA-256 contra el hash registrado de la
versión activa) ANTES de deserializarlo, y lo carga UNA sola vez: las
lecturas siguientes y /health/detalle reutilizan el mismo estimador.

El lifespan omite este paso con ENVIRONMENT=test (las pruebas no tienen la
base del proceso), así que aquí se arranca con ENVIRONMENT=development, el
modelo legado gobernando (IA_LEGADO_MODO=activo) y la fábrica de sesiones del
proceso apuntando a la base de la prueba. Nada sale de la máquina: MQTT
desactivado y sin broker ni correo configurados."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.domain.entities.usuario import PRIVACY_POLICY_VERSION, Usuario
from src.domain.entities.version_modelo_ia import VersionModeloIA
from src.domain.value_objects.rol import Rol
from src.infrastructure.ai import random_forest_service as rf
from src.infrastructure.ai.random_forest_service import RandomForestRiesgoService
from src.infrastructure.config import get_settings
from src.infrastructure.database.models import ThermalReadingModel
from src.infrastructure.database.repositories.modelo_ia_repository import SQLAlchemyModeloIARepository
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.infrastructure.security.password_hasher import hash_password
from src.interface import main
from src.interface.api import deps
from tests.api_postgres import CLAVE
from tests.postgres import a_asyncpg, base_migrada

VERSION = "4.0.0-binario"  # la que declara el artefacto legado del repositorio
DEVICE = "FARM-HU16-ARRANQUE"


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


@pytest.fixture
def arranque_no_test(monkeypatch, dsn):
    for clave, valor in {
        "ENVIRONMENT": "development", "IA_LEGADO_MODO": "activo", "MQTT_ENABLED": "false",
        "IA_PREVENTIVO_MODO": "desactivado", "DATABASE_URL": a_asyncpg(dsn),
    }.items():
        monkeypatch.setenv(clave, valor)
    get_settings.cache_clear()
    # Servicio legado recién creado: nada cargado antes del arranque.
    servicio = RandomForestRiesgoService()
    monkeypatch.setattr(rf, "_instancia", servicio)
    eventos: list[str] = []
    hash_original = RandomForestRiesgoService.hash_artefacto
    load_original = rf.joblib.load

    def hash_espia(self):
        eventos.append("verificacion_sha256")
        return hash_original(self)

    def load_espia(ruta, *args, **kwargs):
        eventos.append("deserializacion")
        return load_original(ruta, *args, **kwargs)

    monkeypatch.setattr(RandomForestRiesgoService, "hash_artefacto", hash_espia)
    monkeypatch.setattr(rf.joblib, "load", load_espia)
    yield servicio, eventos
    get_settings.cache_clear()


def test_el_arranque_verifica_antes_de_deserializar_y_carga_una_sola_vez(dsn, arranque_no_test, monkeypatch):
    servicio, eventos = arranque_no_test
    hash_artefacto = rf.hashlib.sha256(rf.DEFAULT_MODEL_PATH.read_bytes()).hexdigest()

    async def flujo():
        motor = create_async_engine(a_asyncpg(dsn))
        fabrica = async_sessionmaker(motor, expire_on_commit=False)
        monkeypatch.setattr(main, "_session_factory", fabrica)
        try:
            async with fabrica() as session:
                admin = await SQLAlchemyUsuarioRepository(session).agregar(Usuario(
                    nombre="admin", email="admin.hu16@farmacia.example.org", password_hash=hash_password(CLAVE),
                    rol=Rol.ADMINISTRADOR, privacy_accepted=True, privacy_version_accepted=PRIVACY_POLICY_VERSION,
                ))
                await SQLAlchemyUsuarioRepository(session).agregar(Usuario(
                    nombre="tecnico", email="tecnico.hu16@farmacia.example.org", password_hash=hash_password(CLAVE),
                    rol=Rol.TECNICO, privacy_accepted=True, privacy_version_accepted=PRIVACY_POLICY_VERSION,
                ))
                repo = SQLAlchemyModeloIARepository(session)
                await repo.registrar(VersionModeloIA(
                    version=VERSION, model_hash=hash_artefacto, feature_schema_version="1",
                    dataset_version="sintetico-v3", scikit_learn_version="1.9.0", python_version="3.12",
                    trained_at=datetime(2026, 9, 19, tzinfo=timezone.utc), aprobado_por=admin.id,
                ))
                await repo.activar(VERSION, datetime.now(tz=timezone.utc))
                await session.commit()

            assert eventos == [], "nada se verifica ni se carga antes del arranque"
            app = main.create_app()

            async def get_db_postgres():
                async with fabrica() as session:
                    yield session

            app.dependency_overrides[deps.get_db] = get_db_postgres
            app.state.session_factory = fabrica

            async with app.router.lifespan_context(app):
                tras_arranque = list(eventos)
                transporte = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transporte, base_url="http://testserver") as cliente:
                    async def cabecera(email):
                        r = await cliente.post("/api/auth/login", data={"username": email, "password": CLAVE})
                        assert r.status_code == 200, r.text
                        return {"Authorization": f"Bearer {r.json()['access_token']}"}

                    tecnico = await cabecera("tecnico.hu16@farmacia.example.org")
                    admin_h = await cabecera("admin.hu16@farmacia.example.org")
                    inicio = datetime.now(tz=timezone.utc) - timedelta(minutes=30)
                    for i in range(4):
                        r = await cliente.post("/api/lecturas", headers=tecnico, json={
                            "device_id": DEVICE, "timestamp": (inicio + timedelta(minutes=5 * i)).isoformat(),
                            "temperatura_interna": 5.0, "temperatura_ambiental": 21.0, "humedad_ambiental": 50.0,
                            "apertura_refrigerador": False, "estado_conectividad": "online",
                        })
                        assert r.status_code == 201, r.text
                    salud = (await cliente.get("/health/detalle", headers=admin_h)).json()
            async with fabrica() as session:
                versiones = (await session.scalars(
                    select(ThermalReadingModel.modelo_version).where(ThermalReadingModel.device_id == DEVICE)
                )).all()
            return tras_arranque, list(eventos), salud, versiones
        finally:
            await motor.dispose()

    tras_arranque, al_final, salud, versiones = asyncio.run(flujo())

    # Al arrancar: la verificación del SHA-256 contra la versión activa va
    # ANTES de la deserialización, y ocurre una sola vez cada una.
    assert tras_arranque == ["verificacion_sha256", "deserializacion"]
    # Cuatro lecturas y /health/detalle después: el mismo modelo, sin recargar.
    assert al_final == tras_arranque
    assert servicio.hash_aprobado == rf.hashlib.sha256(rf.DEFAULT_MODEL_PATH.read_bytes()).hexdigest()
    assert VERSION in versiones, "el modelo cargado al arrancar clasificó las lecturas"
    modelo_ia = salud["modelo_ia"]
    assert modelo_ia["version_activa_registrada"] == VERSION
    assert modelo_ia["disponible"] is True and modelo_ia["hash_aprobado_fijado"] is True
    assert modelo_ia["en_uso"] == {**modelo_ia["en_uso"], "modelo": "legado", "version": VERSION, "aprobado": True}
