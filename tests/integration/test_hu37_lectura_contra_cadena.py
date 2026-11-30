"""HU-37 esc. 2: la lectura que muestra el sistema se contrasta con su eslabón.

El dashboard, el historial y los reportes leen `thermal_readings`, no el
payload encadenado. Recalcular solo el hash del eslabón deja fuera una
alteración de la fila (p. ej. un superusuario que desactiva el trigger de
solo anexado de la migración 0018): el segmento seguía íntegro. Aquí se
altera `thermal_readings` directamente y la verificación por dispositivo y
periodo debe señalar la lectura "corrupta" con su ID y timestamp, y seguir
evaluando el resto. Una fila sin eslabón también es corrupta: toda lectura
válida se encadena en la misma transacción en que se persiste."""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from src.application.use_cases.clasificar_riesgo_termico import ClasificarRiesgoTermicoUseCase
from src.application.use_cases.registrar_lectura_termica import RegistrarLecturaTermicaUseCase
from src.application.use_cases.verificar_integridad_registro import (
    EstadoSegmento,
    TipoDiscrepancia,
    VerificarIntegridadPorDispositivoYPeriodoUseCase,
)
from src.domain.entities.lectura_termica import LecturaTermica
from src.infrastructure.ai.random_forest_service import get_random_forest_service
from src.infrastructure.database.models import ThermalReadingModel, TraceabilityRecordModel
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from tests.conftest import auth_header

DEVICE = "ESP32-HU37-FILA"
BASE = datetime.now(tz=timezone.utc).replace(microsecond=0) - timedelta(hours=2)


def _ingestar_manual(client, token, minuto: int) -> None:
    respuesta = client.post(
        "/api/lecturas",
        json={
            "device_id": DEVICE,
            "timestamp": (BASE + timedelta(minutes=minuto)).isoformat(),
            "temperatura_interna": 5.0,
            "temperatura_ambiental": 21.0,
            "humedad_ambiental": 55.0,
            "apertura_refrigerador": False,
            "estado_conectividad": "online",
        },
        headers=auth_header(token),
    )
    assert respuesta.status_code == 201, respuesta.text


async def _ingestar_telemetria(fabrica, seq_no: int, minuto: int, **campos) -> None:
    """Telemetría del nodo (boot_id + seq_no), por el mismo caso de uso que MQTT."""
    valores = {
        "temperatura_ambiental": 21.4,
        "humedad_ambiental": 55.3,
        "temperatura_interna": 4.37,
        "apertura_refrigerador": False,
        "time_quality": "synced",
        **campos,
    }
    async with fabrica() as session:
        await SQLAlchemyDeviceRepository(session).obtener_o_crear(DEVICE)
        await RegistrarLecturaTermicaUseCase(
            SQLAlchemyLecturaRepository(session), SQLAlchemyAlertaRepository(session),
            SQLAlchemyTrazabilidadRepository(session), ClasificarRiesgoTermicoUseCase(get_random_forest_service()),
            device_repository=SQLAlchemyDeviceRepository(session),
        ).execute(
            LecturaTermica(
                device_id=DEVICE, timestamp=BASE + timedelta(minutes=minuto), estado_conectividad="online",
                boot_id=7, seq_no=seq_no, reading_id=f"r-7-{seq_no}", **valores,
            )
        )
        await session.commit()


async def _filas(fabrica) -> list[ThermalReadingModel]:
    async with fabrica() as session:
        return list(
            (
                await session.execute(
                    select(ThermalReadingModel)
                    .where(ThermalReadingModel.device_id == DEVICE)
                    .order_by(ThermalReadingModel.timestamp)
                )
            ).scalars().all()
        )


async def _eslabones(fabrica) -> list[TraceabilityRecordModel]:
    async with fabrica() as session:
        return list(
            (
                await session.execute(
                    select(TraceabilityRecordModel)
                    .where(
                        TraceabilityRecordModel.chain_id == DEVICE,
                        TraceabilityRecordModel.tipo_evento == "LECTURA_TERMICA",
                    )
                    .order_by(TraceabilityRecordModel.chain_seq)
                )
            ).scalars().all()
        )


