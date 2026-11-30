import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import datetime, timezone
from uuid import UUID

import anyio
from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from src.domain.exceptions import CredencialesInvalidasError
from src.infrastructure.database.repositories.jti_repository import MOTIVO_TICKET_SSE, SQLAlchemyJtiRepository
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.infrastructure.security.jwt_handler import TicketSSE
from src.interface.api.deps import DbSessionDep, JWTHandlerDep, SettingsDep
from src.interface.api.sse_broadcaster import (
    CERRADO_POR_COLA_LLENA,
    EVENTO_RESINCRONIZAR,
    FIN_DEL_FLUJO,
    TAM_COLA_SUSCRIPTOR,
)

router = APIRouter(prefix="/api/sse", tags=["sse"])

logger = logging.getLogger("interface.api.sse_router")

# Devuelve False en cuanto la sesión que abrió el stream deja de ser válida.
SesionVigente = Callable[[], Awaitable[bool]]

# D9: tope de la comprobación de sesión de cada vuelta (protegida de la
# cancelación). Con la BD sana dura milisegundos; con PostgreSQL colgado, sin
# tope, un stream cuyo cliente ya se fue retenía su cupo (BE-019) y su cola
# hasta que vencieran los tiempos de la BD.
SEGUNDOS_MAX_COMPROBACION_SESION = 5.0

# HU-32 esc. 3 / BE-019: la cuenta ya tiene abiertos SSE_MAX_STREAMS_POR_USUARIO
# flujos (10 por defecto). Código estable, no un texto: el frontend lo traduce
# («Demasiadas pestañas en tiempo real») en vez de quedarse en «Reconectando…».
DETALLE_DEMASIADOS_FLUJOS = "demasiados_flujos"
SEGUNDOS_REINTENTO_FLUJOS = 15


def rechazar_si_flujos_agotados(abiertos: dict, usuario_id: UUID, maximo: int) -> None:
    """429 `demasiados_flujos` si la cuenta ya tiene `maximo` flujos abiertos.

    Lo comprueban la emisión del ticket (POST /api/auth/sse-ticket, que el
    frontend sí puede leer) y la apertura del stream (EventSource no expone el
    cuerpo ni el estado de un error, así que ahí solo cubre la carrera entre
    dos pestañas que pidieron ticket a la vez)."""
    if abiertos.get(usuario_id, 0) >= maximo:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=DETALLE_DEMASIADOS_FLUJOS,
            headers={"Retry-After": str(SEGUNDOS_REINTENTO_FLUJOS)},
        )


async def sesion_del_ticket_vigente(fabrica, ticket: TicketSSE) -> bool:
    """BE-010: la sesión que abrió el stream sigue valiendo.

    No basta con que no se haya cerrado con logout: el access token padre no
    debe haber caducado, y el usuario debe seguir activo y sin sesiones
    invalidadas (desactivación HU-45, cambio de rol o de contraseña)."""
    if ticket.token_padre_exp is not None and datetime.now(tz=timezone.utc) >= ticket.token_padre_exp:
        return False
    async with fabrica() as sesion:
        if ticket.token_padre_jti is not None and await SQLAlchemyJtiRepository(sesion).esta_invalidado(
            ticket.token_padre_jti
        ):
            return False
        usuario = await SQLAlchemyUsuarioRepository(sesion).obtener_por_id(ticket.usuario_id)
    if usuario is None or not usuario.is_active:
        return False
    return ticket.token_padre_iat is None or usuario.token_vigente(ticket.token_padre_iat)


