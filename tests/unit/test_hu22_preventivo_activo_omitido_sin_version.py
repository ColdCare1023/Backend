"""HU-22 esc. 2 en el modelo PREVENTIVO en modo activo: cuando la inferencia
queda OMITIDA (excursión en curso, fallo de sensor o historial insuficiente),
la lectura no conserva ninguna `modelo_version`, ni la que traía de la
clasificación legada ni la del manifiesto preventivo. Solo una inferencia
COMPLETADA deja versión de modelo."""

from datetime import datetime, timezone

import pytest

from src.application.use_cases.predecir_riesgo_preventivo import PredecirRiesgoPreventivoUseCase
from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.entities.prediccion_preventiva import PrediccionPreventiva
from src.domain.value_objects.nivel_riesgo import NivelRiesgo
from src.infrastructure.ai.prediccion_preventiva.configuracion import (
    CALIDAD_EXCURSION_EN_CURSO,
    CALIDAD_HISTORIAL_INSUFICIENTE,
    CALIDAD_OK,
    CALIDAD_SENSOR_FAULT,
)
from src.infrastructure.ai.prediccion_preventiva.servicio import MODO_ACTIVO
from src.infrastructure.ai.random_forest_service import ESTADO_COMPLETADA, ESTADO_OMITIDA

AHORA = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
VERSION_PREVENTIVA = "prev-1.2.0"


class _ServicioActivo:
    modo = MODO_ACTIVO
    habilitado = True


def _lectura() -> LecturaTermica:
    # Como sale de la clasificación legada: con versión del modelo legado.
    return LecturaTermica(
        device_id="FARM-HU22-PREV", timestamp=AHORA, temperatura_ambiental=21.0, humedad_ambiental=50.0,
        temperatura_interna=5.0, apertura_refrigerador=False, estado_conectividad="online",
        nivel_riesgo=NivelRiesgo.NORMAL, modelo_version="4.0.0-binario", estado_inferencia=ESTADO_COMPLETADA,
    )


@pytest.mark.parametrize("estado", [CALIDAD_EXCURSION_EN_CURSO, CALIDAD_SENSOR_FAULT, CALIDAD_HISTORIAL_INSUFICIENTE])
def test_preventivo_activo_omitido_no_deja_version_de_modelo(estado):
    caso = PredecirRiesgoPreventivoUseCase(_ServicioActivo(), None, None)
    lectura = _lectura()
    prediccion = PrediccionPreventiva(
        device_id=lectura.device_id, timestamp_inferencia=AHORA, modo=MODO_ACTIVO, estado=estado,
        modelo_version=VERSION_PREVENTIVA, motivo=estado,
    )

    assert caso.aplicar_a_lectura(lectura, prediccion) is True

    assert lectura.estado_inferencia == ESTADO_OMITIDA
    assert lectura.modelo_version is None
    assert lectura.nivel_riesgo is None
    assert lectura.probabilidades_ia is None and lectura.confianza_ia is None


def test_preventivo_activo_completado_si_deja_su_version():
    caso = PredecirRiesgoPreventivoUseCase(_ServicioActivo(), None, None)
    lectura = _lectura()
    prediccion = PrediccionPreventiva(
        device_id=lectura.device_id, timestamp_inferencia=AHORA, modo=MODO_ACTIVO, estado=CALIDAD_OK,
        clase=NivelRiesgo.RIESGO_PREVENTIVO, puntuacion=0.8, umbral=0.5, modelo_version=VERSION_PREVENTIVA,
    )

    assert caso.aplicar_a_lectura(lectura, prediccion) is True

    assert lectura.estado_inferencia == ESTADO_COMPLETADA
    assert lectura.modelo_version == VERSION_PREVENTIVA
    assert lectura.probabilidades_ia == {"normal": 0.2, "riesgo_preventivo": 0.8}