async def _alterar_fila(fabrica, lectura_id, **campos) -> None:
    """Equivale a un UPDATE directo con el trigger de la 0018 desactivado."""
    async with fabrica() as session:
        fila = await session.get(ThermalReadingModel, lectura_id)
        for campo, valor in campos.items():
            setattr(fila, campo, valor)
        await session.commit()


def _instante(texto: str) -> datetime:
    """SQLite devuelve la hora sin zona; se guarda en UTC."""
    valor = datetime.fromisoformat(texto)
    return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)


def _segmento(client, token, desde: datetime, hasta: datetime) -> dict:
    respuesta = client.get(
        "/api/trazabilidad/verificar-dispositivo",
        params={"device_id": DEVICE, "desde": desde.isoformat(), "hasta": hasta.isoformat()},
        headers=auth_header(token),
    )
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()


async def test_temperatura_alterada_en_thermal_readings_es_corrupta_con_id_y_timestamp(
    client, token_farmaceutico, db_session_factory
):
    """HU-37 esc. 2: la fila cambia, el eslabón no; antes el segmento salía íntegro."""
    for minuto in (0, 10, 20):
        _ingestar_manual(client, token_farmaceutico, minuto)
    filas, eslabones = await _filas(db_session_factory), await _eslabones(db_session_factory)
    await _alterar_fila(db_session_factory, filas[1].id, temperatura_interna=4.0)

    cuerpo = _segmento(client, token_farmaceutico, BASE - timedelta(minutes=1), BASE + timedelta(minutes=21))

    assert cuerpo["estado"] == "corrupta"
    assert cuerpo["integra"] is False
    assert cuerpo["total_corruptos"] == 1
    assert cuerpo["total_bloques_verificados"] == 3
    # El resto del segmento se sigue evaluando.
    assert [r["estado"] for r in cuerpo["registros_del_dispositivo"]] == ["integro", "corrupto", "integro"]
    corrupta = cuerpo["registros_del_dispositivo"][1]
    assert corrupta["id"] == str(eslabones[1].id)
    assert corrupta["origen_id"] == "eslabon"
    assert _instante(corrupta["timestamp"]) == BASE + timedelta(minutes=10)
    assert corrupta["tipo_discrepancia"] == "lectura_difiere_de_cadena"
    assert corrupta["lectura_id"] == str(filas[1].id)
    assert corrupta["campos_discrepantes"] == ["temperatura_interna"]
    assert cuerpo["primer_registro_inconsistente"] == str(eslabones[1].id)


async def test_telemetria_se_contrasta_por_boot_id_y_seq_no(client, token_farmaceutico, db_session_factory):
    """Con boot_id + seq_no la identidad no es la hora: una hora alterada se
    detecta como campo distinto, no como lectura nueva. Campos nulos (sin
    MC-38, SHT31 caído) no dan falsos positivos."""
    await _ingestar_telemetria(db_session_factory, 1, 0, apertura_refrigerador=None, temperatura_ambiental=None)
    await _ingestar_telemetria(db_session_factory, 2, 10)
    await _ingestar_telemetria(db_session_factory, 3, 20)
    await _ingestar_telemetria(db_session_factory, 4, 30)
    filas = await _filas(db_session_factory)
    desde, hasta = BASE - timedelta(minutes=1), BASE + timedelta(minutes=31)

    intacto = _segmento(client, token_farmaceutico, desde, hasta)
    assert intacto["estado"] == "integra", intacto["registros_del_dispositivo"]

    await _alterar_fila(db_session_factory, filas[1].id, humedad_ambiental=40.0, apertura_refrigerador=True)
    await _alterar_fila(db_session_factory, filas[2].id, timestamp=BASE + timedelta(minutes=25))

    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert cuerpo["estado"] == "corrupta"
    assert cuerpo["total_corruptos"] == 2
    por_lectura = {r["lectura_id"]: r for r in cuerpo["registros_del_dispositivo"]}
    assert por_lectura[str(filas[1].id)]["campos_discrepantes"] == ["apertura_refrigerador", "humedad_ambiental"]
    assert por_lectura[str(filas[2].id)]["campos_discrepantes"] == ["timestamp"]
    assert por_lectura[str(filas[0].id)]["estado"] == "integro"
    assert por_lectura[str(filas[3].id)]["estado"] == "integro"
    # Ninguna se confunde con una lectura sin eslabón.
    assert all(r["tipo_discrepancia"] != "lectura_sin_eslabon" for r in cuerpo["registros_del_dispositivo"])


