import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

import aiomqtt
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.use_cases.actualizar_conectividad import (
    ActualizarConectividadUseCase,
    CambioConectividad,
)
from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.application.use_cases.clasificar_riesgo_termico import ClasificarRiesgoTermicoUseCase
from src.application.use_cases.detectar_anomalia_reloj import VENTANA_REFERENCIA as VENTANA_REFERENCIA_RELOJ
from src.application.use_cases.detectar_anomalia_reloj import anomalias_de_reloj
from src.application.use_cases.gestionar_dispositivos import ActualizarIntervaloReporteUseCase
from src.application.use_cases.gestionar_firmware import RegistrarResultadoOtaUseCase, normalizar_version
from src.application.use_cases.incidentes_lectura import abrir_incidente
from src.application.use_cases.predecir_riesgo_preventivo import PredecirRiesgoPreventivoUseCase
from src.application.use_cases.prueba_posesion import (
    REEMISION_MINIMA,
    espera_prueba,
    mensaje_desafio,
    preparar_desafio,
    verificar_posesion,
)
from src.application.use_cases.registrar_estado_nodo import (
    RegistrarEpisodioBufferUseCase,
    RegistrarEstadoNodoUseCase,
)
from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.application.use_cases.registrar_lectura_termica import (
    RegistrarLecturaTermicaUseCase,
    credencial_en_cuarentena,
    credencial_revocada,
)
from src.application.use_cases.retencion_compromiso import cerrar_retencion, evaluar_excursion_retenida
from src.application.use_cases.vigilar_sin_datos import CambioIncidente, resolver_sin_datos_por_lectura
from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.exceptions import (
    CredencialEnCuarentenaError,
    CredencialRevocadaError,
    DispositivoNoAutorizadoError,
    DomainError,
    LecturaInvalidaError,
)
from src.domain.repositories.i_incidente_repository import TIPO_COLISION_CLAVE
from src.infrastructure.ai import gobierno
from src.infrastructure.ai.prediccion_preventiva.servicio import obtener_servicio_preventivo
from src.infrastructure.ai.random_forest_service import CODIGO_DESACTIVADO, get_random_forest_service
from src.infrastructure.config import get_settings
from src.infrastructure.database.exclusion_instancia import ExclusionInstancia
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.audit_log_repository import (
    SQLAlchemyAuditLogRepository,
)
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.estado_nodo_repository import SQLAlchemyEstadoNodoRepository
from src.infrastructure.database.repositories.firmware_repository import SQLAlchemyFirmwareRepository
from src.infrastructure.database.repositories.incidente_repository import SQLAlchemyIncidenteRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.modelo_ia_repository import SQLAlchemyModeloIARepository
from src.infrastructure.database.repositories.prediccion_preventiva_repository import (
    SQLAlchemyPrediccionPreventivaRepository,
)
from src.infrastructure.database.repositories.trazabilidad_repository import (
    SQLAlchemyTrazabilidadRepository,
)
from src.infrastructure.database.session import _session_factory
from src.infrastructure.mqtt import contrato_v1
from src.infrastructure.mqtt.broker_admin import BrokerAdmin
from src.infrastructure.mqtt.mqtt_client import ESTADO_CONEXION, mqtt_session
from src.infrastructure.mqtt.payload_schema import (
    MAX_BYTES_PAYLOAD_MQTT,
    SCHEMA_VERSION_ACTUAL,
    SCHEMA_VERSIONS_SOPORTADAS,
    EventoDispositivoPayload,
    LecturaPayload,
    TipoEventoDispositivo,
)
from src.infrastructure.notifications.despachador import DespachadorNotificaciones
from src.infrastructure.security.rate_limiter import SlidingWindowRateLimiter
from src.interface.api.alertas_router import router as alertas_router
from src.interface.api.api_protection import instalar_proteccion_api
from src.interface.api.auditoria_router import router as auditoria_router
from src.interface.api.auth_router import router as auth_router
from src.interface.api.checklist_router import router as checklist_router
from src.interface.api.deps import (
    SEGUNDOS_REINTENTO_BD_INACCESIBLE,
    DbSessionDep,
    SesionNoVerificable,
    SettingsDep,
    get_admin_o_sesion_no_verificable,
)
from src.interface.api.dispositivos_router import router as dispositivos_router
from src.interface.api.firmware_router import router as firmware_router
from src.interface.api.ia_router import router as ia_router
from src.interface.api.lecturas_router import router as lecturas_router
from src.interface.api.mappers import evidencia_edge, lectura_to_response, tipo_sse_episodio, tipo_sse_lectura
from src.interface.api.notificaciones_router import router as notificaciones_router
from src.interface.api.reportes_router import router as reportes_router
from src.interface.api.security_headers import instalar_security_headers
from src.interface.api.sse_broadcaster import SSEBroadcaster
from src.interface.api.sse_router import router as sse_router
from src.interface.api.trazabilidad_router import router as trazabilidad_router
from src.interface.api.usuarios_router import router as usuarios_router
from src.interface.limitador_auditoria import LIMITE_AUDITORIA, auditar_suprimidos
from src.interface.tareas import VigilanteRespaldos, VigilanteSinDatos, tipo_sse

logger = logging.getLogger("interface.main")

# HU-44: última vez que se envió el desafío a cada nodo (el reenvío se espacia
# REEMISION_MINIMA). El tope de una fila de auditoría por minuto y clave
# durante la retención es LIMITE_AUDITORIA, compartido con el router y el
# vigilante.
_DESAFIOS_ENVIADOS: dict[str, float] = {}


def _toca_reenviar_desafio(device_id: str, sesion_nueva: bool) -> bool:
    previo = _DESAFIOS_ENVIADOS.get(device_id)
    return sesion_nueva or previo is None or time.monotonic() - previo >= REEMISION_MINIMA.total_seconds()


def _device_id_del_topic(topic: str, sufijo: str = "lecturas") -> str | None:
    """En `farmacias/{device_id}/{sufijo}` el segmento intermedio identifica
    al dispositivo autenticado ante el broker."""
    partes = topic.split("/")
    if len(partes) != 3 or partes[0] != "farmacias" or partes[2] != sufijo:
        return None
    return partes[1] or None


def _topico_ack(device_id: str) -> str:
    """HU-07: tópico donde el backend confirma, a nivel de aplicación, que una
    lectura hizo COMMIT en PostgreSQL. El ESP32 debe esperar este mensaje
    (no solo el PUBACK de transporte) antes de borrar el bloque de LittleFS."""
    return f"farmacias/{device_id}/ack"


async def _publicar_ack_lectura(
    client: aiomqtt.Client | None,
    device_id: str,
    reading_id: str | None,
    timestamp: datetime,
    estado: str = "commit_confirmado",
    boot_id: int | None = None,
    seq_no: int | None = None,
    contenido: bytes | None = None,
    status: str | None = None,
) -> None:
    """HU-07 Escenario 1: el acuse lógico se publica DESPUÉS de que la
    transacción de la lectura ya hizo COMMIT (se llama tras `session.commit()`
    en `_procesar_lectura_mqtt`), nunca antes. `client=None` en pruebas que
    invocan el manejador directamente sin un broker real: el acuse se omite
    sin romper el resto del pipeline, igual que hace `broadcaster.publicar`
    cuando no hay suscriptores SSE.

    `estado` distingue un COMMIT real (`"commit_confirmado"`) de un rechazo
    PERMANENTE ya auditado (`estado != "ok"`/dispositivo no autorizado,
    timestamp inválido): el firmware solo necesita SABER que el backend
    terminó de procesar esta lectura —para dejar de reintentarla y liberar
    el bloque de LittleFS— no reinterpretar el motivo. Sin esto, una lectura
    permanentemente rechazada nunca recibía acuse y el nodo la reintentaba
    para siempre, bloqueando toda la cola FIFO detrás de ella (core::drenar
    se detiene en el primer fallo de publicación)."""
    if client is None:
        return
    acuse: dict = {
        "device_id": device_id,
        "reading_id": reading_id,
        "timestamp": timestamp.isoformat(),
        "estado": estado,
    }
    # Contrato v1.0 (firmware ColdCare): el nodo correlaciona por boot_id+seq_no
    # y decide por `status` si libera el registro o lo pasa a cuarentena.
    if boot_id is not None and seq_no is not None:
        acuse.update(boot_id=boot_id, seq_no=seq_no, status=status or contrato_v1.STATUS_ACK.get(estado, "rejected"))
    # IOT-008: huella de los bytes EXACTOS recibidos. El nodo solo libera el
    # registro si coincide con la del JSON que publicó: un acuse ajeno (ACL
    # mal puesta, broker o backend comprometido) no borra evidencia.
    if contenido is not None:
        acuse["content_sha256"] = hashlib.sha256(contenido).hexdigest()
    cuerpo = json.dumps(
        acuse,
        # Compacto a propósito: el firmware extrae `reading_id` con una búsqueda de
        # texto plano (`"reading_id":"..."`, core::extraerCampoString) y no tolera el
        # espacio tras los dos puntos que emite json.dumps por defecto.
        separators=(",", ":"),
    )
    try:
        await client.publish(_topico_ack(device_id), payload=cuerpo, qos=1)
    except Exception:  # pragma: no cover - defensa: un fallo de publish no debe tumbar la ingesta
        logger.exception("No se pudo publicar el acuse lógico MQTT para %s", device_id)


def _payload_en_conflicto(existente, nueva) -> bool:
    """True si dos lecturas con la misma identidad traen valores distintos
    (HU-11 esc. 3 / HU-22 esc. 4): sensores, puerta, duración de la apertura y
    estados por sensor.
    `captured_at` queda fuera a propósito: el firmware lo vuelve a serializar
    al reintentar (docs/evidencias/HU-11_evidencia.md), y un reintento con
    boot_id+seq_no iguales es un duplicado, no un conflicto."""
    def distinto(a, b) -> bool:
        if a is None or b is None:
            return a is not b
        return abs(float(a) - float(b)) > 0.005

    def duracion_puerta(lectura) -> int | None:
        valor = (lectura.payload or {}).get("duracion_apertura_segundos")
        return int(valor) if isinstance(valor, (int, float)) and not isinstance(valor, bool) else None

    def estado_distinto(campo: str) -> bool:
        # HU-22 esc. 1/4: los estados por sensor se guardan (0047). Solo cuentan
        # si ambos lados los declaran: el firmware anterior no los envía.
        a, b = getattr(existente, campo, None), getattr(nueva, campo, None)
        return a is not None and b is not None and a != b

    return (
        distinto(existente.temperatura_interna, nueva.temperatura_interna)
        or distinto(existente.temperatura_ambiental, nueva.temperatura_ambiental)
        or distinto(existente.humedad_ambiental, nueva.humedad_ambiental)
        or existente.apertura_refrigerador != nueva.apertura_refrigerador
        or duracion_puerta(existente) != duracion_puerta(nueva)
        or any(estado_distinto(campo) for campo in _ESTADOS_DE_SENSOR)
    )


_ESTADOS_DE_SENSOR = (
    "estado_temperatura_interna",
    "estado_temperatura_ambiental",
    "estado_humedad_ambiental",
    "mc38_status",
)


# Última expulsión por dispositivo: se expulsa una vez por ventana, no con cada
# lectura (cada DELETE al broker es una llamada HTTP y el nodo reconecta).
_EXPULSIONES_REVOCADAS: dict[str, float] = {}
_VENTANA_EXPULSION_REVOCADA = 60.0
# SEG-01: el acuse `rejected` ya salió, pero el broker aún debe entregarlo al
# nodo; expulsar de inmediato lo corta y el nodo reintenta la lectura.
_PAUSA_ANTES_DE_EXPULSAR_S = 0.5


