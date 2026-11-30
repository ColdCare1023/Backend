"""HU-54: incidente SIN_DATOS persistente.

Un nodo que deja de reportar no produce lecturas, así que ninguna regla de la
ingesta puede detectarlo: hace falta alguien que mire el reloj. La tarea
periódica del backend (`interface/tareas.py`) ejecuta este caso de uso cada
pocos segundos:

- abre un incidente cuando el silencio del nodo alcanza N x su intervalo de
  captura (3 x 10 s = 30 s con el perfil inicial), con auditoría en la cadena del
  dispositivo y un aviso que se entrega DESPUÉS del COMMIT;
- lo resuelve cuando vuelven las lecturas (también lo hace la propia ingesta,
  ver `resolver_sin_datos_por_lectura`).

El incidente es operativo, no térmico: no pasa por `thermal_alerts` ni por la
IA. Un nodo que nunca reportó (recién dado de alta) no abre incidente: el
tablero lo muestra SIN_DATOS, pero no hay nada que avisar todavía.

D2 (banco local, 29-nov-2026): el silencio que abre el incidente es el
ocurrido con la ingesta escuchando (`escuchado`). Tras un reinicio del backend
o una caída del broker el nodo no tiene la culpa de que no llegaran lecturas, y
la sesión persistente las entrega en cuanto el consumidor vuelve a conectar.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.domain.repositories.i_device_repository import IDeviceRepository
from src.domain.repositories.i_incidente_repository import (
    TIPO_SIN_DATOS,
    IIncidenteRepository,
    IncidenteOperativo,
)
from src.domain.repositories.i_lectura_repository import ILecturaRepository
from src.domain.value_objects.intervalo_reporte import INTERVALO_REPORTE_POR_DEFECTO

# Ciclos perdidos tolerados antes de declarar SIN_DATOS: una reconexión breve
# no dispara la alarma (HU-33/HU-54).
N_INTERVALOS_SIN_DATOS = 3
# HU-54 (revisión de D2): cuánto tiempo, como mucho, se excusa al nodo porque la
# ingesta MQTT no escuchaba (o estaba en la gracia de reconexión) con el backend
# en marcha. Pasado el tope, el SIN_DATOS se abre igual, marcado con
# CAUSA_INGESTA_SIN_ESCUCHAR: una ingesta caída no puede dejar la cadena de frío
# sin vigilar en silencio. 180 s = gracia de reconexión del nodo (70 s) más un
# corte del broker de unos 110 s. Pendiente de decisión de producto
# (SIN_DATOS_TOPE_SIN_INGESTA_SEGUNDOS).
TOPE_SIN_INGESTA_SEGUNDOS = 180
CAUSA_INGESTA_SIN_ESCUCHAR = "ingesta_mqtt_sin_escuchar"


def umbral_sin_datos(intervalo_segundos: int | None, n_intervalos: int = N_INTERVALOS_SIN_DATOS) -> int:
    return n_intervalos * (intervalo_segundos or INTERVALO_REPORTE_POR_DEFECTO)


def _como_utc(instante: datetime | None) -> datetime | None:
    if instante is None:
        return None
    return instante if instante.tzinfo else instante.replace(tzinfo=timezone.utc)


def _iso(instante: datetime | None) -> str | None:
    return _como_utc(instante).isoformat() if instante is not None else None


@dataclass(frozen=True, slots=True)
class AvisoSinDatos:
    """Aviso pendiente de un incidente operativo recién abierto (SIN_DATOS y,
    HU-44, monitoreo suspendido o excursión no verificada). Se entrega al
    despachador después del COMMIT, igual que `AvisoExcursion`."""

    incidente_id: UUID
    device_id: str
    abierto_en: datetime
    ultimo_reporte_en: datetime | None
    umbral_segundos: int
    tipo: str = TIPO_SIN_DATOS
    detalle: dict | None = None
    # HU-54 (D7): cuándo lo detectó de verdad el backend (`abierto_en` es
    # «último reporte + umbral»). None en los incidentes de HU-44.
    detectado_real_en: datetime | None = None


@dataclass(frozen=True, slots=True)
class CambioIncidente:
    incidente: IncidenteOperativo
    tipo: str  # "abierto" | "resuelto"

    def como_evento_sse(self) -> dict:
        return {
            "id": str(self.incidente.id),
            "device_id": self.incidente.device_id,
            "tipo": self.incidente.tipo,
            "estado": "activo" if self.tipo == "abierto" else "resuelto",
            "detectado_en": self.incidente.abierto_en.isoformat(),
            "ultimo_reporte_en": (
                self.incidente.ultimo_reporte_en.isoformat() if self.incidente.ultimo_reporte_en else None
            ),
            "umbral_silencio_segundos": self.incidente.umbral_segundos,
            "recuperado_en": self.incidente.resuelto_en.isoformat() if self.incidente.resuelto_en else None,
            "detalle": self.incidente.detalle,
            # HU-54 (D7), aditivos: `detectado_en` sigue siendo «último reporte
            # + umbral»; estos dan la hora real y el inicio estimado del hueco.
            "detectado_real_en": _iso(self.incidente.detectado_real_en),
            "ausencia_estimada_desde": _iso(self.incidente.ausencia_estimada_desde),
        }


async def resolver_incidente(
    incidentes: IIncidenteRepository,
    auditoria: AuditarAccionCriticaUseCase,
    abierto: IncidenteOperativo,
    cuando: datetime,
) -> CambioIncidente:
    resuelto = await incidentes.resolver(abierto.id, cuando)
    duracion = (cuando - _como_utc(abierto.abierto_en)).total_seconds()
    await auditoria.execute(
        usuario_id=None,
        accion=f"{abierto.tipo.upper()}_RESUELTO",
        recurso=f"incidentes/{abierto.id}",
        detalle={
            "incidente_id": str(abierto.id),
            "abierto_en": _como_utc(abierto.abierto_en).isoformat(),
            "resuelto_en": cuando.isoformat(),
            "duracion_s": round(max(duracion, 0.0), 1),
        },
        ip_origen=None,
        device_id=abierto.device_id,
    )
    return CambioIncidente(resuelto, "resuelto")


async def resolver_sin_datos_por_lectura(
    incidentes: IIncidenteRepository,
    auditoria: AuditarAccionCriticaUseCase,
    device_id: str,
    recibida_en: datetime,
) -> CambioIncidente | None:
    """Una lectura del nodo cierra el incidente abierto en la misma transacción
    que la persiste: no espera a la siguiente pasada de la tarea periódica."""
    abierto = await incidentes.abierto(device_id)
    if abierto is None:
        return None
    return await resolver_incidente(incidentes, auditoria, abierto, _como_utc(recibida_en))


# Segundos entre dos instantes con la ingesta del backend escuchando.
SegundosEscuchando = Callable[[datetime, datetime], float]


class VigilarSinDatosUseCase:
    def __init__(
        self,
        device_repository: IDeviceRepository,
        lectura_repository: ILecturaRepository,
        incidente_repository: IIncidenteRepository,
        auditoria: AuditarAccionCriticaUseCase,
        n_intervalos: int = N_INTERVALOS_SIN_DATOS,
        escuchado: SegundosEscuchando | None = None,
        tope_sin_escuchar_s: float | None = None,
        observando_desde: datetime | None = None,
    ) -> None:
        self._dispositivos = device_repository
        self._lecturas = lectura_repository
        self._incidentes = incidente_repository
        self._auditoria = auditoria
        self._n = n_intervalos
        # None: todo el silencio cuenta (sin una ingesta que vigilar, p. ej. en
        # las pruebas del caso de uso).
        self._escuchado = escuchado
        # Con `escuchado`: el tope de tiempo sin escuchar que se excusa, medido
        # desde que el backend observa (`observando_desde`, su primera pasada)
        # y no desde la última lectura: un reinicio largo del backend no lo agota.
        self._tope = tope_sin_escuchar_s
        self._observando_desde = _como_utc(observando_desde)
        self.avisos_pendientes: list[AvisoSinDatos] = []

    async def execute(self, ahora: datetime | None = None) -> list[CambioIncidente]:
        ahora = _como_utc(ahora) or datetime.now(tz=timezone.utc)
        cambios: list[CambioIncidente] = []
        for dispositivo in await self._dispositivos.listar():
            abierto = await self._incidentes.abierto(dispositivo["id"])
            if not dispositivo.get("activo", True):
                # Un nodo dado de baja deja de reportar a propósito.
                if abierto is not None:
                    cambios.append(await resolver_incidente(self._incidentes, self._auditoria, abierto, ahora))
                continue
            if dispositivo.get("rotacion_por_compromiso"):
                # HU-44: la telemetría está retenida a propósito; el incidente es
                # «monitoreo_suspendido» (abierto al rotar), no un SIN_DATOS.
                continue
            ultima = await self._lecturas.ultima_recibida_por_device(dispositivo["id"])
            if ultima is None:
                continue
            ultimo_reporte = _como_utc(ultima.received_at or ultima.timestamp)
            umbral = umbral_sin_datos(dispositivo.get("intervalo_reporte_segundos"), self._n)
            silencio = (ahora - ultimo_reporte).total_seconds()
            # Solo el silencio con la ingesta escuchando abre el incidente; el
            # cierre sigue mirando la última lectura real, para que arrancar no
            # dé por resuelto un SIN_DATOS legítimo anterior al reinicio.
            atribuible = silencio if self._escuchado is None else min(silencio, self._escuchado(ultimo_reporte, ahora))
            detalle = None
            if atribuible < umbral <= silencio and abierto is None:
                sin_escuchar = self._sin_escuchar(ultimo_reporte, ahora)
                if sin_escuchar is not None and sin_escuchar >= self._tope:
                    # La ingesta lleva el tope sin escuchar: se avisa igual, sin
                    # culpar al nodo (la causa probable es el backend o el broker).
                    atribuible = silencio
                    detalle = {"causa_probable": CAUSA_INGESTA_SIN_ESCUCHAR, "segundos_sin_escuchar": round(sin_escuchar)}
            if atribuible >= umbral and abierto is None:
                cambios.append(await self._abrir(dispositivo, ultimo_reporte, umbral, ahora, atribuible, detalle))
            elif silencio < umbral and abierto is not None:
                cambios.append(await resolver_incidente(self._incidentes, self._auditoria, abierto, ultimo_reporte))
        return cambios

    def _sin_escuchar(self, ultimo_reporte: datetime, ahora: datetime) -> float | None:
        """Segundos con el backend observando, desde la última lectura del nodo,
        en que la ingesta no escuchaba (o estaba en la gracia de reconexión)."""
        if self._escuchado is None or self._tope is None:
            return None
        desde = max(ultimo_reporte, self._observando_desde or ultimo_reporte)
        return max((ahora - desde).total_seconds() - self._escuchado(desde, ahora), 0.0)

    async def _abrir(
        self, dispositivo: dict, ultimo_reporte: datetime, umbral: int, ahora: datetime, escuchado_s: float,
        detalle: dict | None = None,
    ) -> CambioIncidente:
        # `abierto_en` conserva su contrato (último reporte + umbral: lo usan el
        # tablero, el reporte HU-38 y la recuperación de avisos). D7: la hora
        # real de detección y el inicio estimado del hueco (la lectura que no
        # llegó) se guardan aparte para medir la latencia de detección.
        detectado = ultimo_reporte + timedelta(seconds=umbral)
        intervalo = dispositivo.get("intervalo_reporte_segundos") or INTERVALO_REPORTE_POR_DEFECTO
        ausencia_desde = ultimo_reporte + timedelta(seconds=intervalo)
        incidente = await self._incidentes.abrir(
            dispositivo["id"], detectado, ultimo_reporte, umbral, detalle=detalle,
            detectado_real_en=ahora, ausencia_estimada_desde=ausencia_desde,
        )
        latido = _como_utc(dispositivo.get("ultimo_latido_en"))
        await self._auditoria.execute(
            usuario_id=None,
            accion="SIN_DATOS_DETECTADO",
            recurso=f"incidentes/{incidente.id}",
            detalle={
                "incidente_id": str(incidente.id),
                "ultimo_reporte_en": ultimo_reporte.isoformat(),
                "umbral_s": umbral,
                "intervalo_s": dispositivo.get("intervalo_reporte_segundos"),
                "detectado_real_en": ahora.isoformat(),
                "ausencia_estimada_desde": ausencia_desde.isoformat(),
                "silencio_al_detectar_s": round((ahora - ultimo_reporte).total_seconds(), 1),
                # D2: la parte de ese silencio con la ingesta escuchando.
                "silencio_escuchado_s": round(escuchado_s, 1),
                # Revisión de D2: abierto por tope con la ingesta sin escuchar.
                "causa_probable": (detalle or {}).get("causa_probable"),
                # Un latido posterior a la última lectura: el nodo vive pero
                # no entrega lecturas (sensor, cola o ACK), no está apagado.
                "nodo_con_latido": bool(latido and latido > ultimo_reporte),
            },
            ip_origen=None,
            device_id=dispositivo["id"],
        )
        self.avisos_pendientes.append(
            AvisoSinDatos(
                incidente_id=incidente.id, device_id=dispositivo["id"], abierto_en=detectado,
                ultimo_reporte_en=ultimo_reporte, umbral_segundos=umbral, detalle=detalle,
                detectado_real_en=ahora,
            )
        )
        return CambioIncidente(incidente, "abierto")