async def test_lectura_sin_eslabon_en_la_cadena_es_corrupta(client, token_farmaceutico, db_session_factory):
    """Una fila insertada en thermal_readings sin pasar por la ingesta no tiene
    eslabón: el dashboard la mostraría como evidencia real."""
    for minuto in (0, 20):
        _ingestar_manual(client, token_farmaceutico, minuto)
    falsa = uuid.uuid4()
    async with db_session_factory() as session:
        session.add(
            ThermalReadingModel(
                id=falsa, device_id=DEVICE, timestamp=BASE + timedelta(minutes=10), temperatura_interna=5.0,
                temperatura_ambiental=21.0, humedad_ambiental=55.0, apertura_refrigerador=False,
                estado_conectividad="online", excursion_confirmada=False, riesgo_efectivo="normal",
                origen="dispositivo", boot_id=9, seq_no=1,
            )
        )
        await session.commit()

    cuerpo = _segmento(client, token_farmaceutico, BASE - timedelta(minutes=1), BASE + timedelta(minutes=21))

    assert cuerpo["estado"] == "corrupta"
    assert cuerpo["total_corruptos"] == 1
    sin_eslabon = [r for r in cuerpo["registros_del_dispositivo"] if r["estado"] == "corrupto"]
    assert len(sin_eslabon) == 1
    # El ID es el de la fila de thermal_readings, no el de un eslabón: se
    # declara con `origen_id` para no usarlo como registro de trazabilidad.
    assert sin_eslabon[0]["id"] == str(falsa)
    assert sin_eslabon[0]["origen_id"] == "lectura"
    assert sin_eslabon[0]["lectura_id"] == str(falsa)
    assert sin_eslabon[0]["tipo_discrepancia"] == "lectura_sin_eslabon"
    assert _instante(sin_eslabon[0]["timestamp"]) == BASE + timedelta(minutes=10)
    assert sin_eslabon[0]["chain_seq"] is None
    # primer_registro_inconsistente solo nombra eslabones (lo que se puede
    # aislar con /trazabilidad/corrupcion/{registro_id}/aislar).
    assert cuerpo["primer_registro_inconsistente"] is None
    assert cuerpo["primer_lectura_sin_eslabon"] == str(falsa)
    # La constancia encadenada (HU-37 esc. 3) distingue también eslabón y lectura.
    async with db_session_factory() as session:
        evento = (
            await session.execute(
                select(TraceabilityRecordModel).where(TraceabilityRecordModel.tipo_evento == "VERIFICACION_INTEGRIDAD")
            )
        ).scalar_one()
    assert evento.payload["primer_registro_inconsistente"] is None
    assert evento.payload["primer_lectura_sin_eslabon"] == str(falsa)
    # Los dos eslabones reales siguen íntegros.
    assert cuerpo["total_bloques_verificados"] == 2
    assert [r["estado"] for r in cuerpo["registros_del_dispositivo"]].count("integro") == 2

    # Un periodo sin ningún eslabón tampoco se da por íntegro si tiene lecturas.
    solo_falsa = _segmento(client, token_farmaceutico, BASE + timedelta(minutes=5), BASE + timedelta(minutes=15))
    assert solo_falsa["estado"] == "corrupta"
    assert solo_falsa["total_bloques_verificados"] == 0
    assert [r["id"] for r in solo_falsa["registros_del_dispositivo"]] == [str(falsa)]