async def _expulsar_sesion_revocada(device_id: str) -> None:
    """HU-44: un nodo con credencial revocada que sigue publicando se expulsa una
    vez por ventana, no en cada intento. Es el mismo efecto de `DELETE /clients/{id}` que al revocar, y
    cubre la ventana en que el usuario sigue vivo en el broker (EMQX Serverless:
    se retira a mano en la consola)."""
    ahora = time.monotonic()
    ultima = _EXPULSIONES_REVOCADAS.get(device_id)
    if ultima is not None and ahora - ultima < _VENTANA_EXPULSION_REVOCADA:
        return
    _EXPULSIONES_REVOCADAS[device_id] = ahora
    await asyncio.sleep(_PAUSA_ANTES_DE_EXPULSAR_S)
    if await BrokerAdmin(get_settings()).desconectar_cliente(device_id) is False:
        logger.warning("No se pudo expulsar la sesión del dispositivo con credencial revocada: %s", device_id)


async def _procesar_mensaje_mqtt(
    message: aiomqtt.Message,
    broadcaster: SSEBroadcaster,
    client: aiomqtt.Client | None = None,
    notificaciones: DespachadorNotificaciones | None = None,
) -> None:
    """Despacha según el tópico. B-09: los mensajes de `/eventos` tienen su
    propio esquema; antes se validaban contra LecturaPayload, fallaban y se
    descartaban en silencio, así que las desconexiones del nodo nunca se
    registraban."""
    topico = str(message.topic)
    if topico.endswith("/eventos"):
        return await _procesar_evento_mqtt(message, broadcaster, client, notificaciones)
    return await _procesar_lectura_mqtt(message, broadcaster, client, notificaciones)


def _como_instante(valor) -> datetime | None:
    if not isinstance(valor, str):
        return None
    try:
        instante = datetime.fromisoformat(valor)
    except ValueError:
        return None
    return instante if instante.tzinfo else instante.replace(tzinfo=timezone.utc)


async def _publicar_desafio(client: aiomqtt.Client | None, device_id: str, nonce: str) -> None:
    if client is None:
        return
    try:
        await client.publish(_topico_ack(device_id), payload=mensaje_desafio(device_id, nonce), qos=1)
    except Exception:  # pragma: no cover - defensa: no debe tumbar la ingesta
        logger.exception("No se pudo publicar el desafío de posesión para %s", device_id)


async def _atender_retencion(
    device_id: str,
    client: aiomqtt.Client | None,
    broadcaster: SSEBroadcaster,
    notificaciones: DespachadorNotificaciones | None,
    *,
    temperatura: float | None = None,
    capturada_en: datetime | None = None,
    origen: str | None = None,
    boot_id: int | None = None,
    seq_no: int | None = None,
    sesion_nueva: bool = False,
) -> None:
    """HU-44: lo que se hace con un mensaje retenido por rotación por compromiso,
    después de auditarlo.

    - La regla 2-8 °C se aplica igual (P3): fuera de rango abre una excursión
      crítica de origen no verificado y se avisa. No se persiste como lectura.
    - Con la consola confirmada, el mensaje prueba que el nodo está en línea:
      se le (re)envía el desafío de posesión. La retención solo termina cuando
      el nodo lo firma con el token nuevo."""
    ahora = datetime.now(timezone.utc)
    excursion = None
    nonce = None
    async with _session_factory() as session:
        dispositivos = SQLAlchemyDeviceRepository(session)
        if origen is not None:
            excursion = await evaluar_excursion_retenida(
                SQLAlchemyIncidenteRepository(session),
                AuditarAccionCriticaUseCase(
                    SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
                ),
                device_id, temperatura, capturada_en, origen, ahora, boot_id=boot_id, seq_no=seq_no,
            )
        credencial = await dispositivos.obtener_credencial(device_id)
        if espera_prueba(credencial) and _toca_reenviar_desafio(device_id, sesion_nueva):
            nonce = await preparar_desafio(dispositivos, device_id, credencial, ahora)
        await session.commit()
    if excursion is not None:
        cambio, aviso = excursion
        if notificaciones is not None:
            notificaciones.encolar(aviso)
        await broadcaster.publicar(cambio.como_evento_sse(), tipo_sse(cambio))
    if nonce is not None:
        _DESAFIOS_ENVIADOS[device_id] = time.monotonic()
        await _publicar_desafio(client, device_id, nonce)


async def _procesar_prueba_posesion(evento: contrato_v1.EventoV1, broadcaster: SSEBroadcaster) -> None:
    """HU-44: respuesta del nodo al desafío. Solo una firma válida con el token
    nuevo termina la retención; una con el token anterior (consola sin cambiar)
    queda auditada y la retención sigue."""
    detalle = evento.detail or {}
    nonce, firma = detalle.get("nonce"), detalle.get("hmac")
    cambios = []
    async with _session_factory() as session:
        dispositivos = SQLAlchemyDeviceRepository(session)
        if not await dispositivos.esta_activo(evento.device_id):
            return
        auditoria = AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        )
        ahora = datetime.now(timezone.utc)
        if isinstance(nonce, str) and isinstance(firma, str):
            resultado = await verificar_posesion(dispositivos, evento.device_id, nonce, firma, ahora)
            verificada, motivo = resultado.verificada, resultado.motivo
        else:
            verificada, motivo = False, "formato_invalido"
        if motivo == "sin_retencion":
            return  # respuesta tardía o repetida: no hay nada que probar
        # Un fallo por minuto y motivo: quien tiene el token viejo puede
        # publicar respuestas falsas en bucle.
        suprimidos = 0 if verificada else LIMITE_AUDITORIA.permitir("pop_fallida", evento.device_id, motivo)
        if suprimidos is not None:
            await auditoria.execute(
                usuario_id=None,
                accion="CREDENCIAL_POSESION_VERIFICADA" if verificada else "PRUEBA_POSESION_FALLIDA",
                recurso=f"dispositivos/{evento.device_id}/credenciales",
                detalle={"motivo": motivo, "boot_id": evento.boot_id, "suprimidos_desde_anterior": suprimidos},
                ip_origen=None,
                device_id=evento.device_id,
            )
        if verificada:
            cambios = await cerrar_retencion(SQLAlchemyIncidenteRepository(session), auditoria, evento.device_id, ahora)
            # Lo que el limitador solo contó desde la última fila de cada clave
            # se perdería al terminar la retención: queda en una fila de cierre.
            await auditar_suprimidos(
                auditoria, evento.device_id, LIMITE_AUDITORIA.vaciar(evento.device_id), "verificada"
            )
        await session.commit()
    if not verificada:
        logger.warning("Prueba de posesión fallida para %s: %s", evento.device_id, motivo)
    # El aviso en tiempo real de un fallo pasa por el mismo tope que la
    # bitácora: respuestas falsas en bucle no deben inundar el SSE.
    if verificada or suprimidos is not None:
        await broadcaster.publicar(
            {"device_id": evento.device_id, "verificada": verificada, "motivo": motivo}, "prueba_posesion"
        )
    for cambio in cambios:
        await broadcaster.publicar(cambio.como_evento_sse(), tipo_sse(cambio))


async def _procesar_lectura_vigente(
    evento: contrato_v1.EventoV1,
    broadcaster: SSEBroadcaster,
    client: aiomqtt.Client | None,
    notificaciones: DespachadorNotificaciones | None,
) -> None:
    """HU-44: muestra de la última captura que el nodo publica mientras su cola
    está detenida por falta de acuse. Solo se usa durante la retención: el
    drenaje FIFO reintenta la lectura más antigua y, sin esta muestra, una
    excursión ocurrida en la ventana no se vería hasta el final."""
    async with _session_factory() as session:
        dispositivos = SQLAlchemyDeviceRepository(session)
        if not await dispositivos.esta_activo(evento.device_id) or not await credencial_en_cuarentena(
            dispositivos, evento.device_id
        ):
            return
    detalle = evento.detail or {}
    temperatura = detalle.get("temperatura_interna")
    if isinstance(temperatura, bool) or not isinstance(temperatura, (int, float)):
        temperatura = None
    seq_no = detalle.get("seq_no")
    await _atender_retencion(
        evento.device_id, client, broadcaster, notificaciones,
        temperatura=float(temperatura) if temperatura is not None else None,
        capturada_en=_como_instante(detalle.get("captured_at")),
        origen="lectura_vigente",
        boot_id=evento.boot_id,
        seq_no=seq_no if isinstance(seq_no, int) and not isinstance(seq_no, bool) else None,
    )


# Contrato v1.0: `event_type` → tipo interno. Los que no tienen equivalente se
# auditan con su propio nombre (ver `_evento_desde_v1`).
_EVENTOS_V1 = {
    "online": TipoEventoDispositivo.LWT_ONLINE,
    "lwt_offline": TipoEventoDispositivo.LWT_OFFLINE,
    "buffer_80": TipoEventoDispositivo.BUFFER_CAPACIDAD_ALTA,
    "buffer_saturado": TipoEventoDispositivo.BUFFER_SATURADO,
    "wifi_reconexion_prolongada": TipoEventoDispositivo.WIFI_RECONEXION_PROLONGADA,
    "conmutacion_respaldo": TipoEventoDispositivo.CONMUTACION_RESPALDO,
    "suministro_restablecido": TipoEventoDispositivo.CONMUTACION_RESPALDO,
    "respaldo_autonomia_critica": TipoEventoDispositivo.RESPALDO_BAJO,
}