async def _event_stream(
    request: Request,
    sesion_vigente: SesionVigente | None = None,
    al_cerrar: Callable[[], None] | None = None,
    ultimo_id: str | None = None,
) -> AsyncGenerator[str, None]:
    broadcaster = request.app.state.sse_broadcaster
    queue = broadcaster.subscribe()
    # HU-19 esc. 1: justo tras suscribirse (sin await de por medio), lo que se
    # perdió desde `ultimo_id`; None = no se puede reenviar completo.
    reenvio = broadcaster.reenviar_desde(ultimo_id)
    try:
        # Chunk inicial: fuerza el envío de headers a través de proxies y
        # dispara el evento `open` del EventSource del navegador.
        yield ": connected\n\n"
        if reenvio is None:
            logger.info("Stream SSE: no se puede reenviar desde %s; el cliente debe resincronizar.", ultimo_id)
            yield f"event: {EVENTO_RESINCRONIZAR}\ndata: {{}}\n\n"
        else:
            for mensaje in reenvio:
                yield f"{mensaje}\n\n"
        while True:
            # N1: el proceso se apaga (SIGTERM del redespliegue). Uvicorn no
            # llega al shutdown del lifespan (desconexión MQTT ordenada)
            # mientras quede un stream abierto; el navegador reconecta solo.
            if broadcaster.cerrado:
                logger.debug("Stream SSE cerrado: el servidor se está apagando.")
                break
            if await request.is_disconnected():
                logger.debug("Stream SSE cerrado: el cliente se desconectó.")
                break
            # La sesión se comprueba en CADA vuelta, no solo al abrir el stream.
            # Un stream SSE vive horas: si solo se validara al principio, cerrar
            # sesión dejaría el caudal de datos térmicos fluyendo hasta que el
            # navegador se cerrase, contradiciendo la revocación de JWT que el
            # sistema declara como control de seguridad (RF-17).
            if sesion_vigente is not None:
                # D9: detrás del BaseHTTPMiddleware el cierre del cliente se
                # descubre al enviar el fragmento anterior y llega como
                # cancelación justo cuando esta consulta ya está en vuelo.
                # Cancelada a medias, SQLAlchemy invalidaba la conexión y su
                # cierre (cancelado también) dejaba un ERROR con traceback en
                # cada cierre de pestaña. Protegida, la consulta termina (dura
                # milisegundos), la conexión vuelve sana al pool y la
                # cancelación se entrega en la espera siguiente.
                # El tope acota la espera si la BD no responde; vencido, la
                # sesión no se pudo comprobar y el stream se cierra (falla
                # cerrado): el navegador reconecta con un ticket nuevo.
                vigente: bool | None = None
                with anyio.CancelScope(shield=True), anyio.move_on_after(SEGUNDOS_MAX_COMPROBACION_SESION):
                    vigente = await sesion_vigente()
                if vigente is None:
                    logger.warning(
                        "Stream SSE cerrado: la sesión no pudo comprobarse en %.0f s (¿base de datos colgada?).",
                        SEGUNDOS_MAX_COMPROBACION_SESION,
                    )
                    break
                if not vigente:
                    # El navegador reconecta con un ticket nuevo; si la sesión ya
                    # no vale, ese ticket se rechaza y el cliente vuelve al login.
                    yield "event: sesion_expirada\ndata: {}\n\n"
                    break
            try:
                primero = await asyncio.wait_for(queue.get(), timeout=15.0)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            # HU-19 esc. 1 / HU-12: tras la comprobación de sesión se envía de
            # una vez todo lo que ya espera en la cola (lote). Comprobar antes
            # de CADA evento ataba el caudal del flujo a lo que tarda la base:
            # en una ráfaga (banco HU-12, 1000 lecturas) la cola de 100 se
            # llenaba y el flujo se cerraba con 9 eventos entregados.
            lote = [primero]
            while len(lote) < TAM_COLA_SUSCRIPTOR:
                try:
                    lote.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            terminar = False
            for mensaje in lote:
                if mensaje is FIN_DEL_FLUJO:
                    logger.debug("Stream SSE cerrado: el servidor se está apagando.")
                    terminar = True
                    break
                if mensaje is CERRADO_POR_COLA_LLENA:
                    # HU-32 esc. 3: el broadcaster ya lo registró y contó.
                    logger.debug("Stream SSE cerrado: el cliente no leía y su cola se llenó.")
                    terminar = True
                    break
                yield f"{mensaje}\n\n"
            if terminar:
                break
    except (asyncio.CancelledError, GeneratorExit):
        # D9: así termina un stream cuyo cliente se fue (pestaña cerrada,
        # navegación, red caída): un evento normal, no un error. Un fallo real
        # (p. ej. de la BD al comprobar la sesión) no pasa por aquí y se propaga.
        logger.debug("Stream SSE cerrado: el cliente se desconectó.")
        raise
    finally:
        broadcaster.unsubscribe(queue)
        if al_cerrar is not None:
            al_cerrar()


@router.get("/lecturas")
async def stream_lecturas(
    request: Request,
    ticket: str,
    jwt_handler: JWTHandlerDep,
    session: DbSessionDep,
    settings: SettingsDep,
    last_event_id: str | None = Query(
        default=None, max_length=64,
        description="HU-19: id del último evento recibido (el frontend abre un EventSource nuevo con otro ticket).",
    ),
    last_event_id_cabecera: str | None = Header(default=None, alias="Last-Event-ID", max_length=64),
) -> StreamingResponse:
    """RF-11: el dashboard consume actualizaciones en tiempo real vía SSE.

    Requiere un ticket efímero emitido en POST /api/auth/sse-ticket porque
    EventSource no puede enviar el header Authorization. El ticket es de UN
    SOLO USO: viaja como query param (puede quedar en logs de proxies), así
    que reutilizarlo se rechaza aunque no haya expirado.

    BE-009: el consumo del ticket y la revocación de la sesión se resuelven
    contra `jti_invalidados`, comunes a todas las instancias del backend.
    """
    try:
        datos_ticket = jwt_handler.validar_ticket_sse(ticket)
    except CredencialesInvalidasError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc

    jtis = SQLAlchemyJtiRepository(session)
    if not await jtis.invalidar(datos_ticket.jti, datos_ticket.exp, MOTIVO_TICKET_SSE):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Ticket SSE ya utilizado"
        )
    await session.commit()

    fabrica = request.app.state.session_factory
    # Un ticket cuya sesión ya se cerró o caducó entre la emisión y el uso no
    # abre nada.
    if not await sesion_del_ticket_vigente(fabrica, datos_ticket):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="La sesión fue cerrada"
        )

    async def sesion_vigente() -> bool:
        return await sesion_del_ticket_vigente(fabrica, datos_ticket)

    # BE-019: cada stream retiene una cola y una conexión durante horas; un
    # usuario no puede abrir un número ilimitado de ellos.
    abiertos = request.app.state.sse_streams_por_usuario
    usuario = datos_ticket.usuario_id
    rechazar_si_flujos_agotados(abiertos, usuario, settings.sse_max_streams_por_usuario)
    abiertos[usuario] = abiertos.get(usuario, 0) + 1
    liberado = False

    def liberar() -> None:
        # Idempotente: lo llama el `finally` del generador y, por si Starlette
        # cancela el stream antes de iniciarlo, la tarea de fondo de la respuesta.
        nonlocal liberado
        if liberado:
            return
        liberado = True
        restantes = abiertos.get(usuario, 1) - 1
        if restantes <= 0:
            abiertos.pop(usuario, None)
        else:
            abiertos[usuario] = restantes

    # HU-19 esc. 1: reconexión. La cabecera estándar la envía EventSource al
    # reconectar solo; el parámetro, un EventSource nuevo (ticket nuevo).
    ultimo_id = last_event_id_cabecera or last_event_id
    return StreamingResponse(
        _event_stream(request, sesion_vigente, liberar, ultimo_id),
        media_type="text/event-stream",
        background=BackgroundTask(liberar),
    )
