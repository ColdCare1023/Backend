"""HU-18 esc. 4: la evidencia de /api/ia/inferencia/{id} identifica la
versión del modelo, el horizonte H (o declara «sin_horizonte» en el legado),
la versión del esquema de características y la política operativa vigente, y
el modelo nunca expone excursion_critica como clase."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from src.infrastructure.ai import random_forest_service as rf
from src.infrastructure.ai.features import ESQUEMA_FEATURES_LEGADO
from src.infrastructure.ai.random_forest_service import RandomForestRiesgoService
from src.infrastructure.database.models import ThermalReadingModel
from tests.conftest import auth_header
from tests.integration.test_hu46_hu47_rechazos_y_evidencia import VERSION_DESPLEGADA, _version

DEVICE_ID = "FARM-HU18-04"


@pytest.fixture(autouse=True)
def _servicio_aislado(monkeypatch):
    monkeypatch.setattr(rf, "_instancia", RandomForestRiesgoService())


def _lecturas(client, token, temperaturas=(5.0, 5.0, 5.0)) -> dict:
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=20)
    ultima = None
    for i, temperatura in enumerate(temperaturas):
        ultima = client.post(
            "/api/lecturas",
            json={
                "device_id": DEVICE_ID,
                "timestamp": (base + timedelta(minutes=5 * i)).isoformat(),
                "temperatura_interna": temperatura,
                "temperatura_ambiental": 21.0,
                "humedad_ambiental": 55.0,
                "apertura_refrigerador": False,
                "estado_conectividad": "online",
            },
            headers=auth_header(token),
        ).json()
    return ultima


def _evidencia(client, token, lectura_id) -> dict:
    respuesta = client.get(f"/api/ia/inferencia/{lectura_id}", headers=auth_header(token))
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()


def test_legado_sin_version_registrada_declara_sin_horizonte_y_su_esquema(client, token_tecnico, token_farmaceutico):
    lectura = _lecturas(client, token_tecnico)
    assert lectura["estado_inferencia"] == "completada"
    cuerpo = _evidencia(client, token_farmaceutico, lectura["id"])

    assert cuerpo["modelo_version"] == VERSION_DESPLEGADA
    assert cuerpo["modelo_tipo"] == "legado"
    assert cuerpo["horizonte_min"] is None
    assert cuerpo["horizonte_declaracion"] == "sin_horizonte"
    assert cuerpo["feature_schema_version"] == ESQUEMA_FEATURES_LEGADO
    assert cuerpo["politica_operativa"] == "experimental"
    assert cuerpo["clase_modelo"] in {"normal", "riesgo_preventivo"}
    assert cuerpo["clase_modelo"] == cuerpo["clasificacion_final"]


def test_legado_con_version_registrada_usa_su_horizonte_y_esquema(
    client, token_admin, token_tecnico, token_farmaceutico
):
    client.post("/api/ia/modelo/versiones", json=_version(VERSION_DESPLEGADA), headers=auth_header(token_admin))
    client.post(f"/api/ia/modelo/versiones/{VERSION_DESPLEGADA}/activar", headers=auth_header(token_admin))
    lectura = _lecturas(client, token_tecnico)
    cuerpo = _evidencia(client, token_farmaceutico, lectura["id"])

    assert cuerpo["horizonte_min"] == 30
    assert cuerpo["horizonte_declaracion"] == "con_horizonte"
    assert cuerpo["feature_schema_version"] == "1"
    # El legado corre en modo experimental por defecto (IA_LEGADO_MODO).
    assert cuerpo["politica_operativa"] == "experimental"


def test_lectura_sin_inferencia_no_declara_horizonte_ni_clase(client, token_tecnico, token_farmaceutico):
    lectura = _lecturas(client, token_tecnico, temperaturas=(5.0,))
    cuerpo = _evidencia(client, token_farmaceutico, lectura["id"])

    assert cuerpo["modelo_tipo"] is None
    assert cuerpo["horizonte_declaracion"] is None
    assert cuerpo["clase_modelo"] is None
    assert cuerpo["politica_operativa"] is None


def test_excursion_critica_por_regla_no_es_clase_del_modelo(client, token_tecnico, token_farmaceutico):
    lectura = _lecturas(client, token_tecnico, temperaturas=(5.0, 5.0, 15.0))
    cuerpo = _evidencia(client, token_farmaceutico, lectura["id"])

    # La excursión la decide la regla (riesgo efectivo), no el modelo.
    assert cuerpo["riesgo_efectivo"] == "excursion_critica"
    assert cuerpo["origen_clasificacion"] != "random_forest"
    assert cuerpo["clase_modelo"] is None
    assert "excursion_critica" not in (cuerpo["probabilidades_por_clase"] or {})


async def test_nunca_expone_excursion_critica_como_clase_del_modelo(
    client, token_tecnico, token_farmaceutico, db_session_factory
):
    """Aunque la fila diga que el modelo produjo excursion_critica (dato
    legado o alterado), la evidencia no lo presenta como clase del modelo ni
    como probabilidad de una clase del modelo."""
    lectura = _lecturas(client, token_tecnico)
    async with db_session_factory() as session:
        await session.execute(
            update(ThermalReadingModel)
            .where(ThermalReadingModel.device_id == DEVICE_ID)
            .values(
                nivel_riesgo="excursion_critica",
                probabilidades_ia={"normal": 0.1, "riesgo_preventivo": 0.2, "excursion_critica": 0.7},
            )
        )
        await session.commit()
    cuerpo = _evidencia(client, token_farmaceutico, lectura["id"])

    assert cuerpo["clase_modelo"] is None
    assert set(cuerpo["probabilidades_por_clase"]) == {"normal", "riesgo_preventivo"}