async def _procesar_evento_v1(
    message: aiomqtt.Message,
    crudo: dict,
    broadcaster: SSEBroadcaster,
    client: aiomqtt.Client | None = None,
    notificaciones: DespachadorNotificaciones | None = None,
) -> None:
    """Eventos del firmware ColdCare (contrato v1.0)."""
    try:
        evento = contrato_v1.EventoV1.model_validate(crudo)
    except ValidationError as exc:
        logger.warning("Evento v1.0 inválido en tópico %s: %s", message.topic, exc.error_count())
        await _rechazar_evento_invalido_de_revocado(message, "esquema_v1")
        return
    device_topic = _device_id_del_topic(str(message.topic), sufijo="eventos")
    if device_topic is None or device_topic != evento.device_id:
        logger.warning("Descartado: evento v1.0 de %s en tópico de %s", evento.device_id, device_topic)
        await _auditar_rechazo_sin_acuse(
            "EVENTO_RECHAZADO_SUPLANTACION", "mqtt/eventos", device_topic,
            {"device_id_topico": device_topic, "device_id_payload": evento.device_id}, "suplantacion",
        )
        return

    # HU-44: los dos eventos de la retención por compromiso se atienden antes
    # del filtro que descarta lo que llega durante ella.
    if evento.event_type == "prueba_posesion":
        await _procesar_prueba_posesion(evento, broadcaster)
        return
    if evento.event_type == "lectura_vigente":
        await _procesar_lectura_vigente(evento, broadcaster, client, notificaciones)
        return

    ocurrido = evento.occurred_at or datetime.now(timezone.utc)
    sse = {
        "device_id": evento.device_id,
        "tipo_evento": evento.event_type,
        "timestamp": ocurrido.isoformat(),
        "detalle": evento.detail,
        "boot_id": evento.boot_id,
    }
    # estado_nodo llega cada 5 min: es telemetría de salud, no un hecho auditable.
    # Se emite por SSE para el dashboard pero no se escribe en la cadena de auditoría.
    # HU-54: sí deja el latido del nodo y, si cambió, su intervalo de captura
    # (`intervalo_s`), del que sale el umbral SIN_DATOS.
    if evento.event_type == "estado_nodo":
        if await _registrar_estado_nodo(evento):
            await _atender_retencion(evento.device_id, client, broadcaster, notificaciones)
            return
        await broadcaster.publicar(sse, "estado_nodo")
        return

    async with _session_factory() as session:
        device_repository = SQLAlchemyDeviceRepository(session)
        auditoria = AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        )
        if not await device_repository.esta_activo(evento.device_id):
            # BE-003: desconocido o dado de baja: se audita y no altera el estado.
            dado_de_baja = await device_repository.existe(evento.device_id)
            await auditoria.execute(
                usuario_id=None,
                accion="EVENTO_DISPOSITIVO_DADO_DE_BAJA" if dado_de_baja else "EVENTO_DISPOSITIVO_DESCONOCIDO",
                recurso="mqtt/eventos",
                detalle={"device_id": evento.device_id, "tipo_evento": evento.event_type},
                ip_origen=None,
            )
            await session.commit()
            return
        if await credencial_en_cuarentena(device_repository, evento.device_id):
            # HU-44: rotación por compromiso en curso: el evento puede venir de
            # quien tiene el token filtrado; no altera el estado del nodo.
            suprimidos = LIMITE_AUDITORIA.permitir("evento_retenido", evento.device_id)
            if suprimidos is not None:
                await auditoria.execute(
                    usuario_id=None,
                    accion="EVENTO_RETENIDO_ROTACION_COMPROMISO",
                    recurso="mqtt/eventos",
                    detalle={"device_id": evento.device_id, "tipo_evento": evento.event_type,
                             "suprimidos_desde_anterior": suprimidos},
                    ip_origen=None,
                )
                await session.commit()
            # Un `online` es una sesión nueva: el desafío anterior se perdió.
            await _atender_retencion(
                evento.device_id, client, broadcaster, notificaciones, sesion_nueva=evento.event_type == "online"
            )
            return
        if await credencial_revocada(device_repository, evento.device_id):
            # HU-44: credencial revocada: el evento no altera el estado del nodo.
            suprimidos = LIMITE_AUDITORIA.permitir("evento_revocado", evento.device_id)
            if suprimidos is not None:
                await auditoria.execute(
                    usuario_id=None,
                    accion="EVENTO_CREDENCIAL_REVOCADA",
                    recurso="mqtt/eventos",
                    detalle={"device_id": evento.device_id, "tipo_evento": evento.event_type,
                             "suprimidos_desde_anterior": suprimidos},
                    ip_origen=None,
                )
                await session.commit()
            await _expulsar_sesion_revocada(evento.device_id)
            return

        tipo = _EVENTOS_V1.get(evento.event_type)
        detalle: dict = {"tipo_evento": evento.event_type, "boot_id": evento.boot_id}
        if evento.detail:
            detalle["detalle"] = evento.detail
        if evento.occurred_at:
            detalle["occurred_at"] = evento.occurred_at.isoformat()
        cambio = None
        if tipo in (TipoEventoDispositivo.LWT_OFFLINE, TipoEventoDispositivo.LWT_ONLINE):
            # HU-13: reglas de transición (incluido el LWT obsoleto) y su
            # auditoría viven en el caso de uso. `desde` es el instante en que
            # el backend observa el cambio: la hora del nodo puede no estar
            # sincronizada y el LWT no trae hora.
            cambio = await ActualizarConectividadUseCase(device_repository, auditoria).execute(
                evento.device_id,
                "lwt" if tipo is TipoEventoDispositivo.LWT_OFFLINE else "online",
                boot_id=evento.boot_id,
                detalle=detalle,
            )
            if cambio is None:
                await session.commit()
                return
        else:
            await auditoria.execute(
                usuario_id=None,
                accion=(tipo.value if tipo else evento.event_type).upper(),
                recurso=f"dispositivos/{evento.device_id}",
                detalle=detalle,
                ip_origen=None,
                device_id=evento.device_id,
            )
            if evento.event_type == "arranque":
                await _registrar_version_arranque(device_repository, evento)
            elif evento.event_type == "buffer_saturado":
                # HU-48 esc. 2: además de auditarse, el episodio (desde, hasta,
                # causa, pérdidas) queda consultable para el tablero.
                await RegistrarEpisodioBufferUseCase(SQLAlchemyEstadoNodoRepository(session)).execute(
                    evento.device_id, evento.detail, recibido_en=datetime.now(timezone.utc)
                )
        # IOT-004: el resultado de un despliegue OTA lo informa el propio nodo.
        await RegistrarResultadoOtaUseCase(
            device_repository,
            SQLAlchemyFirmwareRepository(session),
            RegistrarHashEncadenadoUseCase(SQLAlchemyTrazabilidadRepository(session)),
        ).execute(evento.device_id, evento.event_type, evento.detail)
        await session.commit()

    await broadcaster.publicar(sse, evento.event_type)
    if cambio is not None:
        await broadcaster.publicar(cambio.como_evento_sse(), "conectividad")


async def _registrar_version_arranque(device_repository, evento: contrato_v1.EventoV1) -> None:
    """La versión que corre el nodo llega en cada `arranque`. Es la única vía
    para un firmware grabado por USB, que no emite eventos de OTA: sin ella la
    ficha conservaría el valor por defecto de la columna."""
    version = (evento.detail or {}).get("firmware_version")
    if not isinstance(version, str) or not version:
        return
    try:
        normalizada = normalizar_version(version)
    except DomainError:
        logger.warning("firmware_version ilegible en el arranque de %s", evento.device_id)
        return
    await device_repository.actualizar_firmware_version(evento.device_id, normalizada)


async def _registrar_estado_nodo(evento: contrato_v1.EventoV1) -> bool:
    """Devuelve True si el latido llegó durante una retención por compromiso
    (no se registra: puede venir de quien tiene el token filtrado)."""
    intervalo = (evento.detail or {}).get("intervalo_s")
    async with _session_factory() as session:
        dispositivos = SQLAlchemyDeviceRepository(session)
        if not await dispositivos.esta_activo(evento.device_id) or await credencial_revocada(
            dispositivos, evento.device_id
        ):
            return False
        if await credencial_en_cuarentena(dispositivos, evento.device_id):
            return True
        recibido_en = datetime.now(timezone.utc)
        await dispositivos.registrar_latido(evento.device_id, recibido_en)
        # HU-48: último estado del buffer LittleFS (pendientes, capacidad,
        # pérdidas), consultable en /api/dispositivos/estado-operativo.
        await RegistrarEstadoNodoUseCase(SQLAlchemyEstadoNodoRepository(session)).execute(
            evento.device_id,
            evento.detail,
            recibido_en=recibido_en,
            # Sin reloj sincronizado, la hora del nodo no sirve para ubicar los pendientes.
            ocurrido_en=evento.occurred_at if evento.time_quality != "unsynced" else None,
            boot_id=evento.boot_id,
        )
        if isinstance(intervalo, int) and not isinstance(intervalo, bool):
            try:
                await ActualizarIntervaloReporteUseCase(dispositivos).execute(
                    evento.device_id, intervalo, None, "dispositivo"
                )
            except DomainError:
                logger.warning("intervalo_s fuera de rango en estado_nodo de %s: %s", evento.device_id, intervalo)
        await session.commit()
    return False


async def _rechazar_evento_invalido_de_revocado(message: aiomqtt.Message, motivo: str) -> None:
    """HU-44 esc. 1: «rechaza y audita toda telemetría y todo evento posterior».
    Un evento que no supera el tamaño o el esquema se descarta; si su tópico es
    el de un equipo con la credencial revocada, además se audita como tal y se
    expulsa la sesión, igual que una lectura inválida (`_rechazar_payload_invalido`).
    El tópico es fiable: el ACL del broker solo deja publicar en el propio."""
    device_id = _device_id_del_topic(str(message.topic), sufijo="eventos")
    if device_id is None:
        return
    async with _session_factory() as session:
        if not await credencial_revocada(SQLAlchemyDeviceRepository(session), device_id):
            return
        suprimidos = LIMITE_AUDITORIA.permitir("evento_revocado", device_id)
        if suprimidos is not None:
            await AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            ).execute(
                usuario_id=None,
                accion="EVENTO_CREDENCIAL_REVOCADA",
                recurso="mqtt/eventos",
                detalle={"device_id": device_id, "evento_invalido": True, "motivo_descarte": motivo,
                         "suprimidos_desde_anterior": suprimidos},
                ip_origen=None,
            )
            await session.commit()
    await _expulsar_sesion_revocada(device_id)


