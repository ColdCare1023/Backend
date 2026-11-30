from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from src.application.use_cases.resumen_periodo import resumen_del_periodo
from src.application.use_cases.ubicacion_periodo import equipos_del_periodo
from src.application.use_cases.vigilar_sin_datos import N_INTERVALOS_SIN_DATOS
from src.domain.entities.alerta_termica import AlertaTermica
from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.entities.registro_trazabilidad import RegistroTrazabilidad
from src.domain.repositories.i_accion_correctiva_repository import IAccionCorrectivaRepository
from src.domain.repositories.i_alerta_repository import IAlertaRepository
from src.domain.repositories.i_device_repository import IDeviceRepository
from src.domain.repositories.i_estado_nodo_repository import IEstadoNodoRepository
from src.domain.repositories.i_incidente_repository import IIncidenteRepository
from src.domain.repositories.i_lectura_repository import ILecturaRepository
from src.domain.repositories.i_reporte_repository import IReporteRepository
from src.domain.repositories.i_trazabilidad_repository import ITrazabilidadRepository

# Tope de filas de los LISTADOS de detalle del JSON (lecturas, alertas y
# registros de trazabilidad).
#
# Existe por memoria: 10.000 lecturas + 10.000 alertas + 10.000 registros de
# trazabilidad convertidos a objetos de respuesta ocupan ~43 MB, y serializarlos
# a JSON llega a un pico de ~81 MB. La instancia de Railway tiene 512 MB
# compartidos con el modelo Random Forest, el pool de conexiones y las colas SSE.
#
# HU-38: el tope ya NO afecta al resumen. A 10 s de cadencia un mes son
# ~268.000 lecturas; totales, mín/máx/media, fuera de rango, tiempo en rango,
# curva, brechas, alertas, acciones e integridad se calculan con agregados SQL
# sobre el periodo completo (`resumen_periodo.py`), y el CSV completo se
# transmite fila a fila (GET /api/reportes/bpa/csv). Solo el detalle por fila
# del JSON queda recortado, y lo declaran las banderas `*_truncadas`.
LIMITE_REGISTROS_REPORTE = 10_000


@dataclass(frozen=True, slots=True)
class ReporteBPA:
    device_id: str | None
    fecha_desde: datetime
    fecha_hasta: datetime
    lecturas: list[LecturaTermica]
    alertas: list[AlertaTermica]
    registros_trazabilidad: list[RegistroTrazabilidad]
    # Cada bandera indica que esa colección alcanzó el tope y quedó recortada:
    # hay más registros en el periodo de los que el reporte muestra.
    lecturas_truncadas: bool = False
    alertas_truncadas: bool = False
    trazabilidad_truncada: bool = False
    # Tope efectivamente aplicado. Lo declara el caso de uso y no el router:
    # es quien lo conoce, y así el valor informado nunca puede desviarse del
    # que se usó de verdad.
    limite_aplicado: int = LIMITE_REGISTROS_REPORTE
    # HU-51 esc. 4: ubicación e instalación vigentes en el periodo, por equipo
    # (las mismas que el PDF). Vacía si no hay catálogo de dispositivos.
    equipos: list[dict] = field(default_factory=list)
    # HU-38: resumen del periodo COMPLETO (agregados SQL). None solo si el
    # repositorio no ofrece agregados: entonces el resumen sale del detalle.
    resumen: dict | None = None

    @property
    def resumen_completo(self) -> bool:
        return self.resumen is not None

    @property
    def truncado(self) -> bool:
        return self.lecturas_truncadas or self.alertas_truncadas or self.trazabilidad_truncada


async def listar_detectando_truncamiento(consulta, **kwargs) -> tuple[list, bool]:
    """Ejecuta `consulta` pidiendo un registro de más que el tope.

    Si vuelve ese registro extra es que el periodo contiene más datos de los que
    caben; se descarta y se devuelve la bandera. Pedir uno de más es mucho más
    barato que un `COUNT(*)` sobre la serie temporal completa, y es todo lo que
    hace falta para poder DECLARAR el recorte.
    """
    limite = kwargs.pop("limite", LIMITE_REGISTROS_REPORTE)
    registros = await consulta(limite=limite + 1, **kwargs)
    if len(registros) > limite:
        return registros[:limite], True
    return registros, False


