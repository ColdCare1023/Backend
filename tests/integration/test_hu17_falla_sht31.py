"""HU-17 esc. 3: una falla del SHT31 (SENSOR_FAULT o valor implausible) excluye
la lectura de la inferencia del modelo legado, porque el legado usa variables
del SHT31 (temperatura y humedad ambientales y la diferencia entre sensores).
Antes se sustituía el valor por el último válido y se seguía clasificando.
La regla 2-8 °C sigue actuando con la temperatura interna (DS18B20) válida."""

from datetime import timedelta

import pytest

from src.infrastructure.ai.features import FEATURE_NAMES
from src.interface import main
from tests.integration.test_hu22_estados_sensor import _ahora, _enviar, _fila, _v1


@pytest.fixture
def ingesta(db_session_factory, monkeypatch):
    """La ingesta MQTT real (`_procesar_lectura_mqtt`) sobre la base de la prueba."""
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    return db_session_factory


SHT31_FEATURES = {"temperatura_ambiental", "humedad_ambiental", "diferencia_sensores"}


def test_el_legado_usa_variables_del_sht31():
    """Premisa de la decisión: si el legado no usara el SHT31, bastaría
    excluir el valor. Usa tres variables derivadas de él."""
    assert SHT31_FEATURES <= set(FEATURE_NAMES)


def _captura(minutos_atras: int) -> str:
    return (_ahora() - timedelta(minutes=minutos_atras)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _historial_valido(boot_id: int) -> None:
    for seq_no, minutos in enumerate((4, 3, 2), start=1):
        ack = await _enviar(_v1("telemetria_normal", boot_id=boot_id, seq_no=seq_no, captured_at=_captura(minutos)))
        assert ack["status"] == "committed"


async def test_con_historial_la_inferencia_del_legado_corre_sin_falla(ingesta):
    """Control: con el SHT31 sano y el mismo historial, el legado clasifica."""
    await _historial_valido(81)
    ack = await _enviar(_v1("telemetria_normal", boot_id=81, seq_no=4, captured_at=_captura(1)))
    assert ack["status"] == "committed"
    fila = await _fila(ingesta, 81, 4)
    assert fila.estado_inferencia == "completada"


async def test_falla_del_sht31_excluye_la_lectura_de_la_inferencia_del_legado(ingesta):
    await _historial_valido(82)
    ack = await _enviar(_v1("telemetria_sht31_desconectado", boot_id=82, seq_no=4, captured_at=_captura(1)))
    assert ack["status"] == "committed"

    fila = await _fila(ingesta, 82, 4)
    assert fila.estado_temperatura_ambiental == "sensor_error"
    assert fila.estado_inferencia == "omitida"
    assert fila.origen_clasificacion == "fallo_sensor"
    assert fila.motivo_no_inferencia == "sensor_sht31_fault"
    assert fila.probabilidades_ia is None and fila.vector_features_ia is None
    assert fila.confianza_ia is None
    # La temperatura interna (DS18B20) es válida y se conserva para la regla 2-8 °C.
    assert fila.temperatura_interna == 4.25
    assert fila.excursion_confirmada is False


async def test_falla_del_sht31_no_genera_excursion_por_el_valor_invalido(ingesta):
    """Con la interna fuera de rango, la excursión la sigue decidiendo la regla
    con el DS18B20 (válido); el SHT31 en falla no la provoca ni la evita."""
    await _historial_valido(83)
    datos = _v1("telemetria_sht31_desconectado", boot_id=83, seq_no=4, captured_at=_captura(1), temp_ds18b20=9.5)
    assert (await _enviar(datos))["status"] == "committed"
    fila = await _fila(ingesta, 83, 4)
    assert fila.estado_inferencia == "omitida"
    assert fila.excursion_confirmada is True


@pytest.mark.parametrize("estado", ["sensor_error", "fuera_de_rango"])
def test_estado_no_ok_del_sht31_omite_el_modelo(estado):
    """Unidad: el caso de uso no imputa el último valor válido cuando el
    SHT31 está marcado en falla o fuera de rango físico."""
    from datetime import datetime, timezone

    from src.application.use_cases.clasificar_riesgo_termico import ClasificarRiesgoTermicoUseCase
    from src.domain.entities.lectura_termica import LecturaTermica
    from src.infrastructure.ai.random_forest_service import RandomForestRiesgoService

    t = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    historial = [
        LecturaTermica(
            device_id="D", timestamp=t - timedelta(minutes=m), temperatura_ambiental=21.0,
            humedad_ambiental=55.0, temperatura_interna=5.0, apertura_refrigerador=False,
            estado_conectividad="online", time_quality="synced",
        )
        for m in (3, 2, 1)
    ]
    lectura = LecturaTermica(
        device_id="D", timestamp=t, temperatura_ambiental=None if estado == "sensor_error" else 21.0,
        humedad_ambiental=None if estado == "sensor_error" else 140.0, temperatura_interna=5.0,
        apertura_refrigerador=False, estado_conectividad="online", time_quality="synced",
        estado_temperatura_ambiental="sensor_error" if estado == "sensor_error" else "ok",
        estado_humedad_ambiental=estado,
    )
    resultado = ClasificarRiesgoTermicoUseCase(RandomForestRiesgoService(), "experimental").execute(lectura, historial)
    assert resultado.estado_inferencia == "omitida"
    assert resultado.nivel is None
    assert resultado.motivo_no_inferencia == "sensor_sht31_fault"
