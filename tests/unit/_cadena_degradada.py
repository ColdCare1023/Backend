"""Cadenas de prueba para D3: eslabones registrados con la clave vigente y
reescritos como v2 por quien escribe en la base sin la clave HMAC."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.domain.value_objects.hash_encadenado import GENESIS_HASH, HashEncadenado, timestamp_canonico
from src.infrastructure.config import get_settings
from src.infrastructure.database.models import TraceabilityRecordModel
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository

CLAVE = "clave-hmac-d3-degradacion-para-pruebas-000"
DEVICE = "D-D3-DEGRADA"
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def fijar_clave(monkeypatch, valor: str | None) -> None:
    monkeypatch.setattr(get_settings(), "trazabilidad_hmac_key", valor)


def fijar_corte(monkeypatch, valor: datetime | None) -> None:
    monkeypatch.setattr(get_settings(), "trazabilidad_v3_desde", valor)


async def registrar(session, desde_minuto: int, n: int) -> None:
    """Eslabones con hora T0 + minuto; la versión depende de la clave vigente."""
    repo = SQLAlchemyTrazabilidadRepository(session)
    for i in range(desde_minuto, desde_minuto + n):
        await RegistrarHashEncadenadoUseCase(repo).execute(
            "EVENTO", {"i": i}, device_id=DEVICE, timestamp=T0 + timedelta(minutes=i)
        )
    await session.commit()


async def reescribir_como_v2(session, desde_seq: int, alterar: dict | None = None) -> None:
    """Atacante con escritura en la base y SIN la clave: reescribe desde
    `desde_seq` hasta el final con la fórmula pública v2, recalculando todos
    los enlaces (y opcionalmente cambia el payload del primero)."""
    modelos = (
        await session.execute(
            select(TraceabilityRecordModel)
            .where(TraceabilityRecordModel.chain_id == DEVICE)
            .order_by(TraceabilityRecordModel.chain_seq)
        )
    ).scalars().all()
    previo = GENESIS_HASH
    for modelo in modelos:
        if modelo.chain_seq < desde_seq:
            previo = modelo.hash_actual
            continue
        if modelo.chain_seq == desde_seq and alterar is not None:
            modelo.payload = alterar
        modelo.hash_version = 2
        modelo.previous_hash = previo
        modelo.hash_actual = HashEncadenado.calcular_hash(
            modelo.chain_id, previo, timestamp_canonico(modelo.timestamp), modelo.payload
        )
        previo = modelo.hash_actual
    await session.commit()