class ExportarReporteBPAUseCase:
    """RF-13: reporte exportable con soporte documental de Buenas Prácticas de
    Almacenamiento (historial térmico, alertas y trazabilidad del periodo)."""

    def __init__(
        self,
        lectura_repository: ILecturaRepository,
        alerta_repository: IAlertaRepository,
        trazabilidad_repository: ITrazabilidadRepository,
        reporte_repository: IReporteRepository,
        device_repository: IDeviceRepository | None = None,
        nombre_de_usuario: Callable[[UUID], Awaitable[str | None]] | None = None,
        accion_repository: IAccionCorrectivaRepository | None = None,
        incidente_repository: IIncidenteRepository | None = None,
        estado_nodo_repository: IEstadoNodoRepository | None = None,
        n_intervalos_sin_datos: int = N_INTERVALOS_SIN_DATOS,
    ) -> None:
        self._accion_repository = accion_repository
        self._incidente_repository = incidente_repository
        self._estado_nodo_repository = estado_nodo_repository
        self._n_intervalos_sin_datos = n_intervalos_sin_datos
        self._lectura_repository = lectura_repository
        self._alerta_repository = alerta_repository
        self._trazabilidad_repository = trazabilidad_repository
        self._reporte_repository = reporte_repository
        self._device_repository = device_repository
        self._nombre_de_usuario = nombre_de_usuario

    async def execute(
        self,
        usuario_id: UUID,
        fecha_desde: datetime,
        fecha_hasta: datetime,
        device_id: str | None = None,
    ) -> ReporteBPA:
        # RF-13: las tres colecciones se ciñen al mismo periodo. Antes solo las
        # lecturas se acotaban, así que el reporte de un mes se acompañaba de
        # las alertas y la trazabilidad de todo el histórico.
        lecturas, lecturas_truncadas = await listar_detectando_truncamiento(
            self._lectura_repository.listar,
            device_id=device_id, desde=fecha_desde, hasta=fecha_hasta,
        )
        # HU-38 esc. 3: el listado se ancla en la hora de captura, igual que
        # el conteo por nivel y las acciones correctivas.
        alertas, alertas_truncadas = await listar_detectando_truncamiento(
            self._alerta_repository.listar_del_periodo,
            device_id=device_id, desde=fecha_desde, hasta=fecha_hasta,
        )
        trazabilidad, trazabilidad_truncada = await listar_detectando_truncamiento(
            self._trazabilidad_repository.listar,
            device_id=device_id, desde=fecha_desde, hasta=fecha_hasta,
        )

        # HU-51 esc. 4: la misma reconstrucción que el PDF.
        equipos = (
            await equipos_del_periodo(
                self._device_repository, self._nombre_de_usuario, device_id, fecha_desde, fecha_hasta
            )
            if self._device_repository is not None
            else []
        )
        resumen = await resumen_del_periodo(
            lecturas=self._lectura_repository,
            alertas=self._alerta_repository,
            trazabilidad=self._trazabilidad_repository,
            device_id=device_id,
            desde=fecha_desde,
            hasta=fecha_hasta,
            equipos=equipos,
            catalogo_disponible=self._device_repository is not None,
            acciones=self._accion_repository,
            incidentes=self._incidente_repository,
            estado_nodo=self._estado_nodo_repository,
            n_intervalos_sin_datos=self._n_intervalos_sin_datos,
        )

        await self._reporte_repository.registrar_exportacion(
            usuario_id=usuario_id,
            tipo_reporte="BPA",
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
        )

        return ReporteBPA(
            device_id=device_id,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            lecturas=lecturas,
            alertas=alertas,
            registros_trazabilidad=trazabilidad,
            lecturas_truncadas=lecturas_truncadas,
            alertas_truncadas=alertas_truncadas,
            trazabilidad_truncada=trazabilidad_truncada,
            limite_aplicado=LIMITE_REGISTROS_REPORTE,
            equipos=equipos,
            resumen=resumen,
        )
