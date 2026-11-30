import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from numbers import Real
from uuid import UUID

from src.domain.value_objects.nivel_riesgo import NivelRiesgo
from src.domain.value_objects.rango_termico import RANGO_TERMICO_BPA

# B-10 — ventana temporal admisible de una lectura entrante.
#
# Futuro: tolerancia mínima, solo para absorber la deriva del reloj del ESP32
# frente al servidor. Un dispositivo no puede reportar el futuro, y aceptarlo
# permitiría "adelantar" registros para desplazar el orden de la cadena hash.
DERIVA_FUTURO_MAXIMA = timedelta(minutes=10)
#
# Pasado: generoso a propósito. Cuando el nodo pierde conectividad almacena las
# lecturas y las reenvía al reconectar; una ventana corta (p. ej. 2 horas)
# descartaría en silencio datos legítimos de una caída de red nocturna, que es
# justo el escenario donde la evidencia térmica más importa. El límite existe
# para rechazar valores absurdos (relojes sin sincronizar, epoch 1970), no
# para acotar el reenvío normal.
#
# HU-07: con 48 h, un corte de red de un fin de semana largo mandaba a
# cuarentena lecturas legítimas que el nodo aún conservaba en LittleFS (505 en
# el ensayo local tras 15 días sin backend). Por defecto se aceptan 7 días;
# cada instancia lo ajusta con LECTURA_ANTIGUEDAD_MAX_HORAS. Lo que llega
# tarde no pisa el estado en vivo: el dashboard muestra la lectura más
# reciente por captura, y una excursión diferida se avisa como tal (HU-53).
ANTIGUEDAD_MAXIMA = timedelta(days=7)

# BE-001: procedencia de la lectura. La telemetría del nodo y una lectura que
# registra una persona (por ejemplo, la de un termómetro de respaldo durante
# una caída del sensor) son evidencias distintas y nunca se confunden.
ORIGEN_DISPOSITIVO = "dispositivo"
ORIGEN_MANUAL = "manual"

# Una lectura manual no viene de un buffer offline: no hay reenvío que
# justificar, así que la ventana admisible es mucho más corta que la del nodo
# y no admite futuro (no hay deriva de reloj de un ESP32 que absorber).
ANTIGUEDAD_MAXIMA_MANUAL = timedelta(hours=24)
DERIVA_FUTURO_MAXIMA_MANUAL = timedelta(minutes=1)

# HU-34 esc. 4: estados que el tablero debe distinguir de Normal, Riesgo
# Preventivo y Excursión Crítica (ver LecturaTermica.estado_riesgo).
ESTADO_RIESGO_FALLA_SENSOR = "falla_sensor"
ESTADO_RIESGO_SIN_CLASIFICACION_IA = "sin_clasificacion_ia"
ESTADOS_RIESGO = (
    NivelRiesgo.NORMAL.value,
    NivelRiesgo.RIESGO_PREVENTIVO.value,
    NivelRiesgo.EXCURSION_CRITICA.value,
    ESTADO_RIESGO_SIN_CLASIFICACION_IA,
    ESTADO_RIESGO_FALLA_SENSOR,
)
_INFERENCIA_COMPLETADA = "completada"
_ORIGEN_FALLO_SENSOR = "fallo_sensor"


