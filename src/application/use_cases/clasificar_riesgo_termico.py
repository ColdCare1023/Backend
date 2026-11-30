import math
from dataclasses import replace
from datetime import datetime, timezone
from numbers import Real

import numpy as np

from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.value_objects.rango_termico import RANGO_TERMICO_BPA
from src.infrastructure.ai.features import FeaturesRiesgoTermico
from src.infrastructure.ai.random_forest_service import (
    ESTADO_OMITIDA,
    ORIGEN_DATO_INSUFICIENTE,
    ORIGEN_FALLO_SENSOR,
    RandomForestRiesgoService,
    ResultadoInferencia,
)

MOTIVO_REGLA_DIRECTA = "regla_directa_fuera_de_rango"
# HU-17 esc. 3 (decisión provisional R5, pendiente de ratificar con el
# asesor): el legado usa variables del SHT31 (temperatura_ambiental,
# humedad_ambiental y diferencia_sensores, ver FEATURE_NAMES). Con el SHT31 en
# SENSOR_FAULT o con un valor físicamente implausible, la lectura se EXCLUYE de
# la inferencia del legado: no se imputa el último valor válido.
MOTIVO_SHT31_FAULT = "sensor_sht31_fault"
_ESTADOS_SENSOR_VALIDOS = frozenset({None, "ok"})
UMBRAL_DESVIACION_C = 0.5
# HU-17: se requieren al menos 2 temperaturas internas previas válidas para
# calcular una tendencia térmica real (regresión lineal). Con menos, no se
# imputa un valor neutro (0.0) — eso produciría el mismo training-serving
# skew que la historia prohíbe explícitamente para la humedad — se marca la
# lectura como no_clasificable y queda sujeta únicamente a la regla directa
# de rango 2-8 °C (HU-21), que no depende de este historial.
MINIMO_HISTORIAL_PARA_TENDENCIA = 2

# HU-17 esc. 1 (sin fuga y con paridad entre entrenamiento y servicio):
# - Solo cuentan lecturas capturadas ANTES de t (timestamp < t).
# - El historial se lleva a una rejilla de PASO_REJILLA_MIN hacia atrás desde
#   t (t-1, t-2, ... min), tomando en cada punto la lectura válida más cercana.
#   train_model_v3 genera un tick por minuto; el nodo captura cada 10 s (banco)
#   o 30 s (nominal). Sin la rejilla, la pendiente «por índice» y el conteo de
#   desviaciones cambiaban con la cadencia (a 10 s, la pendiente salía 6 veces
#   menor que en entrenamiento).
# - Se mira como mucho VENTANA_HISTORIAL_MIN hacia atrás: el episodio de
#   entrenamiento más largo (TICKS_MAX = 35 ticks) nunca ve más que esto, así
#   que la ventana no recorta lo que vio el modelo.
# Entrenamiento (train_model_v3) y servicio llaman a esta MISMA función.
PASO_REJILLA_MIN = 1.0
VENTANA_HISTORIAL_MIN = 35
# Lecturas a pedir al repositorio para cubrir la ventana a la cadencia mínima
# del nodo (10 s → 6 por minuto) con margen.
LIMITE_HISTORIAL_IA = int(VENTANA_HISTORIAL_MIN * 6 + 30)

TIME_QUALITY_SIN_SINCRONIZAR = "unsynced"


def _a_utc(valor: datetime) -> datetime:
    """SQLite devuelve datetimes naive aunque la columna sea timezone=True;
    se asumen UTC para poder operar contra timestamps aware."""
    return valor if valor.tzinfo is not None else valor.replace(tzinfo=timezone.utc)


def _es_invalido(valor: object | None) -> bool:
    """NaN e infinito nunca deben llegar al modelo (AIV-03). `None` se trata
    aparte (ausencia, no invalidez de tipo)."""
    return valor is not None and (not isinstance(valor, Real) or isinstance(valor, bool) or not math.isfinite(valor))


def _ultimo_valor_valido(historial_ordenado: list[LecturaTermica], campo: str) -> float | None:
    for h in reversed(historial_ordenado):
        valor = getattr(h, campo)
        if valor is not None and math.isfinite(valor):
            return valor
    return None


