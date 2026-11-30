"""Ingesta del contrato v1.0 del firmware ColdCare1023/IoT.

Las entradas son los mensajes que genera el firmware real
(`tests/fixtures/contrato_v1/`, copiados de ColdCare1023/Backend
`contrato/ejemplos/`). Solo se ajusta `captured_at` a "ahora" para que no caiga
fuera de la ventana de antigüedad máxima (48 h) y, donde hace falta, `seq_no`
para no chocar entre casos.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from src.infrastructure.database.models import AuditLogModel
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.interface import main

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
    def __init__(self) -> None:
        self.eventos: list[tuple[dict, str]] = []

    async def publicar(self, evento, tipo="lectura"):
        self.eventos.append((evento, tipo))


def _ejemplo(nombre: str, **cambios) -> dict:
    datos = json.loads((EJEMPLOS / f"{nombre}.json").read_text(encoding="utf-8"))
    if datos.get("captured_at"):
        datos["captured_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    datos.update(cambios)
    return datos


@pytest_asyncio.fixture
async def entorno(db_session_factory, monkeypatch):
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    async with db_session_factory() as session:
        repo = SQLAlchemyDeviceRepository(session)
        await repo.obtener_o_crear(DEV)
        await repo.obtener_o_crear("ESP32_DEMO_01")
        await session.commit()
    return db_session_factory


async def _enviar(datos: dict, espia: _Espia, topic: str = TOPIC) -> dict:
    await main._procesar_lectura_mqtt(_Mensaje(topic, json.dumps(datos)), _Mudo(), espia)
    return espia.acks[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "nombre",
    [
        "telemetria_normal",
        "telemetria_con_respaldo",
        "telemetria_ds18b20_crc_error",
        "telemetria_ds18b20_desconectado",
        "telemetria_sht31_desconectado",
        "telemetria_puerta_prolongada",
        "telemetria_retrofechada",
        "telemetria_sin_hora",
        "telemetria_sin_mc38",
    ],
)
async def test_mensajes_reales_del_firmware_se_persisten_y_acusan(entorno, nombre):
    espia = _Espia()
    datos = _ejemplo(nombre)

    ack = await _enviar(datos, espia)

    # Acuse en el formato que parsea el firmware (core/Ack.cpp).
    assert ack["status"] == "committed"
    assert (ack["device_id"], ack["boot_id"], ack["seq_no"]) == (DEV, datos["boot_id"], datos["seq_no"])
    async with entorno() as session:
        lectura = await SQLAlchemyLecturaRepository(session).obtener_por_device_boot_seq(
            DEV, datos["boot_id"], datos["seq_no"]
        )
    assert lectura is not None
    assert lectura.temperatura_interna == datos["temp_ds18b20"]
    assert lectura.humedad_ambiental == datos["humedad_sht31"]
    assert lectura.apertura_refrigerador == datos["door_open"]
    assert lectura.uptime_ms == datos["uptime_s"] * 1000
    assert lectura.payload["contrato"] == "1.0"


@pytest.mark.asyncio
async def test_falla_ds18b20_no_alimenta_la_ia(entorno):
    """Regla 1 del contrato: con SENSOR_FAULT no se calcula excursión ni inferencia."""
    espia = _Espia()
    datos = _ejemplo("telemetria_ds18b20_desconectado")
    await _enviar(datos, espia)

    async with entorno() as session:
        lectura = await SQLAlchemyLecturaRepository(session).obtener_por_device_boot_seq(
            DEV, datos["boot_id"], datos["seq_no"]
        )
    assert lectura.temperatura_interna is None
    assert lectura.origen_clasificacion == "fallo_sensor"
    assert lectura.payload["ds18b20_fault"] == datos["ds18b20_fault"]


@pytest.mark.asyncio
async def test_sin_mc38_la_puerta_queda_null(entorno):
    espia = _Espia()
    datos = _ejemplo("telemetria_sin_mc38")
    await _enviar(datos, espia)
    async with entorno() as session:
        lectura = await SQLAlchemyLecturaRepository(session).obtener_por_device_boot_seq(
            DEV, datos["boot_id"], datos["seq_no"]
        )
    assert lectura.apertura_refrigerador is None


@pytest.mark.asyncio
async def test_reenvio_es_duplicate_y_contenido_distinto_va_a_cuarentena(entorno):
    espia = _Espia()
    datos = _ejemplo("telemetria_normal")
    assert (await _enviar(datos, espia))["status"] == "committed"
    assert (await _enviar(datos, espia))["status"] == "duplicate"

    # BE-001: un conflicto no autoriza a borrar la copia del nodo: cuarentena.
    alterada = dict(datos, temp_ds18b20=datos["temp_ds18b20"] + 3)
    assert (await _enviar(alterada, espia))["status"] == "rejected"
    async with entorno() as session:
        conflictos = (
            await session.execute(select(AuditLogModel).where(AuditLogModel.accion == "LECTURA_CONFLICTO"))
        ).scalars().all()
    assert len(conflictos) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cambios",
    [
        {"temp_ds18b20": None},                      # null con status OK
        {"temp_ds18b20": -127.0, "ds18b20_status": "OK"},  # código de error como número
        {"sensor_fault": True},                      # no refleja los sensores
        {"captured_at": None},                       # null sin unsynced
        {"temp_ds18b20": "4.25"},                  # número enviado como texto
        {"door_open": "false"},                    # booleano enviado como texto
        {"uptime_s": True},                        # un booleano no representa segundos
        {"campo_extra": 1},                          # extra="forbid"
        {"firmware_version": "1.0.0"},               # sin la v
        {"schema_version": "2.0"},                   # HU-07: versión de contrato no soportada
        {"schema_version": "9.9"},
    ],
)
async def test_mutaciones_invalidas_se_rechazan_con_identidad(entorno, cambios):
    """HU-15: rechazo con acuse `rejected` → el nodo lo pasa a cuarentena y sigue."""
    espia = _Espia()
    datos = _ejemplo("telemetria_normal", seq_no=7, **cambios)
    ack = await _enviar(datos, espia)
    assert ack["status"] == "rejected"
    assert (ack["boot_id"], ack["seq_no"]) == (42, 7)
    async with entorno() as session:
        assert await SQLAlchemyLecturaRepository(session).obtener_por_device_boot_seq(DEV, 42, 7) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cambios", [
    {"device_id": None}, {"device_id": "ESP32_DEMO_01"}, {"seq_no": "7"},
    {"seq_no": True}, {"seq_no": 7.25}, {"seq_no": 0}, {"boot_id": 2**32},
])
async def test_falla_de_esquema_sin_identidad_fiable_solo_se_audita(entorno, cambios):
    datos = _ejemplo("telemetria_normal", temp_ds18b20="inválida", **cambios)
    espia = _Espia()
    await main._procesar_lectura_mqtt(_Mensaje(TOPIC, json.dumps(datos)), _Mudo(), espia)
    assert espia.acks == []
    async with entorno() as session:
        q = select(AuditLogModel).where(AuditLogModel.accion == "LECTURA_RECHAZADA_ESQUEMA")
        assert (await session.execute(q)).scalar_one().detalle["errores"]


@pytest.mark.asyncio
async def test_payload_v1_mayor_a_768_bytes_se_rechaza(entorno):
    espia = _Espia()
    datos = _ejemplo("telemetria_normal", seq_no=8)
    cuerpo = json.dumps(datos) + " " * 800  # JSON válido, tamaño excedido
    await main._procesar_lectura_mqtt(_Mensaje(TOPIC, cuerpo), _Mudo(), espia)
    assert espia.acks[-1]["status"] == "rejected"


@pytest.mark.asyncio
async def test_lectura_unsynced_se_reancla_con_una_sincronizada_del_mismo_arranque(entorno):
    espia = _Espia()
    sin_hora = _ejemplo("telemetria_sin_hora", boot_id=50, seq_no=1, uptime_s=100)
    await _enviar(sin_hora, espia)
    real = datetime.now(timezone.utc).replace(microsecond=0)
    con_hora = _ejemplo("telemetria_normal", boot_id=50, seq_no=2, uptime_s=160,
                        captured_at=real.strftime("%Y-%m-%dT%H:%M:%SZ"))
    await _enviar(con_hora, espia)

    async with entorno() as session:
        lectura = await SQLAlchemyLecturaRepository(session).obtener_por_device_boot_seq(DEV, 50, 1)
    assert lectura.time_quality == "unsynced"
    assert lectura.timestamp_estimado.replace(tzinfo=timezone.utc) == real - timedelta(seconds=60)


@pytest.mark.asyncio
async def test_eventos_v1_se_auditan(entorno):
    mudo = _Mudo()
    for nombre in ("evento_buffer_saturado", "evento_lwt_offline"):
        datos = json.loads((EJEMPLOS / f"{nombre}.json").read_text(encoding="utf-8"))
        await main._procesar_evento_mqtt(_Mensaje(f"farmacias/{DEV}/eventos", json.dumps(datos)), mudo)

    async with entorno() as session:
        acciones = {
            a.accion for a in (await session.execute(select(AuditLogModel))).scalars().all()
        }
    assert {"BUFFER_SATURADO", "DISPOSITIVO_OFFLINE"} <= acciones
    # HU-13: además del evento crudo, el cambio de estado normalizado (D3).
    assert [t for _, t in mudo.eventos] == ["buffer_saturado", "lwt_offline", "conectividad"]


@pytest.mark.asyncio
async def test_evento_puerta_v1_se_audita_con_occurred_at(entorno):
    """HU-04 esc. 1 / HU-35: cada cambio estable del MC-38 llega como evento
    `puerta` con su propio `occurred_at` (firmware `main.cpp`, `door_open`).
    El backend lo audita con ESA hora (no con la de recepción), lo encadena en
    la cadena del dispositivo y lo publica por SSE con el mismo instante."""
    from src.infrastructure.database.models import TraceabilityRecordModel

    ocurrido = (datetime.now(timezone.utc) - timedelta(minutes=3)).replace(microsecond=0)
    mudo = _Mudo()
    datos = {"schema_version": "1.0", "device_id": DEV, "event_type": "puerta", "boot_id": 42,
             "occurred_at": ocurrido.strftime("%Y-%m-%dT%H:%M:%SZ"), "time_quality": "sntp_synced",
             "uptime_s": 300, "detail": {"door_open": True}}
    await main._procesar_evento_mqtt(_Mensaje(f"farmacias/{DEV}/eventos", json.dumps(datos)), mudo)

    async with entorno() as session:
        auditados = (
            await session.execute(select(AuditLogModel).where(AuditLogModel.accion == "PUERTA"))
        ).scalars().all()
        eslabones = (
            await session.execute(
                select(TraceabilityRecordModel).where(TraceabilityRecordModel.tipo_evento == "AUDIT_LOG")
            )
        ).scalars().all()
    assert len(auditados) == 1
    detalle = auditados[0].detalle
    assert detalle["tipo_evento"] == "puerta"
    assert detalle["boot_id"] == 42
    assert detalle["detalle"] == {"door_open": True}
    assert datetime.fromisoformat(detalle["occurred_at"]) == ocurrido
    assert auditados[0].recurso == f"dispositivos/{DEV}"
    # Encadenado en la cadena del dispositivo, con la hora del nodo bajo el hash.
    puerta = [e for e in eslabones if e.payload["accion"] == "PUERTA"]
    assert [e.chain_id for e in puerta] == [DEV]
    assert datetime.fromisoformat(puerta[0].payload["detalle"]["occurred_at"]) == ocurrido
    # SSE: el dashboard recibe el cambio con el instante en que ocurrió.
    evento, tipo = mudo.eventos[0]
    assert tipo == "puerta"
    assert datetime.fromisoformat(evento["timestamp"]) == ocurrido
    assert evento["detalle"] == {"door_open": True}


@pytest.mark.asyncio
async def test_desconexion_ordenada_se_audita_y_no_marca_offline(entorno):
    """HU-13 esc. 2: antes de un DISCONNECT voluntario (rotación, relevo,
    reversión OTA) el firmware v1.2.1 publica `desconexion_ordenada` con su
    motivo. Antes el contrato lo rechazaba y solo quedaba un aviso en el log.
    Se audita en la cadena del equipo, va por SSE y no se toma como caída."""
    from src.infrastructure.database.models import DeviceModel, TraceabilityRecordModel

    async with entorno() as session:
        (await session.get(DeviceModel, DEV)).estado_conectividad = "online"
        await session.commit()
    mudo = _Mudo()
    datos = {"schema_version": "1.0", "device_id": DEV, "event_type": "desconexion_ordenada", "boot_id": 7,
             "occurred_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "time_quality": "sntp_synced", "uptime_s": 900, "detail": {"motivo": "rotacion_credencial"}}
    await main._procesar_evento_mqtt(_Mensaje(f"farmacias/{DEV}/eventos", json.dumps(datos)), mudo)

    async with entorno() as session:
        auditados = (
            await session.execute(select(AuditLogModel).where(AuditLogModel.accion == "DESCONEXION_ORDENADA"))
        ).scalars().all()
        eslabones = (
            await session.execute(
                select(TraceabilityRecordModel).where(TraceabilityRecordModel.tipo_evento == "AUDIT_LOG")
            )
        ).scalars().all()
        dispositivo = await session.get(DeviceModel, DEV)
    assert len(auditados) == 1
    assert auditados[0].detalle["detalle"] == {"motivo": "rotacion_credencial"}
    assert auditados[0].resultado == "exitoso"
    assert [e.chain_id for e in eslabones if e.payload["accion"] == "DESCONEXION_ORDENADA"] == [DEV]
    assert [t for _, t in mudo.eventos] == ["desconexion_ordenada"]  # sin cambio de conectividad
    assert dispositivo.estado_conectividad == "online"


@pytest.mark.asyncio
async def test_evento_estado_nodo_va_por_sse_sin_auditar(entorno):
    mudo = _Mudo()
    datos = {"schema_version": "1.0", "device_id": DEV, "event_type": "estado_nodo", "boot_id": 42,
             "time_quality": "sntp_synced", "uptime_s": 300, "detail": {"pendientes": 0}}
    await main._procesar_evento_mqtt(_Mensaje(f"farmacias/{DEV}/eventos", json.dumps(datos)), mudo)
    async with entorno() as session:
        assert (await session.execute(select(AuditLogModel))).scalars().all() == []
    assert mudo.eventos[0][1] == "estado_nodo"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "detalle", "accion"),
    [
        ("config_modificada", {"clave": "mqtt_host", "accion": "set"}, "CONFIG_MODIFICADA"),
        ("reinicio_manual", None, "REINICIO_MANUAL"),
        ("consola_desbloqueada", None, "CONSOLA_DESBLOQUEADA"),
        ("consola_desbloqueo_fallido", {"intentos": 5}, "CONSOLA_DESBLOQUEO_FALLIDO"),
    ],
)
async def test_eventos_de_la_consola_del_nodo_se_auditan(entorno, event_type, detalle, accion):
    """IOT-002: los cambios hechos por la consola serie del nodo quedan en la
    bitácora (qué clave, nunca el valor) y llegan al dashboard por SSE."""
    mudo = _Mudo()
    datos = {"schema_version": "1.0", "device_id": DEV, "event_type": event_type, "boot_id": 42,
             "time_quality": "sntp_synced", "uptime_s": 300, "detail": detalle}
    await main._procesar_evento_mqtt(_Mensaje(f"farmacias/{DEV}/eventos", json.dumps(datos)), mudo)

    async with entorno() as session:
        acciones = {a.accion for a in (await session.execute(select(AuditLogModel))).scalars().all()}
    assert accion in acciones
    assert mudo.eventos[0][1] == event_type


@pytest.mark.asyncio
async def test_el_acuse_lleva_la_huella_de_los_bytes_recibidos(entorno):
    """IOT-008: el nodo solo libera el registro si `content_sha256` coincide
    con la huella del JSON exacto que publicó."""
    espia = _Espia()
    cuerpo = json.dumps(_ejemplo("telemetria_normal", seq_no=31))
    await main._procesar_lectura_mqtt(_Mensaje(TOPIC, cuerpo), _Mudo(), espia)
    await main._procesar_lectura_mqtt(_Mensaje(TOPIC, cuerpo), _Mudo(), espia)

    esperado = hashlib.sha256(cuerpo.encode("utf-8")).hexdigest()
    assert [a["status"] for a in espia.acks] == ["committed", "duplicate"]
    assert all(a["content_sha256"] == esperado for a in espia.acks)


async def _acciones_auditadas(entorno) -> list[str]:
    async with entorno() as session:
        return [a.accion for a in (await session.execute(select(AuditLogModel))).scalars().all()]


@pytest.mark.asyncio
async def test_reloj_del_nodo_adelantado_se_audita(entorno):
    """IOT-007: una lectura no puede capturarse después de recibirse."""
    espia = _Espia()
    adelantada = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ack = await _enviar(_ejemplo("telemetria_normal", boot_id=60, seq_no=1, captured_at=adelantada), espia)

    assert ack["status"] == "committed"  # la temperatura se conserva; su hora queda señalada
    assert "RELOJ_NODO_ADELANTADO" in await _acciones_auditadas(entorno)


@pytest.mark.asyncio
async def test_salto_de_reloj_dentro_del_arranque_se_audita(entorno):
    """IOT-007: dentro de un arranque, la base época-uptime solo varía por deriva."""
    espia = _Espia()
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    await _enviar(_ejemplo("telemetria_normal", boot_id=61, seq_no=1, uptime_s=100, captured_at=iso(base)), espia)
    # 60 s de uptime después, pero la hora avanzó una hora más: salto.
    await _enviar(_ejemplo("telemetria_normal", boot_id=61, seq_no=2, uptime_s=160,
                           captured_at=iso(base + timedelta(seconds=60, hours=1))), espia)

    assert "SALTO_RELOJ_NODO" in await _acciones_auditadas(entorno)


@pytest.mark.asyncio
async def test_reloj_coherente_no_genera_anomalias(entorno):
    espia = _Espia()
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    await _enviar(_ejemplo("telemetria_normal", boot_id=62, seq_no=1, uptime_s=100, captured_at=iso(base)), espia)
    await _enviar(_ejemplo("telemetria_normal", boot_id=62, seq_no=2, uptime_s=160,
                           captured_at=iso(base + timedelta(seconds=60))), espia)

    acciones = await _acciones_auditadas(entorno)
    assert "SALTO_RELOJ_NODO" not in acciones
    assert "RELOJ_NODO_ADELANTADO" not in acciones


# D8 (banco de integración local, escenario e): orden de llegada, `seq_no`,
# `captured_at` y `uptime_s` (= seq_no * 10 en nodo_sim) de las lecturas que el
# backend persistió en `datos/e_casos_borde_resumen.json`. La seq 15 es la
# «tardía» (captured_at 2 h antes) y la seq 18 llega después de la 20.
_BANCO_E = [
    (1, "2026-11-30T03:03:33.634Z"),
    (2, "2026-11-30T03:03:36.655Z"),
    (3, "2026-11-30T03:03:39.668Z"),
    (4, "2026-11-30T03:03:42.680Z"),
    (5, "2026-11-30T03:03:45.707Z"),
    (14, "2026-11-30T03:04:19.066Z"),
    (15, "2026-11-30T01:04:22.088Z"),
    (20, "2026-11-30T03:04:28.192Z"),
    (18, "2026-11-30T03:04:11.242Z"),
    (22, "2026-11-30T03:04:37.341Z"),
]


async def _saltos_auditados(entorno) -> dict[int, dict]:
    async with entorno() as session:
        filas = (await session.execute(select(AuditLogModel))).scalars().all()
    return {
        a.detalle["seq_no"]: a.detalle
        for a in filas
        if a.accion == "SALTO_RELOJ_NODO"
    }


@pytest.mark.asyncio
async def test_lectura_tardia_no_contamina_la_referencia_del_arranque(entorno):
    """D8 (IOT-007, HU-15/HU-22): tras la lectura tardía (seq 15), las lecturas
    correctas del mismo arranque (20, 18 fuera de orden, 22) no son saltos de
    reloj. Se reproduce el escenario e del banco desplazado a «ahora»."""
    espia = _Espia()
    ultima = datetime.fromisoformat(_BANCO_E[-1][1].replace("Z", "+00:00"))
    desfase = datetime.now(timezone.utc) - timedelta(seconds=30) - ultima
    for seq, capturada in _BANCO_E:
        hora = datetime.fromisoformat(capturada.replace("Z", "+00:00")) + desfase
        ack = await _enviar(
            _ejemplo("telemetria_normal", device_id="ESP32_DEMO_01", boot_id=1796007813, seq_no=seq,
                     uptime_s=seq * 10, captured_at=hora.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"),
            espia, topic="farmacias/ESP32_DEMO_01/lecturas",
        )
        assert ack["status"] == "committed"

    saltos = await _saltos_auditados(entorno)
    # Solo la lectura cuya hora no cuadra con la base del arranque queda señalada.
    assert set(saltos) == {15}
    assert saltos[15]["seq_no_previa"] == 14


async def _enviar_bases(espia, boot_id: int, desfases_h, inicio: datetime) -> None:
    """Una lectura por `seq_no` (1, 2, ...) cada 60 s de uptime; `desfases_h`
    mueve la hora de captura de cada una esas horas respecto de la base."""
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    for seq, horas in enumerate(desfases_h, start=1):
        await _enviar(_ejemplo("telemetria_normal", boot_id=boot_id, seq_no=seq, uptime_s=seq * 60,
                               captured_at=iso(inicio + timedelta(seconds=seq * 60, hours=horas))), espia)


@pytest.mark.asyncio
async def test_drenaje_del_buffer_con_una_lectura_tardia_no_contamina_la_referencia(entorno):
    """D8: el nodo reenvía desde LittleFS lecturas viejas (captured_at y uptime
    de su captura) cuando ya hay otras más nuevas persistidas: la base
    época↔uptime es la misma y no hay salto. En medio del drenaje llega una
    lectura con la hora fuera de la base (41): solo esa se señala; la 42, cuya
    anterior inmediata es la 41, se contrasta con la referencia no señalada."""
    espia = _Espia()
    inicio = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=4)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    # En vivo llegan 100 y 101; después drena 40..43 (capturadas 1 h antes).
    for seq in (100, 101, 40, 41, 42, 43, 102):
        desfase = timedelta(hours=-2) if seq == 41 else timedelta(0)
        await _enviar(_ejemplo("telemetria_normal", boot_id=63, seq_no=seq, uptime_s=600 + seq * 60,
                               captured_at=iso(inicio + timedelta(seconds=600 + seq * 60) + desfase)), espia)

    assert set(await _saltos_auditados(entorno)) == {41}


@pytest.mark.asyncio
async def test_manipulacion_intermitente_alterna_se_audita_en_cada_lectura(entorno):
    """IOT-007 (HU-22, SNTP manipulado): con bases alternas A, B, A, B... cada
    lectura con la hora movida (las pares) queda señalada. Una lectura ya
    señalada no sirve de referencia: si no, la B siguiente «cuadraba» con ella."""
    inicio = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=6)
    await _enviar_bases(_Espia(), 65, [0, 1] * 6, inicio)

    assert set(await _saltos_auditados(entorno)) == {2, 4, 6, 8, 10, 12}


@pytest.mark.asyncio
async def test_una_lectura_manipulada_de_cada_tres_se_audita_siempre(entorno):
    inicio = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=6)
    await _enviar_bases(_Espia(), 66, [0, 0, 1] * 5, inicio)

    assert set(await _saltos_auditados(entorno)) == {3, 6, 9, 12, 15}


@pytest.mark.asyncio
async def test_la_lectura_señalada_queda_marcada_con_la_hora_en_duda(entorno):
    """IOT-007: la marca vive en la propia lectura (columna `reloj_en_duda`,
    fijada al insertarla), no solo en la auditoría."""
    inicio = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=6)
    await _enviar_bases(_Espia(), 67, [0, 1, 0], inicio)

    async with entorno() as session:
        repo = SQLAlchemyLecturaRepository(session)
        marcas = [(await repo.obtener_por_device_boot_seq(DEV, 67, seq)).reloj_en_duda for seq in (1, 2, 3)]
    assert marcas == [False, True, False]


@pytest.mark.asyncio
async def test_salto_persistente_señala_cada_lectura_con_la_hora_movida(entorno):
    """IOT-007: si la hora se mueve a mitad de arranque y se queda movida, todas
    las lecturas desde la transición tienen la hora en duda y se señalan (la
    referencia son las lecturas no señaladas del arranque)."""
    inicio = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=5)
    await _enviar_bases(_Espia(), 64, [0] * 4 + [1] * 4, inicio)

    assert set(await _saltos_auditados(entorno)) == {5, 6, 7, 8}
