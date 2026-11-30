import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.application.use_cases.gestionar_dispositivos import (
    OPERACION_BROKER_APROVISIONAR,
    OPERACION_BROKER_EXPULSAR_SESION,
    OPERACION_BROKER_RETIRAR,
    ActualizarIntervaloReporteUseCase,
    ActualizarResponsableDispositivoUseCase,
    ActualizarSensoresHabilitadosUseCase,
    ActualizarUbicacionYMetadatosInstalacionUseCase,
    ConfirmarOperacionBrokerUseCase,
    ConsultarEstadoCalibracionUseCase,
    ConsultarHistorialConfiguracionUseCase,
    DarDeBajaDispositivoUseCase,
    RegistrarAltaDispositivoUseCase,
    RegistrarCalibracionUseCase,
    RegistrarOperacionCredencialUseCase,
    RegistrarResultadoBrokerUseCase,
    RegistrarSincronizacionBrokerUseCase,
    RevocarCredencialDispositivoUseCase,
    RotarCredencialDispositivoUseCase,
)
from src.application.use_cases.prueba_posesion import espera_prueba, mensaje_desafio, preparar_desafio
from src.application.use_cases.registrar_estado_nodo import (
    BRECHAS_EN_ESTADO_OPERATIVO,
    construir_vista_buffer,
)
from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.application.use_cases.registrar_lectura_termica import credencial_revocada
from src.application.use_cases.retencion_compromiso import abrir_monitoreo_suspendido
from src.application.use_cases.vigilar_sin_datos import umbral_sin_datos
from src.domain.exceptions import DomainError, RecursoNoEncontradoError
from src.domain.repositories.i_incidente_repository import (
    TIPO_COLISION_CLAVE,
    TIPO_EXCURSION_NO_VERIFICADA,
    TIPO_MONITOREO_SUSPENDIDO,
    TIPO_SENSOR_FAULT,
    IncidenteOperativo,
)
from src.domain.value_objects.device_id import PATRON_DEVICE_ID
from src.domain.value_objects.intervalo_reporte import INTERVALO_REPORTE_POR_DEFECTO
from src.domain.value_objects.resultado_auditoria import ResultadoAuditoria
from src.domain.value_objects.rol import Rol
from src.infrastructure.database.repositories.audit_log_repository import SQLAlchemyAuditLogRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.estado_nodo_repository import SQLAlchemyEstadoNodoRepository
from src.infrastructure.database.repositories.incidente_repository import SQLAlchemyIncidenteRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.trazabilidad_repository import (
    SQLAlchemyTrazabilidadRepository,
)
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.infrastructure.mqtt.broker_admin import BrokerAdmin, obtener_broker_admin
from src.infrastructure.mqtt.desafio_posesion import PublicadorDesafios, obtener_publicador_desafios
from src.infrastructure.security.password_hasher import verify_password_async
from src.interface.api.deps import DbSessionDep, SettingsDep, require_roles
from src.interface.api.mappers import buffer_to_response, nombre_visible
from src.interface.api.schemas import (
    BufferLittleFSResponse,
    CalibracionRequest,
    ConfirmarBrokerRequest,
    CredencialDispositivoResponse,
    DispositivoAltaRequest,
    DispositivoAltaResponse,
    DispositivoBajaRequest,
    DispositivoBajaResponse,
    DispositivoResponse,
    DispositivoResumenResponse,
    EstadoOperativoResponse,
    HistorialConfiguracionResponse,
    IncidenteOperativoResponse,
    InstalacionDispositivoRequest,
    IntervaloReporteRequest,
    ResponsableDispositivoRequest,
    RevocacionCredencialResponse,
    RevocarCredencialRequest,
    RotarCredencialRequest,
    SensoresHabilitadosRequest,
    SensorIoTResponse,
)
from src.interface.limitador_auditoria import LIMITE_AUDITORIA, auditar_suprimidos

router = APIRouter(prefix="/api/dispositivos", tags=["dispositivos"])

# BE-017: el segmento de ruta cumple el mismo patrón que el contrato del nodo.
DeviceIdRuta = Annotated[str, Path(pattern=PATRON_DEVICE_ID)]
logger = logging.getLogger("interface.api.dispositivos")


def get_broker_admin(settings: SettingsDep) -> BrokerAdmin:
    return obtener_broker_admin(settings)


def get_publicador_desafios(settings: SettingsDep) -> PublicadorDesafios:
    return obtener_publicador_desafios(settings)


async def _anotar_expulsion(session, device_id: str, motivo: str) -> None:
    """HU-44: se anota ANTES de expulsar: el LWT puede llegar antes de que
    termine la llamada a la API del broker."""
    await SQLAlchemyDeviceRepository(session).registrar_expulsion_sesion(
        device_id, motivo, datetime.now(tz=timezone.utc)
    )
    await session.commit()


# HU-44 esc. 2 con el broker administrado por API: el token nuevo va primero al
# nodo como relevo; el backend lo carga en el broker cuando el administrador
# confirma (con el token), no en la misma petición de la rotación.
MOTIVO_ESPERANDO_RELEVO = "esperando_relevo"


def _motivo_pendiente(broker: BrokerAdmin, resultado: bool | None) -> str:
    if resultado is False:
        return "api_broker_error"
    return "modo_manual" if broker.configurado else "api_broker_sin_configurar"


async def _registrar_resultado_broker(
    session,
    broker: BrokerAdmin,
    device_id: str,
    operacion: str,
    resultado: bool | None,
    actor_id,
    ip: str | None,
    *,
    origen: str,
    motivo_operacion: str | None = None,
    motivo: str | None = None,
) -> bool:
    """HU-44 Escenario 3: tras el COMMIT de la operación, deja persistente (y
    auditado) lo que el broker no confirmó. Devuelve True si quedó pendiente.

    HU-43 esc. 4: si la API del broker SÍ la confirmó, el resultado también
    queda auditado y encadenado (BROKER_OPERACION_SINCRONIZADA)."""
    motivo = motivo or _motivo_pendiente(broker, resultado)
    # HU-44 esc. 3: una sola columna de pendiente. Si el nuevo sustituye una
    # expulsión aún no hecha, el reemplazo se audita y encadena, y al confirmar
    # el nuevo se vuelve a exigir la expulsión (`_expulsion_adeudada`).
    reemplaza = (
        OPERACION_BROKER_EXPULSAR_SESION
        if resultado is not True
        and operacion != OPERACION_BROKER_EXPULSAR_SESION
        and await _expulsion_adeudada(session, device_id)
        else None
    )
    pendiente = await RegistrarResultadoBrokerUseCase(
        SQLAlchemyDeviceRepository(session), RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    ).execute(device_id, operacion, resultado, motivo, actor_id, reemplaza=reemplaza)
    if pendiente:
        detalle_pendiente = {"operacion": operacion, "motivo": motivo}
        if reemplaza:
            detalle_pendiente["reemplaza"] = reemplaza
        await AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        ).execute(
            usuario_id=actor_id,
            accion="BROKER_OPERACION_PENDIENTE",
            recurso=f"dispositivos/{device_id}/broker",
            detalle=detalle_pendiente,
            ip_origen=ip,
            device_id=device_id,
        )
        await session.commit()
    else:
        await _registrar_sincronizacion(session, device_id, operacion, True, actor_id, ip, origen, motivo_operacion)
    return pendiente


