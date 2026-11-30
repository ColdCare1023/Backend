"""HU-37 esc. 2 sobre PostgreSQL real: un superusuario desactiva el trigger de
solo anexado de `thermal_readings` (migración 0018), cambia la temperatura
de una lectura del rango y lo vuelve a activar. La verificación por
dispositivo y periodo debe señalar esa lectura como "corrupta".

También comprueba que, sin alteración, los tipos reales de PostgreSQL
(float8, JSONB, timestamptz) no producen falsos positivos al contrastar la
fila con el payload encadenado."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.use_cases.clasificar_riesgo_termico import ClasificarRiesgoTermicoUseCase
from src.application.use_cases.registrar_lectura_termica import RegistrarLecturaTermicaUseCase
from src.application.use_cases.verificar_integridad_registro import (
    EstadoRegistro,
    EstadoSegmento,
    TipoDiscrepancia,
    VerificarIntegridadPorDispositivoYPeriodoUseCase,
)
from src.domain.entities.lectura_termica import LecturaTermica
from src.infrastructure.ai.random_forest_service import get_random_forest_service
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from tests.postgres import a_asyncpg, base_migrada

asyncpg = pytest.importorskip("asyncpg")

DEVICE = "PG-HU37-FILA"
BASE = datetime.now(tz=timezone.utc).replace(microsecond=0) - timedelta(hours=1)


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


async def _registrar(fabrica, seq_no: int, temperatura: float) -> None:
    async with fabrica() as session:
        await RegistrarLecturaTermicaUseCase(
            SQLAlchemyLecturaRepository(session), SQLAlchemyAlertaRepository(session),
            SQLAlchemyTrazabilidadRepository(session), ClasificarRiesgoTermicoUseCase(get_random_forest_service()),
            device_repository=SQLAlchemyDeviceRepository(session),
        ).execute(
            LecturaTermica(
                device_id=DEVICE, timestamp=BASE + timedelta(minutes=seq_no, microseconds=123456),
                temperatura_ambiental=21.37, humedad_ambiental=55.1, temperatura_interna=temperatura,
                apertura_refrigerador=None, estado_conectividad="online", boot_id=3, seq_no=seq_no,
                time_quality="synced", reading_id=f"r-3-{seq_no}",
            )
        )
        await session.commit()


async def _verificar(fabrica):
    async with fabrica() as session:
        return await VerificarIntegridadPorDispositivoYPeriodoUseCase(
            SQLAlchemyTrazabilidadRepository(session), SQLAlchemyLecturaRepository(session)
        ).execute(DEVICE, BASE, BASE + timedelta(minutes=10))


async def _como_superusuario(dsn: str, *sentencias: str) -> None:
    conexion = await asyncpg.connect(dsn)
    try:
        for sentencia in sentencias:
            await conexion.execute(sentencia)
    finally:
        await conexion.close()


def test_superusuario_que_desactiva_el_trigger_y_cambia_la_temperatura_es_detectado(dsn):
    async def flujo():
        motor = create_async_engine(a_asyncpg(dsn))
        fabrica = async_sessionmaker(motor, expire_on_commit=False)
        try:
            async with fabrica() as session:
                await SQLAlchemyDeviceRepository(session).obtener_o_crear(DEVICE)
                await session.commit()
            for seq_no, temperatura in ((1, 4.37), (2, 5.1), (3, 6.83)):
                await _registrar(fabrica, seq_no, temperatura)
            intacto = await _verificar(fabrica)
            await _como_superusuario(
                dsn,
                "ALTER TABLE thermal_readings DISABLE TRIGGER thermal_readings_solo_reanclaje",
                f"UPDATE thermal_readings SET temperatura_interna = 4.0 WHERE device_id = '{DEVICE}' AND seq_no = 2",
                "ALTER TABLE thermal_readings ENABLE TRIGGER thermal_readings_solo_reanclaje",
            )
            alterado = await _verificar(fabrica)
            return intacto, alterado
        finally:
            await motor.dispose()

    intacto, alterado = asyncio.run(flujo())

    assert intacto.estado == EstadoSegmento.INTEGRA, intacto.registros_del_dispositivo
    assert intacto.total_bloques_verificados == 3

    assert alterado.estado == EstadoSegmento.CORRUPTA
    assert alterado.total_corruptos == 1
    estados = [r.estado for r in alterado.registros_del_dispositivo]
    assert estados == [EstadoRegistro.INTEGRO, EstadoRegistro.CORRUPTO, EstadoRegistro.INTEGRO]
    corrupta = alterado.registros_del_dispositivo[1]
    assert corrupta.tipo_discrepancia == TipoDiscrepancia.LECTURA_DIFIERE_DE_CADENA
    assert corrupta.campos_discrepantes == ("temperatura_interna",)
    assert corrupta.lectura_id is not None
    assert alterado.primer_registro_inconsistente == corrupta.id


DEVICE_REANCLAJE = "PG-HU37-REANCLAJE"


async def _registrar_arranque(fabrica, seq_no: int, time_quality: str, uptime_ms: int) -> None:
    async with fabrica() as session:
        lecturas = SQLAlchemyLecturaRepository(session)
        await RegistrarLecturaTermicaUseCase(
            lecturas, SQLAlchemyAlertaRepository(session),
            SQLAlchemyTrazabilidadRepository(session), ClasificarRiesgoTermicoUseCase(get_random_forest_service()),
            device_repository=SQLAlchemyDeviceRepository(session),
        ).execute(
            LecturaTermica(
                device_id=DEVICE_REANCLAJE, timestamp=BASE + timedelta(minutes=seq_no, microseconds=654321),
                temperatura_ambiental=21.37, humedad_ambiental=55.1, temperatura_interna=5.0,
                apertura_refrigerador=None, estado_conectividad="online", boot_id=4, seq_no=seq_no,
                time_quality=time_quality, uptime_ms=uptime_ms, reading_id=f"r-4-{seq_no}",
            )
        )
        # El mismo reanclaje que corre la ingesta MQTT tras cada lectura (HU-06).
        await lecturas.reanclar_no_sincronizadas(DEVICE_REANCLAJE, 4)
        await session.commit()


def test_rol_de_la_aplicacion_que_cambia_timestamp_estimado_es_detectado(dsn):
    """HU-37 esc. 2: el trigger de la 0018 deja actualizar `timestamp_estimado`
    sin desactivarse; la verificación lo detecta si no reproduce el
    reanclaje. Sin alteración, la precisión de microsegundos de timestamptz
    no da falsos positivos."""

    async def flujo():
        motor = create_async_engine(a_asyncpg(dsn))
        fabrica = async_sessionmaker(motor, expire_on_commit=False)

        async def verificar():
            async with fabrica() as session:
                return await VerificarIntegridadPorDispositivoYPeriodoUseCase(
                    SQLAlchemyTrazabilidadRepository(session), SQLAlchemyLecturaRepository(session)
                ).execute(DEVICE_REANCLAJE, BASE, BASE + timedelta(minutes=10))

        try:
            async with fabrica() as session:
                await SQLAlchemyDeviceRepository(session).obtener_o_crear(DEVICE_REANCLAJE)
                await session.commit()
            await _registrar_arranque(fabrica, 1, "unsynced", 12_345)
            await _registrar_arranque(fabrica, 2, "synced", 72_001)
            intacto = await verificar()
            conexion = await asyncpg.connect(dsn)
            try:
                # Trigger activo: la actualización se acepta.
                await conexion.execute(
                    "UPDATE thermal_readings SET timestamp_estimado = timestamp_estimado + interval '2 minutes' "
                    f"WHERE device_id = '{DEVICE_REANCLAJE}' AND seq_no = 1"
                )
            finally:
                await conexion.close()
            alterado = await verificar()
            return intacto, alterado
        finally:
            await motor.dispose()

    intacto, alterado = asyncio.run(flujo())

    assert intacto.estado == EstadoSegmento.INTEGRA, intacto.registros_del_dispositivo
    assert alterado.estado == EstadoSegmento.CORRUPTA
    assert alterado.total_corruptos == 1
    corrupta = next(r for r in alterado.registros_del_dispositivo if r.estado == EstadoRegistro.CORRUPTO)
    assert corrupta.tipo_discrepancia == TipoDiscrepancia.LECTURA_DIFIERE_DE_CADENA
    assert corrupta.campos_discrepantes == ("timestamp_estimado",)