async def _procesar_evento_mqtt(
    message: aiomqtt.Message,
    broadcaster: SSEBroadcaster,
    client: aiomqtt.Client | None = None,
    notificaciones: DespachadorNotificaciones | None = None,
) -> None:
    # BE-019: el mismo techo que las lecturas, ANTES de deserializar.
    if len(message.payload) > MAX_BYTES_PAYLOAD_MQTT:
        logger.warning(
            "Descartado: evento MQTT de %d bytes en %s (máximo %d).",
            len(message.payload), message.topic, MAX_BYTES_PAYLOAD_MQTT,
        )
        await _rechazar_evento_invalido_de_revocado(message, "tamano")
        return
    try:
        crudo = json.loads(message.payload)
    except (ValueError, RecursionError):
        crudo = None
    if contrato_v1.es_v1(crudo):
        await _procesar_evento_v1(message, crudo, broadcaster, client, notificaciones)
        return
    try:
        evento = EventoDispositivoPayload.model_validate_json(message.payload)
    except ValidationError as exc:
        logger.warning("Evento MQTT inválido en tópico %s: %s", message.topic, exc.error_count())
        await _rechazar_evento_invalido_de_revocado(message, "esquema")
        return

    # Mismo control anti-suplantación que en las lecturas: el device_id del
    # cuerpo debe coincidir con el tópico sobre el que el broker autorizó
    # publicar; si no, un nodo podría declarar offline a otro.
    device_topic = _device_id_del_topic(str(message.topic), sufijo="eventos")
    if device_topic is None or device_topic != evento.device_id:
        logger.warning(
            "Descartado: evento con device_id (%s) que no coincide con el tópico (%s)",
            evento.device_id,
            device_topic,
        )
        await _auditar_rechazo_sin_acuse(
            "EVENTO_RECHAZADO_SUPLANTACION", "mqtt/eventos", device_topic,
            {"device_id_topico": device_topic, "device_id_payload": evento.device_id}, "suplantacion",
        )
        return

    async with _session_factory() as session:
        device_repository = SQLAlchemyDeviceRepository(session)
        auditoria = AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            )
        # Un evento sobre un dispositivo no provisionado no debe crearlo por la
        # puerta de atrás: se audita y se descarta.
        if not await device_repository.esta_activo(evento.device_id):
            # BE-003: desconocido o dado de baja: se audita y no altera el estado.
            dado_de_baja = await device_repository.existe(evento.device_id)
            await auditoria.execute(
                usuario_id=None,
                accion="EVENTO_DISPOSITIVO_DADO_DE_BAJA" if dado_de_baja else "EVENTO_DISPOSITIVO_DESCONOCIDO",
                recurso="mqtt/eventos",
                detalle={"device_id": evento.device_id, "tipo_evento": evento.tipo_evento.value},
                ip_origen=None,
            )
            await session.commit()
            logger.warning("Evento de dispositivo no registrado o dado de baja: %s", evento.device_id)
            return
        if await credencial_en_cuarentena(device_repository, evento.device_id):
            # HU-44: rotación por compromiso en curso (ver arriba).
            suprimidos = LIMITE_AUDITORIA.permitir("evento_retenido", evento.device_id)
            if suprimidos is not None:
                await auditoria.execute(
                    usuario_id=None,
                    accion="EVENTO_RETENIDO_ROTACION_COMPROMISO",
                    recurso="mqtt/eventos",
                    detalle={"device_id": evento.device_id, "tipo_evento": evento.tipo_evento.value,
                             "suprimidos_desde_anterior": suprimidos},
                    ip_origen=None,
                )
                await session.commit()
            await _atender_retencion(
                evento.device_id, client, broadcaster, notificaciones,
                sesion_nueva=evento.tipo_evento is TipoEventoDispositivo.LWT_ONLINE,
            )
            return
        if await credencial_revocada(device_repository, evento.device_id):
            # HU-44: credencial revocada: el evento no altera el estado del nodo.
            suprimidos = LIMITE_AUDITORIA.permitir("evento_revocado", evento.device_id)
            if suprimidos is not None:
                await auditoria.execute(
                    usuario_id=None,
                    accion="EVENTO_CREDENCIAL_REVOCADA",
                    recurso="mqtt/eventos",
                    detalle={"device_id": evento.device_id, "tipo_evento": evento.tipo_evento.value,
                             "suprimidos_desde_anterior": suprimidos},
                    ip_origen=None,
                )
                await session.commit()
            logger.warning("Evento de dispositivo con credencial revocada: %s", evento.device_id)
            await _expulsar_sesion_revocada(evento.device_id)
            return

        detalle_auditoria: dict = {"tipo_evento": evento.tipo_evento.value}
        if evento.detalle:
            detalle_auditoria["detalle"] = evento.detalle

        cambio = None
        match evento.tipo_evento:
            case TipoEventoDispositivo.LWT_OFFLINE | TipoEventoDispositivo.LWT_ONLINE:
                # HU-13: firmware anterior al contrato v1.0 — sin boot_id, así
                # que el LWT se aplica sin la comparación de arranques.
                es_offline = evento.tipo_evento is TipoEventoDispositivo.LWT_OFFLINE
                cambio = await ActualizarConectividadUseCase(device_repository, auditoria).execute(
                    evento.device_id, "lwt" if es_offline else "online", detalle=detalle_auditoria
                )
                accion, tipo_sse = None, "desconexion" if es_offline else "reconexion"
            case TipoEventoDispositivo.ERROR_SENSOR:
                accion, tipo_sse = "ERROR_SENSOR", "fallo_sensor"
            case TipoEventoDispositivo.BUFFER_SATURADO:
                # HU-06 criterio 3: el `detalle` trae el conteo y el periodo
                # afectado (lo arma el firmware); aquí solo se audita, no se
                # reinterpreta — es evidencia de auditoría, no un dato
                # estructurado sobre el que este backend deba operar.
                accion, tipo_sse = "BUFFER_SATURADO", "saturacion_buffer"
            case TipoEventoDispositivo.BUFFER_CAPACIDAD_ALTA:
                accion, tipo_sse = "BUFFER_CAPACIDAD_ALTA", "capacidad_buffer_alta"
            case TipoEventoDispositivo.WIFI_RECONEXION_PROLONGADA:
                accion, tipo_sse = "WIFI_RECONEXION_PROLONGADA", "reconexion_prolongada"
            case TipoEventoDispositivo.CONMUTACION_RESPALDO:
                # HU-52 escenario 1: solo se audita/traza — el nodo sigue
                # midiendo y persistiendo en LittleFS (HU-06) igual que
                # cualquier otro periodo, con o sin red.
                accion, tipo_sse = "CONMUTACION_RESPALDO", "conmutacion_respaldo"
            case TipoEventoDispositivo.RESPALDO_BAJO:
                # HU-52 escenario 3: diagnóstico antes de un eventual apagado
                # ordenado del nodo — no implica que ya se haya apagado.
                accion, tipo_sse = "RESPALDO_BAJO", "respaldo_bajo"
            case TipoEventoDispositivo.FIRMWARE_UPDATE:
                if evento.firmware_version:
                    version = normalizar_version(evento.firmware_version)
                    await device_repository.actualizar_firmware_version(evento.device_id, version)
                    detalle_auditoria["firmware_version"] = version
                accion, tipo_sse = "FIRMWARE_ACTUALIZADO", "firmware_actualizado"

        if accion is not None:
            await auditoria.execute(
                usuario_id=None,
                accion=accion,
                recurso=f"dispositivos/{evento.device_id}",
                detalle=detalle_auditoria,
                ip_origen=None,
                device_id=evento.device_id,
            )
        await session.commit()

    await broadcaster.publicar(
        {
            "device_id": evento.device_id,
            "tipo_evento": evento.tipo_evento.value,
            "timestamp": evento.timestamp.isoformat(),
            "detalle": evento.detalle,
            "firmware_version": evento.firmware_version,
        },
        tipo_sse,
    )
    if cambio is not None:
        await broadcaster.publicar(cambio.como_evento_sse(), "conectividad")


def _inyectar_fallo_antes_del_commit(settings) -> None:
    """MQT-01 (solo pruebas): simula un fallo justo antes del COMMIT de la lectura,
    para comprobar que el nodo conserva el bloque (sin acuse) y lo reenvía. La
    configuración se niega a arrancar con esta opción en producción."""
    modo = settings.mqtt_prueba_fallo_antes_commit
    if not modo:
        return
    if modo.endswith("_una_vez"):
        marca = Path(settings.mqtt_prueba_fallo_marca)
        if marca.exists():
            return  # ya falló una vez: el interruptor sigue armado pero inactivo
        marca.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
        modo = modo.removesuffix("_una_vez")
    if modo == "excepcion":
        raise RuntimeError("fallo inyectado antes del commit")
    if modo == "salir":
        os._exit(70)


async def _auditar_rechazo_sin_acuse(
    accion: str, recurso: str, device_id: str | None, detalle: dict, motivo: str
) -> None:
    """Rechazo auditado SIN acuse: la identidad del emisor no es confiable (otro
    `device_id` en el payload) o no se pudo leer el mensaje (demasiado grande).
    Una fila por minuto y motivo: quien publica en bucle no inunda la bitácora."""
    clave = device_id or "desconocido"
    suprimidos = LIMITE_AUDITORIA.permitir(accion.lower(), clave, motivo)
    if suprimidos is None:
        return
    async with _session_factory() as session:
        await AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        ).execute(
            usuario_id=None,
            accion=accion,
            recurso=recurso,
            detalle={**detalle, "suprimidos_desde_anterior": suprimidos},
            ip_origen=None,
        )
        await session.commit()


async def _rechazar_payload_invalido(
    message: aiomqtt.Message,
    exc: ValidationError | None,
    client: aiomqtt.Client | None,
    errores: list[dict] | None = None,
) -> None:
    """HU-15: un payload que no cumple el contrato se rechaza sin detener la
    ingesta, queda auditado y —si trae `reading_id`— recibe acuse. Sin acuse el
    nodo reintentaría ese archivo para siempre y su cola FIFO no avanzaría."""
    device_id = _device_id_del_topic(str(message.topic))
    if exc is not None:
        errores = [
            {"campo": ".".join(str(p) for p in e["loc"]), "tipo": e["type"]} for e in exc.errors()[:10]
        ]
    logger.warning("Payload MQTT rechazado en %s: %s", message.topic, errores)
    if device_id is None:
        return
    try:
        crudo = json.loads(message.payload)
    except ValueError:
        crudo = None
    reading_id = None
    boot_id = seq_no = None
    if isinstance(crudo, dict) and crudo.get("device_id") == device_id:
        version = crudo.get("schema_version", SCHEMA_VERSION_ACTUAL)
        if type(version) is int and version in SCHEMA_VERSIONS_SOPORTADAS:
            id_legacy = crudo.get("reading_id")
            if isinstance(id_legacy, str) and 0 < len(id_legacy) <= 100:
                reading_id = id_legacy
        boot, seq = crudo.get("boot_id"), crudo.get("seq_no")
        # Un acuse permite mover el bloque a cuarentena. Su identidad debe
        # provenir literalmente del mensaje, sin convertir booleanos o decimales.
        if (type(boot) is int and 0 <= boot <= contrato_v1.UINT32
                and type(seq) is int and 1 <= seq <= contrato_v1.UINT32):
            boot_id, seq_no = boot, seq

    con_identidad = (isinstance(reading_id, str) and reading_id) or (boot_id is not None and seq_no is not None)
    async with _session_factory() as session:
        # HU-44 esc. 1 (decisión provisional R5): la autorización precede al
        # esquema también en el rechazo. Un equipo revocado (o dado de baja)
        # recibe `dispositivo_no_autorizado` aunque su payload sea inválido,
        # se audita como tal y se expulsa su sesión; no `payload_rechazado`.
        credencial = await SQLAlchemyDeviceRepository(session).obtener_credencial(device_id)
        revocada = bool(credencial and credencial["mqtt_token_hash"] and not credencial["mqtt_token_activo"])
        dado_de_baja = bool(credencial and not credencial["activo"])
        if revocada or dado_de_baja:
            suprimidos = LIMITE_AUDITORIA.permitir("lectura_revocada", device_id) if revocada else 0
            if suprimidos is not None:
                await AuditarAccionCriticaUseCase(
                    SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
                ).execute(
                    usuario_id=None,
                    accion="LECTURA_RECHAZADA_CREDENCIAL_REVOCADA" if revocada else "DISPOSITIVO_RECHAZADO",
                    recurso="mqtt/lecturas",
                    detalle={"device_id": device_id, "payload_invalido": True, "errores": errores}
                    | ({"suprimidos_desde_anterior": suprimidos} if revocada else {}),
                    ip_origen=None,
                )
                await session.commit()
            if con_identidad:
                await _publicar_ack_lectura(
                    client, device_id, reading_id, datetime.now(timezone.utc), estado="dispositivo_no_autorizado",
                    boot_id=boot_id, seq_no=seq_no, contenido=message.payload,
                    status=contrato_v1.STATUS_REVOCADO if revocada else None,
                )
            if revocada:
                await _expulsar_sesion_revocada(device_id)
            return
        await AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        ).execute(
            usuario_id=None,
            accion="LECTURA_RECHAZADA_ESQUEMA",
            recurso="mqtt/lecturas",
            detalle={
                "device_id": device_id, "reading_id": reading_id,
                "boot_id": boot_id, "seq_no": seq_no, "errores": errores,
            },
            ip_origen=None,
        )
        await session.commit()

    if con_identidad:
        await _publicar_ack_lectura(
            client, device_id, reading_id, datetime.now(timezone.utc), estado="payload_rechazado",
            boot_id=boot_id, seq_no=seq_no,
            contenido=message.payload,
        )


async def _atender_lectura_existente(
    existente: LecturaTermica,
    lectura: LecturaTermica,
    session: AsyncSession,
    payload: LecturaPayload,
    message: aiomqtt.Message,
    client: aiomqtt.Client | None,
    broadcaster: SSEBroadcaster,
    notificaciones: DespachadorNotificaciones | None,
) -> None:
    """HU-11 / HU-22 esc. 4: la identidad de la lectura ya está persistida.
    Lo usan la consulta previa y la inserción que pierde una carrera
    (`agregar_si_no_existe` con creada=False), para que ambas rutas comparen el
    contenido y acusen igual: un duplicado no se trata como un COMMIT nuevo."""
    logger.info("Lectura MQTT duplicada omitida: %s/%s", payload.device_id, payload.timestamp)
    # HU-11: un reenvío idéntico es un duplicado inocuo; el mismo identificador
    # con valores distintos es un CONFLICTO y no se puede descartar sin dejar
    # rastro: la lectura original se conserva y la recibida queda auditada.
    if _payload_en_conflicto(existente, lectura):
        auditoria = AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        )
        await auditoria.execute(
            usuario_id=None,
            accion="LECTURA_CONFLICTO",
            recurso="mqtt/lecturas",
            detalle={
                "device_id": payload.device_id,
                "timestamp": payload.timestamp.isoformat(),
                "reading_id_recibido": payload.reading_id,
                "boot_id_recibido": payload.boot_id,
                "seq_no_recibido": payload.seq_no,
                "reading_id_existente": existente.reading_id,
                "temperatura_interna_recibida": payload.temperatura_interna,
                "temperatura_ambiental_recibida": payload.temperatura_ambiental,
                "humedad_ambiental_recibida": payload.humedad_ambiental,
            },
            ip_origen=None,
        )
        colision = await abrir_incidente(
            SQLAlchemyIncidenteRepository(session), auditoria, payload.device_id, TIPO_COLISION_CLAVE,
            datetime.now(timezone.utc),
            {"boot_id": payload.boot_id, "seq_no": payload.seq_no,
             "reading_id": payload.reading_id, "timestamp": payload.timestamp.isoformat()},
        )
        await session.commit()
        if colision is not None:
            if notificaciones is not None:
                notificaciones.encolar(colision[1])
            await broadcaster.publicar(colision[0].como_evento_sse(), tipo_sse(colision[0]))
        logger.warning(
            "Conflicto de lectura MQTT %s/%s: mismo identificador, contenido distinto.",
            payload.device_id, payload.timestamp,
        )
        await _publicar_ack_lectura(
            client, payload.device_id, payload.reading_id, payload.timestamp,
            estado="conflicto_payload", boot_id=payload.boot_id, seq_no=payload.seq_no,
            contenido=message.payload,
        )
        return
    # HU-07 Escenario 2: el nodo puede reenviar un bloque cuyo COMMIT
    # ya ocurrió (el acuse anterior se perdió, o reanudó desde un
    # archivo previo al último confirmado). Confirmar de nuevo permite
    # que LittleFS lo borre en vez de reintentar indefinidamente.
    await _publicar_ack_lectura(
        client, payload.device_id, payload.reading_id or existente.reading_id, payload.timestamp,
        estado="duplicado", boot_id=payload.boot_id, seq_no=payload.seq_no,
        contenido=message.payload,
    )