async def _expulsion_adeudada(session, device_id: str) -> bool:
    """HU-44 esc. 3: la sesión abierta de una credencial retirada sigue sin
    expulsarse: el pendiente es «expulsar_sesion», o el pendiente vigente lo
    reemplazó (su eslabón BROKER_OPERACION_PENDIENTE lo declara)."""
    dispositivo = await SQLAlchemyDeviceRepository(session).obtener(device_id)
    pendiente = (dispositivo or {}).get("broker_pendiente")
    if pendiente == OPERACION_BROKER_EXPULSAR_SESION:
        return True
    if not pendiente:
        return False
    ultimo = await SQLAlchemyTrazabilidadRepository(session).ultimo_de_tipo(device_id, "BROKER_OPERACION_PENDIENTE")
    return bool(ultimo and (ultimo.payload or {}).get("reemplaza") == OPERACION_BROKER_EXPULSAR_SESION)


async def _registrar_sincronizacion(
    session,
    device_id: str,
    operacion: str,
    exitosa: bool,
    actor_id,
    ip: str | None,
    origen: str,
    motivo_operacion: str | None = None,
) -> None:
    """HU-43 esc. 4 / HU-44 esc. 3: resultado de una llamada a la API del broker,
    con quién, qué operación, desde qué flujo (`origen`) y el motivo declarado.
    Eslabón propio en la cadena del dispositivo y fila de la bitácora (de solo
    anexado), también encadenada en esa cadena."""
    detalle: dict = {"operacion": operacion, "origen": origen}
    if motivo_operacion:
        detalle["motivo"] = motivo_operacion
    accion = await RegistrarSincronizacionBrokerUseCase(
        RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    ).execute(device_id, operacion, exitosa, actor_id, detalle)
    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=actor_id,
        accion=accion,
        recurso=f"dispositivos/{device_id}/broker",
        detalle=detalle,
        ip_origen=ip,
        device_id=device_id,
        resultado=ResultadoAuditoria.EXITOSO if exitosa else ResultadoAuditoria.FALLIDO,
    )
    await session.commit()


async def _registrar_expulsion(
    session,
    device_id: str,
    resultado: bool | None,
    actor_id,
    ip: str | None,
    origen: str,
    motivo_operacion: str | None = None,
) -> None:
    """Resultado de `desconectar_cliente`: True (cerrada o sin sesión abierta)
    queda como sincronizada; False, como fallida. None = sin API del broker
    configurada: no se intentó y no se inventa ningún resultado.

    HU-44 esc. 3: una expulsión exitosa resuelve también un «expulsar_sesion»
    que hubiera quedado pendiente (p. ej. de una revocación anterior); si no,
    la respuesta diría a la vez que la sesión se cerró y que sigue pendiente."""
    if resultado is None:
        return
    await _registrar_sincronizacion(
        session, device_id, OPERACION_BROKER_EXPULSAR_SESION, resultado, actor_id, ip, origen, motivo_operacion
    )
    if resultado is True:
        await RegistrarResultadoBrokerUseCase(
            SQLAlchemyDeviceRepository(session),
            RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session)),
        ).execute(device_id, OPERACION_BROKER_EXPULSAR_SESION, True, "", actor_id)
        await session.commit()


async def _marcar_expulsion_pendiente(
    session,
    broker: BrokerAdmin,
    device_id: str,
    actor_id,
    ip: str | None,
    origen: str,
    motivo_operacion: str | None = None,
) -> None:
    """HU-44 esc. 3: el broker no cerró la sesión abierta de un nodo cuya
    credencial se retiró. Además de la fila BROKER_OPERACION_FALLIDA, queda
    pendiente «expulsar_sesion» (visible y auditado) hasta que confirmarla la
    reintente con éxito. Solo un «retirar» pendiente (modo manual) se conserva:
    confirmarlo también vuelve a expulsar. Un «aprovisionar» ya no puede estar
    aquí: la revocación lo anula (`anular_aprovisionamiento_pendiente`)."""
    dispositivo = await SQLAlchemyDeviceRepository(session).obtener(device_id)
    if dispositivo is not None and dispositivo.get("broker_pendiente") == OPERACION_BROKER_RETIRAR:
        return
    await _registrar_resultado_broker(
        session, broker, device_id, OPERACION_BROKER_EXPULSAR_SESION, False, actor_id, ip,
        origen=origen, motivo_operacion=motivo_operacion,
    )


def _mensaje_revocacion(device_id: str, retirada: bool | None, cerrada: bool | None) -> str | None:
    """HU-44 esc. 3: instrucción cuando el broker no confirmó la revocación."""
    partes: list[str] = []
    if retirada is not True:
        causa = (
            "La API del broker no retiró la credencial: revise la instancia."
            if retirada is False
            else "Pendiente en el broker."
        )
        partes.append(
            f"{causa} Retire el usuario «{device_id}» en la consola de EMQX y confirme la operación en el "
            "sistema; al confirmar se vuelve a expulsar la sesión."
        )
    if cerrada is False:
        partes.append(
            "La API del broker no expulsó la sesión abierta del nodo."
            + (" Confirme la operación en el sistema para reintentar la expulsión." if retirada is True else "")
        )
    if not partes:
        return None
    partes.append("Mientras tanto, el backend rechaza y audita la telemetría del nodo y lo expulsa en cada intento.")
    return " ".join(partes)


def _mensaje_aprovisionar(
    device_id: str, resultado: bool | None, alta: bool = False, relevo_api: bool = False
) -> str | None:
    """Instrucción cuando el broker no aprovisionó el token por sí solo.

    En el alta el nodo aún no tiene token: se carga como `mqtt_token`. En una
    rotación el orden importa (IoT ADR-17): el token nuevo va PRIMERO al nodo
    como `mqtt_relevo` y después a la consola de EMQX; el nodo, rechazado con
    el viejo, entra con el relevo sin quedar fuera. El nodo prueba el relevo
    primero y, cuando el broker lo acepta, borra el token anterior."""
    if relevo_api:
        return (
            "Rotación en dos pasos (HU-44): 1) En el nodo (consola desbloqueada): "
            "`nvs set mqtt_relevo <token>`. 2) Confirme la operación en el sistema con este mismo token: "
            "el backend lo carga en el broker y expulsa la sesión; el nodo entra con el relevo y borra el "
            "token anterior. Hasta confirmar, el nodo sigue con el token vigente. El token no se mostrará de nuevo."
        )
    if resultado is True:
        return None
    causa = (
        "La API del broker no aceptó la credencial: revise la instancia."
        if resultado is False
        else "Pendiente en el broker."
    )
    if alta:
        pasos = (
            f"Cree el usuario «{device_id}» con este token en la autenticación de la instancia de EMQX "
            "(consola), cárguelo en el nodo con `nvs set mqtt_token` por la consola serie y confirme la "
            "operación en el sistema."
        )
    else:
        pasos = (
            "1) En el nodo (consola desbloqueada): `nvs set mqtt_relevo <token>`. "
            f"2) En la consola de EMQX: cambie la contraseña del usuario «{device_id}» por este token. "
            "3) Confirme la operación en el sistema: se expulsa la sesión, el nodo entra con el relevo "
            "y borra el token anterior."
        )
    return (
        f"{causa} {pasos} Hasta completarlo el nodo puede no conectar (sus lecturas quedan en LittleFS). "
        "El token no se mostrará de nuevo."
    )

