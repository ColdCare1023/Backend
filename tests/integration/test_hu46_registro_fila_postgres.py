"""HU-46 esc. 1 sobre PostgreSQL: tras registrar una versión aprobada, la fila
de `ai_model_versions` guarda CADA dato que exige el criterio (identificador,
model_hash, feature_schema_version, dataset_version, scikit_learn_version,
python_version, trained_at y fecha de aprobación, con quién aprobó), y al
activarla queda como la única versión activa de producción.

Se lee la fila directamente de la base, no la respuesta de la API: la
evidencia de gobierno es lo que queda almacenado."""

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from src.domain.value_objects.rol import Rol
from src.infrastructure.ai.random_forest_service import get_random_forest_service
from src.infrastructure.database.models import ModeloIAVersionModel, UserModel
from tests.api_postgres import api_postgres, usuario_con_token
from tests.postgres import base_migrada

HASH_ARTEFACTO = get_random_forest_service().hash_artefacto()
METRICAS = {
    "f1_macro": 0.88, "incidentes_evaluables": 12, "sensibilidad_incidente": 0.92,
    "ic95_inferior_sensibilidad": 0.62, "falsas_alarmas_por_dia_sensor": 1.1,
    "mediana_anticipacion_min": 9.0, "ap_random_forest": 0.71, "ap_mejor_baseline": 0.55,
}
PARTICIONES = {"entrenamiento": "2026-09-01/2026-09-05", "prueba": "2026-09-09/2026-09-12", "separacion_min": 30}
REGISTRO = {
    "version": "4.1.0-hu46-pg",
    "model_hash": HASH_ARTEFACTO,
    "feature_schema_version": "2",
    "dataset_version": "corridas-2026-09",
    "scikit_learn_version": "1.9.0",
    "python_version": "3.12.7",
    "trained_at": "2026-09-19T00:59:44+00:00",
    "horizonte_min": 30,
    "metricas": METRICAS,
    "particiones": PARTICIONES,
}
ADMIN = "admin.hu46@farmacia.example.org"


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


@pytest.fixture
def _restaurar_hash_legado():
    """Activar fija el hash aprobado en el servicio legado (singleton del
    proceso); se deja como estaba para no afectar a otras pruebas."""
    servicio = get_random_forest_service()
    previo = servicio.hash_aprobado
    yield
    servicio.fijar_hash_aprobado(previo)


def test_la_fila_registrada_guarda_cada_campo_y_la_activacion_la_marca_activa(dsn, _restaurar_hash_legado):
    async def flujo():
        async with api_postgres(dsn) as (cliente, fabrica):
            admin = await usuario_con_token(cliente, fabrica, ADMIN, Rol.ADMINISTRADOR)
            antes = datetime.now(tz=timezone.utc)
            registro = await cliente.post("/api/ia/modelo/versiones", json=REGISTRO, headers=admin)
            despues = datetime.now(tz=timezone.utc)
            assert registro.status_code == 201, registro.text
            async with fabrica() as session:
                fila = await session.scalar(
                    select(ModeloIAVersionModel).where(ModeloIAVersionModel.version == REGISTRO["version"])
                )
                admin_id = await session.scalar(select(UserModel.id).where(UserModel.email == ADMIN))
            activacion = await cliente.post(f"/api/ia/modelo/versiones/{REGISTRO['version']}/activar", headers=admin)
            assert activacion.status_code == 200, activacion.text
            async with fabrica() as session:
                activa = await session.scalar(
                    select(ModeloIAVersionModel).where(ModeloIAVersionModel.version == REGISTRO["version"])
                )
                n_activas = len((await session.scalars(
                    select(ModeloIAVersionModel).where(ModeloIAVersionModel.activa.is_(True))
                )).all())
            return fila, admin_id, activa, n_activas, antes, despues

    fila, admin_id, activa, n_activas, antes, despues = asyncio.run(flujo())

    assert fila is not None
    assert fila.version == REGISTRO["version"]
    assert fila.model_hash == HASH_ARTEFACTO and len(fila.model_hash) == 64
    assert fila.feature_schema_version == REGISTRO["feature_schema_version"]
    assert fila.dataset_version == REGISTRO["dataset_version"]
    assert fila.scikit_learn_version == REGISTRO["scikit_learn_version"]
    assert fila.python_version == REGISTRO["python_version"]
    assert fila.trained_at == datetime.fromisoformat(REGISTRO["trained_at"])
    # Fecha de aprobación: la del registro por el Administrador, con su autor.
    assert fila.aprobado_en is not None and antes <= fila.aprobado_en <= despues
    assert fila.aprobado_por == admin_id
    assert fila.horizonte_min == 30 and fila.metricas == METRICAS and fila.particiones == PARTICIONES
    # Registrar no la pone en producción por sí solo; activarla sí, y es la única.
    assert fila.activa is False and fila.activada_en is None
    assert activa.activa is True and activa.activada_en is not None and activa.activada_en >= fila.aprobado_en
    assert activa.desactivada_en is None
    assert n_activas == 1
    # La activación no reescribe lo aprobado.
    assert (activa.model_hash, activa.aprobado_en, activa.aprobado_por) == (
        fila.model_hash, fila.aprobado_en, fila.aprobado_por,
    )