async def _es_demo(session: AsyncSession, device_id: str) -> bool:
    """BE-015: solo un dispositivo dado de alta como demo admite lecturas simuladas."""
    dispositivo = await SQLAlchemyDeviceRepository(session).obtener(device_id)
    return dispositivo is not None and bool(dispositivo.get("es_demo"))


async def _rechazar_lectura_no_autorizada(
    exc: DispositivoNoAutorizadoError,
    session: AsyncSession,
    payload: LecturaPayload,
    message: aiomqtt.Message,
    client: aiomqtt.Client | None,
    broadcaster: SSEBroadcaster,
    notificaciones: DespachadorNotificaciones | None,
    *,
    simulada: bool = False,
) -> None:
    """HU-44: rechazo de la telemetría de un dispositivo que ya no aporta
    evidencia (dado de baja, credencial revocada o rotación por compromiso en
    curso). Lo usan la comprobación previa a la búsqueda de duplicados y la de
    `use_case.execute`, para que ambas auditen y acusen igual.

    `simulada`: la lectura trae simulated=true (BE-015)."""
    if isinstance(exc, CredencialEnCuarentenaError):
        # BE-015 dentro de la retención: una lectura que el propio equipo
        # declara simulada no es evidencia salvo en un equipo demo; no se le
        # aplica la regla 2-8 °C (ni incidente, ni correo, ni SSE). La
        # retención y el desafío de posesión siguen igual.
        evaluar = not simulada or await _es_demo(session, payload.device_id)
        suprimidos = LIMITE_AUDITORIA.permitir("lectura_retenida", payload.device_id)
        if suprimidos is not None:
            await AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            ).execute(
                usuario_id=None,
                accion="LECTURA_RETENIDA_ROTACION_COMPROMISO",
                recurso="mqtt/lecturas",
                detalle={"device_id": payload.device_id, "suprimidos_desde_anterior": suprimidos}
                | ({"simulated": True} if simulada else {}),
                ip_origen=None,
            )
            await session.commit()
        logger.warning("Lectura retenida: rotación por compromiso en curso para %s", payload.device_id)
        # HU-44: rechazo TRANSITORIO, sin acuse a propósito. El nodo legítimo
        # conserva la lectura en LittleFS y la reenvía cuando prueba que tiene
        # el token nuevo. La regla 2-8 °C se aplica igual (origen no verificado).
        await _atender_retencion(
            payload.device_id, client, broadcaster, notificaciones,
            temperatura=payload.temperatura_interna, capturada_en=payload.timestamp,
            origen="lectura_retenida" if evaluar else None, boot_id=payload.boot_id, seq_no=payload.seq_no,
        )
        return
    revocada = isinstance(exc, CredencialRevocadaError)
    # Revocada: tope de filas como en la retención; sin él cada reintento
    # del nodo encadena una fila nueva sin límite.
    suprimidos = LIMITE_AUDITORIA.permitir("lectura_revocada", payload.device_id) if revocada else 0
    if suprimidos is not None:
        await AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        ).execute(
            usuario_id=None,
            accion="LECTURA_RECHAZADA_CREDENCIAL_REVOCADA" if revocada else "DISPOSITIVO_RECHAZADO",
            recurso="mqtt/lecturas",
            detalle={"device_id": payload.device_id}
            | ({"suprimidos_desde_anterior": suprimidos} if revocada else {}),
            ip_origen=None,
        )
        await session.commit()
    logger.warning("Dispositivo no autorizado rechazado: %s (%s)", payload.device_id, exc)
    # HU-07: rechazo PERMANENTE ya auditado — sin acuse, el firmware
    # reintentaría este bloque para siempre y bloquearía toda la cola
    # FIFO detrás de él. HU-44: el acuse sale ANTES de expulsar la
    # sesión; si no, la desconexión se lo lleva y el nodo reintenta.
    await _publicar_ack_lectura(
        client, payload.device_id, payload.reading_id, payload.timestamp,
        estado="dispositivo_no_autorizado", boot_id=payload.boot_id, seq_no=payload.seq_no,
        contenido=message.payload,
        # Revocada: `revoked` (el nodo conserva su cola). Dado de baja: `rejected`.
        status=contrato_v1.STATUS_REVOCADO if revocada else None,
    )
    if revocada:
        await _expulsar_sesion_revocada(payload.device_id)


