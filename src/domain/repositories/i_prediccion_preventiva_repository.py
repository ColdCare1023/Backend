from abc import ABC, abstractmethod
from datetime import datetime
from uuid import UUID

from src.domain.entities.prediccion_preventiva import PrediccionPreventiva


class IPrediccionPreventivaRepository(ABC):
    @abstractmethod
    async def agregar(self, prediccion: PrediccionPreventiva) -> PrediccionPreventiva: ...

    @abstractmethod
    async def listar(
        self,
        device_id: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
        limite: int = 100,
    ) -> list[PrediccionPreventiva]: ...

    @abstractmethod
    async def obtener_por_lectura(self, lectura_id: UUID) -> PrediccionPreventiva | None:
        """HU-18 esc. 4: la predicción registrada para una lectura (la última, si
        hubiera más de una), para mostrarla en su evidencia."""
