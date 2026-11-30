"""HU-22 esc. 1: estados de calidad por sensor.

HU-22 esc. 1 pide persistir los «estados de calidad» de cada sensor. Antes se
validaban (contrato v1: ds18b20_status, sht31_status, mc38_status; contrato
interno: estado_*) y se descartaban: solo quedaban *_fault y sensor_fault en
`payload`. Ahora se guardan en columnas propias (migración 0047) con los
valores del contrato interno, y la API de lecturas los expone como campos
aditivos (NULL en las lecturas anteriores).
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from src.infrastructure.database.models import AuditLogModel, ThermalReadingModel
from src.interface import main
from tests.conftest import auth_header

EJEMPLOS = Path(__file__).resolve().parent.parent / "fixtures" / "contrato_v1"
DEV = "ESP32_FARMACIA_01"
TOPIC = f"farmacias/{DEV}/lecturas"


class _Mensaje:
    def __init__(self, topic: str, payload: str) -> None:
        self.topic = topic
        self.payload = payload.encode("utf-8")


class _Espia:
    def __init__(self) -> None:
        self.acks: list[dict] = []

    async def publish(self, topic, payload=None, qos=0, **_kw):
        self.acks.append(json.loads(payload))


class _Mudo:
    async def publicar(self, evento, tipo="lectura"):
        return None


def _ahora() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _v1(nombre: str, **cambios) -> dict:
    datos = json.loads((EJEMPLOS / f"{nombre}.json").read_text(encoding="utf-8"))
    if datos.get("captured_at"):
        datos["captured_at"] = _ahora().strftime("%Y-%m-%dT%H:%M:%SZ")
    datos.update(cambios)
    return datos


async def _enviar(datos: dict) -> dict:
    espia = _Espia()
    await main._procesar_lectura_mqtt(_Mensaje(TOPIC, json.dumps(datos)), _Mudo(), espia)
    return espia.acks[-1]


@pytest.fixture
def ingesta(db_session_factory, monkeypatch):
    """La ingesta MQTT real (`_procesar_lectura_mqtt`) sobre la misma base que la API."""
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    return db_session_factory


async def _fila(fabrica, boot_id: int, seq_no: int) -> ThermalReadingModel:
    async with fabrica() as session:
        return (
            await session.execute(
                select(ThermalReadingModel).where(
                    ThermalReadingModel.device_id == DEV,
                    ThermalReadingModel.boot_id == boot_id,
                    ThermalReadingModel.seq_no == seq_no,
                )
            )
        ).scalar_one()


# --- HU-22 esc. 1: los estados de calidad por sensor se persisten -----------------------------


@pytest.mark.parametrize(
    ("nombre", "esperado"),
    [
        ("telemetria_normal", ("ok", "ok", "ok", "ok")),
        ("telemetria_sht31_desconectado", ("ok", "sensor_error", "sensor_error", "ok")),
        ("telemetria_ds18b20_desconectado", ("sensor_error", "ok", "ok", "ok")),
        ("telemetria_sin_mc38", ("ok", "ok", "ok", "not_installed")),
    ],
)
async def test_hu22_la_telemetria_v1_persiste_los_estados_de_sensor(ingesta, nombre, esperado):
    datos = _v1(nombre)
    assert (await _enviar(datos))["status"] == "committed"

    fila = await _fila(ingesta, datos["boot_id"], datos["seq_no"])

    assert (
        fila.estado_temperatura_interna,
        fila.estado_temperatura_ambiental,
        fila.estado_humedad_ambiental,
        fila.mc38_status,
    ) == esperado


async def test_hu22_el_contrato_interno_persiste_los_estados_declarados_y_null_si_no_los_trae(ingesta):
    base = {
        "device_id": DEV, "boot_id": 9, "temperatura_ambiental": 21.0, "humedad_ambiental": None,
        "temperatura_interna": 4.5, "apertura_refrigerador": None, "time_quality": "synced",
    }
    con_estados = {
        **base, "seq_no": 1, "timestamp": _ahora().isoformat(), "estado_temperatura_interna": "ok",
        "estado_temperatura_ambiental": "ok", "estado_humedad_ambiental": "sensor_error",
        "mc38_status": "not_installed",
    }
    sin_estados = {**base, "seq_no": 2, "timestamp": (_ahora() + timedelta(seconds=1)).isoformat()}
    assert (await _enviar(con_estados))["status"] == "committed"
    assert (await _enviar(sin_estados))["status"] == "committed"

    con = await _fila(ingesta, 9, 1)
    sin = await _fila(ingesta, 9, 2)

    assert (con.estado_temperatura_interna, con.estado_temperatura_ambiental) == ("ok", "ok")
    assert (con.estado_humedad_ambiental, con.mc38_status) == ("sensor_error", "not_installed")
    # Firmware que no declara estados: no se inventan.
    assert (sin.estado_temperatura_interna, sin.estado_humedad_ambiental, sin.mc38_status) == (None, None, None)


async def test_hu22_la_api_de_lecturas_expone_los_estados_y_null_en_lecturas_antiguas(
    ingesta, client, token_farmaceutico
):
    datos = _v1("telemetria_sht31_desconectado", boot_id=3, seq_no=1)
    assert (await _enviar(datos))["status"] == "committed"
    async with ingesta() as session:
        # Fila anterior a la migración 0047: columnas nuevas en NULL.
        session.add(
            ThermalReadingModel(
                device_id=DEV, timestamp=_ahora() - timedelta(minutes=30), temperatura_interna=5.0,
                estado_conectividad="online", origen="dispositivo",
            )
        )
        await session.commit()

    respuesta = client.get("/api/lecturas", params={"device_id": DEV}, headers=auth_header(token_farmaceutico))

    assert respuesta.status_code == 200, respuesta.text
    nueva, antigua = respuesta.json()
    assert nueva["estado_temperatura_interna"] == "ok"
    assert nueva["estado_temperatura_ambiental"] == "sensor_error"
    assert nueva["estado_humedad_ambiental"] == "sensor_error"
    assert nueva["mc38_status"] == "ok"
    for campo in ("estado_temperatura_interna", "estado_temperatura_ambiental", "estado_humedad_ambiental",
                  "mc38_status"):
        assert antigua[campo] is None


# --- HU-22 esc. 4: un reenvío con otro estado de sensor es un conflicto -----------------------


async def _conflictos(fabrica) -> int:
    async with fabrica() as session:
        return len(
            (
                await session.execute(select(AuditLogModel).where(AuditLogModel.accion == "LECTURA_CONFLICTO"))
            ).scalars().all()
        )


@pytest.mark.parametrize(
    ("campo", "original", "reenviado"),
    [
        ("estado_temperatura_interna", "sensor_error", "fuera_de_rango"),
        ("estado_temperatura_ambiental", "sensor_error", "fuera_de_rango"),
        ("estado_humedad_ambiental", "sensor_error", "fuera_de_rango"),
        ("mc38_status", "ok", "not_installed"),
    ],
)
async def test_hu22_reenvio_con_otro_estado_de_sensor_es_conflicto(ingesta, campo, original, reenviado):
    """Mismo boot_id+seq_no, mismos valores (null en ambos) y otro estado: el
    dato guardado difiere del recibido, así que no es un duplicado inocuo."""
    lectura = {
        "device_id": DEV, "boot_id": 11, "seq_no": 1, "timestamp": _ahora().isoformat(),
        "temperatura_ambiental": None, "humedad_ambiental": None, "temperatura_interna": None,
        "apertura_refrigerador": None, "time_quality": "synced", campo: original,
    }
    assert (await _enviar(lectura))["status"] == "committed"
    assert (await _enviar(lectura))["status"] == "duplicate"
    assert await _conflictos(ingesta) == 0

    acuse = await _enviar({**lectura, campo: reenviado})

    assert acuse["status"] != "duplicate"
    assert await _conflictos(ingesta) == 1
    assert getattr(await _fila(ingesta, 11, 1), campo) == original


async def test_hu22_firmware_que_no_declara_estados_no_choca_con_el_que_si(ingesta):
    """Sin estado en uno de los lados (firmware anterior) no hay conflicto."""
    lectura = {
        "device_id": DEV, "boot_id": 12, "seq_no": 1, "timestamp": _ahora().isoformat(),
        "temperatura_ambiental": 21.0, "humedad_ambiental": 50.0, "temperatura_interna": 4.5,
        "apertura_refrigerador": False, "time_quality": "synced",
    }
    assert (await _enviar(lectura))["status"] == "committed"

    acuse = await _enviar({**lectura, "estado_temperatura_interna": "ok", "mc38_status": "ok"})

    assert acuse["status"] == "duplicate"
    assert await _conflictos(ingesta) == 0