async def _procesar_lectura_mqtt(
    message: aiomqtt.Message,
    broadcaster: SSEBroadcaster,
    client: aiomqtt.Client | None = None,
    notificaciones: DespachadorNotificaciones | None = None,
) -> None:
    # El tamaño se comprueba ANTES de deserializar: la ingesta MQTT no pasa por
    # el middleware que acota el cuerpo de las peticiones REST, así que este es
    # el único punto donde se puede rechazar un mensaje desmesurado sin haberlo
    # convertido antes en objetos de Python.
    if len(message.payload) > MAX_BYTES_PAYLOAD_MQTT:
        logger.warning(
            "Descartado: payload MQTT de %d bytes en %s (máximo %d).",
            len(message.payload),
            message.topic,
            MAX_BYTES_PAYLOAD_MQTT,
        )
        await _auditar_rechazo_sin_acuse(
            "LECTURA_RECHAZADA_TAMANO", "mqtt/lecturas", _device_id_del_topic(str(message.topic)),
            {"device_id": _device_id_del_topic(str(message.topic)), "bytes": len(message.payload),
             "maximo": MAX_BYTES_PAYLOAD_MQTT},
            "tamano",
        )
        return

    try:
        crudo = json.loads(message.payload)
    except ValueError:
        crudo = None
    telemetria_v1: contrato_v1.TelemetriaV1 | None = None
    try:
        if contrato_v1.es_v1(crudo):
            # Contrato v1.0 (firmware ColdCare1023/IoT): se valida con su propio
            # esquema y se traduce al modelo interno; el resto del pipeline no cambia.
            if len(message.payload) > contrato_v1.PAYLOAD_MAX_BYTES:
                await _rechazar_payload_invalido(
                    message, None, client,
                    errores=[{"campo": "payload", "tipo": f"excede_{contrato_v1.PAYLOAD_MAX_BYTES}_bytes"}],
                )
                return
            telemetria_v1 = contrato_v1.TelemetriaV1.model_validate_json(message.payload, strict=True)
            payload = LecturaPayload.model_validate(
                contrato_v1.a_lectura_interna(telemetria_v1, datetime.now(timezone.utc))
            )
        else:
            # HU-15 esc. 3: el límite de 768 B del contrato vale también para el
            # formato anterior (el firmware vigente solo emite v1.0). Con identidad
            # recuperable se acusa `rejected`; sin ella no se inventa un acuse.
            if len(message.payload) > contrato_v1.PAYLOAD_MAX_BYTES:
                await _rechazar_payload_invalido(
                    message, None, client,
                    errores=[{"campo": "payload", "tipo": f"excede_{contrato_v1.PAYLOAD_MAX_BYTES}_bytes"}],
                )
                return
            payload = LecturaPayload.model_validate_json(message.payload)
    except ValidationError as exc:
        await _rechazar_payload_invalido(message, exc, client)
        return
    settings = get_settings()

    # Anti-suplantación: el device_id declarado en el payload debe coincidir
    # con el segmento del tópico sobre el que el broker autorizó publicar.
    device_topic = _device_id_del_topic(str(message.topic))
    if device_topic is None or device_topic != payload.device_id:
        logger.warning(
            "Descartado: tópico MQTT inválido o device_id (%s) no coincide con el tópico (%s)",
            payload.device_id,
            device_topic,
        )
        # Sin acuse: ese `device_id` no es confiable, el nodo real no lo envió.
        await _auditar_rechazo_sin_acuse(
            "LECTURA_RECHAZADA_SUPLANTACION", "mqtt/lecturas", device_topic,
            {"device_id_topico": device_topic, "device_id_payload": payload.device_id},
            "suplantacion",
        )
        return

    async with _session_factory() as session:
        lectura_repository = SQLAlchemyLecturaRepository(session)
        alerta_repository = SQLAlchemyAlertaRepository(session)
        trazabilidad_repository = SQLAlchemyTrazabilidadRepository(session)
        # HU-46: el legado solo decide si es la versión activa y aprobada del registro.
        modo_legado = gobierno.modo_legado_efectivo(settings)
        clasificar_use_case = ClasificarRiesgoTermicoUseCase(get_random_forest_service(), modo_legado)
        servicio_preventivo = obtener_servicio_preventivo(
            settings.ia_preventivo_modo, settings.ia_preventivo_version, settings.ia_preventivo_sha256
        )
        use_case = RegistrarLecturaTermicaUseCase(
            lectura_repository,
            alerta_repository,
            trazabilidad_repository,
            clasificar_use_case,
            device_repository=SQLAlchemyDeviceRepository(session),
            registro_dispositivos_estricto=settings.device_registry_estricto,
            audit_log_repository=SQLAlchemyAuditLogRepository(session),
            ventana_normalizacion_alerta_minutos=settings.alerta_ventana_normalizacion_minutos,
            minutos_normales_preventiva=settings.alerta_preventiva_minutos_normales,
            margen_proximidad_c=settings.alerta_proximidad_margen_c,
            antiguedad_maxima_horas=settings.lectura_antiguedad_max_horas,
            ia_legado_modo=modo_legado,
            ia_timeout_s=settings.ia_inferencia_timeout_s,
            ia_prueba_retardo_s=settings.ia_prueba_retardo_s,
            ia_prueba_excepcion=settings.ia_prueba_excepcion,
            incidente_repository=SQLAlchemyIncidenteRepository(session),
            prediccion_preventiva=(
                PredecirRiesgoPreventivoUseCase(
                    servicio_preventivo, lectura_repository, SQLAlchemyPrediccionPreventivaRepository(session)
                )
                if servicio_preventivo.habilitado
                else None
            ),
        )

        lectura = LecturaTermica(
            device_id=payload.device_id,
            timestamp=payload.timestamp,
            temperatura_ambiental=payload.temperatura_ambiental,
            humedad_ambiental=payload.humedad_ambiental,
            temperatura_interna=payload.temperatura_interna,
            apertura_refrigerador=payload.apertura_refrigerador,
            estado_conectividad=payload.estado_conectividad,
            reading_id=payload.reading_id,
            schema_version=payload.schema_version,
            boot_id=payload.boot_id,
            seq_no=payload.seq_no,
            time_quality=payload.time_quality,
            uptime_ms=payload.uptime_ms,
            # HU-22 esc. 1: estados de calidad por sensor (en v1, traducidos
            # por contrato_v1.a_lectura_interna).
            estado_temperatura_interna=payload.estado_temperatura_interna,
            estado_temperatura_ambiental=payload.estado_temperatura_ambiental,
            estado_humedad_ambiental=payload.estado_humedad_ambiental,
            mc38_status=payload.mc38_status,
            payload=evidencia_edge(
                firmware_version=payload.firmware_version,
                duracion_apertura_segundos=payload.duracion_apertura_segundos,
            ),
        )
        if telemetria_v1 is not None:
            lectura.payload = {**(lectura.payload or {}), **contrato_v1.evidencia_v1(telemetria_v1)}
        # HU-44 esc. 1: la autorización va ANTES de buscar la lectura existente.
        # Si no, un nodo revocado que reenvía una identidad ya guardada recibía
        # `duplicate` sin auditarse como rechazo, y con otro contenido abría
        # LECTURA_CONFLICTO, el incidente colision_clave y su correo.
        simulada = telemetria_v1 is not None and bool(telemetria_v1.simulated)
        try:
            await use_case.autorizar(lectura)
        except DispositivoNoAutorizadoError as exc:
            await _rechazar_lectura_no_autorizada(
                exc, session, payload, message, client, broadcaster, notificaciones, simulada=simulada
            )
            return
        # BE-015: una lectura simulada (firmware de demostración) solo se acepta
        # de un dispositivo dado de alta como demo. En un equipo del local
        # contaminaría alertas, notificaciones y reportes BPA con datos falsos.
        # HU-44 esc. 1: va DESPUÉS de autorizar; si no, un equipo revocado que
        # publique simulated=true recibía `payload_rechazado` y no se le expulsaba.
        if simulada:
            if not await _es_demo(session, payload.device_id):
                await AuditarAccionCriticaUseCase(
                    SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
                ).execute(
                    usuario_id=None,
                    accion="LECTURA_SIMULADA_RECHAZADA",
                    recurso="mqtt/lecturas",
                    detalle={"device_id": payload.device_id, "reading_id": payload.reading_id},
                    ip_origen=None,
                )
                await session.commit()
                logger.warning("Lectura simulada rechazada de un dispositivo no demo: %s", payload.device_id)
                await _publicar_ack_lectura(
                    client, payload.device_id, payload.reading_id, payload.timestamp,
                    estado="payload_rechazado", boot_id=payload.boot_id, seq_no=payload.seq_no,
                    contenido=message.payload,
                )
                return

        # Reenvío QoS1: no publicar un segundo SSE lógico. El caso de uso
        # conserva misma garantía en BD; este guard evita notificación doble.
        # HU-11: con boot_id+seq_no (firmware nuevo) esa es la identidad real
        # de la lectura; sin ellos se conserva device_id+timestamp.
        # Con boot_id+seq_no, el timestamp NO identifica la lectura: sin NTP dos
        # arranques repiten marcas (migración 0015).
        if payload.boot_id is not None and payload.seq_no is not None:
            existente = await lectura_repository.obtener_por_device_boot_seq(
                payload.device_id, payload.boot_id, payload.seq_no
            )
        else:
            existente = await lectura_repository.obtener_por_device_y_timestamp(
                payload.device_id, payload.timestamp
            )
        if existente is not None:
            await _atender_lectura_existente(
                existente, lectura, session, payload, message, client, broadcaster, notificaciones
            )
            return

        # IOT-007: reloj del nodo adelantado o con saltos dentro del arranque
        # (SNTP no autenticado). Se evalúa ANTES de persistir para dejar la
        # marca `reloj_en_duda` en la propia fila (evidencia de solo anexado:
        # no se puede fijar después); se audita solo si la lectura se guarda.
        anomalias: list = []
        if lectura.boot_id is not None and lectura.seq_no is not None:
            # El mismo instante que estamparía el caso de uso (HU-05).
            lectura.received_at = datetime.now(tz=timezone.utc)
            previas = await lectura_repository.listar_sincronizadas_anteriores(
                lectura.device_id, lectura.boot_id, lectura.seq_no, VENTANA_REFERENCIA_RELOJ,
            )
            anomalias = anomalias_de_reloj(lectura, previas)
            lectura.reloj_en_duda = bool(anomalias)
        episodio_previo = await alerta_repository.obtener_episodio_abierto(payload.device_id)
        try:
            lectura_guardada = await use_case.execute(lectura)
        except DispositivoNoAutorizadoError as exc:
            # Incluye la cuarentena (CredencialEnCuarentenaError): la credencial
            # pudo cambiar entre la comprobación previa y esta.
            await _rechazar_lectura_no_autorizada(
                exc, session, payload, message, client, broadcaster, notificaciones, simulada=simulada
            )
            return
        except LecturaInvalidaError as exc:
            # El caso de uso ya dejó el motivo del rechazo en audit_logs (p. ej.
            # LECTURA_RECHAZADA_TIMESTAMP); hay que confirmarlo o se pierde al
            # cerrarse la sesión sin commit.
            await session.commit()
            logger.warning(
                "Lectura inválida descartada para device %s: %s", payload.device_id, exc
            )
            # HU-07: mismo motivo que arriba — rechazo permanente, no un fallo
            # transitorio, así que también necesita acuse para liberar LittleFS.
            await _publicar_ack_lectura(
                client, payload.device_id, payload.reading_id, payload.timestamp,
                estado="lectura_invalida", boot_id=payload.boot_id, seq_no=payload.seq_no,
                contenido=message.payload,
            )
            return
        if use_case.lectura_existente is not None:
            # HU-22 esc. 4 (carrera): otra entrega con la misma identidad pasó
            # también la consulta previa y la persistió antes. Sin esto se acusaba
            # `commit_confirmado` con la fila ganadora: el conflicto no quedaba
            # auditado y el nodo borraba su copia.
            await _atender_lectura_existente(
                use_case.lectura_existente, lectura, session, payload, message, client, broadcaster,
                notificaciones,
            )
            return
        # IOT-007: se audita; la lectura se conserva (con su marca).
        if anomalias:
            auditoria_reloj = AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            )
            for anomalia in anomalias:
                await auditoria_reloj.execute(
                    usuario_id=None,
                    accion=anomalia.accion,
                    recurso=f"dispositivos/{lectura_guardada.device_id}",
                    detalle=anomalia.detalle,
                    ip_origen=None,
                )
                logger.warning("Anomalía de reloj %s: %s", anomalia.accion, anomalia.detalle)
        episodio_actual = await alerta_repository.obtener_episodio_abierto(payload.device_id)
        # HU-06: si este arranque ya tiene una lectura sincronizada, reconstruye la
        # hora de las capturadas sin NTP (incluida esta, si llegó sin sincronizar).
        if lectura_guardada.boot_id is not None:
            await lectura_repository.reanclar_no_sincronizadas(
                lectura_guardada.device_id, lectura_guardada.boot_id
            )
        # HU-13 criterio 4: un nodo que envía telemetría está conectado. Corrige
        # un LWT tardío del mismo arranque (reconexión antes del keepalive).
        cambio_conectividad: CambioConectividad | None = await ActualizarConectividadUseCase(
            SQLAlchemyDeviceRepository(session),
            AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            ),
        ).execute(
            lectura_guardada.device_id,
            "telemetria",
            boot_id=lectura_guardada.boot_id,
            detalle={"seq_no": lectura_guardada.seq_no},
        )
        # HU-54: la lectura cierra el incidente SIN_DATOS abierto en la misma
        # transacción, sin esperar a la próxima pasada de la tarea periódica.
        sin_datos_resuelto: CambioIncidente | None = await resolver_sin_datos_por_lectura(
            SQLAlchemyIncidenteRepository(session),
            AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            ),
            lectura_guardada.device_id,
            lectura_guardada.received_at or datetime.now(timezone.utc),
        )
        _inyectar_fallo_antes_del_commit(settings)
        await session.commit()

    # HU-53 (D2): el aviso por correo se ENCOLA después del COMMIT; el envío lo
    # hace el despachador fuera de este manejador, así que un proveedor lento o
    # caído no retrasa el acuse ni la lectura siguiente.
    if notificaciones is not None:
        notificaciones.encolar_todos(use_case.avisos_pendientes)
        notificaciones.encolar_todos(use_case.avisos_incidente)
    for cambio in use_case.cambios_incidente:
        await broadcaster.publicar(cambio.como_evento_sse(), tipo_sse(cambio))

    # HU-07 Escenario 1: el acuse lógico se publica DESPUÉS del COMMIT, nunca
    # antes ni en su lugar. Es lo único que autoriza al firmware a borrar el
    # bloque correspondiente de LittleFS.
    await _publicar_ack_lectura(
        client, lectura_guardada.device_id, lectura_guardada.reading_id, lectura_guardada.timestamp,
        boot_id=lectura_guardada.boot_id, seq_no=lectura_guardada.seq_no,
        contenido=message.payload,
    )

    evento_lectura = lectura_to_response(lectura_guardada).model_dump(mode="json")
    await broadcaster.publicar(evento_lectura, tipo_sse_lectura(lectura_guardada))

    # HU-18/21/34: se sigue riesgo_efectivo, no nivel_riesgo/model_class —
    # una excursión confirmada por rango abre/mantiene episodio de alerta
    # aunque la IA no haya podido clasificar la lectura.
    # Ronda 2b: el tipo lo decide `tipo_sse_episodio` (igual que la ingesta
    # HTTP): un episodio abierto distinto del previo es una alerta nueva.
    tipo_episodio = tipo_sse_episodio(episodio_previo, episodio_actual)
    if lectura_guardada.riesgo_efectivo is not None and tipo_episodio == "recuperacion":
        await broadcaster.publicar(evento_lectura, "recuperacion")
    elif lectura_guardada.riesgo_efectivo is not None and tipo_episodio is not None:
        await broadcaster.publicar(
            {
                **evento_lectura,
                "episodio_alerta": str(episodio_actual.id),
                "alerta_abierta": episodio_actual.episodio_abierto,
                "lectura_inicial_id": str(episodio_actual.lectura_inicial_id),
                "lectura_mas_reciente_id": str(episodio_actual.lectura_mas_reciente_id),
                "normalizacion_desde": (
                    episodio_actual.normalizacion_desde.isoformat()
                    if episodio_actual.normalizacion_desde else None
                ),
            },
            tipo_episodio,
        )

    if cambio_conectividad is not None:
        await broadcaster.publicar(cambio_conectividad.como_evento_sse(), "conectividad")
    if sin_datos_resuelto is not None:
        await broadcaster.publicar(sin_datos_resuelto.como_evento_sse(), tipo_sse(sin_datos_resuelto))


async def _auditar_modelos_rechazados(settings) -> None:
    """Un modelo que no pasa la verificación (hash que no coincide, versión no
    admitida) queda en la bitácora al arrancar, no solo en el log: es la
    evidencia de que el artefacto fue alterado o no es el aprobado."""
    rechazos: list[dict] = []
    if settings.ia_legado_modo != "desactivado":
        legado = get_random_forest_service()
        motivo = legado.motivo_rechazo()
        if motivo:
            rechazos.append({"modelo": "legado", "motivo": motivo, "motivo_codigo": legado.motivo_codigo()})
    servicio = obtener_servicio_preventivo(
        settings.ia_preventivo_modo, settings.ia_preventivo_version, settings.ia_preventivo_sha256
    )
    motivo = servicio.motivo_rechazo()
    if motivo:
        rechazos.append({
            "modelo": "preventivo", "motivo": motivo, "version": settings.ia_preventivo_version,
            "motivo_codigo": servicio.motivo_codigo(),
        })
    if not rechazos:
        return
    async with _session_factory() as session:
        auditoria = AuditarAccionCriticaUseCase(
            SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
        )
        for rechazo in rechazos:
            # HU-46 esc. 3: el rechazo del artefacto del modelo que decide
            # (modo activo) es un error crítico, además del MODELO_RECHAZADO
            # encadenado. Una configuración pendiente (p. ej. ninguna versión
            # activa tras /desactivar) o un modelo en sombra/experimental: aviso.
            critico = gobierno.rechazo_es_critico(settings, rechazo["modelo"], rechazo["motivo_codigo"])
            logger.log(
                logging.CRITICAL if critico else logging.WARNING,
                "Modelo rechazado (%s, %s): %s", rechazo["modelo"], rechazo["motivo_codigo"], rechazo["motivo"],
            )
            await auditoria.execute(
                usuario_id=None, accion="MODELO_RECHAZADO", recurso=f"ia/{rechazo['modelo']}",
                detalle=rechazo, ip_origen=None,
            )
        await session.commit()