def historial_anterior(lectura: LecturaTermica, historial: list[LecturaTermica]) -> list[LecturaTermica]:
    """HU-17: solo lo capturado antes de t, en orden cronológico."""
    t = _a_utc(lectura.timestamp)
    return sorted((h for h in historial if _a_utc(h.timestamp) < t), key=lambda h: _a_utc(h.timestamp))


def historial_en_rejilla(lectura: LecturaTermica, historial: list[LecturaTermica]) -> list[LecturaTermica]:
    """Lecturas que representan los puntos t-1, t-2, ..., t-VENTANA min de la
    rejilla (orden cronológico). Cada punto k toma la lectura con temperatura
    interna válida más cercana a t-k·paso dentro de su medio paso; un punto
    sin lectura queda vacío (no se rellena). Lo capturado a menos de medio
    paso de t corresponde al punto de la propia lectura y no entra."""
    t = _a_utc(lectura.timestamp)
    paso_s = PASO_REJILLA_MIN * 60.0
    elegidas: dict[int, tuple[tuple[float, float], LecturaTermica]] = {}
    for h in historial:
        if h.temperatura_interna is None or _es_invalido(h.temperatura_interna):
            continue
        atras_s = (t - _a_utc(h.timestamp)).total_seconds()
        if atras_s <= 0:
            continue  # t o posterior: sería información del futuro
        k = int((atras_s + paso_s / 2) // paso_s)
        if not 1 <= k <= VENTANA_HISTORIAL_MIN / PASO_REJILLA_MIN:
            continue
        # Más cercana al punto; ante empate, la más reciente.
        clave = (abs(atras_s - k * paso_s), atras_s)
        if k not in elegidas or clave < elegidas[k][0]:
            elegidas[k] = (clave, h)
    return [elegidas[k][1] for k in sorted(elegidas, reverse=True)]


class ClasificarRiesgoTermicoUseCase:
    """Enriquece la lectura con features derivadas del historial y ejecuta el
    modelo Random Forest (ver README secciones 7 y 15)."""

    def __init__(self, ai_service: RandomForestRiesgoService, modo_legado: str = "activo") -> None:
        self._ai_service = ai_service
        # HU-20: IA_LEGADO_MODO. "desactivado" no ejecuta el modelo.
        self._modo_legado = modo_legado

    @property
    def modelo_version(self) -> str | None:
        """Versión del modelo actualmente cargado (hallazgo AI-06: persistida
        por lectura para poder auditar retroactivamente con qué versión se
        clasificó cada registro histórico)."""
        if self._modo_legado == "desactivado":
            return None
        try:
            metadata = self._ai_service.metadata
        except Exception:
            # Artefacto rechazado al cargar (checksum o compatibilidad): no hay
            # versión que registrar. La lectura sigue su curso con la regla
            # directa; el rechazo ya se audita al arrancar.
            return None
        return metadata.get("model_version") if metadata else None

    def _construir_features(
        self, lectura: LecturaTermica, historial: list[LecturaTermica]
    ) -> FeaturesRiesgoTermico:
        temperatura_interna = lectura.temperatura_interna or 0.0
        t = _a_utc(lectura.timestamp)

        # HU-17: misma rejilla causal en entrenamiento y en servicio.
        previas = historial_en_rejilla(lectura, historial)
        temperaturas_previas = [h.temperatura_interna for h in previas]

        duracion_fuera_rango = 0.0
        for h in reversed(previas):
            if RANGO_TERMICO_BPA.contiene(h.temperatura_interna):
                break
            delta = (t - _a_utc(h.timestamp)).total_seconds() / 60.0
            duracion_fuera_rango = max(duracion_fuera_rango, abs(delta))

        frecuencia_desviaciones = sum(
            1
            for temp in temperaturas_previas
            if not RANGO_TERMICO_BPA.contiene(temp)
        )

        # °C/min por tiempo real (no por índice): no depende de la cadencia
        # ni de los huecos por mensajes perdidos.
        tendencia_termica = 0.0
        if len(temperaturas_previas) >= 2:
            x = np.array([(_a_utc(h.timestamp) - t).total_seconds() / 60.0 for h in previas], dtype=float)
            y = np.array(temperaturas_previas, dtype=float)
            pendiente, _ = np.polyfit(x, y, 1)
            tendencia_termica = float(pendiente)

        return FeaturesRiesgoTermico(
            temperatura_ambiental=lectura.temperatura_ambiental,
            humedad_ambiental=lectura.humedad_ambiental,
            temperatura_interna=temperatura_interna,
            diferencia_sensores=lectura.diferencia_sensores(),
            duracion_fuera_rango=duracion_fuera_rango,
            frecuencia_desviaciones=float(frecuencia_desviaciones),
            tendencia_termica=tendencia_termica,
            # HU-04: ausencia de MC-38 es un hecho de configuración de
            # hardware, no un dato faltante — False neutro no afecta la IA,
            # tal como exige HU-04.
            apertura_refrigerador=(
                lectura.apertura_refrigerador
                if lectura.apertura_refrigerador is not None
                else False
            ),
            hora_evento=lectura.timestamp.hour,
            estado_conectividad_online=lectura.estado_conectividad == "online",
        )

    def execute(
        self, lectura: LecturaTermica, historial: list[LecturaTermica], solo_regla: bool = False
    ) -> ResultadoInferencia:
        """Guard completo de sensores (AIV-03). Nunca convierte `None` en
        `0.0`; nunca deja pasar NaN/infinito al modelo; distingue sensor
        crítico ausente/inválido (fallo_sensor, bloquea inferencia) de dato
        secundario ausente sin historial de respaldo (dato_insuficiente,
        también bloquea) de dato secundario ausente CON respaldo en
        historial (aplica fallback documentado, la inferencia continúa)."""
        interna = lectura.temperatura_interna
        ambiental = lectura.temperatura_ambiental

        # Corrige el hallazgo B-05/AIV-03: la temperatura interna (sensor
        # crítico BPA 2-8 °C) ausente o con valor no finito nunca se
        # sustituye por 0.0 °C. Sin este dato la lectura no es clasificable.
        if interna is None:
            return ResultadoInferencia(
                nivel=None, confianza=None, origen=ORIGEN_FALLO_SENSOR,
                estado_inferencia=ESTADO_OMITIDA, motivo_no_inferencia="sensor_interno_ausente",
            )
        if _es_invalido(interna):
            return ResultadoInferencia(
                nivel=None, confianza=None, origen=ORIGEN_FALLO_SENSOR,
                estado_inferencia=ESTADO_OMITIDA, motivo_no_inferencia="sensor_interno_valor_no_finito",
            )
        if not solo_regla and (
            lectura.estado_temperatura_ambiental not in _ESTADOS_SENSOR_VALIDOS
            or lectura.estado_humedad_ambiental not in _ESTADOS_SENSOR_VALIDOS
        ):
            # Fuera de 2-8 °C (solo_regla) decide la regla con el DS18B20, que
            # no depende del SHT31; dentro de rango, el modelo no corre.
            return ResultadoInferencia(
                nivel=None, confianza=None, origen=ORIGEN_FALLO_SENSOR,
                estado_inferencia=ESTADO_OMITIDA, motivo_no_inferencia=MOTIVO_SHT31_FAULT,
            )
        if _es_invalido(ambiental):
            return ResultadoInferencia(
                nivel=None, confianza=None, origen=ORIGEN_FALLO_SENSOR,
                estado_inferencia=ESTADO_OMITIDA, motivo_no_inferencia="sensor_ambiental_valor_no_finito",
            )
        if _es_invalido(lectura.humedad_ambiental):
            return ResultadoInferencia(
                nivel=None, confianza=None, origen=ORIGEN_FALLO_SENSOR,
                estado_inferencia=ESTADO_OMITIDA, motivo_no_inferencia="sensor_humedad_valor_no_finito",
            )

        # HU-17: ni los respaldos ni las features miran lecturas de t o posteriores.
        historial_ordenado = historial_anterior(lectura, historial)

        if ambiental is None:
            # Solo un sensor válido (el crítico): se aplica el fallback
            # documentado (último valor ambiental válido del historial) en
            # vez de inventar 0.0 °C. Si tampoco hay historial disponible,
            # los datos son insuficientes y no se ejecuta inferencia.
            ambiental_fallback = _ultimo_valor_valido(historial_ordenado, "temperatura_ambiental")
            if ambiental_fallback is None:
                return ResultadoInferencia(
                    nivel=None, confianza=None, origen=ORIGEN_DATO_INSUFICIENTE,
                    estado_inferencia=ESTADO_OMITIDA,
                    motivo_no_inferencia="sensor_ambiental_ausente_sin_historial_de_respaldo",
                )
            lectura = replace(lectura, temperatura_ambiental=ambiental_fallback)

        if lectura.humedad_ambiental is None:
            # HU-17: mismo tratamiento que la temperatura ambiental. Antes se
            # sustituía por un 50 % fijo sin importar si había o no historial
            # de respaldo — exactamente la imputación de valor neutro que la
            # historia prohíbe. Ahora usa el mismo fallback documentado
            # (último valor válido del historial) y, si tampoco existe, la
            # lectura queda no_clasificable en vez de inventar el dato.
            humedad_fallback = _ultimo_valor_valido(historial_ordenado, "humedad_ambiental")
            if humedad_fallback is None:
                return ResultadoInferencia(
                    nivel=None, confianza=None, origen=ORIGEN_DATO_INSUFICIENTE,
                    estado_inferencia=ESTADO_OMITIDA,
                    motivo_no_inferencia="sensor_humedad_ausente_sin_historial_de_respaldo",
                )
            lectura = replace(lectura, humedad_ambiental=humedad_fallback)

        # Puntos de la rejilla con temperatura válida (no lecturas crudas: a
        # 10 s, dos lecturas de los últimos 20 s no son una ventana).
        temperaturas_previas_validas = len(historial_en_rejilla(lectura, historial_ordenado))
        if temperaturas_previas_validas < MINIMO_HISTORIAL_PARA_TENDENCIA:
            # HU-17 criterio 2 (caso explícito del enunciado: "el nodo acaba
            # de conectarse y no hay suficiente historial térmico reciente
            # para calcular... tendencia térmica móvil"). No se inyecta 0.0
            # como tendencia neutra: se marca no_clasificable y la lectura
            # queda sujeta únicamente a la regla directa de rango 2-8 °C
            # (HU-21), que LecturaTermica.es_excursion_confirmada() evalúa
            # de forma completamente independiente de este resultado.
            return ResultadoInferencia(
                nivel=None, confianza=None, origen=ORIGEN_DATO_INSUFICIENTE,
                estado_inferencia=ESTADO_OMITIDA,
                motivo_no_inferencia="historial_insuficiente_para_tendencia",
            )

        features = self._construir_features(lectura, historial_ordenado)
        # RF-08: una lectura ya fuera de 2-8 °C no se clasifica con el modelo;
        # la regla directa decide y la IA no consume tiempo del aviso.
        if solo_regla:
            # Se omitió por la regla directa, no porque el modelo falte o esté apagado: la
            # auditoría de HU-47 debe poder distinguirlo.
            return replace(
                self._ai_service.inferir_solo_regla(features),
                estado_inferencia=ESTADO_OMITIDA,
                motivo_no_inferencia=MOTIVO_REGLA_DIRECTA,
            )
        if self._modo_legado == "desactivado":
            return self._ai_service.inferir_solo_regla(features)
        # HU-18 esc. 3: sin hora sincronizada la ventana temporal no es fiable.
        if lectura.time_quality == TIME_QUALITY_SIN_SINCRONIZAR:
            return ResultadoInferencia(
                nivel=None, confianza=None, origen=ORIGEN_DATO_INSUFICIENTE,
                estado_inferencia=ESTADO_OMITIDA, motivo_no_inferencia="time_quality_insuficiente",
            )
        return self._ai_service.inferir(features)