# HU-43 Escenario 4: la HU pide "ADMINISTRADOR o TÉCNICO con permiso especial".
# Este backend no modela permisos granulares por usuario (solo RBAC por rol,
# ver rbac.py), así que se restringe a ADMINISTRADOR — documentado como
# simplificación deliberada en 08_hu43_47_ota_y_cierre.md.
router_dep = require_roles(Rol.ADMINISTRADOR)

# HU-30: la calibración la certifica el responsable técnico farmacéutico, no
# solo el administrador del sistema.
_roles_calibracion = require_roles(Rol.FARMACEUTICO, Rol.ADMINISTRADOR)


@router.get("", response_model=list[DispositivoResponse])
async def listar_dispositivos(session: DbSessionDep, _admin=Depends(router_dep)) -> list[DispositivoResponse]:
    repositorio = SQLAlchemyDeviceRepository(session)
    return [DispositivoResponse(**d) for d in await repositorio.listar()]


@router.post("", response_model=DispositivoAltaResponse, status_code=status.HTTP_201_CREATED)
async def dar_de_alta(
    body: DispositivoAltaRequest,
    session: DbSessionDep,
    request: Request,
    settings: SettingsDep,
    admin=Depends(router_dep),
    broker: BrokerAdmin = Depends(get_broker_admin),
) -> DispositivoAltaResponse:
    """HU-43 Escenario 1: alta explícita de un nodo nuevo — un device_id
    nunca se reutiliza, ni siquiera de un equipo dado de baja.

    El alta emite la credencial MQTT del nodo (criterio de HU-43): la consola
    del broker se configura una sola vez con un token ya conocido, sin pasar
    por una primera «rotación». El token en claro solo viaja en esta respuesta."""
    if body.es_demo and settings.environment == "production":
        # BE-015: un dispositivo demo admite lecturas simuladas; en el piloto
        # ni la API puede crearlo.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Los dispositivos de demostración (es_demo) no se admiten en producción.",
        )
    repositorio = SQLAlchemyDeviceRepository(session)
    registrar_hash = RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    use_case = RegistrarAltaDispositivoUseCase(repositorio, registrar_hash)
    try:
        await use_case.execute(
            body.device_id, body.nombre, body.ubicacion, body.sensores_habilitados, admin.id,
            es_demo=body.es_demo,
        )
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    token = await RotarCredencialDispositivoUseCase(repositorio, registrar_hash).execute(
        body.device_id, admin.id, "emision_en_el_alta", tipo_evento="EMISION_CREDENCIAL_DISPOSITIVO"
    )

    ip = request.client.host if request.client else None
    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=admin.id,
        accion="ALTA_DISPOSITIVO",
        recurso=f"dispositivos/{body.device_id}",
        detalle={
            "nombre": body.nombre, "sensores_habilitados": body.sensores_habilitados, "es_demo": body.es_demo,
            "credencial_emitida": True,
        },
        ip_origen=ip,
    )
    await session.commit()
    generado_en = datetime.now(tz=timezone.utc)
    # BE-002: tras el COMMIT, igual que en la rotación.
    aprovisionada = await broker.aprovisionar_credencial(body.device_id, token)
    await _registrar_resultado_broker(
        session, broker, body.device_id, OPERACION_BROKER_APROVISIONAR, aprovisionada, admin.id, ip, origen="alta"
    )
    dispositivo = await repositorio.obtener(body.device_id)
    return DispositivoAltaResponse(
        **dispositivo,
        credencial=CredencialDispositivoResponse(
            device_id=body.device_id, token=token, generado_en=generado_en,
            credencial_aprovisionada=aprovisionada,
            mensaje_broker=_mensaje_aprovisionar(body.device_id, aprovisionada, alta=True),
            sesion_broker_cerrada=None,
        ),
    )


def _como_utc(instante: datetime | None) -> datetime | None:
    if instante is None:
        return None
    return instante if instante.tzinfo else instante.replace(tzinfo=timezone.utc)


def _incidente_response(incidente: IncidenteOperativo) -> IncidenteOperativoResponse:
    return IncidenteOperativoResponse(
        id=str(incidente.id),
        device_id=incidente.device_id,
        tipo=incidente.tipo,
        estado="activo" if incidente.activo else "resuelto",
        detectado_en=_como_utc(incidente.abierto_en),
        ultimo_reporte_en=_como_utc(incidente.ultimo_reporte_en),
        umbral_silencio_segundos=incidente.umbral_segundos,
        recuperado_en=_como_utc(incidente.resuelto_en),
        notificado_en=_como_utc(incidente.notificado_en),
        detalle=incidente.detalle,
        detectado_real_en=_como_utc(incidente.detectado_real_en),
        ausencia_estimada_desde=_como_utc(incidente.ausencia_estimada_desde),
    )


def _estado_operativo(
    device: dict,
    ultima,
    ahora: datetime,
    abierto: IncidenteOperativo | None,
    n_intervalos: int,
    retencion: list[IncidenteOperativo] | None = None,
    de_lectura: list[IncidenteOperativo] | None = None,
    umbral_puerta: int | None = None,
    buffer: BufferLittleFSResponse | None = None,
) -> EstadoOperativoResponse:
    """Clasifica el nodo por su última lectura recibida (no por la IA).

    HU-54: el umbral es N x el intervalo de captura del propio nodo, y el
    incidente SIN_DATOS es el persistente que abre la tarea periódica."""
    intervalo = device.get("intervalo_reporte_segundos") or INTERVALO_REPORTE_POR_DEFECTO
    umbral = umbral_sin_datos(intervalo, n_intervalos)
    ultimo_reporte = _como_utc(ultima.received_at or ultima.timestamp) if ultima else None
    sensores: list[SensorIoTResponse] = []
    if ultima is not None:
        sensores = [
            SensorIoTResponse(modelo="DS18B20", campo_telemetria="temperatura_interna",
                              estado="ok" if ultima.temperatura_interna is not None else "error"),
            SensorIoTResponse(
                modelo="SHT31", campo_telemetria="temperatura_ambiental",
                estado="ok" if ultima.temperatura_ambiental is not None and ultima.humedad_ambiental is not None
                else "error",
            ),
            SensorIoTResponse(modelo="MC-38", campo_telemetria="apertura_refrigerador",
                              estado="no_instalado" if ultima.apertura_refrigerador is None else "ok"),
        ]

    incidencias: list[IncidenteOperativoResponse] = []
    silencio = (ahora - ultimo_reporte).total_seconds() if ultimo_reporte else None
    if device.get("rotacion_por_compromiso"):
        # HU-44: la telemetría está retenida a propósito (no es un silencio).
        estado = "MONITOREO_SUSPENDIDO"
        incidencias.extend(_incidente_response(i) for i in retencion or [])
    elif abierto is not None:
        estado = "SIN_DATOS"
        incidencias.append(_incidente_response(abierto))
    elif silencio is None or silencio >= umbral:
        # Silencio aún no registrado por la tarea periódica (o nodo que nunca
        # reportó): se informa igual, con un id calculado.
        estado = "SIN_DATOS"
        detectado = (ultimo_reporte + timedelta(seconds=umbral)) if ultimo_reporte else ahora
        incidencias.append(IncidenteOperativoResponse(
            id=f"sin_datos:{device['id']}:{int(detectado.timestamp())}",
            device_id=device["id"], tipo="sin_datos", estado="activo", detectado_en=detectado,
            ultimo_reporte_en=ultimo_reporte, umbral_silencio_segundos=umbral,
        ))
    elif any(s.estado == "error" for s in sensores) or any(i.tipo == TIPO_SENSOR_FAULT for i in de_lectura or []):
        estado = "FALLA_SENSOR"
    else:
        estado = "OPERATIVO"
    # Incidentes que nacen de la ingesta (sensor_fault, colision_clave): visibles
    # en cualquier estado, no solo cuando el nodo calla.
    incidencias.extend(_incidente_response(i) for i in de_lectura or [])

    return EstadoOperativoResponse(
        **{k: v for k, v in device.items() if k not in ("intervalo_reporte_segundos",)},
        ultimo_reporte_en=ultimo_reporte,
        intervalo_reporte_segundos=intervalo,
        umbral_sin_datos_segundos=umbral,
        estado_operativo=estado,
        sensores=sensores,
        incidencias_operativas=incidencias,
        umbral_puerta_abierta_segundos=umbral_puerta,
        buffer_littlefs=buffer,
    )


