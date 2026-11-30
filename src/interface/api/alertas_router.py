from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.application.use_cases.consultar_alertas import (
    ConsultarAccionesCorrectivasUseCase,
    ConsultarAlertasUseCase,
    MarcarAlertaRevisadaUseCase,
)
from src.application.use_cases.registrar_accion_correctiva import (
    CorregirAccionCorrectivaUseCase,
    RegistrarAccionCorrectivaUseCase,
)
from src.domain.entities.accion_correctiva import AccionCorrectiva
from src.domain.entities.alerta_termica import AlertaTermica
from src.domain.exceptions import (
    DomainError,
    PermisoDenegadoError,
    RectificacionSinCambiosError,
    RecursoNoEncontradoError,
)
from src.domain.value_objects.device_id import PATRON_DEVICE_ID
from src.domain.value_objects.rol import Rol
from src.infrastructure.database.repositories.accion_correctiva_repository import (
    SQLAlchemyAccionCorrectivaRepository,
)
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.audit_log_repository import SQLAlchemyAuditLogRepository
from src.infrastructure.database.repositories.trazabilidad_repository import (
    SQLAlchemyTrazabilidadRepository,
)
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.interface.api.deps import DbSessionDep, require_roles
from src.interface.api.mappers import (
    CAMBIO_ATENCION,
    CAMBIO_RECONOCIMIENTO,
    CAMBIO_RECTIFICACION,
    TIPO_SSE_ALERTA_ACTUALIZADA,
    alerta_to_response,
    evento_alerta_actualizada,
    nombre_visible,
)
from src.interface.api.schemas import (
    AccionCorrectivaCreateRequest,
    AccionCorrectivaRectificarRequest,
    AccionCorrectivaResponse,
    AlertaResponse,
)

router = APIRouter(prefix="/api/alertas", tags=["alertas"])


async def _nombres(session, ids) -> dict[UUID, str | None]:
    """D7: el frontend no resuelve UUID (/api/usuarios es solo del admin)."""
    repositorio = SQLAlchemyUsuarioRepository(session)
    return {i: nombre_visible(await repositorio.obtener_por_id(i)) for i in set(ids) if i is not None}


async def _publicar_alerta_actualizada(
    request: Request, alerta: AlertaTermica | None, cambio: str, actor_id: UUID, instante: datetime | None
) -> None:
    """D6 (HU-23 esc. 3 / HU-32): avisa a los tableros abiertos del cambio de
    estado. Se llama SOLO después del COMMIT: si se publicara antes y el COMMIT
    fallara, otro tablero quitaría de «pendientes» una alerta que sigue
    PENDIENTE; y un cliente que relee /api/alertas al recibirlo debe ver ya el
    estado nuevo."""
    broadcaster = getattr(request.app.state, "sse_broadcaster", None)
    if broadcaster is None or alerta is None:
        return
    await broadcaster.publicar(
        evento_alerta_actualizada(alerta, cambio, actor_id, instante or datetime.now(tz=timezone.utc)),
        TIPO_SSE_ALERTA_ACTUALIZADA,
    )


def _accion_response(
    accion: AccionCorrectiva,
    nombres: dict[UUID, str | None],
    rectificada_por: dict[UUID, UUID] | None = None,
) -> AccionCorrectivaResponse:
    rectificada_por_id = (rectificada_por or {}).get(accion.id)
    return AccionCorrectivaResponse(
        id=accion.id,
        alert_id=accion.alert_id,
        usuario_id=accion.usuario_id,
        usuario_nombre=nombres.get(accion.usuario_id),
        decision=accion.decision,
        descripcion=accion.descripcion,
        justificacion=accion.justificacion,
        created_at=accion.created_at,
        corrige_accion_id=accion.corrige_accion_id,
        motivo_rectificacion=accion.motivo_rectificacion,
        rectificada_por_id=rectificada_por_id,
        vigente=rectificada_por_id is None,
    )


