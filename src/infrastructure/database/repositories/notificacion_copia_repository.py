"""HU-52/HU-53: estado de entrega de las copias fijas del correo de excursión
crítica (EMAIL_DESTINOS_COPIA), una fila por alerta y copia."""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import NotificacionCopiaModel


def huella_correo(correo: str) -> str:
    """SHA-256 del correo sin espacios y en minúsculas: identifica la copia sin guardar la dirección."""
    return hashlib.sha256(correo.strip().casefold().encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EstadoCopia:
    intentos: int
    enviada_en: datetime | None


class SQLAlchemyNotificacionCopiaRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def estado(self, alerta_id: UUID) -> dict[str, EstadoCopia]:
        filas = await self._session.execute(
            select(NotificacionCopiaModel).where(NotificacionCopiaModel.alerta_id == alerta_id)
        )
        return {
            f.destinatario_huella: EstadoCopia(f.intentos or 0, f.enviada_en) for f in filas.scalars().all()
        }

    async def asegurar(self, alerta_id: UUID, huellas: list[str]) -> None:
        """Registra como debidas las copias que aún no tienen fila."""
        existentes = set(await self.estado(alerta_id))
        for huella in huellas:
            if huella not in existentes:
                self._session.add(NotificacionCopiaModel(alerta_id=alerta_id, destinatario_huella=huella, intentos=0))
                existentes.add(huella)
        await self._session.flush()

    async def _fila(self, alerta_id: UUID, huella: str) -> NotificacionCopiaModel:
        fila = await self._session.get(NotificacionCopiaModel, (alerta_id, huella))
        if fila is None:
            fila = NotificacionCopiaModel(alerta_id=alerta_id, destinatario_huella=huella, intentos=0)
            self._session.add(fila)
        return fila

    async def registrar_intento_fallido(self, alerta_id: UUID, huella: str) -> int:
        fila = await self._fila(alerta_id, huella)
        fila.intentos = (fila.intentos or 0) + 1
        await self._session.flush()
        return fila.intentos

    async def marcar_enviada(self, alerta_id: UUID, huella: str, momento: datetime) -> int:
        """Devuelve el número de este intento (fallidos previos + 1)."""
        fila = await self._fila(alerta_id, huella)
        fila.enviada_en = momento
        await self._session.flush()
        return (fila.intentos or 0) + 1
