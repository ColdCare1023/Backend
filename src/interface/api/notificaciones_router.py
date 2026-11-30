"""HU-52 esc. 2: avisos de estado de entrega del proveedor de correo.

Un rechazo síncrono del proveedor ya queda como NOTIFICACION_FALLIDA en el
despachador. Lo que el proveedor detecta DESPUÉS de aceptar el mensaje
(rebote, falla de entrega, queja) solo llega por un aviso del proveedor. Este
endpoint lo recibe, lo audita (append-only, en la bitácora y en la cadena del
dispositivo) y, si es un rebote o una falla de un aviso de ColdCare, le aplica
la política de reintentos configurada: el aviso vuelve a pendiente
(`notificada_en` = NULL, un intento más) y se reprograma con la misma espera.

Vinculación: por las etiquetas que el transporte HTTP envía (`tags` de
Resend: alerta_id / incidente_id y device_id) o, si faltan, por el id del
proveedor (`email_id`) guardado en NOTIFICACION_ENVIADA.

Decisión provisional R5 (pendiente de ratificar con el asesor): dos formas de
autenticar, cualquiera basta:
- firma Svix de Resend (`svix-id`, `svix-timestamp`, `svix-signature`) con
  EMAIL_WEBHOOK_SVIX_SECRETO («whsec_…»), tolerancia de 5 min: Resend llama
  directamente, sin relé;
- secreto compartido en `X-ColdCare-Webhook-Secreto` (EMAIL_WEBHOOK_SECRETO,
  ≥ 32 caracteres), para un relé propio u otro proveedor.
Sin ninguno configurado el endpoint no existe (404), y lo dice antes de leer
el cuerpo: un cuerpo inválido tampoco revela que la ruta existe.
Un aviso repetido (mismo mensaje y tipo) se acepta sin aplicarse dos veces.
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, ValidationError

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.infrastructure.config import get_settings
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.audit_log_repository import SQLAlchemyAuditLogRepository
from src.infrastructure.database.repositories.incidente_repository import SQLAlchemyIncidenteRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from src.infrastructure.security.privacidad import enmascarar_emails
from src.interface.api.deps import DbSessionDep

logger = logging.getLogger("interface.api.notificaciones")

router = APIRouter(prefix="/api/notificaciones", tags=["notificaciones"])

LONGITUD_MINIMA_SECRETO = 32
CABECERA_SECRETO = "X-ColdCare-Webhook-Secreto"
PREFIJO_SVIX = "whsec_"
TOLERANCIA_SVIX_S = 5 * 60
# Avisos que significan «el correo aceptado no llegó»: devuelven el aviso a pendiente.
TIPOS_NO_ENTREGA = frozenset({"bounce", "failed"})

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
    # HU-52 esc. 2: el rebote se vinculó a un aviso y se reprogramó su envío.
    vinculado: bool = False
    reintento_programado: bool = False
    duplicado: bool = False


class _AvisoLibre(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tipo: str | None = None
    destinatario: str | None = None
    mensaje_id: str | None = None
    alerta_id: UUID | None = None
    incidente_id: UUID | None = None
    detalle: str | None = None
    # Formato Resend.
    type: str | None = None
    data: dict | None = None


def _uuid(valor) -> str | None:
    try:
        return str(UUID(str(valor))) if valor else None
    except ValueError:
        return None


def _normalizar(aviso: _AvisoLibre) -> dict:
    if aviso.type is not None:
        datos = aviso.data or {}
        destinatarios = datos.get("to") or []
        etiquetas = datos.get("tags") or {}
        if isinstance(etiquetas, list):  # [{name, value}] (formato de envío)
            etiquetas = {e.get("name"): e.get("value") for e in etiquetas if isinstance(e, dict)}
        if not isinstance(etiquetas, dict):
            etiquetas = {}
        mensaje_id = datos.get("email_id")
        return {
            "tipo": TIPO_RESEND.get(aviso.type, aviso.type),
            "destinatario": ", ".join(map(str, destinatarios)) if isinstance(destinatarios, list) else str(destinatarios),
            "mensaje_id": str(mensaje_id)[:100] if mensaje_id else None,
            "alerta_id": _uuid(etiquetas.get("alerta_id")),
            "incidente_id": _uuid(etiquetas.get("incidente_id")),
            "detalle": str((datos.get("bounce") or {}).get("message") or (datos.get("failed") or {}).get("reason")
                           or "")[:300] or None,
        }
    return {
        "tipo": aviso.tipo,
        "destinatario": aviso.destinatario,
        "mensaje_id": (aviso.mensaje_id or "")[:100] or None,
        "alerta_id": str(aviso.alerta_id) if aviso.alerta_id else None,
        "incidente_id": str(aviso.incidente_id) if aviso.incidente_id else None,
        "detalle": (aviso.detalle or "")[:300] or None,
    }


def _clave_svix(secreto: str) -> bytes | None:
    if not secreto.startswith(PREFIJO_SVIX):
        return None
    try:
        clave = base64.b64decode(secreto[len(PREFIJO_SVIX):], validate=True)
    except (binascii.Error, ValueError):
        return None
    return clave or None


def _firma_svix_valida(clave: bytes, request: Request, cuerpo: bytes) -> bool:
    """Firma Svix (la que usa Resend): HMAC-SHA256 de «id.timestamp.cuerpo»
    en base64, en una o varias entradas «v1,<firma>» separadas por espacio."""
    msg_id = request.headers.get("svix-id")
    marca = request.headers.get("svix-timestamp")
    firmas = request.headers.get("svix-signature")
    if not (msg_id and marca and firmas):
        return False
    try:
        instante = int(marca)
    except ValueError:
        return False
    if abs(time.time() - instante) > TOLERANCIA_SVIX_S:
        return False
    esperada = base64.b64encode(
        hmac.new(clave, f"{msg_id}.{marca}.".encode() + cuerpo, hashlib.sha256).digest()
    ).decode()
    for entrada in firmas.split():
        version, _, firma = entrada.partition(",")
        if version == "v1" and hmac.compare_digest(firma.encode(), esperada.encode()):
            return True
    return False


def _autenticar(request: Request, cuerpo: bytes) -> None:
    settings = get_settings()
    secreto = settings.email_webhook_secreto or ""
    secreto = secreto if len(secreto) >= LONGITUD_MINIMA_SECRETO else ""
    clave_svix = _clave_svix(settings.email_webhook_svix_secreto or "")
    if not secreto and clave_svix is None:
        # Desactivado: no se revela que el endpoint exista (ni se lee el cuerpo).
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    recibido = request.headers.get(CABECERA_SECRETO)
    if secreto and recibido and hmac.compare_digest(recibido.encode(), secreto.encode()):
        return
    if clave_svix is not None and _firma_svix_valida(clave_svix, request, cuerpo):
        return
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Firma o secreto inválido")


async def _vincular(session, datos: dict) -> dict | None:
    """Aviso de ColdCare al que se refiere el rebote: por etiquetas o, si no
    las trae, por el id del proveedor guardado al enviar."""
    if datos["alerta_id"] or datos["incidente_id"]:
        return {"alerta_id": datos["alerta_id"], "incidente_id": datos["incidente_id"]}
    if not datos["mensaje_id"]:
        return None
    filas = await SQLAlchemyAuditLogRepository(session).buscar_detalles(
        ["NOTIFICACION_ENVIADA"], "mensaje_id", datos["mensaje_id"], limite=1
    )
    if not filas:
        return None
    # EMAIL_DESTINOS_COPIA: el rebote de una copia queda auditado, pero no
    # devuelve a pendiente el aviso del principal, que sí se entregó (si no,
    # el reintento le reenviaría el correo al responsable).
    if filas[0].get("copia"):
        return None
    return {"alerta_id": _uuid(filas[0].get("alerta_id")), "incidente_id": _uuid(filas[0].get("incidente_id"))}


async def _ya_registrado(session, accion: str, datos: dict, entrega_id: str | None) -> bool:
    repositorio = SQLAlchemyAuditLogRepository(session)
    if datos["mensaje_id"]:
        filas = await repositorio.buscar_detalles([accion], "mensaje_id", datos["mensaje_id"], limite=20)
        if any(f.get("tipo") == datos["tipo"] for f in filas):
            return True
    if entrega_id:
        return bool(await repositorio.buscar_detalles([accion], "entrega_id", entrega_id, limite=1))
    return False


@router.post(
    "/estado-entrega",
    response_model=EstadoEntregaRespuesta,
    status_code=status.HTTP_202_ACCEPTED,
    include_in_schema=False,
)
async def recibir_estado_entrega(request: Request, session: DbSessionDep) -> EstadoEntregaRespuesta:
    cuerpo = await request.body()
    # La autenticación va antes de leer el cuerpo: desactivado = 404 siempre.
    _autenticar(request, cuerpo)
    try:
        aviso = _AvisoLibre.model_validate(json.loads(cuerpo))
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Aviso inválido") from exc

    datos = _normalizar(aviso)
    accion = ACCION_POR_TIPO.get(datos["tipo"] or "")
    if accion is None:
        return EstadoEntregaRespuesta(registrado=False, accion=None)
    entrega_id = (request.headers.get("svix-id") or "")[:100] or None
    if await _ya_registrado(session, accion, datos, entrega_id):
        return EstadoEntregaRespuesta(registrado=False, accion=accion, duplicado=True)

    vinculo = await _vincular(session, datos)
    alerta_id = UUID(vinculo["alerta_id"]) if vinculo and vinculo["alerta_id"] else None
    incidente_id = UUID(vinculo["incidente_id"]) if vinculo and vinculo["incidente_id"] else None
    device_id = None
    intentos = None
    if alerta_id is not None:
        repositorio_alertas = SQLAlchemyAlertaRepository(session)
        alerta = await repositorio_alertas.obtener_por_id(alerta_id)
        device_id = alerta.device_id if alerta else None
        if alerta is not None and datos["tipo"] in TIPOS_NO_ENTREGA:
            await SQLAlchemyTrazabilidadRepository(session).bloquear_cadena(alerta.device_id)
            intentos = await repositorio_alertas.registrar_rebote(alerta_id)
    elif incidente_id is not None:
        repositorio_incidentes = SQLAlchemyIncidenteRepository(session)
        incidente = await repositorio_incidentes.obtener(incidente_id)
        device_id = incidente.device_id if incidente else None
        if incidente is not None and datos["tipo"] in TIPOS_NO_ENTREGA:
            await SQLAlchemyTrazabilidadRepository(session).bloquear_cadena(incidente.device_id)
            intentos = await repositorio_incidentes.registrar_rebote(incidente_id)

    if alerta_id is not None and device_id is not None:
        recurso = f"alertas/{alerta_id}"
    elif incidente_id is not None and device_id is not None:
        recurso = f"incidentes/{incidente_id}"
    else:
        recurso = "notificaciones/correo"
    await AuditarAccionCriticaUseCase(
        SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
    ).execute(
        usuario_id=None,
        accion=accion,
        recurso=recurso,
        detalle={
            "tipo": datos["tipo"],
            "canal": "email",
            "destinatario": enmascarar_emails(datos["destinatario"] or ""),
            "mensaje_id": datos["mensaje_id"],
            "entrega_id": entrega_id,
            "alerta_id": str(alerta_id) if alerta_id and device_id else datos["alerta_id"],
            "incidente_id": str(incidente_id) if incidente_id and device_id else datos["incidente_id"],
            "device_id": device_id,
            "detalle": datos["detalle"],
            # Intento al que corresponde el envío rebotado (None si no se vinculó).
            "intento": intentos,
        },
        ip_origen=request.client.host if request.client else None,
        device_id=device_id,
    )
    await session.commit()
    logger.warning("Aviso del proveedor de correo: %s (%s)", accion, datos["tipo"])

    programado = False
    despachador = getattr(request.app.state, "notificaciones", None)
    if intentos is not None and despachador is not None:
        # Sin despachador vivo el aviso igual queda pendiente (estado en la
        # fila) y el barrido del próximo arranque lo recupera.
        try:
            programado = await despachador.reprogramar_tras_rebote(
                alerta_id=alerta_id, incidente_id=incidente_id if alerta_id is None else None, intentos=intentos
            )
        except Exception:  # pragma: no cover - el aviso ya quedó auditado y pendiente
            logger.exception("No se pudo reprogramar el aviso rebotado")
    return EstadoEntregaRespuesta(
        registrado=True, accion=accion, vinculado=device_id is not None, reintento_programado=programado,
    )
