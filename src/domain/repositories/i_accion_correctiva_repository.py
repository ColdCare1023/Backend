from abc import ABC, abstractmethod
from datetime import datetime
from uuid import UUID

from src.domain.entities.accion_correctiva import AccionCorrectiva


class IAccionCorrectivaRepository(ABC):
    @abstractmethod
    async def agregar(self, accion: AccionCorrectiva) -> AccionCorrectiva: ...

    @abstractmethod
    async def listar_por_alerta(self, alert_id) -> list[AccionCorrectiva]: ...

    async def listar_por_alertas(self, alert_ids: list[UUID]) -> list[AccionCorrectiva]:
        acciones: list[AccionCorrectiva] = []
        for alert_id in alert_ids:
            acciones.extend(await self.listar_por_alerta(alert_id))
        return acciones

    async def listar_por_periodo_de_alertas(
        self, device_id: str | None, desde: datetime | None, hasta: datetime | None
    ) -> list[tuple[AccionCorrectiva, str]] | None:
        """HU-38 esc. 3: acciones de TODAS las alertas del periodo (mismo filtro
        que `IAlertaRepository.listar_del_periodo`: hora de captura de la
        lectura inicial de la alerta), sin tope, con el `device_id` de su
        alerta. None si el repositorio no lo soporta."""
        return None

    @abstractmethod
    async def obtener_por_id(self, accion_id: UUID) -> AccionCorrectiva | None: ...
