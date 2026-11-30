from collections.abc import AsyncIterator
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.entities.registro_trazabilidad import RegistroTrazabilidad
from src.domain.repositories.i_trazabilidad_repository import ITrazabilidadRepository
from src.domain.value_objects.hash_encadenado import GENESIS_HASH, HashEncadenado
from src.infrastructure.database.models import TraceabilityRecordModel


def _to_entity(model: TraceabilityRecordModel) -> RegistroTrazabilidad:
    return RegistroTrazabilidad(
        id=model.id,
        tipo_evento=model.tipo_evento,
        payload=model.payload,
        timestamp=model.timestamp,
        hash_encadenado=HashEncadenado(previous_hash=model.previous_hash, hash_actual=model.hash_actual),
        chain_id=model.chain_id,
        chain_seq=model.chain_seq,
        hash_version=model.hash_version,
        device_id=model.device_id,
        usuario_id=model.usuario_id,
    )


class SQLAlchemyTrazabilidadRepository(ITrazabilidadRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def agregar(self, registro: RegistroTrazabilidad) -> RegistroTrazabilidad:
        model = TraceabilityRecordModel(
            tipo_evento=registro.tipo_evento,
            device_id=registro.device_id,
            usuario_id=registro.usuario_id,
            payload=registro.payload,
            timestamp=registro.timestamp,
            previous_hash=registro.previous_hash,
            hash_actual=registro.hash_actual,
            chain_id=registro.chain_id,
            chain_seq=registro.chain_seq,
            hash_version=registro.hash_version,
        )
        self._session.add(model)
        await self._session.flush()
        await self._session.refresh(model)
        return _to_entity(model)

    async def bloquear_cadena(self, chain_id: str) -> None:
        if self._session.bind is not None and self._session.bind.dialect.name == "postgresql":
            # Candado por cadena (hashtext(chain_id) -> int, cast implícito a
            # bigint): serializa lectura-luego-escritura SOLO dentro de la
            # misma cadena; cadenas de dispositivos distintos no se bloquean
            # entre sí. Se libera automáticamente al terminar la transacción
            # (variante _xact_) y es reentrante dentro de ella: tomarlo antes
            # de actualizar una alerta y otra vez al encadenar su eslabón no
            # espera. Sin efecto en SQLite (tests con aiosqlite).
            await self._session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:chain_id))"),
                {"chain_id": chain_id},
            )

    async def obtener_ultimo_eslabon(self, chain_id: str) -> tuple[str, int]:
        await self.bloquear_cadena(chain_id)
        # Desempate por `id` además de `chain_seq`/`created_at`: incluso dentro
        # de una misma cadena, dos inserciones podrían compartir created_at por
        # resolución de reloj; el mismo criterio de desempate debe usarse aquí
        # (camino de escritura) y en listar_todos_ordenados (camino de
        # verificación) para que ambos recorran la cadena en el mismo orden.
        stmt = (
            select(TraceabilityRecordModel.hash_actual, TraceabilityRecordModel.chain_seq)
            .where(TraceabilityRecordModel.chain_id == chain_id)
            .order_by(TraceabilityRecordModel.chain_seq.desc(), TraceabilityRecordModel.id.desc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        fila = result.one_or_none()
        if fila is None:
            return GENESIS_HASH, 0
        hash_actual, chain_seq = fila
        return hash_actual, chain_seq

    async def ultimo_de_tipo(self, chain_id: str, tipo_evento: str) -> RegistroTrazabilidad | None:
        stmt = (
            select(TraceabilityRecordModel)
            .where(TraceabilityRecordModel.chain_id == chain_id, TraceabilityRecordModel.tipo_evento == tipo_evento)
            .order_by(TraceabilityRecordModel.chain_seq.desc(), TraceabilityRecordModel.id.desc())
            .limit(1)
        )
        modelo = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_entity(modelo) if modelo is not None else None

    @staticmethod
    def _consulta_ordenada(chain_id: str | None):
        stmt = select(TraceabilityRecordModel)
        if chain_id is not None:
            stmt = stmt.where(TraceabilityRecordModel.chain_id == chain_id)
            return stmt.order_by(TraceabilityRecordModel.chain_seq.asc(), TraceabilityRecordModel.id.asc())
        # Orden global de inserción. Dos eslabones de una misma cadena pueden
        # compartir created_at por resolución de reloj (~15,6 ms con Python
        # 3.12 en Windows); desempatar solo por `id` (UUID aleatorio) los
        # invertía y la verificación informaba un enlace roto inexistente.
        # chain_seq desempata dentro de la cadena con el mismo criterio que
        # obtener_ultimo_eslabon(); `id` solo ordena entre cadenas distintas,
        # que se verifican de forma independiente.
        return stmt.order_by(
            TraceabilityRecordModel.created_at.asc(),
            TraceabilityRecordModel.chain_seq.asc(),
            TraceabilityRecordModel.id.asc(),
        )

    async def listar_todos_ordenados(self, chain_id: str | None = None) -> list[RegistroTrazabilidad]:
        result = await self._session.execute(self._consulta_ordenada(chain_id))
        return [_to_entity(m) for m in result.scalars().all()]

    async def iterar_todos_ordenados(self, chain_id: str | None = None) -> AsyncIterator[RegistroTrazabilidad]:
        """BE-019: lotes de 500 filas con cursor del servidor."""
        consulta = self._consulta_ordenada(chain_id).execution_options(yield_per=500)
        resultado = await self._session.stream_scalars(consulta)
        async for modelo in resultado:
            yield _to_entity(modelo)
            # Las filas ya verificadas no deben quedar retenidas en la sesión.
            self._session.expunge(modelo)

    async def listar(
        self,
        tipo_evento: str | None = None,
        device_id: str | None = None,
        chain_id: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
        limite: int = 100,
        offset: int = 0,
    ) -> list[RegistroTrazabilidad]:
        stmt = select(TraceabilityRecordModel)
        if tipo_evento:
            stmt = stmt.where(TraceabilityRecordModel.tipo_evento == tipo_evento)
        if device_id:
            stmt = stmt.where(TraceabilityRecordModel.device_id == device_id)
        if chain_id:
            stmt = stmt.where(TraceabilityRecordModel.chain_id == chain_id)
        # Mismo motivo que en alertas: el reporte BPA debe ceñirse al periodo.
        # Se filtra por `timestamp` (el instante del hecho registrado), que es
        # el campo que el propio reporte muestra al auditor.
        if desde is not None:
            stmt = stmt.where(TraceabilityRecordModel.timestamp >= desde)
        if hasta is not None:
            stmt = stmt.where(TraceabilityRecordModel.timestamp <= hasta)
        stmt = (
            stmt.order_by(TraceabilityRecordModel.created_at.desc(), TraceabilityRecordModel.id.desc())
            .limit(limite)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        return [_to_entity(m) for m in result.scalars().all()]

    async def buscar_por_payload(
        self, tipo_evento: str, clave: str, valor: str
    ) -> RegistroTrazabilidad | None:
        """HU-28: eslabón de un evento por un campo de su payload (p. ej. la
        acción correctiva por `accion_id`). JSON en SQLite, JSONB en PostgreSQL."""
        stmt = (
            select(TraceabilityRecordModel)
            .where(
                TraceabilityRecordModel.tipo_evento == tipo_evento,
                TraceabilityRecordModel.payload[clave].as_string() == valor,
            )
            .order_by(TraceabilityRecordModel.created_at.asc())
            .limit(1)
        )
        modelo = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_entity(modelo) if modelo else None

    async def marcar_corrupto(self, registro_id: UUID) -> None:
        await self._session.execute(
            update(TraceabilityRecordModel)
            .where(TraceabilityRecordModel.id == registro_id)
            .values(is_corrupted=True)
        )
        await self._session.flush()

    async def esta_marcado_corrupto(self, registro_id: UUID) -> bool:
        resultado = await self._session.execute(
            select(TraceabilityRecordModel.is_corrupted).where(TraceabilityRecordModel.id == registro_id)
        )
        return bool(resultado.scalar_one_or_none())

    async def marcar_posteriores_como_afectados(self, ids: list[UUID]) -> None:
        if not ids:
            return
        await self._session.execute(
            update(TraceabilityRecordModel)
            .where(TraceabilityRecordModel.id.in_(ids))
            .values(is_after_corruption=True)
        )
        await self._session.flush()

    async def contar(
        self,
        device_id: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
    ) -> int:
        tabla = TraceabilityRecordModel
        stmt = select(func.count()).select_from(tabla)
        if device_id:
            stmt = stmt.where(tabla.device_id == device_id)
        if desde is not None:
            stmt = stmt.where(tabla.timestamp >= desde)
        if hasta is not None:
            stmt = stmt.where(tabla.timestamp <= hasta)
        return int((await self._session.execute(stmt)).scalar_one())

    async def listar_cadenas(self) -> list[dict]:
        """HU-26: una fila por chain_id con su número de eslabones y el último
        instante registrado, para elegir qué cadena verificar."""
        stmt = (
            select(
                TraceabilityRecordModel.chain_id,
                func.count(TraceabilityRecordModel.id),
                func.max(TraceabilityRecordModel.timestamp),
            )
            .group_by(TraceabilityRecordModel.chain_id)
            .order_by(TraceabilityRecordModel.chain_id)
        )
        filas = (await self._session.execute(stmt)).all()
        return [
            {"chain_id": chain_id, "total_registros": total, "ultimo_registro_en": ultimo}
            for chain_id, total, ultimo in filas
        ]