def _estado_respaldos(vigilante: VigilanteRespaldos | None) -> dict:
    if vigilante is None:
        return {"vigilancia_activa": False, "estado": None, "ultimo_completado": None, "ultima_pasada": None}
    return {
        "vigilancia_activa": vigilante.activo,
        # None = al día o sin nada que vigilar; `fallido` | `vencido` = alerta crítica en el log.
        "estado": vigilante.estado,
        "ultimo_completado": vigilante.ultimo_completado.isoformat() if vigilante.ultimo_completado else None,
        "ultima_pasada": vigilante.ultima_pasada.isoformat() if vigilante.ultima_pasada else None,
    }


@functools.lru_cache(maxsize=1)
def _alembic_head() -> str | None:
    """HU-55 esc. 1: última migración que trae ESTE código (el directorio
    `alembic/` va en la imagen). Comparada con `alembic_revision` dice si el
    pre-deploy `alembic upgrade head` llegó a correr. Se calcula una vez; None
    si no se puede leer (nunca tumba /health/detalle)."""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        raiz = Path(__file__).resolve().parents[2]
        config = Config(str(raiz / "alembic.ini"))
        config.set_main_option("script_location", str(raiz / "alembic"))
        return ScriptDirectory.from_config(config).get_current_head()
    except Exception:  # pragma: no cover - imagen sin alembic/ o con varias cabezas
        logger.warning("No se pudo leer la cabeza de las migraciones de Alembic.", exc_info=True)
        return None


def _estado_mqtt(request: Request) -> dict:
    """HU-12 esc. 4: conexión MQTT vista por el backend (no consulta la BD)."""
    tarea_mqtt = getattr(request.app.state, "mqtt", None)
    return {
        "habilitado": tarea_mqtt is not None,
        "tarea_activa": tarea_mqtt is not None and not tarea_mqtt.done(),
        "conectado": ESTADO_CONEXION.conectado,
        "desde": ESTADO_CONEXION.desde.isoformat() if ESTADO_CONEXION.desde else None,
        # HU-12 esc. 2: mensajes descartados desde el arranque porque la
        # cola de su equipo estaba llena. Las lecturas el nodo las
        # reenvía (sin ACK); los eventos no, y se cuentan aparte.
        "descartados_cola_llena": ESTADO_CONEXION.descartados_cola_llena,
        "eventos_perdidos_cola_llena": ESTADO_CONEXION.eventos_perdidos_cola_llena,
    }


def _estado_notificaciones(request: Request) -> dict:
    despachador = getattr(request.app.state, "notificaciones", None)
    return {
        "worker_activo": despachador is not None and despachador.activo,
        "cola_pendiente": despachador.pendientes if despachador is not None else 0,
    }


def _resumen_bd_inaccesible(request: Request, con_503: bool) -> JSONResponse:
    """D4: /health/detalle con la BD inaccesible y la sesión sin verificar.

    Solo el resumen de componentes que se conoce sin BD (ver
    `get_admin_o_sesion_no_verificable` para la política de acceso). Con
    `HEALTH_DETALLE_BD_CAIDA_503` responde 503 + Retry-After (el servicio no
    persiste lecturas); por defecto 200 con `status: "degradado"`, que es lo
    que el panel desplegado sabe mostrar (ver Settings)."""
    return JSONResponse(
        status_code=503 if con_503 else 200,
        headers={"Retry-After": str(SEGUNDOS_REINTENTO_BD_INACCESIBLE)} if con_503 else None,
        content={
            "status": "degradado",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "db": "error",
            # La revocación, el usuario activo y el rol actual no pudieron
            # comprobarse: por eso no va el detalle completo.
            "sesion_verificada": False,
            "mqtt": _estado_mqtt(request),
            "notificaciones": _estado_notificaciones(request),
        },
    )


def _entero_o_none(valor: str | None) -> int | None:
    try:
        return int(valor) if valor else None
    except ValueError:
        return None


def _estado_modelos_ia(settings, version_activa: str | None = None) -> dict:
    """HU-16: estado de los modelos de IA para /health/detalle. Nunca lanza:
    un modelo alterado se informa como no disponible con su motivo.

    Las claves de primer nivel siguen describiendo el modelo legado; las
    aditivas `preventivo.*` y `en_uso` dicen qué modelo decide el riesgo y si
    es la versión activa del registro (`version_activa` viene de la base)."""
    try:
        modo_legado_efectivo = gobierno.modo_legado_efectivo(settings)
    except Exception:  # defensa en profundidad: el estado no tumba el endpoint
        modo_legado_efectivo = "experimental" if settings.ia_legado_modo == "activo" else settings.ia_legado_modo
    if settings.ia_legado_modo == "desactivado":
        legado = {"disponible": False, "version": None, "motivo_rechazo": None, "motivo_codigo": CODIGO_DESACTIVADO}
    else:
        try:
            legado = get_random_forest_service().estado()
        except Exception as exc:  # defensa en profundidad: el estado no tumba el endpoint
            legado = {
                "disponible": False, "version": None, "motivo_rechazo": f"error_al_consultar:{type(exc).__name__}",
                "motivo_codigo": "error_al_consultar",
            }
    try:
        servicio = obtener_servicio_preventivo(
            settings.ia_preventivo_modo, settings.ia_preventivo_version, settings.ia_preventivo_sha256
        )
        preventivo = {
            "modo": settings.ia_preventivo_modo,
            "motivo_rechazo": servicio.motivo_rechazo(),
            "motivo_codigo": servicio.motivo_codigo(),
            "disponible": servicio.disponible,
            "version": settings.ia_preventivo_version or None,
            "es_version_activa_registrada": servicio.es_version_activa_registrada(),
        }
    except Exception as exc:
        preventivo = {
            "modo": settings.ia_preventivo_modo, "motivo_rechazo": f"error_al_consultar:{type(exc).__name__}",
            "motivo_codigo": "error_al_consultar", "disponible": False, "version": None,
            "es_version_activa_registrada": False,
        }
    # Qué decide el riesgo efectivo de una lectura en rango (HU-20/HU-34):
    # el preventivo activo, el legado activo o, si no, solo la regla 2-8 °C
    # (el legado experimental es evidencia marcada, no decide).
    if settings.ia_preventivo_modo == "activo":
        en_uso = {
            "modelo": "preventivo", "version": preventivo["version"], "disponible": preventivo["disponible"],
            "aprobado": preventivo["disponible"] and preventivo["es_version_activa_registrada"]
            and preventivo["version"] == version_activa,
        }
    elif modo_legado_efectivo == "activo":
        en_uso = {
            "modelo": "legado", "version": legado.get("version"), "disponible": bool(legado.get("disponible")),
            "aprobado": bool(legado.get("disponible")) and bool(legado.get("hash_aprobado_fijado"))
            and version_activa is not None,
        }
    else:
        en_uso = {"modelo": "regla_2_8", "version": None, "disponible": False, "aprobado": False}
    return {
        **legado,
        "modo_legado": settings.ia_legado_modo,
        # HU-46: `activo` sin versión aprobada (o con el preventivo gobernando)
        # opera como `experimental`.
        "modo_legado_efectivo": modo_legado_efectivo,
        "preventivo": preventivo,
        "version_activa_registrada": version_activa,
        "en_uso": en_uso,
    }


async def _aplicar_version_activa() -> None:
    """HU-46 esc. 3: la versión activa de la base decide qué artefacto se
    acepta: el preventivo con IA_PREVENTIVO_MODO=activo, si no el legado."""
    async with _session_factory() as session:
        await gobierno.aplicar_desde_registro(get_settings(), SQLAlchemyModeloIARepository(session))


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    app.state.sse_broadcaster = SSEBroadcaster(
        tam_buffer_reenvio=settings.sse_tam_buffer_reenvio,
        segundos_retencion_sin_clientes=settings.sse_retencion_sin_clientes_s,
    )
    if (
        settings.environment == "production"
        and settings.mqtt_enabled
        and not (settings.broker_api_url and settings.broker_api_key and settings.broker_api_secret)
    ):
        # BE-002: sin la API de administración del broker, las credenciales de
        # dispositivo no se aprovisionan ni se revocan en la autenticación
        # integrada de EMQX.
        logger.warning(
            "BROKER_API_URL/BROKER_API_KEY/BROKER_API_SECRET no configurados: las credenciales de "
            "dispositivos no se aprovisionan ni se revocan en el broker."
        )
    # Una URL de la API mal escrita (por ejemplo sin /api/v5) hacía que cada
    # expulsión de sesión pareciera hecha; se comprueba una vez al arrancar y el
    # resultado queda en /health/detalle.
    app.state.broker_api = await BrokerAdmin(settings).verificar_api()
    if settings.environment != "test":
        try:
            await _aplicar_version_activa()
        except Exception:
            logger.exception("No se pudo leer la versión activa del modelo.")
        try:
            await _auditar_modelos_rechazados(settings)
        except Exception:  # el arranque no depende de poder auditar
            logger.exception("No se pudo auditar el rechazo de modelos al arrancar.")

    # HU-53: UNA instancia por proceso (D1) — la cola, el worker y los
    # reintentos de los avisos por correo viven aquí, no en cada lectura.
    app.state.notificaciones = DespachadorNotificaciones(settings, _session_factory)
    # HU-54: vigilancia periódica de nodos sin datos (una por proceso). Arranca
    # antes que la ingesta, pero solo cuenta el silencio con el consumidor MQTT
    # conectado (D2): un reinicio o un broker caído no abren SIN_DATOS falsos.
    app.state.vigilante_sin_datos = VigilanteSinDatos(
        _session_factory, app.state.sse_broadcaster, app.state.notificaciones,
        settings.sin_datos_periodo_segundos, settings.sin_datos_n_intervalos,
        ingesta=ESTADO_CONEXION, tope_sin_ingesta_segundos=settings.sin_datos_tope_sin_ingesta_segundos,
    )
    # HU-29 esc. 3: alerta crítica en este log si el respaldo programado falla.
    app.state.vigilante_respaldos = VigilanteRespaldos(
        _session_factory, settings.respaldo_vigilancia_periodo_segundos, settings.respaldo_max_antiguedad_horas,
    )
    if settings.environment != "test":
        await app.state.notificaciones.iniciar()
        app.state.vigilante_sin_datos.iniciar()
        app.state.vigilante_respaldos.iniciar()
    try:
        async with _ingesta_mqtt(app, settings):
            yield
    finally:
        await app.state.vigilante_respaldos.detener()
        await app.state.vigilante_sin_datos.detener()
        await app.state.notificaciones.detener()


