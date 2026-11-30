from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.repositories.i_incidente_repository import (
    TIPO_SIN_DATOS,
    IIncidenteRepository,
    IncidenteOperativo,
)
from src.infrastructure.database.models import IncidenteOperativoModel


def _to_entity(model: IncidenteOperativoModel) -> IncidenteOperativo:
    return IncidenteOperativo(
        id=model.id,
        device_id=model.device_id,
        tipo=model.tipo,
        abierto_en=model.abierto_en,
        ultimo_reporte_en=model.ultimo_reporte_en,
        umbral_segundos=model.umbral_segundos,
        resuelto_en=model.resuelto_en,
        notificado_en=model.notificado_en,
        notificacion_intentos=model.notificacion_intentos or 0,
        detalle=model.detalle,
        # D7: la hora real de detección es la del registro; no se duplica.
        detectado_real_en=model.created_at,
        ausencia_estimada_desde=model.ausencia_estimada_desde,
    )


class SQLAlchemyIncidenteRepository(IIncidenteRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _modelo(self, incidente_id: UUID) -> IncidenteOperativoModel:
        model = await self._session.get(IncidenteOperativoModel, incidente_id)
        if model is None:
            raise ValueError(f"Incidente {incidente_id} no encontrado")
        return model

    async def abierto(self, device_id: str, tipo: str = TIPO_SIN_DATOS) -> IncidenteOperativo | None:
        stmt = select(IncidenteOperativoModel).where(
            IncidenteOperativoModel.device_id == device_id,
            IncidenteOperativoModel.tipo == tipo,
            IncidenteOperativoModel.resuelto_en.is_(None),
        )
        model = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_entity(model) if model else None

    async def abrir(
        self, device_id: str, abierto_en: datetime, ultimo_reporte_en: datetime | None, umbral_segundos: int,
        tipo: str = TIPO_SIN_DATOS, detalle: dict | None = None,
        detectado_real_en: datetime | None = None, ausencia_estimada_desde: datetime | None = None,
    ) -> IncidenteOperativo:
        model = IncidenteOperativoModel(
            device_id=device_id, tipo=tipo, abierto_en=abierto_en,
            ultimo_reporte_en=ultimo_reporte_en, umbral_segundos=umbral_segundos, detalle=detalle,
            ausencia_estimada_desde=ausencia_estimada_desde,
        )
        if detectado_real_en is not None:
            # El vigilante registra en el mismo instante que detecta; se fija
            # explícito para que la hora sea la de su pasada y no la del flush.
            model.created_at = detectado_real_en
        self._session.add(model)
        await self._session.flush()
        return _to_entity(model)

    async def resolver(self, incidente_id: UUID, cuando: datetime) -> IncidenteOperativo:
        model = await self._modelo(incidente_id)
        model.resuelto_en = cuando
        await self._session.flush()
        return _to_entity(model)

    async def actualizar_detalle(self, incidente_id: UUID, detalle: dict) -> None:
        model = await self._modelo(incidente_id)
        model.detalle = detalle
        await self._session.flush()

    async def obtener(self, incidente_id: UUID) -> IncidenteOperativo | None:
        model = await self._session.get(IncidenteOperativoModel, incidente_id)
        return _to_entity(model) if model else None

    async def listar(self, device_id: str | None = None, limite: int = 100) -> list[IncidenteOperativo]:
        stmt = select(IncidenteOperativoModel).order_by(IncidenteOperativoModel.abierto_en.desc()).limit(limite)
        if device_id is not None:
            stmt = stmt.where(IncidenteOperativoModel.device_id == device_id)
        return [_to_entity(m) for m in (await self._session.execute(stmt)).scalars().all()]

    async def listar_periodo(
        self, device_id: str | None, desde: datetime, hasta: datetime
    ) -> list[IncidenteOperativo]:
        """HU-38 esc. 3: abiertos antes del fin del periodo y no resueltos
        antes de su inicio (un SIN_DATOS que empezó antes y sigue activo
        también cuenta). Sin tope: el reporte no puede omitir ninguno."""
        tabla = IncidenteOperativoModel
        stmt = (
            select(tabla)
            .where(tabla.abierto_en <= hasta, or_(tabla.resuelto_en.is_(None), tabla.resuelto_en >= desde))
            .order_by(tabla.abierto_en, tabla.id)
        )
        if device_id is not None:
            stmt = stmt.where(tabla.device_id == device_id)
        return [_to_entity(m) for m in (await self._session.execute(stmt)).scalars().all()]

    async def listar_pendientes_de_notificar(self, desde: datetime, max_intentos: int) -> list[IncidenteOperativo]:
        """HU-54: mismo criterio que las alertas (HU-53). El SIN_DATOS se abre con
        `abierto_en = último reporte + umbral`, que puede quedar horas atrás si
        el vigilante lo detecta tarde (backend caído); `created_at` es cuándo se
        registró de verdad y es lo que decide si el aviso sigue siendo útil."""
        stmt = select(IncidenteOperativoModel).where(
            IncidenteOperativoModel.resuelto_en.is_(None),
            IncidenteOperativoModel.notificado_en.is_(None),
            IncidenteOperativoModel.notificacion_intentos < max_intentos,
            or_(
                IncidenteOperativoModel.created_at >= desde,
                IncidenteOperativoModel.abierto_en >= desde,
            ),
        )
        return [_to_entity(m) for m in (await self._session.execute(stmt)).scalars().all()]

    async def listar_reintentos_pendientes(self, desde: datetime, max_intentos: int) -> list[IncidenteOperativo]:
        """HU-52 esc. 2: mismo criterio que las alertas (intentos fallidos con
        reintentos por hacer, registrados desde `desde`)."""
        stmt = select(IncidenteOperativoModel).where(
            IncidenteOperativoModel.notificado_en.is_(None),
            IncidenteOperativoModel.notificacion_intentos > 0,
            IncidenteOperativoModel.notificacion_intentos < max_intentos,
            IncidenteOperativoModel.created_at >= desde,
        )
        return [_to_entity(m) for m in (await self._session.execute(stmt)).scalars().all()]

    async def marcar_notificado(self, incidente_id: UUID, cuando: datetime) -> None:
        model = await self._modelo(incidente_id)
        model.notificado_en = cuando
        model.notificacion_intentos = (model.notificacion_intentos or 0) + 1
        await self._session.flush()

    async def registrar_rebote(self, incidente_id: UUID) -> int | None:
        """HU-52 esc. 2: como en las alertas; aquí el envío ya contó su intento."""
        model = await self._session.get(IncidenteOperativoModel, incidente_id)
        if model is None:
            return None
        model.notificado_en = None
        await self._session.flush()
        return model.notificacion_intentos or 0

    async def registrar_intento_fallido(self, incidente_id: UUID) -> int:
        model = await self._modelo(incidente_id)
        model.notificacion_intentos = (model.notificacion_intentos or 0) + 1
        await self._session.flush()
        return model.notificacion_intentos
