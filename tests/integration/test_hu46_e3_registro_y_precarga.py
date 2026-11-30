"""HU-46 esc. 3 / HU-16: cambios de gobierno que surten efecto sin reiniciar y
sin cargar el modelo dentro del tiempo de una lectura.

- Registrar (sin activar) la versión que declara el artefacto legado basta
  para que vuelva a cargarse: antes había que reiniciar el proceso o activar.
- Tras registrar, activar o desactivar, el artefacto que el nuevo estado
  permite se verifica y se deserializa en la propia petición de
  administración (precarga). Antes se vaciaba y la primera lectura lo
  deserializaba dentro de IA_INFERENCIA_TIMEOUT_S (1 s), con riesgo de quedar
  `fallida`.
- Registrar otra versión no vuelve a cargar un modelo ya cargado."""

import pytest

from src.infrastructure.ai import gobierno
from src.infrastructure.ai import random_forest_service as rf
from src.infrastructure.ai.random_forest_service import (
    CODIGO_SIN_VERSION_REGISTRADA,
    RandomForestRiesgoService,
)
from src.infrastructure.config import get_settings
from tests.conftest import auth_header

HASH_REAL = RandomForestRiesgoService().hash_artefacto()
VERSION_DECLARADA = "4.0.0-binario"
MOTIVO = "Vuelta atrás de prueba: se retira la versión del legado activada"
_METRICAS = {
    "f1_macro": 0.88, "incidentes_evaluables": 12, "sensibilidad_incidente": 0.92,
    "ic95_inferior_sensibilidad": 0.62, "falsas_alarmas_por_dia_sensor": 1.1,
    "mediana_anticipacion_min": 9.0, "ap_random_forest": 0.71, "ap_mejor_baseline": 0.55,
}


def _cuerpo(version: str = VERSION_DECLARADA, model_hash: str = HASH_REAL, **cambios) -> dict:
    return {
        "version": version, "model_hash": model_hash, "feature_schema_version": "1",
        "dataset_version": "dataset-2026-08", "scikit_learn_version": "1.5.0", "python_version": "3.12.0",
        "trained_at": "2026-08-01T00:00:00Z", "horizonte_min": 30, "metricas": _METRICAS,
        "particiones": {"entrenamiento": "2024-09-01/2024-09-05", "prueba": "2024-09-09/2024-09-12",
                        "separacion_min": 30},
        "activar": False, **cambios,
    }


@pytest.fixture
def cargas(monkeypatch):
    llamadas = []
    original = rf.joblib.load

    def _load(ruta, *args, **kwargs):
        llamadas.append(ruta)
        return original(ruta, *args, **kwargs)

    monkeypatch.setattr(rf.joblib, "load", _load)
    return llamadas


@pytest.fixture
def legado(monkeypatch):
    """El legado como queda al arrancar sin su versión registrada."""
    servicio = RandomForestRiesgoService()
    monkeypatch.setattr(rf, "_instancia", servicio)
    gobierno.aplicar_version_activa(get_settings(), None, None)
    assert servicio.motivo_codigo() == CODIGO_SIN_VERSION_REGISTRADA
    return servicio


def test_registrar_la_version_del_legado_sin_activar_lo_habilita_y_lo_precarga(client, token_admin, legado, cargas):
    assert cargas == []

    respuesta = client.post("/api/ia/modelo/versiones", json=_cuerpo(), headers=auth_header(token_admin))

    assert respuesta.status_code == 201, respuesta.text
    assert respuesta.json()["activa"] is False
    # Ya verificado y deserializado en la petición, sin reinicio ni activación.
    assert len(cargas) == 1
    assert legado.modelo_disponible is True and legado.motivo_codigo() is None
    assert len(cargas) == 1


def test_registrar_otra_version_no_recarga_el_modelo(client, token_admin, legado, cargas):
    client.post("/api/ia/modelo/versiones", json=_cuerpo(), headers=auth_header(token_admin))
    assert len(cargas) == 1

    respuesta = client.post(
        "/api/ia/modelo/versiones", json=_cuerpo(version="9.9.9-otra", model_hash="a" * 64),
        headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 201, respuesta.text
    assert legado.modelo_disponible is True
    assert len(cargas) == 1


def test_activar_y_desactivar_dejan_el_modelo_precargado(client, token_admin, legado, cargas):
    client.post("/api/ia/modelo/versiones", json=_cuerpo(), headers=auth_header(token_admin))
    antes = len(cargas)

    activar = client.post(f"/api/ia/modelo/versiones/{VERSION_DECLARADA}/activar", headers=auth_header(token_admin))

    assert activar.status_code == 200, activar.text
    assert legado.hash_aprobado == HASH_REAL
    # La activación vacía el modelo para reverificarlo y lo vuelve a cargar ya.
    assert len(cargas) == antes + 1
    assert legado.modelo_disponible is True and len(cargas) == antes + 1

    desactivar = client.post(
        f"/api/ia/modelo/versiones/{VERSION_DECLARADA}/desactivar", json={"motivo": MOTIVO},
        headers=auth_header(token_admin),
    )

    assert desactivar.status_code == 200, desactivar.text
    assert legado.hash_aprobado is None
    # Sin versión activa vuelve a verificarse contra su fila registrada, en la petición.
    assert len(cargas) == antes + 2
    assert legado.modelo_disponible is True and len(cargas) == antes + 2
