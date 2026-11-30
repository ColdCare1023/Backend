from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime
from uuid import UUID

from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.entities.serie_termica import BucketSerie, ResumenSerie, TramoFallaSensor


class ILecturaRepository(ABC):
    @abstractmethod
    async def agregar(self, lectura: LecturaTermica) -> LecturaTermica: ...

    async def agregar_si_no_existe(self, lectura: LecturaTermica) -> tuple[LecturaTermica, bool]:
        """HU-11/HU-22: inserta la lectura o, si otra transacción ya insertó la
        misma identidad, devuelve esa. (lectura, True) solo si la creó esta."""
        return await self.agregar(lectura), True

    @abstractmethod
    async def obtener_por_id(self, lectura_id: UUID) -> LecturaTermica | None: ...

    @abstractmethod
    async def listar(
        self,
        device_id: str | None = None,
        nivel_riesgo: str | None = None,
        estado_conectividad: str | None = None,
        riesgo_efectivo: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
        limite: int = 100,
        offset: int = 0,
    ) -> list[LecturaTermica]: ...

    @abstractmethod
    async def listar_recientes_por_device(
        self,
        device_id: str,
        limite: int,
        solo_dispositivo: bool = True,
        hasta: datetime | None = None,
        desde: datetime | None = None,
    ) -> list[LecturaTermica]:
        """Las `limite` lecturas más recientes por captura (orden descendente).
        Con `hasta`, solo las capturadas ANTES de ese instante (timestamp <
        hasta): HU-17, las features de la lectura t no pueden ver lecturas
        posteriores, que sí existen cuando el nodo reenvía su buffer. Con
        `desde`, solo las capturadas en ese instante o después (timestamp >=
        desde): el modelo preventivo pide su historial por alcance temporal,
        no por cantidad, para que la cadencia del nodo no lo recorte."""
        ...

    @abstractmethod
    async def obtener_por_device_y_timestamp(
        self, device_id: str, timestamp: datetime
    ) -> LecturaTermica | None:
        """Deduplicación/idempotencia de compatibilidad (RF-07): localiza una
        lectura ya persistida para el mismo dispositivo y el mismo instante
        exacto. Usada cuando el payload no trae boot_id/seq_no (firmware
        anterior); ver obtener_por_device_boot_seq() para la clave preferida."""
        ...

    @abstractmethod
    async def obtener_por_device_boot_seq(
        self, device_id: str, boot_id: int, seq_no: int
    ) -> LecturaTermica | None:
        """HU-11: idempotencia real por identidad lógica de la lectura
        (device_id+boot_id+seq_no) — clave preferida sobre
        obtener_por_device_y_timestamp cuando el payload la declara."""
        ...

    async def listar_por_device_y_periodo(
        self, device_id: str, desde: datetime, hasta: datetime
    ) -> list[LecturaTermica]:
        """HU-37 esc. 2: TODAS las lecturas del dispositivo (de cualquier
        origen) con `timestamp` o `timestamp_estimado` en [desde, hasta], sin
        límite ni filtro, para contrastar cada fila con su eslabón
        LECTURA_TERMICA. No abstracto: un doble de pruebas que no lo necesite
        sigue siendo instanciable."""
        raise NotImplementedError

    async def listar_sincronizadas_con_uptime(self, device_id: str, boot_ids: set[int]) -> list[LecturaTermica]:
        """HU-37 esc. 2: lecturas `synced` con uptime_ms de esos arranques, las
        candidatas a ancla del reanclaje, para comprobar `timestamp_estimado`.
        No abstracto, por la misma razón."""
        raise NotImplementedError

    async def estadisticas_periodo(
        self,
        device_id: str | None,
        desde: datetime | None,
        hasta: datetime | None,
        minimo_celsius: float,
        maximo_celsius: float,
    ) -> dict | None:
        """HU-38: agregados de TODO el periodo (no de una muestra recortada):
        total de lecturas, con temperatura interna, en rango, mín/máx/promedio
        y lecturas por riesgo efectivo. None si el repositorio no lo soporta
        (el llamador calcula sobre las lecturas que ya tiene)."""
        return None

    # ── HU-38: resumen completo del reporte (agregados SQL, sin tope) ─────
    # No abstractos: None significa «no soportado» y el reporte lo declara.

    async def estadisticas_por_equipo(
        self, device_id: str | None, desde: datetime, hasta: datetime, minimo_celsius: float, maximo_celsius: float
    ) -> list[dict] | None:
        """Los agregados de `estadisticas_periodo`, uno por equipo."""
        return None

    async def tiempo_en_rango(
        self,
        device_id: str,
        desde: datetime,
        hasta: datetime,
        minimo_celsius: float,
        maximo_celsius: float,
        cobertura_maxima_segundos: int,
    ) -> dict | None:
        """Segundos dentro y fuera del rango (`en_rango_segundos`,
        `fuera_segundos`), ponderados por la duración de cada lectura."""
        return None

    async def serie_reporte(
        self, device_id: str | None, desde: datetime, hasta: datetime, bucket_segundos: int
    ) -> list[dict] | None:
        """Media, mínimo y máximo por equipo e intervalo del periodo."""
        return None

    def iterar_periodo(
        self, device_id: str | None, desde: datetime, hasta: datetime, lote: int = 1000
    ) -> AsyncIterator[LecturaTermica]:
        """Todas las lecturas del periodo en orden cronológico, por lotes."""
        raise NotImplementedError

    # ── HU-31 / HU-36: serie agregada ─────────────────────────────────────
    # No abstractos: una implementación que no los necesite (p. ej. un doble
    # de pruebas) sigue siendo instanciable. La hora de cada lectura en la
    # serie es la de captura: `timestamp_estimado` si el backend la reancló,
    # `timestamp` si no; las lecturas `unsynced` sin reanclar no tienen hora
    # de captura y quedan fuera de los intervalos (se cuentan aparte).

    async def contar(
        self,
        device_id: str | None = None,
        nivel_riesgo: str | None = None,
        estado_conectividad: str | None = None,
        riesgo_efectivo: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
    ) -> int:
        """Total de filas que `listar()` devolvería con los mismos filtros y
        sin límite (la interfaz avisa del recorte con él)."""
        raise NotImplementedError

    async def agregar_serie(
        self, device_id: str, desde: datetime, hasta: datetime, bucket_segundos: int
    ) -> list[BucketSerie]:
        """Intervalos alineados a múltiplos de `bucket_segundos` (época UNIX)
        con al menos una lectura del nodo con hora; los vacíos no se devuelven."""
        raise NotImplementedError

    async def resumir_periodo(self, device_id: str, desde: datetime, hasta: datetime) -> ResumenSerie:
        raise NotImplementedError

    async def detectar_huecos(
        self, device_id: str, desde: datetime, hasta: datetime, umbral_segundos: int, limite: int | None
    ) -> list[tuple[datetime, datetime]]:
        """Pares (lectura anterior, lectura siguiente) separados por más de
        `umbral_segundos`, en orden cronológico, como mucho `limite` (None:
        todos, para el reporte HU-38)."""
        raise NotImplementedError

    async def tramos_falla_sensor(
        self, device_id: str | None, desde: datetime, hasta: datetime
    ) -> list[TramoFallaSensor]:
        """HU-38 esc. 3: tramos de lecturas consecutivas del nodo con un sensor
        en falla (magnitud nula), por dispositivo y sensor, en orden
        cronológico y sin tope."""
        raise NotImplementedError

    async def fallas_sensor_sin_hora(
        self, device_id: str | None, desde: datetime, hasta: datetime
    ) -> list[TramoFallaSensor]:
        """HU-38 esc. 3: lecturas `unsynced` sin reanclar con un sensor en
        falla, que `tramos_falla_sensor` no puede ubicar en la serie. Una fila
        por dispositivo y sensor; `desde`/`hasta` son horas de LLEGADA."""
        raise NotImplementedError

    async def contar_lecturas_con_falla_sensor(
        self, device_id: str | None, desde: datetime, hasta: datetime
    ) -> int:
        """HU-38 esc. 3: lecturas distintas del nodo con al menos una magnitud
        nula, con o sin hora de captura. Una falla del SHT31 deja nulas dos
        magnitudes y aparece en dos tramos: aquí cuenta una sola vez."""
        raise NotImplementedError

    async def ultima_hora_de_captura(self, device_id: str) -> datetime | None:
        """Hora de captura más reciente persistida del nodo (HU-48: los
        pendientes en LittleFS son posteriores a ella)."""
        raise NotImplementedError
