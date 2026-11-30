from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.entities.accion_correctiva import AccionCorrectiva
from src.domain.repositories.i_accion_correctiva_repository import IAccionCorrectivaRepository
from src.infrastructure.database.models import CorrectiveActionModel, ThermalAlertModel, ThermalReadingModel
from src.infrastructure.database.repositories.alerta_repository import HORA_CAPTURA_INICIAL


def _to_entity(model: CorrectiveActionModel) -> AccionCorrectiva:
    return AccionCorrectiva(
        id=model.id,
        alert_id=model.alert_id,
        usuario_id=model.usuario_id,
        descripcion=model.descripcion,
        decision=model.decision,
        justificacion=model.justificacion,
        created_at=model.created_at,
        corrige_accion_id=model.corrige_accion_id,
        motivo_rectificacion=model.motivo_rectificacion,
    )


class SQLAlchemyAccionCorrectivaRepository(IAccionCorrectivaRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def agregar(self, accion: AccionCorrectiva) -> AccionCorrectiva:
        model = CorrectiveActionModel(
            alert_id=accion.alert_id,
            usuario_id=accion.usuario_id,
            descripcion=accion.descripcion,
            decision=accion.decision,
            justificacion=accion.justificacion,
            corrige_accion_id=accion.corrige_accion_id,
            motivo_rectificacion=accion.motivo_rectificacion,
        )
        self._session.add(model)
        await self._session.flush()
        await self._session.refresh(model)
        return _to_entity(model)

    async def listar_por_alerta(self, alert_id: UUID) -> list[AccionCorrectiva]:
        # HU-23 criterio 4: orden cronológico para reconstruir el ciclo de
        # atención de la alerta (acción original + rectificaciones, HU-28).
        stmt = (
            select(CorrectiveActionModel)
            .where(CorrectiveActionModel.alert_id == alert_id)
            .order_by(CorrectiveActionModel.created_at.asc())
        )
        result = await self._session.execute(stmt)
        return [_to_entity(m) for m in result.scalars().all()]

    async def listar_por_alertas(self, alert_ids: list[UUID]) -> list[AccionCorrectiva]:
        """HU-38: acciones de varias alertas, en lotes para no exceder los parámetros."""
        acciones: list[AccionCorrectiva] = []
        for i in range(0, len(alert_ids), 500):
            stmt = (
                select(CorrectiveActionModel)
                .where(CorrectiveActionModel.alert_id.in_(alert_ids[i:i + 500]))
                .order_by(CorrectiveActionModel.created_at.asc())
            )
            result = await self._session.execute(stmt)
            acciones.extend(_to_entity(m) for m in result.scalars().all())
        return acciones

    async def listar_por_periodo_de_alertas(
        self, device_id: str | None, desde: datetime | None, hasta: datetime | None
    ) -> list[tuple[AccionCorrectiva, str]]:
        """HU-38 esc. 3: consulta propia, sin el tope de 10 000 alertas del
        detalle del reporte: ninguna acción del periodo queda fuera. El periodo
        se ancla en la hora de captura de la lectura inicial de la alerta, como
        el conteo y el listado de alertas del reporte."""
        stmt = (
            select(CorrectiveActionModel, ThermalAlertModel.device_id)
            .join(ThermalAlertModel, ThermalAlertModel.id == CorrectiveActionModel.alert_id)
            .join(ThermalReadingModel, ThermalReadingModel.id == ThermalAlertModel.lectura_inicial_id)
        )
        if device_id:
            stmt = stmt.where(ThermalAlertModel.device_id == device_id)
        if desde is not None:
            stmt = stmt.where(HORA_CAPTURA_INICIAL >= desde)
        if hasta is not None:
            stmt = stmt.where(HORA_CAPTURA_INICIAL <= hasta)
        stmt = stmt.order_by(CorrectiveActionModel.created_at.asc(), CorrectiveActionModel.id.asc())
        result = await self._session.execute(stmt)
        return [(_to_entity(m), device) for m, device in result.all()]

    async def obtener_por_id(self, accion_id: UUID) -> AccionCorrectiva | None:
        model = await self._session.get(CorrectiveActionModel, accion_id)
        return _to_entity(model) if model else None
