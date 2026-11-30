"""HU-53: entrega del aviso por correo fuera de la ingesta y después del COMMIT.

HU-54: el mismo despachador entrega el aviso de un incidente SIN_DATOS
(`AvisoSinDatos`), con las mismas garantías: después del COMMIT, una vez por
incidente (`notificado_en`) y reintentos auditados.

HU-53 (v3.3): el SMS se retiró del alcance; el aviso externo es solo por
correo. El único canal opcional que queda es Telegram (desactivado por
defecto), sin auditoría propia.

Flujo (D2 de la especificación):

    lectura ─> RegistrarLecturaTermicaUseCase ─> avisos_pendientes
                       └─ session.commit() ─> despachador.encolar(aviso)
                                                   │ asyncio.Queue
                                                   ▼
                                      worker (una tarea, lifespan)
        1. alerta ya notificada (notificada_en)          → se descarta
        2. sin transporte de correo → NOTIFICACION_NO_ENVIADA (sigue pendiente)
        3. destinatario: responsable del dispositivo, o el de respaldo
        4. transporte.enviar()
        5. éxito → notificada_en + NOTIFICACION_ENVIADA
           fallo → intentos + NOTIFICACION_FALLIDA, y reintento con espera
        6. alerta térmica (crítica o preventiva): un correo más por cada copia de
           EMAIL_DESTINOS_COPIA (sin repetir al principal), cada uno con su
           fila de auditoría y sus intentos en `notificaciones_copia`

Garantías:

- **No bloquea la ingesta.** El consumidor MQTT solo hace `put_nowait`; un
  proveedor lento retrasa a lo sumo el siguiente correo, nunca la siguiente
  lectura.
- **Una vez por episodio.** `notificada_en` es persistente: sobrevive al
  reinicio del backend y a la reapertura del episodio dentro de la ventana de
  normalización (mismo id de alerta).
- **Fallos visibles.** Cada intento queda en `audit_logs` y en la cadena del
  dispositivo; un aviso que no salió no pasa por enviado.
- **Un destinatario no frena a otro.** El principal y cada copia se envían y
  auditan por separado; el reintento solo vuelve a intentar a quien falló.

Una sola instancia por proceso (D1): se crea en el lifespan de FastAPI.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.application.use_cases.generar_alerta import AvisoExcursion
from src.application.use_cases.vigilar_sin_datos import AvisoSinDatos
from src.domain.entities.alerta_termica import AlertaTermica
from src.infrastructure.config import Settings
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.audit_log_repository import SQLAlchemyAuditLogRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.incidente_repository import SQLAlchemyIncidenteRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.notificacion_copia_repository import (
    SQLAlchemyNotificacionCopiaRepository,
    huella_correo,
)
from src.infrastructure.database.repositories.trazabilidad_repository import (
    SQLAlchemyTrazabilidadRepository,
)
from src.infrastructure.notifications.notificacion_service import (
    NotificacionService,
    componer_correo_excursion,
    componer_correo_preventivo,
    componer_correo_sin_datos,
)
from src.infrastructure.notifications.transporte_email import (
    ErrorEnvioCorreo,
    TransporteEmail,
    construir_transporte,
)
from src.infrastructure.security.privacidad import enmascarar_email, enmascarar_emails

logger = logging.getLogger("infrastructure.notificaciones.despachador")

ESPERAS_REINTENTO_SEGUNDOS: tuple[float, ...] = (30, 120, 300)
CAPACIDAD_COLA = 200
# Al arrancar se recuperan avisos de episodios críticos abiertos que la cola en
# memoria perdió con el reinicio; más antiguos que esto ya no son un aviso útil.
# La antigüedad se mide por la LLEGADA del episodio (created_at), no solo por la
# hora de captura de su lectura: una lectura del buffer del nodo llega con una
# hora de captura de hace horas (incidente del 14/11/2026, alerta 90582b72).
VENTANA_RECUPERACION = timedelta(hours=1)
# HU-53: el aviso no salió porque el proceso no tiene transporte de correo
# (EMAIL_ENABLED/SMTP_ENABLED apagados). Antes devolvía "deshabilitado" sin
# dejar rastro: un episodio crítico pasó 8 h 35 min sin aviso y sin ninguna
# fila NOTIFICACION_* que lo delatara.
ACCION_NO_ENVIADA = "NOTIFICACION_NO_ENVIADA"
MOTIVO_TRANSPORTE_DESHABILITADO = "transporte_deshabilitado"


@dataclass(frozen=True, slots=True)
class ResultadoEnvio:
    # `estado` e `intentos` son del destinatario principal (responsable o respaldo).
    estado: str  # enviado | fallido | ya_notificado | sin_destinatario | alerta_inexistente | deshabilitado
    intentos: int = 0
    # HU-52/HU-53: copias de EMAIL_DESTINOS_COPIA intentadas en esta pasada.
    copias_enviadas: int = 0
    copias_fallidas: int = 0


class DespachadorNotificaciones:
    def __init__(
        self,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        transporte: TransporteEmail | None = None,
        canales_opcionales: NotificacionService | None = None,
        esperas_reintento: Sequence[float] = ESPERAS_REINTENTO_SEGUNDOS,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._transporte = transporte if transporte is not None else construir_transporte(settings)
        self._canales_opcionales = canales_opcionales or NotificacionService(settings)
        self._esperas = tuple(esperas_reintento)
        self._max_intentos = settings.notificacion_max_intentos
        self._cola: asyncio.Queue[AvisoExcursion | AvisoSinDatos] = asyncio.Queue(maxsize=CAPACIDAD_COLA)
        self._worker: asyncio.Task | None = None
        self._reintentos: set[asyncio.Task] = set()

    @property
    def pendientes(self) -> int:
        return self._cola.qsize()

    @property
    def activo(self) -> bool:
        return self._worker is not None and not self._worker.done()

    # ── Entrada ───────────────────────────────────────────────────────────
    def encolar(self, aviso: AvisoExcursion | AvisoSinDatos) -> bool:
        """Nunca bloquea ni lanza: lo llama el consumidor MQTT tras el COMMIT."""
        try:
            self._cola.put_nowait(aviso)
            return True
        except asyncio.QueueFull:
            # El barrido del próximo arranque lo recupera (notificada_en IS NULL).
            logger.error("Cola de notificaciones llena; aviso de %s no encolado.", aviso.device_id)
            return False

    def encolar_todos(self, avisos: Sequence[AvisoExcursion | AvisoSinDatos]) -> None:
        for aviso in avisos:
            self.encolar(aviso)

    # ── Ciclo de vida ─────────────────────────────────────────────────────
    async def iniciar(self) -> None:
        if self.activo:
            return
        self._worker = asyncio.create_task(self._consumir(), name="despachador-notificaciones")
        try:
            await self.recuperar_pendientes()
        except Exception:  # pragma: no cover - una BD caída al arrancar no impide servir
            logger.exception("No se pudieron recuperar avisos pendientes al arrancar.")

    async def detener(self, timeout: float = 5.0) -> None:
        """Da `timeout` segundos para vaciar la cola; lo que quede lo recupera
        el siguiente arranque."""
        for tarea in list(self._reintentos):
            tarea.cancel()
        if self._worker is None:
            return
        try:
            await asyncio.wait_for(self._cola.join(), timeout)
        except TimeoutError:
            logger.warning("Se detiene el despachador con %d avisos sin enviar.", self.pendientes)
        self._worker.cancel()
        try:
            await self._worker
        except asyncio.CancelledError:
            pass
        self._worker = None

    async def recuperar_pendientes(self) -> int:
        ahora = datetime.now(tz=timezone.utc)
        desde = ahora - VENTANA_RECUPERACION
        # HU-52 esc. 2: los reintentos programados en memoria se pierden con el
        # reinicio, pero su estado es persistente (intentos en la fila). Se
        # recuperan dentro de una ventana acotada y configurable.
        horas_reintentos = self._settings.notificacion_recuperacion_reintentos_horas
        desde_reintentos = ahora - timedelta(hours=horas_reintentos) if horas_reintentos > 0 else None
        async with self._session_factory() as session:
            repositorio_alertas = SQLAlchemyAlertaRepository(session)
            alertas = await repositorio_alertas.listar_pendientes_de_notificar(desde, self._max_intentos)
            vistas = {a.id for a in alertas}
            if desde_reintentos is not None:
                alertas += [
                    a
                    for a in await repositorio_alertas.listar_reintentos_pendientes(
                        desde_reintentos, self._max_intentos
                    )
                    if a.id not in vistas
                ]
                vistas = {a.id for a in alertas}
            # HU-52/HU-53: también las que solo deben alguna copia (el principal
            # ya avisado). `procesar` solo reenvía a quien falta: sin dobles envíos.
            alertas += [
                a
                for a in await repositorio_alertas.listar_con_copias_pendientes(
                    desde, self._max_intentos, [huella_correo(c) for c in self._settings.correo_destinos_copia]
                )
                if a.id not in vistas
            ]
            avisos: list[AvisoExcursion | AvisoSinDatos] = [
                await _aviso_de_alerta(session, alerta) for alerta in alertas
            ]
            repositorio_incidentes = SQLAlchemyIncidenteRepository(session)
            incidentes = await repositorio_incidentes.listar_pendientes_de_notificar(desde, self._max_intentos)
            if desde_reintentos is not None:
                vistos = {i.id for i in incidentes}
                incidentes += [
                    i
                    for i in await repositorio_incidentes.listar_reintentos_pendientes(
                        desde_reintentos, self._max_intentos
                    )
                    if i.id not in vistos
                ]
            avisos += [_aviso_de_incidente(incidente) for incidente in incidentes]
        self.encolar_todos(avisos)
        if avisos:
            # D11: el barrido recoge también SIN_DATOS y los incidentes de HU-44.
            de_incidentes = sum(isinstance(aviso, AvisoSinDatos) for aviso in avisos)
            logger.info(
                "Recuperados %d avisos sin enviar: %d de excursión térmica y %d de incidentes operativos.",
                len(avisos), len(avisos) - de_incidentes, de_incidentes,
            )
        return len(avisos)

    async def _consumir(self) -> None:
        while True:
            aviso = await self._cola.get()
            try:
                await self.procesar(aviso)
            except Exception:
                logger.exception("Error no controlado procesando el aviso de %s", aviso.device_id)
            finally:
                self._cola.task_done()

    # ── Un intento ────────────────────────────────────────────────────────
    async def procesar(self, aviso: AvisoExcursion | AvisoSinDatos) -> ResultadoEnvio:
        """Un intento de envío del correo, con su auditoría. Público para que
        las pruebas lo ejerciten sin depender de la cola.

        HU-52/HU-53: en una alerta térmica (crítica o preventiva), además del
        principal se envía una copia a cada dirección de EMAIL_DESTINOS_COPIA. Cada destinatario
        lleva sus propios intentos: el reintento solo vuelve a intentar a quien
        falló, y el fallo de uno no impide el envío a los demás."""
        if isinstance(aviso, AvisoSinDatos):
            return await self._procesar_sin_datos(aviso)
        async with self._session_factory() as session:
            alertas = SQLAlchemyAlertaRepository(session)
            alerta = await alertas.obtener_por_id(aviso.alerta_id)
            if alerta is None:
                return ResultadoEnvio("alerta_inexistente")
            principal_pendiente = alerta.notificada_en is None and alerta.notificacion_intentos < self._max_intentos

            dispositivo: dict | None = None
            copias_repo = SQLAlchemyNotificacionCopiaRepository(session)
            copias: list[tuple[str, str]] = []
            copias_registradas = False
            if self._lleva_copias(aviso):
                dispositivo = await SQLAlchemyDeviceRepository(session).obtener(aviso.device_id) or {}
                copias, copias_registradas = await self._copias_pendientes(
                    copias_repo, aviso.alerta_id, self._destinatario_principal(dispositivo)
                )
            if not principal_pendiente and not copias:
                if alerta.notificada_en is not None:
                    return ResultadoEnvio("ya_notificado", alerta.notificacion_intentos)
                return ResultadoEnvio("fallido", alerta.notificacion_intentos)

            if dispositivo is None:
                dispositivo = await SQLAlchemyDeviceRepository(session).obtener(aviso.device_id) or {}
            trazabilidad = SQLAlchemyTrazabilidadRepository(session)
            auditoria = AuditarAccionCriticaUseCase(SQLAlchemyAuditLogRepository(session), trazabilidad)
            # Telegram, una sola vez por episodio: no en el reintento de una copia.
            primer_intento = (
                alerta.notificacion_intentos == 0 and alerta.notificada_en is None and not copias_registradas
            )
            # Telegram es para la excursión real; el aviso preventivo va solo por correo.
            if primer_intento and not aviso.es_preventivo:
                await self._avisar_por_canales_opcionales(aviso, dispositivo, auditoria)

            if self._transporte is None:
                await self._registrar_no_enviado(auditoria, aviso)
                await session.commit()
                return ResultadoEnvio("deshabilitado")

            if copias:
                # Se registran como debidas antes de enviar: si el proceso muere
                # a mitad, el barrido del arranque las recupera.
                await copias_repo.asegurar(aviso.alerta_id, [huella for _, huella in copias])
                await session.commit()

            reintentar_tras: list[int] = []
            if principal_pendiente:
                resultado = await self._enviar_principal(session, alertas, alerta, aviso, dispositivo, auditoria, trazabilidad)
                if resultado.estado == "fallido" and resultado.intentos < self._max_intentos:
                    reintentar_tras.append(resultado.intentos)
            elif alerta.notificada_en is not None:
                resultado = ResultadoEnvio("ya_notificado", alerta.notificacion_intentos)
            else:
                resultado = ResultadoEnvio("fallido", alerta.notificacion_intentos)

            enviadas = fallidas = 0
            for correo, huella in copias:
                intento_fallido = await self._enviar_copia(
                    session, copias_repo, aviso, correo, huella, dispositivo, auditoria, trazabilidad
                )
                if intento_fallido is None:
                    enviadas += 1
                    continue
                fallidas += 1
                if intento_fallido < self._max_intentos:
                    reintentar_tras.append(intento_fallido)

            if reintentar_tras:
                self._programar_reintento(aviso, min(reintentar_tras))
            return ResultadoEnvio(resultado.estado, resultado.intentos, enviadas, fallidas)

    def _destinatario_principal(self, dispositivo: dict) -> str:
        return dispositivo.get("responsable_email") or self._settings.correo_destino_respaldo

    def _lleva_copias(self, aviso: AvisoExcursion) -> bool:
        """HU-52/HU-53: la copia acompaña a todo correo de alerta térmica, crítica
        o preventiva. Los incidentes (SIN_DATOS, HU-44) no pasan por aquí."""
        return bool(self._settings.correo_destinos_copia)

    async def _copias_pendientes(
        self, copias_repo: SQLAlchemyNotificacionCopiaRepository, alerta_id: UUID, principal: str
    ) -> tuple[list[tuple[str, str]], bool]:
        """Copias (correo, huella) que aún se deben y si la alerta ya tenía
        alguna registrada. Una copia igual al principal (sin distinguir
        mayúsculas; el respaldo puede ser una lista) no se envía dos veces."""
        principales = {c.strip().casefold() for c in principal.split(",") if c.strip()}
        estado = await copias_repo.estado(alerta_id)
        pendientes = []
        for correo in self._settings.correo_destinos_copia:
            if correo.casefold() in principales:
                continue
            huella = huella_correo(correo)
            fila = estado.get(huella)
            if fila is None or (fila.enviada_en is None and fila.intentos < self._max_intentos):
                pendientes.append((correo, huella))
        return pendientes, bool(estado)

    @staticmethod
    def _latencia(aviso: AvisoExcursion, ahora: datetime) -> float | None:
        if aviso.received_at is None:
            return None
        recibido = aviso.received_at
        if recibido.tzinfo is None:
            recibido = recibido.replace(tzinfo=timezone.utc)
        return round((ahora - recibido).total_seconds(), 1)

    @staticmethod
    def _error(exc: Exception) -> str:
        return str(exc)[:200] if isinstance(exc, ErrorEnvioCorreo) else type(exc).__name__

    def _componer(self, aviso: AvisoExcursion, destinatario: str, dispositivo: dict):
        componer = componer_correo_preventivo if aviso.es_preventivo else componer_correo_excursion
        return componer(
            aviso,
            remitente=self._settings.correo_remitente,
            destinatario=destinatario,
            frontend_url=self._settings.frontend_url,
            dispositivo=dispositivo,
        )

    async def _enviar_principal(
        self,
        session: AsyncSession,
        alertas: SQLAlchemyAlertaRepository,
        alerta: AlertaTermica,
        aviso: AvisoExcursion,
        dispositivo: dict,
        auditoria: AuditarAccionCriticaUseCase,
        trazabilidad: SQLAlchemyTrazabilidadRepository,
    ) -> ResultadoEnvio:
        """Responsable del dispositivo o, sin él, el respaldo: deja la marca de
        la alerta (`notificada_en` / `notificacion_intentos`)."""
        destinatario = self._destinatario_principal(dispositivo)
        if not destinatario:
            await self._auditar(auditoria, "NOTIFICACION_SIN_DESTINATARIO", aviso, {})
            await session.commit()
            return ResultadoEnvio("sin_destinatario")

        mensaje = self._componer(aviso, destinatario, dispositivo)
        # HU-52 esc. 2: el aviso de rebote del proveedor trae estas etiquetas.
        mensaje = replace(mensaje, etiquetas=(("alerta_id", str(aviso.alerta_id)), ("device_id", aviso.device_id)))
        try:
            mensaje_id = await self._transporte.enviar(mensaje)
        except Exception as exc:
            # Orden de bloqueos de la ingesta (HU-25): cadena del equipo y
            # después la fila de la alerta. Se toma tras el envío, para no
            # retener la cadena mientras responde el proveedor de correo.
            await trazabilidad.bloquear_cadena(aviso.device_id)
            intentos = await alertas.registrar_intento_fallido(aviso.alerta_id)
            await self._auditar(
                auditoria,
                "NOTIFICACION_FALLIDA",
                aviso,
                {"destinatario": enmascarar_emails(destinatario), "intento": intentos, "error": self._error(exc)},
            )
            await session.commit()
            logger.warning("Aviso de %s no enviado (intento %d): %s", aviso.device_id, intentos, exc)
            return ResultadoEnvio("fallido", intentos)

        ahora = datetime.now(tz=timezone.utc)
        await trazabilidad.bloquear_cadena(aviso.device_id)
        await alertas.marcar_notificada(aviso.alerta_id, ahora)
        await self._auditar(
            auditoria,
            "NOTIFICACION_ENVIADA",
            aviso,
            {
                "destinatario": enmascarar_emails(destinatario),
                "latencia_s": self._latencia(aviso, ahora),
                "diferida": aviso.diferida,
                "intento": alerta.notificacion_intentos + 1,
                "mensaje_id": mensaje_id if isinstance(mensaje_id, str) else None,
            },
        )
        await session.commit()
        logger.info("Aviso por correo enviado para %s (alerta %s)", aviso.device_id, aviso.alerta_id)
        return ResultadoEnvio("enviado", alerta.notificacion_intentos + 1)

    async def _enviar_copia(
        self,
        session: AsyncSession,
        copias_repo: SQLAlchemyNotificacionCopiaRepository,
        aviso: AvisoExcursion,
        correo: str,
        huella: str,
        dispositivo: dict,
        auditoria: AuditarAccionCriticaUseCase,
        trazabilidad: SQLAlchemyTrazabilidadRepository,
    ) -> int | None:
        """Una copia de EMAIL_DESTINOS_COPIA. None si salió; si no, el número
        del intento fallido. Nunca lanza por un fallo del proveedor."""
        mensaje = self._componer(aviso, correo, dispositivo)
        # Sin `alerta_id`: el rebote de una copia no debe devolver a pendiente
        # el aviso del principal (HU-52 esc. 2). Se vincula por `mensaje_id`,
        # y la fila de la copia lleva `copia: true`.
        mensaje = replace(mensaje, etiquetas=(("device_id", aviso.device_id), ("copia", "true")))
        try:
            mensaje_id = await self._transporte.enviar(mensaje)
        except Exception as exc:
            await trazabilidad.bloquear_cadena(aviso.device_id)  # mismo orden que la ingesta
            intentos = await copias_repo.registrar_intento_fallido(aviso.alerta_id, huella)
            await self._auditar(
                auditoria,
                "NOTIFICACION_FALLIDA",
                aviso,
                {"destinatario": enmascarar_email(correo), "copia": True, "intento": intentos, "error": self._error(exc)},
            )
            await session.commit()
            logger.warning("Copia del aviso de %s no enviada (intento %d): %s", aviso.device_id, intentos, exc)
            return intentos

        ahora = datetime.now(tz=timezone.utc)
        await trazabilidad.bloquear_cadena(aviso.device_id)
        intento = await copias_repo.marcar_enviada(aviso.alerta_id, huella, ahora)
        await self._auditar(
            auditoria,
            "NOTIFICACION_ENVIADA",
            aviso,
            {
                "destinatario": enmascarar_email(correo),
                "copia": True,
                "latencia_s": self._latencia(aviso, ahora),
                "diferida": aviso.diferida,
                "intento": intento,
                "mensaje_id": mensaje_id if isinstance(mensaje_id, str) else None,
            },
        )
        await session.commit()
        logger.info("Copia del aviso por correo enviada para %s (alerta %s)", aviso.device_id, aviso.alerta_id)
        return None

    async def _procesar_sin_datos(self, aviso: AvisoSinDatos) -> ResultadoEnvio:
        """HU-54: mismo flujo que una excursión, sobre `incidentes_operativos`."""
        async with self._session_factory() as session:
            incidentes = SQLAlchemyIncidenteRepository(session)
            incidente = await incidentes.obtener(aviso.incidente_id)
            if incidente is None:
                return ResultadoEnvio("alerta_inexistente")
            if incidente.notificado_en is not None:
                return ResultadoEnvio("ya_notificado", incidente.notificacion_intentos)
            if incidente.notificacion_intentos >= self._max_intentos:
                return ResultadoEnvio("fallido", incidente.notificacion_intentos)

            dispositivo = await SQLAlchemyDeviceRepository(session).obtener(aviso.device_id) or {}
            trazabilidad = SQLAlchemyTrazabilidadRepository(session)
            auditoria = AuditarAccionCriticaUseCase(SQLAlchemyAuditLogRepository(session), trazabilidad)
            if incidente.notificacion_intentos == 0:
                await self._avisar_sin_datos_por_canales_opcionales(aviso, dispositivo, auditoria)

            if self._transporte is None:
                await self._registrar_no_enviado(auditoria, aviso)
                await session.commit()
                return ResultadoEnvio("deshabilitado")

            destinatario = dispositivo.get("responsable_email") or self._settings.correo_destino_respaldo
            if not destinatario:
                await self._auditar(auditoria, "NOTIFICACION_SIN_DESTINATARIO", aviso, {})
                await session.commit()
                return ResultadoEnvio("sin_destinatario")

            mensaje = componer_correo_sin_datos(
                aviso,
                remitente=self._settings.correo_remitente,
                destinatario=destinatario,
                frontend_url=self._settings.frontend_url,
                dispositivo=dispositivo,
            )
            mensaje = replace(
                mensaje, etiquetas=(("incidente_id", str(aviso.incidente_id)), ("device_id", aviso.device_id))
            )
            try:
                mensaje_id = await self._transporte.enviar(mensaje)
            except Exception as exc:
                await trazabilidad.bloquear_cadena(aviso.device_id)  # mismo orden que la ingesta
                intentos = await incidentes.registrar_intento_fallido(aviso.incidente_id)
                await self._auditar(
                    auditoria,
                    "NOTIFICACION_FALLIDA",
                    aviso,
                    {
                        "destinatario": enmascarar_emails(destinatario),
                        "intento": intentos,
                        "error": str(exc)[:200] if isinstance(exc, ErrorEnvioCorreo) else type(exc).__name__,
                    },
                )
                await session.commit()
                logger.warning("Aviso SIN_DATOS de %s no enviado (intento %d): %s", aviso.device_id, intentos, exc)
                if intentos < self._max_intentos:
                    self._programar_reintento(aviso, intentos)
                return ResultadoEnvio("fallido", intentos)

            await trazabilidad.bloquear_cadena(aviso.device_id)
            await incidentes.marcar_notificado(aviso.incidente_id, datetime.now(tz=timezone.utc))
            await self._auditar(
                auditoria,
                "NOTIFICACION_ENVIADA",
                aviso,
                {
                    "destinatario": enmascarar_emails(destinatario),
                    "intento": incidente.notificacion_intentos + 1,
                    "mensaje_id": mensaje_id if isinstance(mensaje_id, str) else None,
                },
            )
            await session.commit()
            logger.info("Aviso SIN_DATOS enviado para %s (incidente %s)", aviso.device_id, aviso.incidente_id)
            return ResultadoEnvio("enviado", incidente.notificacion_intentos + 1)

    async def _registrar_no_enviado(
        self, auditoria: AuditarAccionCriticaUseCase, aviso: AvisoExcursion | AvisoSinDatos
    ) -> None:
        """HU-53 / HU-54: sin transporte el aviso no sale, pero queda en la
        bitácora y en el log. No se marca como notificado ni consume intentos:
        el barrido del próximo arranque con el correo habilitado lo recupera
        (si sigue dentro de VENTANA_RECUPERACION).

        Se audita en todos los entornos: en `test` el despachador no arranca
        (lifespan) y en desarrollo una fila por aviso es el rastro honesto de
        que el correo está apagado, no ruido."""
        await self._auditar(auditoria, ACCION_NO_ENVIADA, aviso, {"motivo": MOTIVO_TRANSPORTE_DESHABILITADO})
        if isinstance(aviso, AvisoSinDatos):
            referencia = f"incidente {aviso.incidente_id}"
        else:
            referencia = f"alerta {aviso.alerta_id}"
        logger.warning(
            "Aviso de %s (%s) NO enviado: no hay transporte de correo (EMAIL_ENABLED/SMTP_ENABLED). "
            "Queda pendiente y se recupera al arrancar con el correo habilitado.",
            aviso.device_id,
            referencia,
        )

    async def _auditar(
        self,
        auditoria: AuditarAccionCriticaUseCase,
        accion: str,
        aviso: AvisoExcursion | AvisoSinDatos,
        extra: dict,
        canal: str = "email",
    ) -> None:
        if isinstance(aviso, AvisoSinDatos):
            recurso, referencia = f"incidentes/{aviso.incidente_id}", {"incidente_id": str(aviso.incidente_id)}
        else:
            recurso, referencia = f"alertas/{aviso.alerta_id}", {"alerta_id": str(aviso.alerta_id)}
        await auditoria.execute(
            usuario_id=None,
            accion=accion,
            recurso=recurso,
            detalle={
                **referencia,
                # Sin el dispositivo en el detalle no se puede medir una corrida
                # (informe de latencia por device_id).
                "device_id": aviso.device_id,
                "canal": canal,
                "transporte": getattr(self._transporte, "nombre", None) if canal == "email" else None,
                **extra,
            },
            ip_origen=None,
            device_id=aviso.device_id,
        )

    async def _avisar_sin_datos_por_canales_opcionales(
        self, aviso: AvisoSinDatos, dispositivo: dict, auditoria: AuditarAccionCriticaUseCase
    ) -> None:
        """Solo la excursión de origen no verificado (HU-44) se trata como
        excursión crítica en Telegram; el resto de incidentes va solo por correo."""
        if aviso.tipo != "excursion_no_verificada":
            return
        detalle = aviso.detalle or {}
        try:
            await self._canales_opcionales.notificar_excursion_critica(
                device_id=aviso.device_id,
                temperatura=detalle.get("temperatura_interna"),
                timestamp=detalle.get("captured_at") or aviso.abierto_en.isoformat(),
                origen_no_verificado=True,
            )
        except Exception:  # pragma: no cover - el canal ya traga sus fallos
            logger.exception("Fallo en canales opcionales (SIN_DATOS) para %s", aviso.device_id)

    async def _avisar_por_canales_opcionales(
        self, aviso: AvisoExcursion, dispositivo: dict, auditoria: AuditarAccionCriticaUseCase
    ) -> None:
        try:
            await self._canales_opcionales.notificar_excursion_critica(
                device_id=aviso.device_id,
                temperatura=aviso.temperatura,
                timestamp=aviso.captured_at.isoformat(),
            )
        except Exception:  # pragma: no cover - el canal ya traga sus fallos
            logger.exception("Fallo en canales opcionales para %s", aviso.device_id)

    async def reprogramar_tras_rebote(
        self, *, alerta_id: UUID | None, incidente_id: UUID | None, intentos: int
    ) -> bool:
        """HU-52 esc. 2: el proveedor avisó que no entregó un correo ya aceptado
        (rebote/falla). El endpoint de estado ya devolvió el aviso a pendiente
        (`notificada_en`/`notificado_en` = NULL, intento contado); aquí se le
        aplica la misma política de reintentos (espera según `intentos`). Si ya
        se agotaron, no se reprograma. Devuelve True si quedó programado."""
        if intentos >= self._max_intentos:
            return False
        async with self._session_factory() as session:
            aviso: AvisoExcursion | AvisoSinDatos | None = None
            if alerta_id is not None:
                alerta = await SQLAlchemyAlertaRepository(session).obtener_por_id(alerta_id)
                aviso = await _aviso_de_alerta(session, alerta) if alerta is not None else None
            elif incidente_id is not None:
                incidente = await SQLAlchemyIncidenteRepository(session).obtener(incidente_id)
                aviso = _aviso_de_incidente(incidente) if incidente is not None else None
        if aviso is None:
            return False
        self._programar_reintento(aviso, intentos)
        return True

    def _programar_reintento(self, aviso: AvisoExcursion | AvisoSinDatos, intentos: int) -> None:
        espera = self._esperas[min(intentos - 1, len(self._esperas) - 1)] if self._esperas else 0

        async def reencolar() -> None:
            await asyncio.sleep(espera)
            self.encolar(aviso)

        tarea = asyncio.create_task(reencolar())
        self._reintentos.add(tarea)
        tarea.add_done_callback(self._reintentos.discard)


async def _aviso_de_alerta(session: AsyncSession, alerta: AlertaTermica) -> AvisoExcursion:
    lectura = await SQLAlchemyLecturaRepository(session).obtener_por_id(alerta.lectura_inicial_id or alerta.reading_id)
    return AvisoExcursion(
        alerta_id=alerta.id,
        device_id=alerta.device_id,
        temperatura=lectura.temperatura_interna if lectura else None,
        captured_at=lectura.timestamp if lectura else alerta.created_at,
        received_at=lectura.received_at if lectura else None,
        time_quality=lectura.time_quality if lectura else None,
        nivel=alerta.nivel_riesgo,
        origen=alerta.origen,
    )


def _aviso_de_incidente(incidente) -> AvisoSinDatos:
    return AvisoSinDatos(
        incidente_id=incidente.id, device_id=incidente.device_id, abierto_en=incidente.abierto_en,
        ultimo_reporte_en=incidente.ultimo_reporte_en, umbral_segundos=incidente.umbral_segundos,
        tipo=incidente.tipo, detalle=incidente.detalle,
        detectado_real_en=incidente.detectado_real_en,
    )
