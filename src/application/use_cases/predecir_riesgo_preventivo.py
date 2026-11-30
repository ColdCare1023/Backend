import asyncio
import math
from datetime import datetime, timedelta, timezone

from src.application.use_cases.gestionar_dispositivos import ActualizarIntervaloReporteUseCase
from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.entities.prediccion_preventiva import PrediccionPreventiva
from src.domain.repositories.i_lectura_repository import ILecturaRepository
from src.domain.repositories.i_prediccion_preventiva_repository import IPrediccionPreventivaRepository
from src.domain.value_objects.nivel_riesgo import NivelRiesgo
from src.infrastructure.ai.prediccion_preventiva.configuracion import (
    CALIDAD_EXCURSION_EN_CURSO,
    CALIDAD_HISTORIAL_INSUFICIENTE,
    CALIDAD_OK,
    CALIDAD_SENSOR_FAULT,
)
from src.infrastructure.ai.prediccion_preventiva.servicio import (
    MODO_ACTIVO,
    MODO_SOMBRA,
    ServicioPrediccionPreventiva,
)
from src.infrastructure.ai.random_forest_service import (
    ESTADO_COMPLETADA,
    ESTADO_OMITIDA,
    ORIGEN_DATO_INSUFICIENTE,
    ORIGEN_FALLO_SENSOR,
    ORIGEN_MODELO,
    ORIGEN_REGLA_SALVAGUARDA,
)

# HU-17: el historial se pide por ALCANCE TEMPORAL (servicio.alcance_historial:
# 15 min de ventana + 3 min de segmentación + 90 s de agregación = 1170 s por
# defecto), no por cantidad. El antiguo tope fijo de 120 filas solo cubría ese
# alcance con un intervalo de captura de ~9,75 s o más, y el backend admite
# nodos a 5 s (HU-54). El tope de filas queda como defensa ante un nodo que
# reporte más rápido de lo admitido: el doble de las lecturas que caben en el
# alcance al intervalo mínimo (468 filas con 1170 s).
INTERVALO_MINIMO_CAPTURA_S = ActualizarIntervaloReporteUseCase.MINIMO_SEGUNDOS
FACTOR_MARGEN_FILAS = 2


def limite_historial_preventivo(alcance: timedelta) -> int:
    return FACTOR_MARGEN_FILAS * math.ceil(alcance.total_seconds() / INTERVALO_MINIMO_CAPTURA_S)

# Estados sin predicción que, en modo activo, SÍ sustituyen a la clasificación
# legada (no hay clase que inventar). MODELO_NO_DISPONIBLE y FALLO_INFERENCIA
# no están: en esos casos se conserva la clasificación existente.
_ORIGEN_POR_ESTADO = {
    CALIDAD_EXCURSION_EN_CURSO: ORIGEN_REGLA_SALVAGUARDA,
    CALIDAD_SENSOR_FAULT: ORIGEN_FALLO_SENSOR,
    CALIDAD_HISTORIAL_INSUFICIENTE: ORIGEN_DATO_INSUFICIENTE,
}