async def test_lectura_alterada_fuera_del_periodo_no_cuenta(client, token_farmaceutico, db_session_factory):
    for minuto in (0, 10, 20):
        _ingestar_manual(client, token_farmaceutico, minuto)
    filas = await _filas(db_session_factory)
    await _alterar_fila(db_session_factory, filas[0].id, temperatura_interna=9.5)

    cuerpo = _segmento(client, token_farmaceutico, BASE + timedelta(minutes=5), BASE + timedelta(minutes=21))

    assert cuerpo["estado"] == "integra"
    assert cuerpo["total_bloques_verificados"] == 2


async def test_el_evento_de_verificacion_cuenta_la_lectura_alterada(
    client, token_farmaceutico, db_session_factory
):
    """HU-37 esc. 3: la constancia encadenada refleja el resultado del contraste."""
    for minuto in (0, 10):
        _ingestar_manual(client, token_farmaceutico, minuto)
    filas = await _filas(db_session_factory)
    await _alterar_fila(db_session_factory, filas[1].id, temperatura_ambiental=30.0)

    _segmento(client, token_farmaceutico, BASE - timedelta(minutes=1), BASE + timedelta(minutes=11))

    async with db_session_factory() as session:
        evento = (
            await session.execute(
                select(TraceabilityRecordModel).where(TraceabilityRecordModel.tipo_evento == "VERIFICACION_INTEGRIDAD")
            )
        ).scalar_one()
    assert evento.payload["resultado"] == "corrupta"
    assert evento.payload["registros_corruptos"] == 1


async def test_drenaje_del_buffer_intercalado_no_es_lectura_ausente(client, token_farmaceutico, db_session_factory):
    """HU-37 esc. 2 + HU-07: el drenaje FIFO del buffer encadena lecturas
    antiguas DESPUÉS de las en vivo. El eslabón drenado queda entre dos
    eslabones del periodo, con su hora fuera de él: no se contrasta con las
    filas del periodo ni se da por ausente."""
    await _ingestar_telemetria(db_session_factory, 10, 60)
    await _ingestar_telemetria(db_session_factory, 2, 0)  # drenaje del buffer offline
    await _ingestar_telemetria(db_session_factory, 11, 61)
    desde, hasta = BASE + timedelta(minutes=55), BASE + timedelta(minutes=65)

    intacto = _segmento(client, token_farmaceutico, desde, hasta)

    assert intacto["estado"] == "integra", intacto["registros_del_dispositivo"]
    assert intacto["total_bloques_verificados"] == 3

    # Si la fila drenada se mueve DENTRO del periodo, difiere de su eslabón.
    drenada = next(f for f in await _filas(db_session_factory) if f.seq_no == 2)
    await _alterar_fila(db_session_factory, drenada.id, timestamp=BASE + timedelta(minutes=62))
    eslabon = next(e for e in await _eslabones(db_session_factory) if e.payload["seq_no"] == 2)

    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert cuerpo["estado"] == "corrupta"
    assert cuerpo["total_corruptos"] == 1
    corruptas = [r for r in cuerpo["registros_del_dispositivo"] if r["estado"] == "corrupto"]
    assert len(corruptas) == 1
    assert corruptas[0]["id"] == str(eslabon.id)
    assert corruptas[0]["origen_id"] == "eslabon"
    assert corruptas[0]["lectura_id"] == str(drenada.id)
    assert corruptas[0]["tipo_discrepancia"] == "lectura_difiere_de_cadena"
    assert corruptas[0]["campos_discrepantes"] == ["timestamp"]
    # El eslabón no aparece dos veces en el resultado.
    assert [r["id"] for r in cuerpo["registros_del_dispositivo"]].count(str(eslabon.id)) == 1
    assert cuerpo["primer_registro_inconsistente"] == str(eslabon.id)


async def test_lectura_manual_retroactiva_intercalada_no_es_lectura_ausente(
    client, token_farmaceutico, db_session_factory
):
    """HU-37 esc. 2: una lectura manual retroactiva (hasta 24 h) se encadena
    entre dos lecturas en vivo con una hora fuera del periodo verificado."""
    await _ingestar_telemetria(db_session_factory, 10, 60)
    _ingestar_manual(client, token_farmaceutico, 0)
    await _ingestar_telemetria(db_session_factory, 11, 61)

    cuerpo = _segmento(client, token_farmaceutico, BASE + timedelta(minutes=55), BASE + timedelta(minutes=65))

    assert cuerpo["estado"] == "integra", cuerpo["registros_del_dispositivo"]
    assert cuerpo["total_bloques_verificados"] == 3