@dataclass(slots=True)
class LecturaTermica:
    """Lectura térmica capturada por el nodo edge (ESP32 + SHT31 + DS18B20)."""

    device_id: str
    timestamp: datetime
    temperatura_ambiental: float | None
    humedad_ambiental: float | None
    temperatura_interna: float | None
    # HU-04: None cuando el dispositivo no tiene MC-38 instalado — no se
    # simula una puerta cerrada que en realidad no existe.
    apertura_refrigerador: bool | None
    estado_conectividad: str
    id: UUID | None = None
    nivel_riesgo: NivelRiesgo | None = None
    payload: dict | None = None
    # Evidencia de la inferencia de IA (RNF-04, corrige hallazgo AI-06): con
    # qué versión de modelo, confianza y origen (modelo/regla/sin dato) se
    # clasificó esta lectura. None cuando aún no se clasificó.
    modelo_version: str | None = None
    confianza_ia: float | None = None
    origen_clasificacion: str | None = None
    # AIV-07: estado real de la inferencia (completada/omitida/fallida/
    # modelo_no_disponible) y motivo breve cuando no fue "completada" — nunca
    # contiene trazas de pila ni secretos, solo un código corto.
    estado_inferencia: str | None = None
    inferido_en: datetime | None = None
    motivo_no_inferencia: str | None = None
    # HU-05: identificador lógico de la lectura generado por el firmware
    # (None en payloads antiguos sin este campo) y versión del contrato de
    # payload con el que se construyó.
    reading_id: str | None = None
    schema_version: int | None = None
    # HU-01/HU-11 (backlog 54 HU): identidad lógica real para idempotencia.
    # None en payloads de firmware que aún no los declara (ver reading_id).
    boot_id: int | None = None
    seq_no: int | None = None
    # HU-01: calidad de sincronización temporal en el instante de captura.
    time_quality: str | None = None
    # HU-05: instante en que el backend recibió el mensaje (distinto de
    # `timestamp`=captured_at, el instante de captura declarado por el nodo).
    received_at: datetime | None = None
    # millis() del nodo al capturar, y la hora reconstruida a partir de él para
    # lecturas capturadas sin NTP (ver migración 0016). `timestamp` nunca se
    # sobrescribe: es lo que declaró el nodo.
    uptime_ms: int | None = None
    timestamp_estimado: datetime | None = None
    # IOT-007/D8: hora en duda por una anomalía de reloj (se fija antes de
    # persistir). None = no evaluada (filas anteriores, lecturas manuales).
    reloj_en_duda: bool | None = None
    # HU-22 esc. 1: estados de calidad por sensor tal como los declaró el nodo
    # (ok/sensor_error/fuera_de_rango; mc38_status ok/not_installed). None si
    # el firmware no los envía o la lectura es manual.
    estado_temperatura_interna: str | None = None
    estado_temperatura_ambiental: str | None = None
    estado_humedad_ambiental: str | None = None
    mc38_status: str | None = None
    # HU-18/21/34: `nivel_riesgo` (arriba) sigue siendo la clase cruda que
    # produce el pipeline IA/salvaguarda (model_class). `excursion_confirmada`
    # y `riesgo_efectivo` son conceptos DISTINTOS y deliberadamente separados
    # (Observación 5 del backlog de 51 HU): una excursión confirmada depende
    # ÚNICAMENTE de que la temperatura válida esté fuera de 2-8 °C, nunca de
    # lo que diga la IA; `riesgo_efectivo` es la política determinista que
    # combina ambas para decidir qué se muestra/alerta.
    excursion_confirmada: bool = False
    riesgo_efectivo: NivelRiesgo | None = None
    # HU-47: evidencia completa de la inferencia para auditoría — None cuando
    # no hubo inferencia real de Random Forest.
    probabilidades_ia: dict[str, float] | None = None
    vector_features_ia: dict[str, float] | None = None
    # BE-001: ver ORIGEN_DISPOSITIVO / ORIGEN_MANUAL. `registrado_por` solo
    # tiene valor en lecturas manuales: identifica a la persona que la cargó.
    origen: str = ORIGEN_DISPOSITIVO
    registrado_por: UUID | None = None

    @property
    def es_manual(self) -> bool:
        return self.origen == ORIGEN_MANUAL

    def es_excursion_confirmada(self) -> bool:
        """HU-21: regla directa de rango térmico, inmediata e independiente de
        la IA — sin duración mínima ni tendencia, a diferencia de la
        salvaguarda determinista de `reglas_riesgo.clasificar_por_regla`
        (esa alimenta `nivel_riesgo`/model_class, no esta excursión)."""
        if self.temperatura_interna is None:
            return False
        return not RANGO_TERMICO_BPA.contiene(self.temperatura_interna)

    def calcular_riesgo_efectivo(self) -> NivelRiesgo | None:
        """HU-18/21/34: una excursión confirmada por rango es EXCURSION_CRITICA
        sin importar qué haya clasificado la IA (incluso si `nivel_riesgo` es
        None por no_clasificable). Sin excursión, manda la clase del pipeline
        IA/salvaguarda cuando la hay.

        IA-D18 (P-8): si el modelo no dio clase (inferencia omitida por
        historial o reloj, fallida, tiempo agotado, modelo no disponible; en
        cualquier modo), decide la regla 2-8 °C: una temperatura interna válida
        dentro del rango es NORMAL. Con None la lectura no llegaba a la gestión
        de alertas, un episodio crítico ATENDIDO no se cerraba por recuperación
        y la excursión siguiente quedaba escondida en él, sin alerta pendiente
        ni aviso. Sin temperatura interna (falla de sensor) sigue siendo None;
        el tablero distingue «Sin clasificación IA» con `estado_riesgo`."""
        if self.es_excursion_confirmada():
            return NivelRiesgo.EXCURSION_CRITICA
        if self.nivel_riesgo is not None:
            return self.nivel_riesgo
        if self.tiene_temperatura_interna_valida():
            return NivelRiesgo.NORMAL  # válida y no fuera de rango: en 2-8 °C
        return None

    def tiene_temperatura_interna_valida(self) -> bool:
        """Temperatura del DS18B20 presente, numérica y finita."""
        valor = self.temperatura_interna
        return (
            valor is not None
            and isinstance(valor, Real)
            and not isinstance(valor, bool)
            and math.isfinite(valor)
        )

    def estado_riesgo(self) -> str:
        """HU-34 esc. 4: lo que el tablero debe mostrar como riesgo.

        `riesgo_efectivo` sigue siendo «normal» para una lectura en rango sin
        clasificación del modelo (la regla 2-8 °C no ve excursión), y así se
        conserva por compatibilidad. Este estado no lo confunde: sin excursión
        confirmada, si no hay temperatura interna válida es `falla_sensor`, y si
        el modelo no llegó a clasificar (historial insuficiente, reloj sin
        sincronizar, modelo no disponible o rechazado, inferencia fallida) es
        `sin_clasificacion_ia`. Solo con una inferencia completada vale Normal
        o Riesgo Preventivo."""
        if self.excursion_confirmada or self.es_excursion_confirmada():
            return NivelRiesgo.EXCURSION_CRITICA.value
        if self.temperatura_interna is None or self.origen_clasificacion == _ORIGEN_FALLO_SENSOR:
            return ESTADO_RIESGO_FALLA_SENSOR
        if (
            self.riesgo_efectivo is None
            or self.nivel_riesgo is None
            or self.estado_inferencia != _INFERENCIA_COMPLETADA
        ):
            return ESTADO_RIESGO_SIN_CLASIFICACION_IA
        return self.riesgo_efectivo.value

    def diferencia_sensores(self) -> float:
        if self.temperatura_ambiental is None or self.temperatura_interna is None:
            return 0.0
        return self.temperatura_ambiental - self.temperatura_interna

    def es_lectura_valida(self) -> bool:
        """Validación básica de rango plausible antes de persistir/clasificar."""
        for valor, minimo, maximo in (
            (self.temperatura_ambiental, -40.0, 125.0),
            (self.temperatura_interna, -55.0, 125.0),
            (self.humedad_ambiental, 0.0, 100.0),
        ):
            if valor is not None and (
                not isinstance(valor, Real)
                or isinstance(valor, bool)
                or not math.isfinite(valor)
                or not minimo <= valor <= maximo
            ):
                return False
        return True

    @staticmethod
    def es_timestamp_valido(
        timestamp: datetime,
        ahora: datetime | None = None,
        origen: str = ORIGEN_DISPOSITIVO,
        antiguedad_maxima: timedelta | None = None,
    ) -> tuple[bool, str]:
        """B-10: verifica que el instante declarado sea plausible. Devuelve
        (válido, motivo) para que quien llame pueda auditar el motivo exacto
        del rechazo. Las lecturas manuales usan una ventana más estricta."""
        ahora = ahora or datetime.now(tz=timezone.utc)
        # SQLite devuelve datetimes naive aunque la columna sea aware; se
        # asume UTC, igual criterio que `timestamp_canonico` en la cadena hash.
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        manual = origen == ORIGEN_MANUAL
        deriva = DERIVA_FUTURO_MAXIMA_MANUAL if manual else DERIVA_FUTURO_MAXIMA
        antiguedad = ANTIGUEDAD_MAXIMA_MANUAL if manual else (antiguedad_maxima or ANTIGUEDAD_MAXIMA)
        if timestamp > ahora + deriva:
            return False, "timestamp_futuro"
        if timestamp < ahora - antiguedad:
            return False, "timestamp_demasiado_antiguo"
        return True, "ok"