async def _buffer_littlefs(
    device_id: str, estados_nodo: SQLAlchemyEstadoNodoRepository, lecturas: SQLAlchemyLecturaRepository
) -> BufferLittleFSResponse | None:
    """HU-48: último `estado_nodo` y brechas por buffer agotado del nodo."""
    estado = await estados_nodo.obtener_estado(device_id)
    episodios = await estados_nodo.listar_episodios(device_id, limite=BRECHAS_EN_ESTADO_OPERATIVO)
    ultima_captura = None
    if estado is not None and estado.pendientes and not (estado.pendientes_desde and estado.pendientes_hasta):
        # Solo hace falta para estimar el rango de los pendientes.
        ultima_captura = await lecturas.ultima_hora_de_captura(device_id)
    return buffer_to_response(construir_vista_buffer(estado, episodios, ultima_captura))


@router.get("/estado-operativo", response_model=list[EstadoOperativoResponse])
async def estado_operativo(
    session: DbSessionDep,
    settings: SettingsDep,
    _usuario=Depends(require_roles(Rol.TECNICO, Rol.FARMACEUTICO, Rol.AUDITOR)),
    todos: bool = Query(default=False, description="Incluir también los nodos sin incidencias"),
) -> list[EstadoOperativoResponse]:
    """HU-33/HU-54: estado operativo de los nodos activos.

    Por defecto solo los que requieren atención (SIN_DATOS o FALLA_SENSOR), que
    es lo que el dashboard muestra como incidencias; con `todos=true`, todos los
    nodos activos (selector de dispositivo del dashboard).
    """
    ahora = datetime.now(timezone.utc)
    lecturas = SQLAlchemyLecturaRepository(session)
    incidentes = SQLAlchemyIncidenteRepository(session)
    estados_nodo = SQLAlchemyEstadoNodoRepository(session)
    resultado = []
    for device in await SQLAlchemyDeviceRepository(session).listar():
        if not device.get("activo", True):
            continue
        retencion = [
            i for tipo in (TIPO_MONITOREO_SUSPENDIDO, TIPO_EXCURSION_NO_VERIFICADA)
            if (i := await incidentes.abierto(device["id"], tipo)) is not None
        ]
        de_lectura = [
            i for tipo in (TIPO_SENSOR_FAULT, TIPO_COLISION_CLAVE)
            if (i := await incidentes.abierto(device["id"], tipo)) is not None
        ]
        estado = _estado_operativo(
            device, await lecturas.ultima_recibida_por_device(device["id"]), ahora,
            await incidentes.abierto(device["id"]), settings.sin_datos_n_intervalos, retencion, de_lectura,
            umbral_puerta=settings.puerta_umbral_prolongada_segundos,
            buffer=await _buffer_littlefs(device["id"], estados_nodo, lecturas),
        )
        if todos or estado.estado_operativo != "OPERATIVO":
            resultado.append(estado)
    return sorted(resultado, key=lambda e: e.id)


@router.get("/incidentes", response_model=list[IncidenteOperativoResponse])
async def listar_incidentes_operativos(
    session: DbSessionDep,
    _usuario=Depends(require_roles(Rol.TECNICO, Rol.FARMACEUTICO, Rol.AUDITOR, Rol.ADMINISTRADOR)),
    device_id: Annotated[str | None, Query(pattern=PATRON_DEVICE_ID)] = None,
    limite: int = Query(default=100, ge=1, le=500),
) -> list[IncidenteOperativoResponse]:
    """HU-54: historial de incidentes SIN_DATOS (apertura, aviso y recuperación),
    separado de las alertas térmicas. Se declara ANTES de `/{device_id}`."""
    incidentes = await SQLAlchemyIncidenteRepository(session).listar(device_id=device_id, limite=limite)
    return [_incidente_response(i) for i in incidentes]


@router.get("/calibracion/estado")
async def consultar_estado_calibracion(
    session: DbSessionDep,
    _usuario=Depends(_roles_calibracion),
    dias_preaviso: int | None = Query(default=None, ge=1, le=365),
) -> dict:
    """HU-30: dispositivos con certificado vencido o próximo a vencer.

    Se declara ANTES de `/{device_id}` para que "calibracion" no se capture
    como un device_id."""
    use_case = ConsultarEstadoCalibracionUseCase(SQLAlchemyDeviceRepository(session))
    estado = await use_case.execute(datetime.now(tz=timezone.utc).date(), dias_preaviso)
    # BE-013: vista resumida (sin contacto del responsable ni credenciales).
    return {
        "vencidos": [DispositivoResumenResponse(**d).model_dump(mode="json") for d in estado["vencidos"]],
        "proximos_a_vencer": [
            DispositivoResumenResponse(**d).model_dump(mode="json") for d in estado["proximos_a_vencer"]
        ],
    }