class PredecirRiesgoPreventivoUseCase:
    """Predicción preventiva temporal de una lectura entrante.

    - Modo sombra: se calcula y se guarda en `predicciones_preventivas`; no
      cambia `nivel_riesgo`, alertas, SSE ni la cadena hash.
    - Modo activo (solo con un modelo APPROVED_FOR_DEPLOYMENT): además decide
      `nivel_riesgo` (normal / riesgo_preventivo). La excursión crítica sigue
      siendo exclusiva de la regla determinista (`riesgo_efectivo`).

    Las lecturas manuales y las simuladas de dispositivos demo nunca se
    predicen: no son telemetría real del DS18B20.
    """

    def __init__(
        self,
        servicio: ServicioPrediccionPreventiva,
        lectura_repository: ILecturaRepository,
        prediccion_repository: IPrediccionPreventivaRepository,
    ) -> None:
        self._servicio = servicio
        self._lectura_repository = lectura_repository
        self._prediccion_repository = prediccion_repository

    @property
    def modo(self) -> str:
        return self._servicio.modo

    async def predecir(self, lectura: LecturaTermica) -> PrediccionPreventiva | None:
        if not self._servicio.habilitado or lectura.es_manual or (lectura.payload or {}).get("simulated"):
            return None
        # HU-17: las lecturas del alcance del extractor ANTERIORES a t, no las
        # más recientes del equipo (al reenviar el buffer, estas serían
        # posteriores y el extractor las descartaría, dejando la ventana vacía).
        # El alcance sale de la configuración del manifiesto cargado; pedirlo
        # puede cargar el modelo, por eso en un hilo.
        alcance = await asyncio.to_thread(self._servicio.alcance_historial)
        historial = await self._lectura_repository.listar_recientes_por_device(
            lectura.device_id,
            limite=limite_historial_preventivo(alcance),
            solo_dispositivo=True,
            hasta=lectura.timestamp,
            desde=lectura.timestamp - alcance,
        )
        # En un hilo: el modelo es CPU y no debe bloquear el bucle de eventos.
        return await asyncio.to_thread(self._servicio.predecir, lectura, historial)

    def aplicar_a_lectura(self, lectura: LecturaTermica, prediccion: PrediccionPreventiva | None) -> bool:
        """Solo en modo activo. Devuelve True si la predicción reemplazó la
        clasificación legada de la lectura.

        HU-34 esc. 2: en modo sombra la clase NO cambia el riesgo efectivo ni
        abre alertas; solo viaja rotulada (`ia_sombra` en la evidencia) para
        que el tablero la muestre como «IA en modo sombra»."""
        if prediccion is None:
            return False
        if self.modo == MODO_SOMBRA:
            if prediccion.estado == CALIDAD_OK and prediccion.clase is not None:
                lectura.payload = {
                    **(lectura.payload or {}),
                    "ia_sombra": {"clase": prediccion.clase.value, "modelo_version": prediccion.modelo_version},
                }
            return False
        if self.modo != MODO_ACTIVO:
            return False
        if prediccion.estado == CALIDAD_OK:
            lectura.nivel_riesgo = prediccion.clase
            lectura.origen_clasificacion = ORIGEN_MODELO
            lectura.estado_inferencia = ESTADO_COMPLETADA
            lectura.inferido_en = datetime.now(tz=timezone.utc)
            lectura.motivo_no_inferencia = None
            lectura.modelo_version = prediccion.modelo_version
            lectura.vector_features_ia = prediccion.vector_features
            # HU-18 esc. 1 / HU-47 esc. 1: se almacenan las probabilidades de
            # AMBAS clases que devolvió predict_proba. Si el manifiesto no las
            # declara calibradas, la evidencia lo dice (`puntuacion_calibrada`
            # en el payload y `probabilidades_calibradas` en la API) en vez de
            # ocultarlas.
            if prediccion.puntuacion is not None:
                p = prediccion.puntuacion
                lectura.probabilidades_ia = {
                    NivelRiesgo.NORMAL.value: round(1 - p, 6),
                    NivelRiesgo.RIESGO_PREVENTIVO.value: round(p, 6),
                }
                lectura.confianza_ia = round(p if prediccion.clase == NivelRiesgo.RIESGO_PREVENTIVO else 1 - p, 4)
            else:
                lectura.probabilidades_ia = None
                lectura.confianza_ia = None
            lectura.payload = {
                **(lectura.payload or {}),
                "puntuacion_calibrada": bool(prediccion.puntuacion_calibrada),
            }
            return True
        if prediccion.estado in _ORIGEN_POR_ESTADO:
            lectura.nivel_riesgo = None
            lectura.confianza_ia = None
            lectura.probabilidades_ia = None
            lectura.vector_features_ia = None
            # HU-22 esc. 2: omitida, sin versión de modelo (no clasificó).
            lectura.modelo_version = None
            lectura.origen_clasificacion = _ORIGEN_POR_ESTADO[prediccion.estado]
            lectura.estado_inferencia = ESTADO_OMITIDA
            lectura.motivo_no_inferencia = (prediccion.motivo or prediccion.estado)[:100]
            return True
        return False

    async def registrar(self, prediccion: PrediccionPreventiva, lectura_id) -> PrediccionPreventiva:
        prediccion.lectura_id = lectura_id
        return await self._prediccion_repository.agregar(prediccion)
