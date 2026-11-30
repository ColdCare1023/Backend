"""HU-37 esc. 2: la lectura mostrada se contrasta con su eslabón, campo a campo.

estado_conectividad, los estados de sensor (HU-22, migración 0047) y otros
campos que la API de lecturas muestra no se encadenaban: alterarlos en
thermal_readings no se detectaba; tampoco un `timestamp_estimado` puesto a
NULL. Los eslabones NUEVOS los encadenan y la verificación por dispositivo y
periodo los contrasta. Los antiguos (sin esas claves o sin uptime_ms) no se
dan por íntegros: lo encadenado se contrasta igual, y lo no encadenado se
informa «no_verificable» (decisión provisional R5, pendiente de ratificar con
el asesor).
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.application.use_cases.verificar_integridad_registro import (
    VerificarIntegridadPorDispositivoYPeriodoUseCase,
)
from src.infrastructure.config import get_settings
from src.infrastructure.database.models import ThermalReadingModel, TraceabilityRecordModel
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from src.interface import main
from tests.conftest import auth_header
from tests.integration.test_hu22_estados_sensor import DEV, _ahora, _enviar, _fila, _v1
from tests.integration.test_preventivo_integracion import BASE, _activo, _ingestar_serie, _registrar_modelo


@pytest.fixture
def ingesta(db_session_factory, monkeypatch):
    """La ingesta MQTT real (`_procesar_lectura_mqtt`) sobre la misma base que la API."""
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    return db_session_factory


async def _alterar_fila(fabrica, lectura_id, **campos) -> None:
    """Equivale a un UPDATE directo con el trigger de la 0018 desactivado."""
    async with fabrica() as session:
        fila = await session.get(ThermalReadingModel, lectura_id)
        for campo, valor in campos.items():
            setattr(fila, campo, valor)
        await session.commit()


def _segmento(client, token, desde: datetime, hasta: datetime) -> dict:
    respuesta = client.get(
        "/api/trazabilidad/verificar-dispositivo",
        params={"device_id": DEV, "desde": desde.isoformat(), "hasta": hasta.isoformat()},
        headers=auth_header(token),
    )
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()


def _periodo() -> tuple[datetime, datetime]:
    return _ahora() - timedelta(hours=1), _ahora() + timedelta(minutes=10)


def _por_lectura(cuerpo: dict) -> dict[str, dict]:
    return {r["lectura_id"]: r for r in cuerpo["registros_del_dispositivo"] if r["lectura_id"]}


@pytest.mark.parametrize(
    ("cambios", "campos"),
    [
        ({"estado_conectividad": "offline"}, ["estado_conectividad"]),
        ({"estado_temperatura_interna": "sensor_error"}, ["estado_temperatura_interna"]),
        (
            {"estado_temperatura_ambiental": "sensor_error", "estado_humedad_ambiental": "fuera_de_rango"},
            ["estado_humedad_ambiental", "estado_temperatura_ambiental"],
        ),
        ({"mc38_status": "not_installed"}, ["mc38_status"]),
        ({"estado_inferencia": "completada"}, ["estado_inferencia_lectura"]),
        ({"origen_clasificacion": "modelo"}, ["origen_clasificacion_lectura"]),
        ({"motivo_no_inferencia": None}, ["motivo_no_inferencia_lectura"]),
        ({"schema_version": 2}, ["schema_version"]),
        # HU-47: lo que muestra /api/ia/inferencia/{id} desde la fila.
        ({"probabilidades_ia": {"normal": 0.1, "riesgo_preventivo": 0.9}}, ["probabilidades_ia"]),
        ({"vector_features_ia": {"temp_media": 9.5}}, ["vector_features_ia"]),
        ({"inferido_en": datetime(2026, 1, 1, tzinfo=timezone.utc)}, ["inferido_en"]),
    ],
)
async def test_hu37_campo_mostrado_alterado_es_corrupto(
    ingesta, client, token_farmaceutico, cambios, campos
):
    datos = _v1("telemetria_normal", boot_id=60, seq_no=1)
    assert (await _enviar(datos))["status"] == "committed"
    fila = await _fila(ingesta, 60, 1)
    desde, hasta = _periodo()
    assert _segmento(client, token_farmaceutico, desde, hasta)["estado"] == "integra"

    await _alterar_fila(ingesta, fila.id, **cambios)
    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert cuerpo["estado"] == "corrupta", cuerpo["registros_del_dispositivo"]
    corrupta = _por_lectura(cuerpo)[str(fila.id)]
    assert corrupta["estado"] == "corrupto"
    assert corrupta["tipo_discrepancia"] == "lectura_difiere_de_cadena"
    assert corrupta["campos_discrepantes"] == campos


async def test_hu37_evidencia_mostrada_en_payload_y_hora_de_recepcion_alteradas_son_corruptas(
    ingesta, client, token_farmaceutico
):
    """`duracion_apertura_segundos`, la apertura continua (`door_open_streak_s`)
    y `recibida_en` salen de la fila: también se contrastan."""
    datos = _v1("telemetria_puerta_prolongada", boot_id=61, seq_no=1)
    assert (await _enviar(datos))["status"] == "committed"
    fila = await _fila(ingesta, 61, 1)
    desde, hasta = _periodo()
    assert _segmento(client, token_farmaceutico, desde, hasta)["estado"] == "integra"

    payload = {**fila.payload, "duracion_apertura_segundos": 1, "door_open_streak_s": 2}
    await _alterar_fila(ingesta, fila.id, payload=payload, received_at=fila.received_at - timedelta(hours=3))
    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    corrupta = _por_lectura(cuerpo)[str(fila.id)]
    assert corrupta["estado"] == "corrupto"
    assert corrupta["campos_discrepantes"] == ["door_open_streak_s", "duracion_apertura_segundos", "received_at"]


async def test_hu37_timestamp_estimado_puesto_a_null_es_corrupto(ingesta, client, token_farmaceutico):
    """Una `unsynced` reanclada por la ingesta que pierde su hora reconstruida
    vuelve a mostrarse «sin hora» y fuera de su lugar en la curva."""
    assert (await _enviar(_v1("telemetria_sin_hora", boot_id=62, seq_no=1, uptime_s=100)))["status"] == "committed"
    assert (await _enviar(_v1("telemetria_normal", boot_id=62, seq_no=2, uptime_s=160)))["status"] == "committed"
    sin_hora = await _fila(ingesta, 62, 1)
    assert sin_hora.timestamp_estimado is not None
    desde, hasta = _periodo()
    assert _segmento(client, token_farmaceutico, desde, hasta)["estado"] == "integra"

    await _alterar_fila(ingesta, sin_hora.id, timestamp_estimado=None)
    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert cuerpo["estado"] == "corrupta", cuerpo["registros_del_dispositivo"]
    corrupta = _por_lectura(cuerpo)[str(sin_hora.id)]
    assert corrupta["tipo_discrepancia"] == "lectura_difiere_de_cadena"
    assert corrupta["campos_discrepantes"] == ["timestamp_estimado"]


async def test_hu37_unsynced_sin_lectura_sincronizada_del_arranque_no_es_corrupta(
    ingesta, client, token_farmaceutico
):
    """Sin ancla, `timestamp_estimado` NULL es lo esperado: no es un falso positivo."""
    assert (await _enviar(_v1("telemetria_sin_hora", boot_id=63, seq_no=1, uptime_s=100)))["status"] == "committed"
    desde, hasta = _periodo()

    assert _segmento(client, token_farmaceutico, desde, hasta)["estado"] == "integra"


async def test_hu37_calibracion_mostrada_en_la_inferencia_alterada_es_corrupta(
    ingesta, client, token_farmaceutico
):
    """`probabilidades_calibradas` de /api/ia/inferencia/{id} sale de
    `payload.puntuacion_calibrada` de la fila."""
    assert (await _enviar(_v1("telemetria_normal", boot_id=66, seq_no=1)))["status"] == "committed"
    fila = await _fila(ingesta, 66, 1)
    desde, hasta = _periodo()
    assert _segmento(client, token_farmaceutico, desde, hasta)["estado"] == "integra"

    await _alterar_fila(ingesta, fila.id, payload={**(fila.payload or {}), "puntuacion_calibrada": True})
    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert _por_lectura(cuerpo)[str(fila.id)]["campos_discrepantes"] == ["puntuacion_calibrada"]


# --- Regresión: eslabones antiguos (v2 y v3) sin los campos nuevos -----------------------------


def _payload_antiguo(fila: ThermalReadingModel) -> dict:
    """Las claves de LECTURA_TERMICA antes de este cambio (f606eb5), sin uptime_ms
    como en los eslabones anteriores a la revisión 2."""
    return {
        "device_id": fila.device_id,
        "temperatura_ambiental": fila.temperatura_ambiental,
        "humedad_ambiental": fila.humedad_ambiental,
        "temperatura_interna": fila.temperatura_interna,
        "apertura_refrigerador": fila.apertura_refrigerador,
        "nivel_riesgo": fila.nivel_riesgo,
        "reading_id": fila.reading_id,
        "boot_id": fila.boot_id,
        "seq_no": fila.seq_no,
        "time_quality": fila.time_quality,
        "excursion_confirmada": fila.excursion_confirmada,
        "riesgo_efectivo": fila.riesgo_efectivo,
        "confianza_ia": None,
        "origen_clasificacion": "regla",
        "modelo_version": None,
        "estado_inferencia": "omitida",
        "motivo_no_inferencia": None,
        "ia_experimental": False,
        "origen": "dispositivo",
        "registrado_por": None,
    }


async def _eslabones_antiguos(db_session_factory, monkeypatch, version, base, **alterar_primera):
    monkeypatch.setattr(get_settings(), "trazabilidad_hmac_key", "k" * 40 if version == 3 else None)
    async with db_session_factory() as session:
        await SQLAlchemyDeviceRepository(session).obtener_o_crear(DEV)
        filas = [
            ThermalReadingModel(
                device_id=DEV, timestamp=base, temperatura_interna=4.2, temperatura_ambiental=21.0,
                humedad_ambiental=55.0, apertura_refrigerador=False, estado_conectividad="online",
                reading_id="r-70-1", boot_id=70, seq_no=1, time_quality="unsynced", uptime_ms=5_000,
                excursion_confirmada=False, riesgo_efectivo="normal", origen="dispositivo",
                payload={"duracion_apertura_segundos": 0},
            ),
            ThermalReadingModel(
                device_id=DEV, timestamp=base + timedelta(minutes=5), temperatura_interna=4.3,
                temperatura_ambiental=21.0, humedad_ambiental=55.0, apertura_refrigerador=False,
                estado_conectividad="offline", reading_id="r-70-2", boot_id=70, seq_no=2,
                time_quality="synced", uptime_ms=305_000, excursion_confirmada=False,
                riesgo_efectivo="normal", origen="dispositivo", payload={"duracion_apertura_segundos": 0},
            ),
        ]
        session.add_all(filas)
        await session.flush()
        registrar = RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
        for fila in filas:
            await registrar.execute(
                tipo_evento="LECTURA_TERMICA", payload=_payload_antiguo(fila), device_id=DEV,
                timestamp=fila.timestamp,
            )
        await session.commit()
    if alterar_primera:
        await _alterar_fila(db_session_factory, filas[0].id, **alterar_primera)
    async with db_session_factory() as session:
        versiones = (
            await session.execute(
                select(TraceabilityRecordModel.hash_version).where(TraceabilityRecordModel.chain_id == DEV)
            )
        ).scalars().all()
        assert set(versiones) == {version}
        assert (await SQLAlchemyLecturaRepository(session).obtener_por_device_boot_seq(DEV, 70, 1)).timestamp_estimado is None
    return filas


@pytest.mark.parametrize("version", [2, 3])
async def test_hu37_eslabones_antiguos_sin_los_campos_nuevos_son_no_verificables(
    db_session_factory, client, token_farmaceutico, monkeypatch, version
):
    """Filas con las columnas nuevas en NULL, `timestamp_estimado` NULL en una
    `unsynced` con ancla y eslabones sin las claves nuevas ni uptime_ms: no
    hay falsos positivos (nada «corrupto»), pero tampoco se informan
    «íntegros»: lo que la cadena no cubre queda «no_verificable», campo a
    campo, y el segmento no concluye."""
    base = _ahora() - timedelta(minutes=20)
    filas = await _eslabones_antiguos(db_session_factory, monkeypatch, version, base)

    cuerpo = _segmento(client, token_farmaceutico, base - timedelta(minutes=1), base + timedelta(minutes=6))

    assert cuerpo["total_bloques_verificados"] == 2
    assert cuerpo["estado"] == "no_concluida", cuerpo["registros_del_dispositivo"]
    assert cuerpo["integra"] is False
    assert cuerpo["total_corruptos"] == 0
    assert cuerpo["total_no_verificables"] == 2
    registros = _por_lectura(cuerpo)
    for fila in filas:
        registro = registros[str(fila.id)]
        assert registro["estado"] == "no_verificable"
        assert registro["tipo_discrepancia"] == "campos_no_encadenados"
        assert registro["campos_discrepantes"] == []
        assert {"uptime_ms", "estado_conectividad", "mc38_status", "received_at"} <= set(
            registro["campos_no_verificables"]
        )
    # La hora reanclada de la `unsynced` no se puede juzgar sin uptime_ms encadenado.
    assert "timestamp_estimado" in registros[str(filas[0].id)]["campos_no_verificables"]
    assert "timestamp_estimado" not in registros[str(filas[1].id)]["campos_no_verificables"]


async def test_hu37_eslabon_antiguo_con_campo_encadenado_alterado_sigue_siendo_corrupto(
    db_session_factory, client, token_farmaceutico, monkeypatch
):
    """Lo que el eslabón antiguo sí encadena se sigue contrastando: alterar la
    temperatura es «corrupto», no «no_verificable»."""
    base = _ahora() - timedelta(minutes=20)
    filas = await _eslabones_antiguos(db_session_factory, monkeypatch, 3, base, temperatura_interna=9.9)

    cuerpo = _segmento(client, token_farmaceutico, base - timedelta(minutes=1), base + timedelta(minutes=6))

    assert cuerpo["estado"] == "corrupta"
    registro = _por_lectura(cuerpo)[str(filas[0].id)]
    assert registro["estado"] == "corrupto"
    assert registro["campos_discrepantes"] == ["temperatura_interna"]
    assert "uptime_ms" in registro["campos_no_verificables"]


async def test_hu37_eslabon_nuevo_no_tiene_campos_no_verificables(ingesta, client, token_farmaceutico):
    assert (await _enviar(_v1("telemetria_normal", boot_id=71, seq_no=1, uptime_s=50)))["status"] == "committed"
    cuerpo = _segmento(client, token_farmaceutico, *_periodo())
    assert cuerpo["estado"] == "integra", cuerpo["registros_del_dispositivo"]
    assert all(r["campos_no_verificables"] == [] for r in cuerpo["registros_del_dispositivo"])


# --- Periodo de la hora reconstruida (revisión: la lectura no debe desaparecer) ----------------


async def _drenada_horas_despues(fabrica, boot_id: int) -> tuple[ThermalReadingModel, datetime]:
    """Una `unsynced` del buffer que se reancla 4 h antes de su llegada: su
    eslabón y su `timestamp` quedan en la hora de recepción, lejos de la hora
    con que la ubican dashboard y reportes."""
    cuatro_horas = 4 * 3600
    assert (await _enviar(_v1("telemetria_sin_hora", boot_id=boot_id, seq_no=1, uptime_s=100)))["status"] == "committed"
    assert (
        await _enviar(_v1("telemetria_normal", boot_id=boot_id, seq_no=2, uptime_s=100 + cuatro_horas))
    )["status"] == "committed"
    sin_hora = await _fila(fabrica, boot_id, 1)
    assert sin_hora.timestamp_estimado is not None
    estimada = sin_hora.timestamp_estimado.replace(tzinfo=sin_hora.timestamp_estimado.tzinfo or _ahora().tzinfo)
    assert estimada < _ahora() - timedelta(hours=3)
    return sin_hora, estimada


async def test_hu37_null_detectado_en_el_periodo_de_la_hora_reconstruida(ingesta, client, token_farmaceutico):
    """Sin la fila (su `timestamp_estimado` ya es NULL) ni eslabón en el periodo
    de la hora reconstruida, la verificación lo daba por «integra». La hora
    esperada sale solo de la cadena: base del ancla encadenada + uptime_ms."""
    sin_hora, estimada = await _drenada_horas_despues(ingesta, 64)
    desde, hasta = estimada - timedelta(minutes=10), estimada + timedelta(minutes=10)
    assert _segmento(client, token_farmaceutico, desde, hasta)["estado"] == "integra"

    await _alterar_fila(ingesta, sin_hora.id, timestamp_estimado=None)
    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert cuerpo["estado"] == "corrupta", cuerpo["registros_del_dispositivo"]
    corrupta = _por_lectura(cuerpo)[str(sin_hora.id)]
    assert corrupta["estado"] == "corrupto"
    assert corrupta["tipo_discrepancia"] == "lectura_difiere_de_cadena"
    assert corrupta["campos_discrepantes"] == ["timestamp_estimado"]
    assert corrupta["id"] and corrupta["timestamp"]


async def test_hu37_hora_reconstruida_movida_fuera_de_su_periodo_es_corrupta(
    ingesta, client, token_farmaceutico
):
    """Mismo caso con la hora reconstruida desplazada (no NULL) fuera del periodo."""
    sin_hora, estimada = await _drenada_horas_despues(ingesta, 65)
    desde, hasta = estimada - timedelta(minutes=10), estimada + timedelta(minutes=10)

    await _alterar_fila(ingesta, sin_hora.id, timestamp_estimado=sin_hora.timestamp_estimado - timedelta(hours=2))
    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert cuerpo["estado"] == "corrupta", cuerpo["registros_del_dispositivo"]
    assert _por_lectura(cuerpo)[str(sin_hora.id)]["campos_discrepantes"] == ["timestamp_estimado"]


async def test_hu37_inferencia_real_del_preventivo_activo_no_da_falsos_positivos(db_session_factory, tmp_path):
    """Probabilidades, vector de features, hora de inferencia y calibración
    reales (preventivo activo y aprobado) cuadran con su eslabón."""
    _registrar_modelo(tmp_path, aprobado=True)
    temps = [5.0] * 20 + [5.0 + 0.12 * i for i in range(1, 6)]
    lecturas = await _ingestar_serie(db_session_factory, "ESP32-HU37-IA", _activo(tmp_path), temps)
    con_modelo = [lectura for lectura in lecturas if lectura.probabilidades_ia]
    assert con_modelo and all(lectura.vector_features_ia and lectura.inferido_en for lectura in con_modelo)

    async with db_session_factory() as session:
        resultado = await VerificarIntegridadPorDispositivoYPeriodoUseCase(
            SQLAlchemyTrazabilidadRepository(session), SQLAlchemyLecturaRepository(session)
        ).execute("ESP32-HU37-IA", BASE - timedelta(minutes=1), BASE + timedelta(hours=1))

    assert resultado.estado.value == "integra", [
        (r.lectura_id, r.campos_discrepantes) for r in resultado.registros_del_dispositivo if not r.integro
    ]
    assert resultado.total_bloques_verificados >= len(temps)