@router.patch("/{device_id}/calibracion", response_model=DispositivoResponse)
async def registrar_calibracion(
    device_id: DeviceIdRuta,
    body: CalibracionRequest,
    session: DbSessionDep,
    request: Request,
    usuario=Depends(_roles_calibracion),
) -> DispositivoResponse:
    """HU-30: registra el certificado de calibración del sensor y lo ancla a
    la cadena de trazabilidad SHA-256."""
    use_case = RegistrarCalibracionUseCase(
        SQLAlchemyDeviceRepository(session),
        RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session)),
    )
    try:
        dispositivo = await use_case.execute(
            device_id=device_id,
            fecha_calibracion=body.fecha_calibracion,
            numero_certificado=body.numero_certificado,
            observaciones=body.observaciones,
            meses_vigencia=body.meses_vigencia,
            usuario_id=usuario.id,
            fecha_vencimiento=body.fecha_vencimiento,
            margen_aviso_dias=body.margen_aviso_dias,
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=usuario.id,
        accion="CALIBRACION_REGISTRADA",
        recurso=f"dispositivos/{device_id}/calibracion",
        detalle={
            "numero_certificado": body.numero_certificado,
            "fecha_calibracion": body.fecha_calibracion.isoformat(),
        },
        ip_origen=request.client.host if request.client else None,
    )
    await session.commit()
    return DispositivoResponse(**dispositivo)


@router.post("/{device_id}/baja", response_model=DispositivoBajaResponse)
async def dar_de_baja(
    device_id: DeviceIdRuta,
    body: DispositivoBajaRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
    broker: BrokerAdmin = Depends(get_broker_admin),
) -> DispositivoBajaResponse:
    repositorio = SQLAlchemyDeviceRepository(session)
    use_case = DarDeBajaDispositivoUseCase(
        repositorio, RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    )
    try:
        dispositivo = await use_case.execute(
            device_id, body.motivo, body.descripcion, body.device_id_reemplazo, admin_id=admin.id
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    ip = request.client.host if request.client else None
    auditoria = AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    )
    await auditoria.execute(
        usuario_id=admin.id,
        accion="BAJA_DISPOSITIVO",
        recurso=f"dispositivos/{device_id}",
        detalle={"motivo": body.motivo, "reemplazo": body.device_id_reemplazo, "credencial_revocada": True},
        ip_origen=ip,
    )
    # HU-44: lo que el limitador solo contó durante una retención se perdería con la baja.
    await auditar_suprimidos(auditoria, device_id, LIMITE_AUDITORIA.vaciar(device_id), "baja")
    await session.commit()
    # BE-003: la baja revoca la credencial (se elimina del broker) y cierra la sesión abierta.
    eliminada = await broker.eliminar_credencial(device_id)
    if eliminada is not True:
        logger.warning("Dispositivo %s dado de baja, pero su credencial no se eliminó del broker.", device_id)
    await _anotar_expulsion(session, device_id, "baja")
    expulsada = await broker.desconectar_cliente(device_id)
    if expulsada is not True:
        logger.warning("Dispositivo %s dado de baja, pero su sesión MQTT no se pudo expulsar.", device_id)
    await _registrar_resultado_broker(
        session, broker, device_id, OPERACION_BROKER_RETIRAR, eliminada, admin.id, ip,
        origen="baja", motivo_operacion=body.motivo,
    )
    await _registrar_expulsion(session, device_id, expulsada, admin.id, ip, "baja", body.motivo)
    # HU-44 esc. 3: igual que la revocación, una expulsión fallida no puede
    # quedar solo en el log: «expulsar_sesion» queda pendiente y visible.
    if expulsada is False:
        await _marcar_expulsion_pendiente(session, broker, device_id, admin.id, ip, "baja", body.motivo)
    estado = await repositorio.obtener(device_id) or dispositivo
    evento_id, resultado_broker = await RegistrarOperacionCredencialUseCase(
        RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    ).execute(
        device_id, "baja", body.motivo, admin.id,
        credencial=eliminada, sesion_cerrada=expulsada,
        broker_pendiente=estado.get("broker_pendiente"),
        broker_pendiente_motivo=estado.get("broker_pendiente_motivo"),
        extra={"reemplazo": body.device_id_reemplazo} if body.device_id_reemplazo else None,
    )
    await session.commit()
    return DispositivoBajaResponse(
        **estado,
        credencial_broker_retirada=eliminada,
        sesion_broker_cerrada=expulsada,
        mensaje_broker=_mensaje_revocacion(device_id, eliminada, expulsada),
        resultado_broker=resultado_broker,
        evento_id=evento_id,
    )