@router.get("", response_model=list[AlertaResponse])
async def listar_alertas(
    session: DbSessionDep,
    _usuario=Depends(require_roles(Rol.TECNICO, Rol.FARMACEUTICO, Rol.AUDITOR)),
    device_id: str | None = Query(default=None, pattern=PATRON_DEVICE_ID),
    revisada: bool | None = None,
    estado: str | None = None,
    limite: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> list[AlertaResponse]:
    alerta_repository = SQLAlchemyAlertaRepository(session)
    use_case = ConsultarAlertasUseCase(alerta_repository)
    alertas = await use_case.execute(
        device_id=device_id, revisada=revisada, estado=estado, limite=limite, offset=offset
    )
    nombres = await _nombres(session, (a.revisada_por for a in alertas))
    return [alerta_to_response(a, nombres.get(a.revisada_por)) for a in alertas]


@router.patch("/{alerta_id}/revisar", response_model=AlertaResponse)
async def revisar_alerta(
    alerta_id: UUID,
    session: DbSessionDep,
    request: Request,
    usuario=Depends(require_roles(Rol.FARMACEUTICO)),
) -> AlertaResponse:
    """HU-23 Escenario 1: PENDIENTE -> RECONOCIDA. El nombre del endpoint
    (/revisar) se conserva por compatibilidad; el efecto ahora es un
    reconocimiento formal con máquina de estados, no solo un booleano."""
    alerta_repository = SQLAlchemyAlertaRepository(session)
    use_case = MarcarAlertaRevisadaUseCase(alerta_repository, SQLAlchemyTrazabilidadRepository(session))
    try:
        alerta = await use_case.execute(alerta_id, usuario.id)
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    auditoria_repository = SQLAlchemyAuditLogRepository(session)
    await AuditarAccionCriticaUseCase(
        auditoria_repository, SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=usuario.id,
        accion="REVISAR_ALERTA",
        recurso=f"alertas/{alerta_id}",
        detalle={"nivel_riesgo": alerta.nivel_riesgo.value},
        ip_origen=request.client.host if request.client else None,
        device_id=alerta.device_id,
    )
    await session.commit()
    await _publicar_alerta_actualizada(request, alerta, CAMBIO_RECONOCIMIENTO, usuario.id, alerta.reconocida_en)
    return alerta_to_response(alerta, nombre_visible(usuario))


@router.get(
    "/{alerta_id}/acciones-correctivas",
    response_model=list[AccionCorrectivaResponse],
)
async def listar_acciones_correctivas(
    alerta_id: UUID,
    session: DbSessionDep,
    _usuario=Depends(require_roles(Rol.TECNICO, Rol.FARMACEUTICO, Rol.AUDITOR)),
) -> list[AccionCorrectivaResponse]:
    """HU-23 criterio 4: cronología de atención de una alerta (decisión,
    acción, justificación, responsable y timestamp), incluidas las
    rectificaciones (HU-28) — de solo lectura, sin permitir modificarla."""
    use_case = ConsultarAccionesCorrectivasUseCase(
        SQLAlchemyAlertaRepository(session), SQLAlchemyAccionCorrectivaRepository(session)
    )
    try:
        acciones = await use_case.execute(alerta_id)
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    # HU-28: qué acción rectificó a cuál; la que no fue rectificada es la vigente.
    rectificada_por = {a.corrige_accion_id: a.id for a in acciones if a.corrige_accion_id is not None}
    nombres = await _nombres(session, (a.usuario_id for a in acciones))
    return [_accion_response(a, nombres, rectificada_por) for a in acciones]


@router.post(
    "/{alerta_id}/acciones-correctivas",
    response_model=AccionCorrectivaResponse,
    status_code=status.HTTP_201_CREATED,
)
async def registrar_accion_correctiva(
    alerta_id: UUID,
    body: AccionCorrectivaCreateRequest,
    session: DbSessionDep,
    request: Request,
    # HU-27: la registra el Químico Farmacéutico responsable (H16). El técnico
    # no puede: registrar la acción sobre una alerta PENDIENTE la reconoce
    # (HU-23 esc. 1), y reconocer es solo del QF (PATCH /revisar). El
    # administrador conserva su acceso implícito (rbac.verificar_permiso).
    usuario=Depends(require_roles(Rol.FARMACEUTICO)),
) -> AccionCorrectivaResponse:
    """HU-27 + HU-23: acción correctiva sobre una alerta PENDIENTE o
    RECONOCIDA. Si estaba PENDIENTE, primero queda RECONOCIDA por quien
    registra la acción (REVISAR_ALERTA con origen `accion_correctiva`) y
    después ATENDIDA. 409 si ya estaba ATENDIDA (otra acción ganó)."""
    accion_repository = SQLAlchemyAccionCorrectivaRepository(session)
    alerta_repository = SQLAlchemyAlertaRepository(session)
    trazabilidad_repository = SQLAlchemyTrazabilidadRepository(session)
    auditoria_repository = SQLAlchemyAuditLogRepository(session)
    use_case = RegistrarAccionCorrectivaUseCase(
        accion_repository, alerta_repository, trazabilidad_repository, auditoria_repository
    )
    try:
        accion = await use_case.execute(
            alerta_id, usuario.id, body.descripcion, body.decision, body.justificacion,
            ip_origen=request.client.host if request.client else None,
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DomainError as exc:
        # HU-27 Escenario 2: la alerta ya no está vigente (otro usuario la
        # atendió primero) — 409, no un 500 ni una sobrescritura silenciosa.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    # La alerta ya cambió de estado (ATENDIDA) dentro del use case; se relee
    # para obtener su device_id y encadenar este evento en la cadena de ESE
    # dispositivo (HU-25/HU-28), no en la cadena de sistema. Se refresca: el
    # UPDATE atómico no pasa por la identidad de la sesión y el evento SSE (D6)
    # anuncia el estado y el instante de atención reales.
    alerta_para_auditoria = await alerta_repository.obtener_por_id(alerta_id, refrescar=True)
    await AuditarAccionCriticaUseCase(
        auditoria_repository, trazabilidad_repository
    ).execute(
        usuario_id=usuario.id,
        accion="REGISTRAR_ACCION_CORRECTIVA",
        # audit_logs.recurso es VARCHAR(100): ".../acciones-correctivas/<uuid>"
        # medía 102 y en PostgreSQL toda acción correctiva fallaba con 500
        # (SQLite, el de las pruebas, no valida longitudes).
        recurso=f"alertas/{alerta_id}/acciones/{accion.id}",
        detalle={"decision": body.decision, "descripcion": body.descripcion, "justificacion": body.justificacion},
        ip_origen=request.client.host if request.client else None,
        device_id=alerta_para_auditoria.device_id if alerta_para_auditoria else None,
    )
    await session.commit()
    await _publicar_alerta_actualizada(
        request, alerta_para_auditoria, CAMBIO_ATENCION, usuario.id,
        alerta_para_auditoria.atendida_en if alerta_para_auditoria else None,
    )
    return _accion_response(accion, {usuario.id: nombre_visible(usuario)})


@router.post(
    "/acciones-correctivas/{accion_id}/rectificar",
    response_model=AccionCorrectivaResponse,
    status_code=status.HTTP_201_CREATED,
)
async def rectificar_accion_correctiva(
    accion_id: UUID,
    body: AccionCorrectivaRectificarRequest,
    session: DbSessionDep,
    request: Request,
    usuario=Depends(require_roles(Rol.TECNICO, Rol.FARMACEUTICO)),
) -> AccionCorrectivaResponse:
    """HU-28: corrige la decisión, la acción y/o la justificación de la
    versión vigente creando un nuevo evento que referencia a la anterior, sin
    sobrescribirla (lo no enviado se hereda). Solo la versión vigente (409 si
    ya fue rectificada), por su autor o un farmacéutico (403 en otro caso),
    con motivo obligatorio y al menos un cambio real (422)."""
    accion_repository = SQLAlchemyAccionCorrectivaRepository(session)
    alerta_repository = SQLAlchemyAlertaRepository(session)
    trazabilidad_repository = SQLAlchemyTrazabilidadRepository(session)
    use_case = CorregirAccionCorrectivaUseCase(accion_repository, alerta_repository, trazabilidad_repository)
    try:
        accion = await use_case.execute(
            accion_id,
            usuario.id,
            body.descripcion,
            body.motivo_rectificacion,
            usuario.rol,
            nueva_decision=body.decision,
            nueva_justificacion=body.justificacion,
        )
    except RecursoNoEncontradoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermisoDenegadoError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except RectificacionSinCambiosError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    alerta_para_auditoria = await alerta_repository.obtener_por_id(accion.alert_id)
    auditoria_repository = SQLAlchemyAuditLogRepository(session)
    await AuditarAccionCriticaUseCase(auditoria_repository, trazabilidad_repository).execute(
        usuario_id=usuario.id,
        accion="RECTIFICAR_ACCION_CORRECTIVA",
        recurso=f"alertas/acciones-correctivas/{accion_id}/rectificar",
        detalle={
            "decision": accion.decision,
            "descripcion": accion.descripcion,
            "justificacion": accion.justificacion,
            "campos_enviados": [
                campo for campo in ("decision", "descripcion", "justificacion") if getattr(body, campo) is not None
            ],
            "corrige_accion_id": str(accion_id),
            "motivo_rectificacion": body.motivo_rectificacion,
        },
        ip_origen=request.client.host if request.client else None,
        device_id=alerta_para_auditoria.device_id if alerta_para_auditoria else None,
    )
    await session.commit()
    # HU-28: la alerta sigue ATENDIDA, pero su cronología cambió; el panel
    # abierto en otro tablero la vuelve a leer.
    await _publicar_alerta_actualizada(
        request, alerta_para_auditoria, CAMBIO_RECTIFICACION, usuario.id, accion.created_at
    )
    return _accion_response(accion, {usuario.id: nombre_visible(usuario)})