@contextlib.asynccontextmanager
async def _ingesta_mqtt(app: FastAPI, settings) -> AsyncIterator[None]:
    if settings.mqtt_enabled and settings.environment != "test":

        async def manejador(client: aiomqtt.Client, message: aiomqtt.Message) -> None:
            await _procesar_mensaje_mqtt(
                message, app.state.sse_broadcaster, client, app.state.notificaciones
            )

        # La conexión y sus reintentos viven dentro de la tarea consumidora, así
        # que el arranque nunca se bloquea ni se cae por un broker inaccesible.
        # Se captura Exception y no solo MqttError a propósito: un fallo al
        # construir el cliente (configuración TLS, parámetros incompatibles con
        # la versión de aiomqtt) no es un MqttError y antes tumbaba el arranque
        # completo del backend en Railway.
        # D10 (HU-12 esc. 4): con client_id fijo, conectar mientras otra
        # instancia consume la expulsaría. El candado se toma dentro de la
        # tarea (no bloquea el arranque) y se suelta DESPUÉS de desconectar.
        exclusion = ExclusionInstancia(settings.database_url) if settings.mqtt_exclusion_instancia else None
        app.state.exclusion_mqtt = exclusion
        try:
            async with mqtt_session(settings, manejador, exclusion) as tarea_mqtt:
                app.state.mqtt = tarea_mqtt
                yield
        except Exception as exc:
            logger.exception(
                "No se pudo iniciar la ingesta MQTT (%s). Backend continúa sin MQTT.", exc
            )
            app.state.mqtt = None
            yield
        finally:
            if exclusion is not None:
                await exclusion.liberar()
    else:
        app.state.mqtt = None
        app.state.exclusion_mqtt = None
        yield


# (solicitudes, ventana en segundos) por cuenta.
LIMITE_RECUPERACION_POR_CUENTA = (3, 900)
LIMITE_CODIGOS_LOGIN_POR_CUENTA = (8, 900)


def create_app() -> FastAPI:
    settings = get_settings()
    es_produccion = settings.environment == "production"

    app = FastAPI(
        title="IoT Cadena de Frío Farmacéutica - Backend",
        description=(
            "Prototipo IoT + IA con trazabilidad digital verificable para el monitoreo "
            "de la cadena de frío de medicamentos termolábiles en farmacias independientes."
        ),
        version="1.0.0",
        lifespan=lifespan,
        # La documentación interactiva no se expone en producción.
        docs_url=None if es_produccion else "/docs",
        redoc_url=None if es_produccion else "/redoc",
        openapi_url=None if es_produccion else "/openapi.json",
    )

    app.state.login_rate_limiter = SlidingWindowRateLimiter(
        max_intentos=settings.login_max_intentos,
        ventana_segundos=settings.login_ventana_segundos,
        max_claves=settings.security_state_max_entries,
    )
    # BE-019: semáforos de operaciones costosas y streams SSE por usuario.
    app.state.semaforos_costosos = {}
    app.state.sse_streams_por_usuario = {}
    app.state.login_cuenta_rate_limiter = SlidingWindowRateLimiter(
        max_intentos=settings.login_cuenta_max_intentos,
        ventana_segundos=settings.login_cuenta_ventana_segundos,
        max_claves=settings.security_state_max_entries,
    )
    # Recuperación de contraseña: cuota por CUENTA (3 solicitudes / 15 min)
    # además de la de IP. Pasada la cuota la respuesta sigue siendo el mismo
    # 202, solo que sin emitir ni enviar nada: no revela si la cuenta existe y
    # no deja inundar el buzón de un tercero.
    app.state.recuperacion_cuenta_rate_limiter = SlidingWindowRateLimiter(
        max_intentos=LIMITE_RECUPERACION_POR_CUENTA[0],
        ventana_segundos=LIMITE_RECUPERACION_POR_CUENTA[1],
        max_claves=settings.security_state_max_entries,
    )
    # Códigos de login emitidos o reenviados por cuenta: cada uno es un correo.
    app.state.codigo_login_emision_rate_limiter = SlidingWindowRateLimiter(
        max_intentos=LIMITE_CODIGOS_LOGIN_POR_CUENTA[0],
        ventana_segundos=LIMITE_CODIGOS_LOGIN_POR_CUENTA[1],
        max_claves=settings.security_state_max_entries,
    )
    # BE-009: la revocación de tokens y el consumo de tickets SSE viven en la
    # tabla `jti_invalidados`. El stream SSE revalida la sesión con sesiones
    # propias de esta fábrica (las pruebas la sustituyen por la suya).
    app.state.session_factory = _session_factory

    # BE-022: Starlette ejecuta primero el ÚLTIMO middleware añadido. Orden
    # efectivo de fuera hacia dentro: cabeceras de seguridad → CORS → hosts
    # de confianza → límites de la API. Así las respuestas 413/429 de los
    # límites también llevan las cabeceras de seguridad y las de CORS (sin
    # ellas el navegador ni siquiera deja leer el 429 al frontend).
    instalar_proteccion_api(app, settings)
    if es_produccion:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
        # El frontend necesita leer cuándo reintentar tras un 429/503, el
        # total sin paginar de GET /api/lecturas (HU-31/HU-36) y el nombre de
        # archivo de las descargas (PDF BPA, CSV de bitácora HU-50). El
        # middleware reemplaza el Access-Control-Expose-Headers que ponga la
        # ruta, así que Content-Disposition tiene que declararse aquí.
        expose_headers=["Retry-After", "X-Total-Count", "Content-Disposition"],
    )
    instalar_security_headers(app, hsts=es_produccion)

    app.include_router(auth_router)
    app.include_router(usuarios_router)
    app.include_router(lecturas_router)
    app.include_router(alertas_router)
    app.include_router(trazabilidad_router)
    app.include_router(reportes_router)
    app.include_router(auditoria_router)
    app.include_router(ia_router)
    app.include_router(sse_router)
    app.include_router(dispositivos_router)
    app.include_router(firmware_router)
    app.include_router(checklist_router)
    app.include_router(notificaciones_router)

    @app.get("/health", tags=["health"])
    async def health() -> dict:
        # Liveness: NO consulta la base de datos a propósito. Si PostgreSQL cae,
        # Railway reiniciaría el backend en bucle sin arreglar nada; el estado de
        # las dependencias está en /health/detalle.
        return {"status": "ok", "timestamp": datetime.now(tz=timezone.utc).isoformat()}

    @app.get(
        "/health/detalle",
        tags=["health"],
        responses={
            200: {
                "description": "Estado de las dependencias. Con la BD inaccesible (D4) y sin "
                "HEALTH_DETALLE_BD_CAIDA_503, solo el resumen `{status: \"degradado\", db: \"error\", "
                "sesion_verificada: false, mqtt, notificaciones}`.",
            },
            503: {
                "description": "Solo con HEALTH_DETALLE_BD_CAIDA_503=true: BD inaccesible y sesión sin "
                "verificar. Mismo resumen `{status: \"degradado\", db: \"error\", sesion_verificada: false, "
                "mqtt, notificaciones}`.",
                "headers": {
                    "Retry-After": {
                        "description": "Segundos hasta volver a consultar.",
                        "schema": {"type": "integer"},
                    },
                },
            },
        },
    )
    async def health_detalle(
        request: Request,
        session: DbSessionDep,
        settings: SettingsDep,
        acceso=Depends(get_admin_o_sesion_no_verificable),
    ) -> dict:
        """HU-55: estado de las dependencias para el operador (solo administrador)."""
        # D4: con la BD inaccesible la sesión no puede verificarse; un token de
        # administrador recibe el resumen de componentes, nunca un 500.
        if isinstance(acceso, SesionNoVerificable):
            return _resumen_bd_inaccesible(request, settings.health_detalle_bd_caida_503)
        try:
            await session.execute(text("SELECT 1"))
            db = "ok"
        except Exception as exc:  # pragma: no cover - depende de una BD caída
            db = f"error: {type(exc).__name__}"
        try:
            revision = (await session.execute(text("SELECT version_num FROM alembic_version"))).scalar()
        except Exception:
            # Sin tabla alembic_version (BD creada con create_all en pruebas).
            await session.rollback()
            revision = None
        exclusion_mqtt = getattr(request.app.state, "exclusion_mqtt", None)
        exclusion = exclusion_mqtt.estado() if exclusion_mqtt is not None else None
        # D10: sin el candado esta instancia no consume MQTT (otra lo tiene o
        # PostgreSQL no responde). «pendiente» (aún no se intentó, al arrancar)
        # y «liberado» (cierre ordenado) no son una degradación.
        sin_candado = (
            exclusion is not None
            and not exclusion["lock_adquirido"]
            and exclusion.get("situacion") not in ("pendiente", "liberado")
        )
        vigilante = getattr(request.app.state, "vigilante_sin_datos", None)
        api_broker = getattr(request.app.state, "broker_api", None)
        broker_api = "sin_configurar" if api_broker is None else ("ok" if api_broker else "error")
        try:
            activa = await SQLAlchemyModeloIARepository(session).obtener_activa()
            version_activa = activa.version if activa is not None else None
        except Exception:  # pragma: no cover - depende de una BD caída
            await session.rollback()
            version_activa = None
        # HU-16: la carga del modelo es CPU y disco; fuera del bucle de eventos.
        modelo_ia = await asyncio.to_thread(_estado_modelos_ia, get_settings(), version_activa)
        # Un artefacto rechazado (alterado o distinto del aprobado) degrada el
        # estado; uno simplemente ausente, no: la ingesta no depende de la IA.
        modelo_rechazado = bool(modelo_ia["motivo_rechazo"] or modelo_ia["preventivo"]["motivo_rechazo"])
        return {
            "status": (
                "ok" if db == "ok" and broker_api != "error" and not modelo_rechazado and not sin_candado
                else "degradado"
            ),
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "db": db,
            "alembic_revision": revision,
            # HU-55 esc. 1: cabeza de migraciones del código desplegado. Si no
            # coincide con `alembic_revision`, el pre-deploy no se aplicó.
            "alembic_head": _alembic_head(),
            # Resultado de BrokerAdmin.verificar_api() al arrancar.
            "broker_api": broker_api,
            # D10 / HU-12 esc. 4: candado de instancia del consumidor (None
            # si la ingesta no arrancó o la exclusión está desactivada).
            "mqtt": {**_estado_mqtt(request), "exclusion_instancia": exclusion},
            "notificaciones": _estado_notificaciones(request),
            # HU-32 esc. 3: flujos SSE abiertos, tope de cola por flujo y
            # eventos descartados (flujos cerrados por cola llena).
            "sse": request.app.state.sse_broadcaster.estado(),
            # HU-55 / HU-12 esc. 4: con qué comando arrancó el proceso. Lo deja
            # scripts/arrancar_api.py (1 worker, proxy de confianza); None si el
            # panel de la plataforma arrancó uvicorn con otro comando.
            "arranque": {
                "lanzador": os.environ.get("COLDCARE_ARRANQUE") or None,
                "workers": _entero_o_none(os.environ.get("COLDCARE_WORKERS")),
            },
            # B-11: lo que el backend ve detrás del proxy de la plataforma. Con
            # las cabeceras bien configuradas, `esquema` es https y `ip_cliente`
            # es la del navegador, no la del proxy.
            "proxy": {
                "forwarded_allow_ips": os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
                "esquema": request.url.scheme,
                "ip_cliente": request.client.host if request.client else None,
                "x_forwarded_for_presente": "x-forwarded-for" in request.headers,
            },
            "vigilancia_sin_datos": {
                "activa": vigilante is not None and vigilante.activo,
                "ultima_pasada": vigilante.ultima_pasada.isoformat() if vigilante and vigilante.ultima_pasada else None,
                # HU-54 (D2): con la ingesta MQTT desconectada el silencio de
                # los nodos no corre (no se les culpa de un corte del backend).
                "en_espera_de_ingesta": vigilante is not None and vigilante.en_espera_de_ingesta,
            },
            # HU-29 esc. 3: resultado del respaldo programado visto desde el backend.
            "respaldos": _estado_respaldos(getattr(request.app.state, "vigilante_respaldos", None)),
            # HU-16 esc. 2: modelo no disponible y por qué (sin rutas ni secretos).
            "modelo_ia": modelo_ia,
        }

    return app


app = create_app()
