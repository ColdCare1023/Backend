"""HU-52 esc. 2: avisos de estado de entrega del proveedor de correo.

Un rechazo síncrono del proveedor ya queda como NOTIFICACION_FALLIDA en el
despachador. Lo que el proveedor detecta DESPUÉS de aceptar el mensaje
(rebote, falla de entrega, queja) solo llega por un aviso del proveedor o de
un relé propio. Este endpoint lo recibe y lo deja auditado (append-only, en la
bitácora y en la cadena del dispositivo si se conoce la alerta).

Decisión provisional R5 (pendiente de ratificar con el asesor): protección por
secreto compartido en la cabecera `X-ColdCare-Webhook-Secreto`
(EMAIL_WEBHOOK_SECRETO). Sin secreto configurado el endpoint no existe (404).
Acepta un cuerpo propio ({tipo, destinatario, mensaje_id, alerta_id, detalle})
o el formato de eventos de Resend ({type: "email.bounced", data: {...}}); la
firma Svix de Resend no se verifica aquí: con Resend se usa un relé que añada
la cabecera, o se amplía este endpoint.
"""

import hmac
import logging
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.infrastructure.config import get_settings
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.audit_log_repository import SQLAlchemyAuditLogRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from src.infrastructure.security.privacidad import enmascarar_emails
from src.interface.api.deps import DbSessionDep

logger = logging.getLogger("interface.api.notificaciones")

router = APIRouter(prefix="/api/notificaciones", tags=["notificaciones"])

LONGITUD_MINIMA_SECRETO = 32
CABECERA_SECRETO = "X-ColdCare-Webhook-Secreto"

# Tipo de aviso -> acción auditada. Los que no están (entregado, demorado,
# abierto...) se aceptan sin registrar: no son una falla de entrega.
ACCION_POR_TIPO = {
    "bounce": "NOTIFICACION_REBOTADA",
    "complained": "NOTIFICACION_REBOTADA",
    "failed": "NOTIFICACION_FALLIDA_PROVEEDOR",
}
# Formato de eventos de Resend.
TIPO_RESEND = {
    "email.bounced": "bounce",
    "email.complained": "complained",
    "email.failed": "failed",
    "email.delivered": "delivered",
    "email.delivery_delayed": "delayed",
}


class EstadoEntregaRespuesta(BaseModel):
    registrado: bool
    accion: str | None = None


class _AvisoLibre(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tipo: str | None = None
    destinatario: str | None = None
    mensaje_id: str | None = None
    alerta_id: UUID | None = None
    detalle: str | None = None
    # Formato Resend.
    type: str | None = None
    data: dict | None = None


def _normalizar(aviso: _AvisoLibre) -> dict:
    if aviso.type is not None:
        datos = aviso.data or {}
        destinatarios = datos.get("to") or []
        etiquetas = datos.get("tags") or {}
        alerta = etiquetas.get("alerta_id") if isinstance(etiquetas, dict) else None
        return {
            "tipo": TIPO_RESEND.get(aviso.type, aviso.type),
            "destinatario": ", ".join(destinatarios) if isinstance(destinatarios, list) else str(destinatarios),
            "mensaje_id": datos.get("email_id"),
            "alerta_id": str(alerta) if alerta else None,
            "detalle": str((datos.get("bounce") or {}).get("message") or "")[:300] or None,
        }
    return {
        "tipo": aviso.tipo,
        "destinatario": aviso.destinatario,
        "mensaje_id": aviso.mensaje_id,
        "alerta_id": str(aviso.alerta_id) if aviso.alerta_id else None,
        "detalle": (aviso.detalle or "")[:300] or None,
    }


@router.post(
    "/estado-entrega",
    response_model=EstadoEntregaRespuesta,
    status_code=status.HTTP_202_ACCEPTED,
    include_in_schema=False,
)
async def recibir_estado_entrega(
    aviso: _AvisoLibre,
    request: Request,
    session: DbSessionDep,
    secreto: str | None = Header(default=None, alias=CABECERA_SECRETO),
) -> EstadoEntregaRespuesta:
    configurado = get_settings().email_webhook_secreto or ""
    if len(configurado) < LONGITUD_MINIMA_SECRETO:
        # Desactivado: no se revela que el endpoint exista.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    if not secreto or not hmac.compare_digest(secreto.encode(), configurado.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Secreto inválido")

    datos = _normalizar(aviso)
    accion = ACCION_POR_TIPO.get(datos["tipo"] or "")
    if accion is None:
        return EstadoEntregaRespuesta(registrado=False, accion=None)

    device_id = None
    if datos["alerta_id"]:
        try:
            alerta = await SQLAlchemyAlertaRepository(session).obtener_por_id(UUID(datos["alerta_id"]))
        except ValueError:
            alerta = None
        device_id = alerta.device_id if alerta else None
    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=None,
        accion=accion,
        recurso=f"alertas/{datos['alerta_id']}" if datos["alerta_id"] else "notificaciones/correo",
        detalle={
            "tipo": datos["tipo"],
            "canal": "email",
            "destinatario": enmascarar_emails(datos["destinatario"] or ""),
            "mensaje_id": datos["mensaje_id"],
            "alerta_id": datos["alerta_id"],
            "device_id": device_id,
            "detalle": datos["detalle"],
        },
        ip_origen=request.client.host if request.client else None,
        device_id=device_id,
    )
    await session.commit()
    logger.warning("Aviso del proveedor de correo: %s (%s)", accion, datos["tipo"])
    return EstadoEntregaRespuesta(registrado=True, accion=accion)