@router.post("/{device_id}/credenciales/rotar", response_model=CredencialDispositivoResponse)
async def rotar_credencial(
    device_id: DeviceIdRuta,
    body: RotarCredencialRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
    broker: BrokerAdmin = Depends(get_broker_admin),
) -> CredencialDispositivoResponse:
    """HU-44 Escenario 2: genera y aprovisiona un nuevo token MQTT. El valor
    en claro solo se devuelve en ESTA respuesta — el backend únicamente
    conserva su hash a partir de aquí."""
    repositorio = SQLAlchemyDeviceRepository(session)
    use_case = RotarCredencialDispositivoUseCase(
        repositorio, RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    )
    # HU-44 esc. 1 (decisión provisional R5): una rotación sobre una credencial
    # revocada no reactiva la sesión revocada. Mientras el broker siga
    # aceptando el token anterior (operación pendiente), se trata como una
    # rotación por compromiso: retención hasta la prueba de posesión.
    tras_revocacion = await credencial_revocada(repositorio, device_id)
    try:
        token = await use_case.execute(device_id, admin.id, body.motivo, causa=body.causa)
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    ip = request.client.host if request.client else None
    auditoria = AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    )
    await auditoria.execute(
        usuario_id=admin.id,
        accion="ROTAR_CREDENCIAL_DISPOSITIVO",
        recurso=f"dispositivos/{device_id}/credenciales",
        detalle={"motivo": body.motivo, "causa": body.causa}
        | ({"tras_revocacion": True} if tras_revocacion else {}),
        ip_origen=ip,
    )
    # HU-44: una rotación nueva cierra la retención que hubiera en curso; lo
    # que el limitador solo contó en ella queda en una fila de cierre.
    await auditar_suprimidos(auditoria, device_id, LIMITE_AUDITORIA.vaciar(device_id), "rotacion")
    await session.commit()
    relevo_api = bool(getattr(broker, "gestiona_usuarios", False))
    if relevo_api:
        # HU-44 esc. 2: con el broker administrado por API el token NO se carga
        # todavía: primero va al nodo como `mqtt_relevo`. Queda pendiente hasta
        # que el administrador confirme con el token (`confirmar_operacion_broker`).
        aprovisionada = None
        cerrada = None
        pendiente = await _registrar_resultado_broker(
            session, broker, device_id, OPERACION_BROKER_APROVISIONAR, None, admin.id, ip,
            origen="rotacion", motivo_operacion=body.motivo, motivo=MOTIVO_ESPERANDO_RELEVO,
        )
    else:
        # BE-002: tras el COMMIT. Primero se aprovisiona el token nuevo en el broker
        # (autenticación integrada de EMQX) y luego se expulsa la sesión anterior,
        # para que la reconexión ya use la credencial nueva.
        aprovisionada = await broker.aprovisionar_credencial(device_id, token)
        if aprovisionada is not True:
            logger.warning("Credencial de %s rotada, pero no se aprovisionó en el broker.", device_id)
        await _anotar_expulsion(session, device_id, "rotacion")
        cerrada = await broker.desconectar_cliente(device_id)
        pendiente = await _registrar_resultado_broker(
            session, broker, device_id, OPERACION_BROKER_APROVISIONAR, aprovisionada, admin.id, ip,
            origen="rotacion", motivo_operacion=body.motivo,
        )
        await _registrar_expulsion(session, device_id, cerrada, admin.id, ip, "rotacion", body.motivo)
        if cerrada is False and not (await repositorio.obtener(device_id) or {}).get("broker_pendiente"):
            # HU-44 esc. 3: la sesión anterior sigue abierta; no se informa
            # éxito en silencio: queda «expulsar_sesion» pendiente y visible.
            await _marcar_expulsion_pendiente(session, broker, device_id, admin.id, ip, "rotacion", body.motivo)
    # HU-44: si el token anterior se filtró y la consola sigue sin cambiar, el
    # broker aún lo acepta y el backend no distingue al nodo de quien lo tenga.
    # Hasta la confirmación, la ingesta retiene la telemetría sin acuse.
    retenida = pendiente and (body.causa == "compromiso" or tras_revocacion)
    if retenida:
        await repositorio.marcar_rotacion_por_compromiso(device_id)
        await AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        ).execute(
            usuario_id=admin.id,
            accion="TELEMETRIA_RETENIDA_ROTACION_COMPROMISO",
            recurso=f"dispositivos/{device_id}/credenciales",
            detalle={"motivo": body.motivo},
            ip_origen=ip,
            device_id=device_id,
        )
        # El monitoreo queda suspendido: se avisa en lugar de dejar que un
        # SIN_DATOS confunda la causa.
        suspendido = await abrir_monitoreo_suspendido(
            SQLAlchemyIncidenteRepository(session),
            AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            ),
            device_id, datetime.now(tz=timezone.utc), body.motivo,
        )
        await session.commit()
        if suspendido is not None:
            cambio, aviso = suspendido
            notificaciones = getattr(request.app.state, "notificaciones", None)
            if notificaciones is not None:
                notificaciones.encolar(aviso)
            broadcaster = getattr(request.app.state, "sse_broadcaster", None)
            if broadcaster is not None:
                await broadcaster.publicar(cambio.como_evento_sse(), cambio.incidente.tipo)
    mensaje = _mensaje_aprovisionar(device_id, aprovisionada, relevo_api=relevo_api)
    if cerrada is False:
        mensaje = " ".join(
            filter(None, [mensaje, "La API del broker no expulsó la sesión anterior del nodo: confirme la operación "
                                   "en el sistema para reintentar la expulsión."])
        )
    estado = await repositorio.obtener(device_id) or {}
    evento_id, resultado_broker = await RegistrarOperacionCredencialUseCase(
        RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    ).execute(
        device_id, "rotacion", body.motivo, admin.id,
        credencial=aprovisionada, sesion_cerrada=cerrada,
        broker_pendiente=estado.get("broker_pendiente"),
        broker_pendiente_motivo=estado.get("broker_pendiente_motivo"),
        extra={"causa": body.causa, "telemetria_retenida": retenida, "tras_revocacion": tras_revocacion},
    )
    await session.commit()
    if retenida and mensaje:
        mensaje += (
            " Rotación por compromiso: el sistema retiene la telemetría del nodo (sin acuse; queda en "
            "LittleFS) hasta que confirme la consola y el nodo demuestre que tiene la credencial nueva. "
            "Mientras tanto, las lecturas fuera de 2-8 °C generan una alerta de origen no verificado."
        )
    return CredencialDispositivoResponse(
        device_id=device_id, token=token, generado_en=datetime.now(tz=timezone.utc),
        credencial_aprovisionada=aprovisionada, mensaje_broker=mensaje,
        sesion_broker_cerrada=cerrada, telemetria_retenida=retenida,
        broker_pendiente=estado.get("broker_pendiente"),
        broker_pendiente_motivo=estado.get("broker_pendiente_motivo"),
        resultado_broker=resultado_broker, evento_id=evento_id,
    )


@router.post("/{device_id}/credenciales/revocar", response_model=RevocacionCredencialResponse)
async def revocar_credencial(
    device_id: DeviceIdRuta,
    body: RevocarCredencialRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
    broker: BrokerAdmin = Depends(get_broker_admin),
) -> RevocacionCredencialResponse:
    """HU-44 Escenario 1: invalida de inmediato la credencial de un
    dispositivo cuyas credenciales se sospechan comprometidas.

    HU-44 Escenario 3: responde con el resultado en el broker (credencial
    retirada y sesión expulsada) y lo que quedó pendiente, en lugar de un 204
    sin cuerpo que aparentaba éxito aunque el broker no hubiera expulsado."""
    repositorio = SQLAlchemyDeviceRepository(session)
    use_case = RevocarCredencialDispositivoUseCase(
        repositorio, RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    )
    try:
        anulado = await use_case.execute(device_id, admin.id, body.motivo)
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    ip = request.client.host if request.client else None
    auditoria = AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    )
    detalle: dict = {"motivo": body.motivo}
    if anulado:
        # HU-44 esc. 3: el aprovisionamiento pendiente (relevo o alta manual) se anuló.
        detalle["pendiente_anulado"] = anulado
    await auditoria.execute(
        usuario_id=admin.id,
        accion="REVOCAR_CREDENCIAL_DISPOSITIVO",
        recurso=f"dispositivos/{device_id}/credenciales",
        detalle=detalle,
        ip_origen=ip,
    )
    # HU-44: la revocación cierra la retención; lo que el limitador solo contó
    # en ella queda en una fila de cierre.
    await auditar_suprimidos(auditoria, device_id, LIMITE_AUDITORIA.vaciar(device_id), "revocacion")
    await session.commit()
    # BE-002: se elimina el usuario del broker y se cierra la sesión abierta;
    # sin esto el dispositivo (o quien tuviera su token) seguiría publicando
    # hasta la próxima reconexión. Mientras el usuario siga vivo en el broker
    # (modo manual), la ingesta rechaza y expulsa al nodo en cada intento.
    eliminada = await broker.eliminar_credencial(device_id)
    if eliminada is not True:
        logger.warning("Credencial de %s revocada, pero no se eliminó del broker.", device_id)
    await _anotar_expulsion(session, device_id, "revocacion")
    expulsada = await broker.desconectar_cliente(device_id)
    if expulsada is not True:
        logger.warning("Credencial de %s revocada, pero su sesión MQTT no se pudo expulsar.", device_id)
    await _registrar_resultado_broker(
        session, broker, device_id, OPERACION_BROKER_RETIRAR, eliminada, admin.id, ip,
        origen="revocacion", motivo_operacion=body.motivo,
    )
    await _registrar_expulsion(session, device_id, expulsada, admin.id, ip, "revocacion", body.motivo)
    if expulsada is False:
        await _marcar_expulsion_pendiente(session, broker, device_id, admin.id, ip, "revocacion", body.motivo)
    estado = await repositorio.obtener(device_id) or {}
    evento_id, resultado_broker = await RegistrarOperacionCredencialUseCase(
        RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    ).execute(
        device_id, "revocacion", body.motivo, admin.id,
        credencial=eliminada, sesion_cerrada=expulsada,
        broker_pendiente=estado.get("broker_pendiente"),
        broker_pendiente_motivo=estado.get("broker_pendiente_motivo"),
        extra={"pendiente_anulado": anulado} if anulado else None,
    )
    await session.commit()
    return RevocacionCredencialResponse(
        device_id=device_id,
        revocada_en=estado.get("mqtt_credencial_actualizada_en") or datetime.now(tz=timezone.utc),
        credencial_broker_retirada=eliminada,
        sesion_broker_cerrada=expulsada,
        broker_pendiente=estado.get("broker_pendiente"),
        broker_pendiente_motivo=estado.get("broker_pendiente_motivo"),
        mensaje_broker=_mensaje_revocacion(device_id, eliminada, expulsada),
        resultado_broker=resultado_broker,
        evento_id=evento_id,
    )