async def _reanclar(fabrica) -> None:
    """El mismo reanclaje que corre la ingesta MQTT tras cada lectura (HU-06)."""
    async with fabrica() as session:
        await SQLAlchemyLecturaRepository(session).reanclar_no_sincronizadas(DEVICE, 7)
        await session.commit()


async def test_timestamp_estimado_alterado_es_corrupto(client, token_farmaceutico, db_session_factory):
    """HU-37 esc. 2: `timestamp_estimado` es la hora que muestran dashboard,
    historial y reportes, y el trigger de la 0018 deja modificarla a
    cualquier rol de la aplicación. Solo es legítima si reproduce el
    reanclaje: lectura `unsynced` con uptime_ms y la base (timestamp -
    uptime_ms) de una lectura `synced` del mismo arranque."""
    await _ingestar_telemetria(db_session_factory, 1, 0, time_quality="unsynced", uptime_ms=5_000)
    await _ingestar_telemetria(db_session_factory, 2, 10, uptime_ms=900_000)
    await _ingestar_telemetria(db_session_factory, 3, 20, uptime_ms=1_500_000)
    await _ingestar_telemetria(db_session_factory, 4, 100, uptime_ms=6_300_000)
    await _reanclar(db_session_factory)
    filas = {f.seq_no: f for f in await _filas(db_session_factory)}
    assert filas[1].timestamp_estimado is not None
    desde, hasta = BASE - timedelta(minutes=1), BASE + timedelta(minutes=31)

    # El reanclaje legítimo de una lectura `unsynced` no es una alteración.
    intacto = _segmento(client, token_farmaceutico, desde, hasta)
    assert intacto["estado"] == "integra", intacto["registros_del_dispositivo"]

    # Reanclaje desplazado en una `unsynced`, y una hora estimada en una `synced`.
    await _alterar_fila(
        db_session_factory, filas[1].id, timestamp_estimado=filas[1].timestamp_estimado + timedelta(minutes=3)
    )
    await _alterar_fila(db_session_factory, filas[3].id, timestamp_estimado=BASE + timedelta(minutes=25))
    # Una lectura de otro momento llevada al periodo solo por su hora estimada.
    await _alterar_fila(db_session_factory, filas[4].id, timestamp_estimado=BASE + timedelta(minutes=15))

    cuerpo = _segmento(client, token_farmaceutico, desde, hasta)

    assert cuerpo["estado"] == "corrupta"
    assert cuerpo["total_corruptos"] == 3
    por_lectura = {r["lectura_id"]: r for r in cuerpo["registros_del_dispositivo"] if r["lectura_id"]}
    for seq_no in (1, 3, 4):
        corrupta = por_lectura[str(filas[seq_no].id)]
        assert corrupta["estado"] == "corrupto", seq_no
        assert corrupta["tipo_discrepancia"] == "lectura_difiere_de_cadena"
        assert corrupta["campos_discrepantes"] == ["timestamp_estimado"]
        assert corrupta["origen_id"] == "eslabon"
    assert por_lectura[str(filas[2].id)]["estado"] == "integro"


async def _reanclaje_de_prueba(fabrica) -> dict:
    await _ingestar_telemetria(fabrica, 1, 0, time_quality="unsynced", uptime_ms=5_000)
    await _ingestar_telemetria(fabrica, 2, 10, uptime_ms=900_000)
    await _ingestar_telemetria(fabrica, 3, 20, uptime_ms=1_500_000)
    await _ingestar_telemetria(fabrica, 4, 100, uptime_ms=6_300_000)
    await _reanclar(fabrica)
    return {f.seq_no: f for f in await _filas(fabrica)}


