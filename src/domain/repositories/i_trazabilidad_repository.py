from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime
from uuid import UUID

from src.domain.entities.registro_trazabilidad import RegistroTrazabilidad


class ITrazabilidadRepository(ABC):
    @abstractmethod
    async def agregar(self, registro: RegistroTrazabilidad) -> RegistroTrazabilidad: ...

    @abstractmethod
    async def marcar_corrupto(self, registro_id: UUID) -> None: ...

    @abstractmethod
    async def marcar_posteriores_como_afectados(self, ids: list[UUID]) -> None: ...

    @abstractmethod
    async def esta_marcado_corrupto(self, registro_id: UUID) -> bool:
        """BE-006: si el registro ya fue aislado como corrupto."""

    @abstractmethod
    async def obtener_ultimo_eslabon(self, chain_id: str) -> tuple[str, int]:
        """Devuelve (hash_actual, chain_seq) del último registro de esa
        cadena, o (GENESIS_HASH, 0) si la cadena aún no tiene registros.

        Para PostgreSQL, serializa la sección crítica lectura-luego-escritura
        con un candado consultivo derivado de chain_id (HU-25 criterio 3):
        cadenas distintas no se bloquean entre sí."""
        ...

    async def bloquear_cadena(self, chain_id: str) -> None:
        """HU-25/HU-27: toma el candado de la cadena `chain_id` hasta el fin de
        la transacción, el mismo que toma `obtener_ultimo_eslabon`.

        Todo camino que actualiza la fila de una alerta y después encadena un
        eslabón en la cadena de su dispositivo debe tomarlo ANTES del UPDATE:
        así sigue el orden de la ingesta (candado de la cadena, luego fila de
        la alerta) y dos transacciones nunca se esperan en sentido inverso
        (deadlock en PostgreSQL). Por defecto no hace nada (repositorios en
        memoria y SQLite, que serializan con el candado de proceso)."""
        return None

    @abstractmethod
    def iterar_todos_ordenados(self, chain_id: str | None = None) -> AsyncIterator[RegistroTrazabilidad]:
        """BE-019: mismo orden que listar_todos_ordenados, sin materializarlo."""

    @abstractmethod
    async def listar_todos_ordenados(self, chain_id: str | None = None) -> list[RegistroTrazabilidad]:
        """Sin chain_id: todos los registros, orden global de inserción
        (para una verificación que recorre todas las cadenas a la vez). Con
        chain_id: solo esa cadena, en orden de chain_seq (HU-26)."""
        ...

    @abstractmethod
    async def buscar_por_payload(
        self, tipo_evento: str, clave: str, valor: str
    ) -> RegistroTrazabilidad | None:
        """HU-28: primer eslabón de `tipo_evento` cuyo payload[clave] == valor."""
        ...

    @abstractmethod
    async def listar(
        self,
        tipo_evento: str | None = None,
        device_id: str | None = None,
        chain_id: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
        limite: int = 100,
        offset: int = 0,
    ) -> list[RegistroTrazabilidad]: ...

    async def ultimo_de_tipo(self, chain_id: str, tipo_evento: str) -> RegistroTrazabilidad | None:
        """Eslabón más reciente (por chain_seq) de `tipo_evento` en la cadena."""
        raise NotImplementedError

    async def contar(
        self,
        device_id: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
    ) -> int:
        """HU-38 esc. 3: total de eslabones que `listar()` devolvería con los
        mismos filtros y sin límite (el PDF declara el recorte con él)."""
        raise NotImplementedError

    async def listar_cadenas(self) -> list[dict]:
        """HU-26: [{chain_id, total_registros, ultimo_registro_en}] por cadena."""
        raise NotImplementedError