@router.post("/{device_id}/broker/confirmar", response_model=DispositivoResponse)
async def confirmar_operacion_broker(
    device_id: DeviceIdRuta,
    body: ConfirmarBrokerRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
    broker: BrokerAdmin = Depends(get_broker_admin),
    publicador: PublicadorDesafios = Depends(get_publicador_desafios),
) -> DispositivoResponse:
    """HU-43/HU-44: el administrador confirma que hizo en la consola del broker
    la operación pendiente (crear/actualizar o retirar el usuario del nodo).

    Cambiar la contraseña en la consola no cierra las sesiones abiertas: tras
    confirmar se expulsa la sesión, para que quien siguiera conectado con el
    token anterior tenga que reautenticarse (y el broker ya lo rechace).

    Rotación por compromiso: confirmar NO termina la retención. Si la consola
    no se cambió (o el cambio no se guardó), el broker seguiría aceptando el
    token filtrado. Se envía un desafío y la retención termina cuando el nodo
    lo firma con el token nuevo (`posesion_pendiente` hasta entonces).

    HU-44 esc. 2 con el broker administrado por API: la rotación quedó
    esperando el relevo; aquí, con el token ya cargado en el nodo, el backend
    comprueba que es el emitido (contra su hash), lo carga en el broker y recién
    entonces expulsa la sesión."""
    repositorio_previo = SQLAlchemyDeviceRepository(session)
    previo = await repositorio_previo.obtener(device_id)
    if (
        previo is not None
        and previo.get("broker_pendiente") == OPERACION_BROKER_APROVISIONAR
        and previo.get("broker_pendiente_motivo") == MOTIVO_ESPERANDO_RELEVO
    ):
        if not body.token:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Falta el token: con el broker por API se confirma con el token ya cargado en el nodo.",
            )
        credencial = await repositorio_previo.obtener_credencial(device_id) or {}
        if not credencial.get("mqtt_token_activo") or not credencial.get("activo"):
            # HU-44 esc. 3: cargar el relevo de una credencial revocada (o de un
            # equipo dado de baja) devolvería al broker un token invalidado.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="La credencial del dispositivo está revocada: no se carga en el broker. Rote la credencial.",
            )
        hash_vigente = credencial.get("mqtt_token_hash")
        if not hash_vigente or not await verify_password_async(body.token, hash_vigente):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="El token no corresponde a la credencial vigente del dispositivo.",
            )
        ip_relevo = request.client.host if request.client else None
        cargado = await broker.aprovisionar_credencial(device_id, body.token)
        await _registrar_sincronizacion(
            session, device_id, OPERACION_BROKER_APROVISIONAR, cargado is True, admin.id, ip_relevo,
            "relevo_confirmado",
        )
        if cargado is not True:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="La API del broker no aceptó el token; la operación sigue pendiente.",
            )
    expulsion_adeudada = await _expulsion_adeudada(session, device_id)
    use_case = ConfirmarOperacionBrokerUseCase(
        SQLAlchemyDeviceRepository(session), RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    )
    try:
        dispositivo, operacion = await use_case.execute(device_id, admin.id, body.nota)
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=admin.id,
        accion="BROKER_CONSOLA_CONFIRMADA",
        recurso=f"dispositivos/{device_id}/broker",
        detalle={"operacion": operacion, "nota": body.nota, "ventana_s": use_case.ventana_s},
        ip_origen=request.client.host if request.client else None,
        device_id=device_id,
    )
    nonce = None
    if dispositivo.get("rotacion_por_compromiso"):
        repositorio = SQLAlchemyDeviceRepository(session)
        nonce = await preparar_desafio(
            repositorio, device_id, await repositorio.obtener_credencial(device_id), datetime.now(tz=timezone.utc)
        )
    await session.commit()
    await _anotar_expulsion(session, device_id, "consola_confirmada")
    expulsada = await broker.desconectar_cliente(device_id)
    if expulsada is not True:
        logger.warning("Consola confirmada para %s, pero su sesión MQTT no se pudo expulsar.", device_id)
    await _registrar_expulsion(
        session, device_id, expulsada, admin.id, request.client.host if request.client else None,
        "consola_confirmada",
    )
    if expulsada is False and (
        operacion in (OPERACION_BROKER_RETIRAR, OPERACION_BROKER_EXPULSAR_SESION) or expulsion_adeudada
    ):
        # HU-44 esc. 3: la credencial ya no está en el broker, pero la sesión
        # abierta sigue: el reintento fallido no limpia el pendiente. Tampoco
        # cuando el pendiente confirmado había reemplazado esa expulsión.
        await _marcar_expulsion_pendiente(
            session, broker, device_id, admin.id, request.client.host if request.client else None,
            "consola_confirmada",
        )
    if nonce is not None and await publicador.publicar(device_id, mensaje_desafio(device_id, nonce)) is not True:
        # El nodo puede estar reconectando: la ingesta lo reenvía con su próximo mensaje.
        logger.warning("Desafío de posesión para %s no publicado; se reenviará desde la ingesta.", device_id)
    return DispositivoResponse(**(await SQLAlchemyDeviceRepository(session).obtener(device_id) or dispositivo))


@router.post("/{device_id}/credenciales/reenviar-desafio", response_model=DispositivoResponse)
async def reenviar_desafio_posesion(
    device_id: DeviceIdRuta,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
    broker: BrokerAdmin = Depends(get_broker_admin),
    publicador: PublicadorDesafios = Depends(get_publicador_desafios),
) -> DispositivoResponse:
    """HU-44, caso E: se confirmó la consola pero el nodo sigue sin probar el
    token nuevo (la contraseña no se cambió, o el nodo no recibió el desafío).
    Tras corregir la consola, el administrador fuerza la reconexión: se expulsa
    la sesión (el nodo vuelve a probar el relevo) y se reenvía el desafío.
    Sin esto, la salida dependía del sondeo del relevo del nodo (cada 5 min)."""
    repositorio = SQLAlchemyDeviceRepository(session)
    credencial = await repositorio.obtener_credencial(device_id)
    if credencial is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Dispositivo {device_id} no encontrado")
    if not espera_prueba(credencial):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="El dispositivo no espera una prueba de posesión (sin rotación por compromiso o consola pendiente).",
        )
    nonce = await preparar_desafio(repositorio, device_id, credencial, datetime.now(tz=timezone.utc))
    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=admin.id,
        accion="DESAFIO_POSESION_REENVIADO",
        recurso=f"dispositivos/{device_id}/credenciales",
        detalle={},
        ip_origen=request.client.host if request.client else None,
        device_id=device_id,
    )
    await session.commit()
    await _anotar_expulsion(session, device_id, "reenvio_desafio")
    expulsada = await broker.desconectar_cliente(device_id)
    if expulsada is not True:
        logger.warning("Reenvío del desafío para %s: la sesión MQTT no se pudo expulsar.", device_id)
    await _registrar_expulsion(
        session, device_id, expulsada, admin.id, request.client.host if request.client else None,
        "reenvio_desafio",
    )
    if nonce is not None and await publicador.publicar(device_id, mensaje_desafio(device_id, nonce)) is not True:
        logger.warning("Desafío de posesión para %s no publicado; se reenviará desde la ingesta.", device_id)
    return DispositivoResponse(**(await repositorio.obtener(device_id) or {}))