async def test_hora_estimada_movida_junto_con_su_uptime_es_corrupta(client, token_farmaceutico, db_session_factory):
    """HU-37 esc. 2: la hora estimada se juzga con `uptime_ms`. Si este no se
    encadena, mover ambos a la vez (uptime_ms = T - base de una `synced`)
    reproduce un reanclaje «legítimo» y el segmento salía íntegro."""
    filas = await _reanclaje_de_prueba(db_session_factory)
    await _alterar_fila(
        db_session_factory, filas[1].id,
        timestamp_estimado=filas[1].timestamp_estimado + timedelta(minutes=12),
        uptime_ms=filas[1].uptime_ms + 720_000,
    )

    cuerpo = _segmento(client, token_farmaceutico, BASE - timedelta(minutes=1), BASE + timedelta(minutes=31))

    assert cuerpo["estado"] == "corrupta", cuerpo["registros_del_dispositivo"]
    [corrupta] = [r for r in cuerpo["registros_del_dispositivo"] if r["lectura_id"] == str(filas[1].id)]
    assert corrupta["tipo_discrepancia"] == "lectura_difiere_de_cadena"
    assert "uptime_ms" in corrupta["campos_discrepantes"]


async def test_ancla_alterada_fuera_del_periodo_no_legitima_una_hora_estimada(
    client, token_farmaceutico, db_session_factory
):
    """HU-37 esc. 2: la base del reanclaje sale de la lectura `synced` del
    mismo arranque, que puede estar fuera del periodo y no se contrasta con
    su eslabón. Alterar su uptime_ms fabricaba una base a medida para mover
    la hora estimada de una `unsynced` a cualquier instante."""
    filas = await _reanclaje_de_prueba(db_session_factory)
    destino = BASE + timedelta(minutes=30)
    # Base fabricada: destino - 5 s (uptime de la `unsynced`), con el ancla
    # de la seq 4 (minuto 100, fuera del periodo verificado).
    await _alterar_fila(
        db_session_factory, filas[4].id,
        uptime_ms=int((filas[4].timestamp.replace(tzinfo=timezone.utc) - (destino - timedelta(seconds=5)))
                      .total_seconds() * 1000),
    )
    await _alterar_fila(db_session_factory, filas[1].id, timestamp_estimado=destino)

    cuerpo = _segmento(client, token_farmaceutico, BASE + timedelta(minutes=25), BASE + timedelta(minutes=35))

    assert cuerpo["estado"] == "corrupta", cuerpo["registros_del_dispositivo"]
    [corrupta] = [r for r in cuerpo["registros_del_dispositivo"] if r["lectura_id"] == str(filas[1].id)]
    assert corrupta["campos_discrepantes"] == ["timestamp_estimado"]


async def test_lectura_ingerida_durante_la_verificacion_no_es_lectura_sin_eslabon(db_session_factory):
    """HU-37 esc. 2: la cadena y las filas se leen en dos consultas. Una
    ingesta (fila y eslabón en el mismo commit) confirmada entre ambas deja
    la fila visible sin su eslabón en la cadena ya leída: queda fuera del
    corte de esta verificación, no se informa como lectura sin eslabón."""
    await _ingestar_telemetria(db_session_factory, 1, 0)
    await _ingestar_telemetria(db_session_factory, 2, 10)

    class LecturasConIngestaConcurrente(SQLAlchemyLecturaRepository):
        async def listar_por_device_y_periodo(self, device_id, desde, hasta):
            await _ingestar_telemetria(db_session_factory, 3, 20)
            return await super().listar_por_device_y_periodo(device_id, desde, hasta)

    async with db_session_factory() as session:
        resultado = await VerificarIntegridadPorDispositivoYPeriodoUseCase(
            SQLAlchemyTrazabilidadRepository(session), LecturasConIngestaConcurrente(session)
        ).execute(DEVICE, BASE - timedelta(minutes=1), BASE + timedelta(minutes=21))

    assert resultado.estado == EstadoSegmento.INTEGRA, resultado.registros_del_dispositivo
    assert resultado.total_bloques_verificados == 2
    assert all(r.tipo_discrepancia != TipoDiscrepancia.LECTURA_SIN_ESLABON for r in resultado.registros_del_dispositivo)