@router.patch("/{device_id}/intervalo", response_model=DispositivoResponse)
async def actualizar_intervalo_reporte(
    device_id: DeviceIdRuta,
    body: IntervaloReporteRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
) -> DispositivoResponse:
    """HU-54: fija el intervalo de captura del nodo (si el firmware no lo
    informa en `estado_nodo`). El umbral SIN_DATOS se recalcula con él."""
    repositorio = SQLAlchemyDeviceRepository(session)
    try:
        actualizado = await ActualizarIntervaloReporteUseCase(repositorio).execute(
            device_id, body.segundos, admin.id, "administrador"
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if actualizado is not None:
        await AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        ).execute(
            usuario_id=admin.id,
            accion="INTERVALO_REPORTE_ACTUALIZADO",
            recurso=f"dispositivos/{device_id}/intervalo",
            detalle={"segundos": body.segundos},
            ip_origen=request.client.host if request.client else None,
            device_id=device_id,
        )
        await session.commit()
    return DispositivoResponse(**(actualizado or await repositorio.obtener(device_id)))


@router.patch("/{device_id}/sensores", response_model=DispositivoResponse)
async def actualizar_sensores_habilitados(
    device_id: DeviceIdRuta,
    body: SensoresHabilitadosRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
) -> DispositivoResponse:
    """HU-49 esc. 1: cambia los sensores habilitados (p. ej. MC-38 instalado o
    retirado). El cambio queda en el historial de configuración y en la
    bitácora; la telemetría anterior y sus hashes no se tocan (esc. 3)."""
    repositorio = SQLAlchemyDeviceRepository(session)
    try:
        actualizado = await ActualizarSensoresHabilitadosUseCase(repositorio).execute(
            device_id, list(body.sensores_habilitados), admin.id
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if actualizado is not None:
        await AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        ).execute(
            usuario_id=admin.id,
            accion="SENSORES_HABILITADOS_ACTUALIZADOS",
            recurso=f"dispositivos/{device_id}/sensores",
            detalle={"sensores_habilitados": list(body.sensores_habilitados)},
            ip_origen=request.client.host if request.client else None,
            device_id=device_id,
        )
        await session.commit()
    return DispositivoResponse(**(actualizado or await repositorio.obtener(device_id)))


@router.patch("/{device_id}/instalacion", response_model=DispositivoResponse)
async def actualizar_instalacion(
    device_id: DeviceIdRuta,
    body: InstalacionDispositivoRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
) -> DispositivoResponse:
    """HU-51: ubicación física del DS18B20 y metadatos de instalación. Un
    cambio de ubicación queda como evento histórico (HU-49), no como
    sobrescritura silenciosa."""
    repositorio = SQLAlchemyDeviceRepository(session)
    use_case = ActualizarUbicacionYMetadatosInstalacionUseCase(
        repositorio, RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    )
    try:
        dispositivo = await use_case.execute(
            device_id, body.ubicacion, body.fecha_instalacion, admin.id, body.observaciones,
            # PATCH: lo que el cliente no envía se conserva (exclude_unset).
            campos_enviados=set(body.model_dump(exclude_unset=True)),
            responsable_instalacion=body.responsable_instalacion,
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=admin.id,
        accion="ACTUALIZAR_INSTALACION_DISPOSITIVO",
        recurso=f"dispositivos/{device_id}/instalacion",
        detalle={
            "ubicacion": dispositivo["ubicacion"],
            "responsable_instalacion": dispositivo.get("responsable_instalacion"),
        },
        ip_origen=request.client.host if request.client else None,
        device_id=device_id,
    )
    await session.commit()
    return DispositivoResponse(**dispositivo)


@router.patch("/{device_id}/responsable", response_model=DispositivoResponse)
async def actualizar_responsable(
    device_id: DeviceIdRuta,
    body: ResponsableDispositivoRequest,
    session: DbSessionDep,
    request: Request,
    admin=Depends(router_dep),
) -> DispositivoResponse:
    """HU-52: destinatario del correo de excursión crítica de este
    dispositivo, en vez del destinatario único global. Un cambio queda como
    evento histórico (HU-49). HU-53 (v3.3): sin SMS; `telefono` se conserva
    solo por compatibilidad."""
    repositorio = SQLAlchemyDeviceRepository(session)
    use_case = ActualizarResponsableDispositivoUseCase(
        repositorio, RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session))
    )
    try:
        dispositivo = await use_case.execute(
            device_id, body.nombre, body.email, body.telefono, admin.id
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=admin.id,
        accion="ACTUALIZAR_RESPONSABLE_DISPOSITIVO",
        recurso=f"dispositivos/{device_id}/responsable",
        detalle={"responsable_nombre": body.nombre},
        ip_origen=request.client.host if request.client else None,
        device_id=device_id,
    )
    await session.commit()
    return DispositivoResponse(**dispositivo)


@router.get("/{device_id}/historial-configuracion", response_model=list[HistorialConfiguracionResponse])
async def historial_configuracion(
    device_id: DeviceIdRuta,
    session: DbSessionDep,
    _usuario=Depends(require_roles(Rol.ADMINISTRADOR, Rol.AUDITOR)),
    categoria: Literal["instalacion", "calibracion", "responsable", "intervalo", "sensores", "reemplazo", "otro"]
    | None = None,
    campo: str | None = Query(default=None, max_length=50),
    desde: datetime | None = None,
    hasta: datetime | None = None,
) -> list[HistorialConfiguracionResponse]:
    """HU-49: historial auditable de cambios de configuración/instalación/
    calibración/reemplazo de un dispositivo, de solo lectura. Esc. 2: cada
    cambio dice desde cuándo y hasta cuándo estuvo vigente, quién lo hizo
    (`actor_nombre`) y se filtra por categoría, campo o periodo. 404 si el
    dispositivo no existe."""
    use_case = ConsultarHistorialConfiguracionUseCase(SQLAlchemyDeviceRepository(session))
    try:
        historial = await use_case.execute(device_id, categoria=categoria, campo=campo, desde=desde, hasta=hasta)
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    usuarios = SQLAlchemyUsuarioRepository(session)
    nombres = {
        actor: nombre_visible(await usuarios.obtener_por_id(actor))
        for actor in {h["actor_id"] for h in historial if h["actor_id"] is not None}
    }
    return [HistorialConfiguracionResponse(**h, actor_nombre=nombres.get(h["actor_id"])) for h in historial]
