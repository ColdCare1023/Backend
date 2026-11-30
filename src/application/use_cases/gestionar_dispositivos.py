import re
import secrets
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from src.application.use_cases.prueba_posesion import clave_posesion
from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.domain.exceptions import DomainError, RecursoNoEncontradoError
from src.domain.repositories.i_device_repository import IDeviceRepository
from src.infrastructure.security.password_hasher import hash_password_async
from src.infrastructure.security.privacidad import enmascarar_email


def _contacto_minimizado(email: str | None, telefono: str | None) -> str:
    """B-10 (Ley 29733): la cadena y el historial son inmutables; guardan el
    contacto enmascarado, suficiente para saber a quién se avisaba."""
    correo = enmascarar_email(email) if email else None
    fono = f"***{telefono[-3:]}" if telefono else None
    return f"{correo} / {fono}"

_MOTIVOS_BAJA = frozenset({"falla_hardware", "mantenimiento", "reemplazo", "fin_de_servicio"})
# HU-49: origen de las filas del historial que registran la configuración inicial.
ORIGEN_ALTA = "alta"

class DarDeBajaDispositivoUseCase:
    """HU-43: retira un ESP32/sensor de operación sin corromper la trazabilidad
    histórica — el dispositivo se marca inactivo, sus lecturas y alertas
    previas permanecen intactas, y (si aplica) el reemplazo hereda solo
    lectura del histórico mediante un vínculo explícito en `devices`."""

    def __init__(
        self,
        device_repository: IDeviceRepository,
        registrar_hash: RegistrarHashEncadenadoUseCase,
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        motivo: str,
        descripcion: str | None,
        device_id_reemplazo: str | None,
        admin_id: UUID | None = None,
    ) -> dict:
        """admin_id (HU-49 esc. 1): actor de la baja y del reemplazo."""
        if motivo not in _MOTIVOS_BAJA:
            raise DomainError(f"Motivo de baja inválido: {motivo}")
        dispositivo = await self._device_repository.obtener(device_id)
        if dispositivo is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        if not dispositivo["activo"]:
            raise DomainError("El dispositivo ya está dado de baja")
        if device_id_reemplazo is not None:
            # BE-017: el reemplazo es un dispositivo ya dado de alta (HU-43), no
            # uno que la baja cree por la puerta de atrás sin pasar por el alta.
            if device_id_reemplazo == device_id:
                raise DomainError("Un dispositivo no puede reemplazarse a sí mismo")
            if not await self._device_repository.esta_activo(device_id_reemplazo):
                raise DomainError(
                    f"El dispositivo de reemplazo {device_id_reemplazo} debe estar dado de alta y activo"
                )

        cuando = datetime.now(tz=timezone.utc)
        actualizado = await self._device_repository.dar_de_baja(
            device_id, motivo, descripcion, device_id_reemplazo, cuando
        )
        # BE-003: un equipo retirado (o extraviado) no conserva una credencial
        # válida. La sesión abierta la expulsa el router tras el COMMIT.
        await self._device_repository.revocar_credencial(device_id, cuando)
        actualizado["mqtt_token_activo"] = False
        anulado = await anular_aprovisionamiento_pendiente(self._device_repository, device_id, dispositivo)
        if anulado:
            actualizado.update(broker_pendiente=None, broker_pendiente_motivo=None, broker_pendiente_desde=None)

        # HU-49 esc. 1: la baja y el reemplazo constan en el historial de
        # configuración con su actor (antes el reemplazo quedaba sin autor).
        await self._device_repository.registrar_evento_config(
            device_id, campo="baja", valor_anterior="activo", valor_nuevo=motivo, actor_id=admin_id,
        )
        if device_id_reemplazo:
            # Cadena de custodia virtual: el nuevo device_id queda vinculado al
            # anterior para lectura de histórico; inicia su propia cadena hash
            # de lecturas independiente (no se copian ni migran registros).
            await self._device_repository.vincular_reemplazo(device_id_reemplazo, device_id)
            await self._device_repository.registrar_evento_config(
                device_id, campo="reemplazado_por", valor_anterior=None,
                valor_nuevo=device_id_reemplazo, actor_id=admin_id,
            )
            # El historial del equipo nuevo dice desde cuándo reemplaza al anterior.
            await self._device_repository.registrar_evento_config(
                device_id_reemplazo, campo="reemplaza_a", valor_anterior=None,
                valor_nuevo=device_id, actor_id=admin_id,
            )

        payload = {
            "device_id_anterior": device_id,
            "motivo_baja": motivo,
            "device_id_reemplazo_si_existe": device_id_reemplazo,
            "timestamp_baja": cuando.isoformat(),
            "admin_id": str(admin_id) if admin_id else None,
        }
        if anulado:
            payload["pendiente_anulado"] = anulado
        await self._registrar_hash.execute(
            tipo_evento="BAJA_HARDWARE",
            payload=payload,
            device_id=device_id,
            usuario_id=admin_id,
        )
        return actualizado


def _sumar_meses(origen: date, meses: int) -> date:
    """Avanza `meses` sobre una fecha sin depender de dateutil. Si el día no
    existe en el mes destino (31 de enero + 1 mes), se ancla al último día
    válido — nunca desborda al mes siguiente."""
    total = origen.month - 1 + meses
    anio = origen.year + total // 12
    mes = total % 12 + 1
    dia_maximo = monthrange(anio, mes)[1]
    return date(anio, mes, min(origen.day, dia_maximo))


class RegistrarCalibracionUseCase:
    """HU-30: deja constancia del certificado de calibración de un sensor.

    Un registro térmico solo sirve como evidencia ante una inspección si el
    instrumento que lo produjo estaba calibrado. Por eso el certificado se
    ancla a la cadena SHA-256 (RF-14): quien audite el histórico puede
    demostrar que la calibración declarada no se alteró después.
    """

    def __init__(
        self,
        device_repository: IDeviceRepository,
        registrar_hash: RegistrarHashEncadenadoUseCase,
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        fecha_calibracion: date,
        numero_certificado: str,
        observaciones: str | None,
        meses_vigencia: int | None = None,
        usuario_id: UUID | None = None,
        fecha_vencimiento: date | None = None,
        margen_aviso_dias: int = 30,
    ) -> dict:
        dispositivo = await self._device_repository.obtener(device_id)
        if dispositivo is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        if not dispositivo["activo"]:
            raise DomainError("No se puede calibrar un dispositivo dado de baja")

        # HU-30 esc. 1 y 4: manda la fecha del certificado; no se impone periodicidad.
        if fecha_vencimiento is not None:
            fecha_proxima = fecha_vencimiento
        elif meses_vigencia is not None:
            fecha_proxima = _sumar_meses(fecha_calibracion, meses_vigencia)
        else:
            raise DomainError("Indique la fecha de vencimiento del certificado")
        actualizado = await self._device_repository.registrar_calibracion(
            device_id, fecha_calibracion, numero_certificado, fecha_proxima, observaciones, margen_aviso_dias
        )
        # HU-49: historial de configuración también cubre calibración: fecha,
        # certificado, vencimiento y margen de aviso (cada uno desde cuándo rige).
        for campo, nuevo in (
            ("fecha_ultima_calibracion", fecha_calibracion.isoformat()),
            ("numero_certificado_calibracion", numero_certificado),
            ("fecha_proxima_calibracion", fecha_proxima.isoformat()),
            ("margen_aviso_calibracion_dias", str(margen_aviso_dias)),
        ):
            previo = _como_texto(dispositivo.get(campo))
            if campo == "fecha_ultima_calibracion" or previo != nuevo:
                await self._device_repository.registrar_evento_config(
                    device_id, campo=campo, valor_anterior=previo, valor_nuevo=nuevo, actor_id=usuario_id
                )

        await self._registrar_hash.execute(
            tipo_evento="CALIBRACION_SENSORES",
            payload={
                "device_id": device_id,
                "fecha_calibracion": fecha_calibracion.isoformat(),
                "numero_certificado": numero_certificado,
                "fecha_proxima_calibracion": fecha_proxima.isoformat(),
                "meses_vigencia": meses_vigencia,
                "margen_aviso_dias": margen_aviso_dias,
                "observaciones": observaciones,
            },
            device_id=device_id,
            usuario_id=usuario_id,
        )
        return actualizado


class ConsultarEstadoCalibracionUseCase:
    """Dispositivos con certificado vencido o por vencer, para avisar antes de
    que el histórico térmico pierda validez documental."""

    def __init__(self, device_repository: IDeviceRepository) -> None:
        self._device_repository = device_repository

    async def execute(self, hoy: date, dias_preaviso: int | None = None) -> dict:
        vencidos = await self._device_repository.listar_calibracion_vencida(hoy)
        if dias_preaviso is not None:
            proximos = await self._device_repository.listar_calibracion_proxima(
                hoy, hoy + timedelta(days=dias_preaviso)
            )
        else:
            # HU-30 esc. 2: sin un valor explícito, cada equipo usa su propio margen.
            candidatos = await self._device_repository.listar_calibracion_proxima(hoy, hoy + timedelta(days=365))
            proximos = [
                d for d in candidatos
                if d["fecha_proxima_calibracion"] <= hoy + timedelta(days=d["margen_aviso_calibracion_dias"])
            ]
        return {"vencidos": vencidos, "proximos_a_vencer": proximos}


class RotarCredencialDispositivoUseCase:
    """HU-44/HU-10: genera un nuevo token MQTT para un dispositivo y lo deja
    activo, invalidando implícitamente cualquier token anterior (se
    sobrescribe el hash, no se conservan hashes previos como válidos). El
    valor en claro se devuelve UNA sola vez para aprovisionarlo en el ESP32
    — igual que una API key, el backend nunca vuelve a poder mostrarlo
    porque solo conserva su hash. El llamador lo aprovisiona además en la
    autenticación integrada del broker (BrokerAdmin.aprovisionar_credencial)."""

    def __init__(
        self, device_repository: IDeviceRepository, registrar_hash: RegistrarHashEncadenadoUseCase
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        admin_id: UUID,
        motivo: str,
        tipo_evento: str = "ROTACION_CREDENCIAL_DISPOSITIVO",
        causa: str = "preventiva",
    ) -> str:
        dispositivo = await self._device_repository.obtener(device_id)
        if dispositivo is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        if not dispositivo["activo"]:
            raise DomainError("No se puede aprovisionar credenciales a un dispositivo dado de baja")

        token = secrets.token_urlsafe(32)
        cuando = datetime.now(tz=timezone.utc)
        await self._device_repository.guardar_credencial(
            device_id, await hash_password_async(token), cuando, pop_clave=clave_posesion(token)
        )

        await self._registrar_hash.execute(
            tipo_evento=tipo_evento,
            payload={"device_id": device_id, "admin_id": str(admin_id), "motivo": motivo, "causa": causa},
            device_id=device_id,
            usuario_id=admin_id,
            timestamp=cuando,
        )
        return token


class RevocarCredencialDispositivoUseCase:
    """HU-44: corta de inmediato el acceso de un nodo cuyas credenciales se
    sospechan comprometidas, sin alterar su historial de telemetría."""

    def __init__(
        self, device_repository: IDeviceRepository, registrar_hash: RegistrarHashEncadenadoUseCase
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(self, device_id: str, admin_id: UUID, motivo: str) -> str | None:
        """Devuelve la operación del broker que la revocación dejó sin efecto
        («aprovisionar»), o None."""
        dispositivo = await self._device_repository.obtener(device_id)
        if dispositivo is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")

        cuando = datetime.now(tz=timezone.utc)
        await self._device_repository.revocar_credencial(device_id, cuando)
        anulado = await anular_aprovisionamiento_pendiente(self._device_repository, device_id, dispositivo)

        payload = {"device_id": device_id, "admin_id": str(admin_id), "motivo": motivo}
        if anulado:
            payload["pendiente_anulado"] = anulado
        await self._registrar_hash.execute(
            tipo_evento="REVOCACION_CREDENCIAL_DISPOSITIVO",
            payload=payload,
            device_id=device_id,
            usuario_id=admin_id,
            timestamp=cuando,
        )
        return anulado


class RegistrarAltaDispositivoUseCase:
    """HU-43 Escenario 1: alta explícita de un nuevo nodo — un device_id
    único, estado activo, sensores habilitados y metadatos básicos, sin
    reutilizar la identidad de un equipo que haya existido antes (incluso
    dado de baja)."""

    def __init__(
        self, device_repository: IDeviceRepository, registrar_hash: RegistrarHashEncadenadoUseCase
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        nombre: str | None,
        ubicacion: str | None,
        sensores_habilitados: list[str],
        admin_id: UUID,
        es_demo: bool = False,
    ) -> dict:
        if await self._device_repository.existio_alguna_vez(device_id):
            raise DomainError(
                f"El device_id {device_id} ya fue usado por otro equipo (activo o dado de baja)"
            )

        creado = await self._device_repository.crear(
            device_id, nombre, ubicacion, sensores_habilitados, admin_id, es_demo=es_demo
        )
        # HU-49 esc. 1 y 2: la configuración INICIAL también consta en el
        # historial, para saber desde cuándo rige. Sin estas filas, la ubicación
        # y los sensores del alta solo se deducían del valor anterior del primer
        # cambio, y los sensores (que ningún endpoint modifica) no constaban.
        # El origen «(alta)» los distingue de una modificación posterior.
        if ubicacion is not None:
            await self._device_repository.registrar_evento_config(
                device_id, campo=f"ubicacion ({ORIGEN_ALTA})", valor_anterior=None, valor_nuevo=ubicacion,
                actor_id=admin_id,
            )
        await self._device_repository.registrar_evento_config(
            device_id,
            campo=f"sensores_habilitados ({ORIGEN_ALTA})",
            valor_anterior=None,
            valor_nuevo=", ".join(sensores_habilitados) if sensores_habilitados else "ninguno",
            actor_id=admin_id,
        )

        await self._registrar_hash.execute(
            tipo_evento="ALTA_DISPOSITIVO",
            payload={
                "device_id": device_id,
                "nombre": nombre,
                "ubicacion": ubicacion,
                "sensores_habilitados": sensores_habilitados,
                "admin_id": str(admin_id),
                "es_demo": es_demo,
            },
            device_id=device_id,
            usuario_id=admin_id,
        )
        return creado


class ActualizarUbicacionYMetadatosInstalacionUseCase:
    """HU-51: documenta la ubicación física del DS18B20 y los metadatos de
    instalación. Un cambio de ubicación genera un evento histórico (HU-49)
    en vez de sobrescribir en silencio la ubicación previa.

    `campos_enviados` (semántica PATCH): si se indica, los campos que no
    figuran conservan su valor actual — omitir `ubicacion` ya no la borra. Un
    `None` enviado explícitamente sí la borra. Sin `campos_enviados` se
    reemplazan los tres (comportamiento anterior, para otros llamadores).

    HU-51 esc. 2: `responsable_instalacion` es quien instaló físicamente el
    sensor (texto libre); `instalado_por` sigue siendo el actor que registra.
    Si no se envía (o el llamador no lo conoce) se conserva el valor previo."""

    def __init__(
        self, device_repository: IDeviceRepository, registrar_hash: RegistrarHashEncadenadoUseCase
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        ubicacion: str | None,
        fecha_instalacion: date | None,
        instalado_por: UUID,
        observaciones: str | None,
        campos_enviados: set[str] | frozenset[str] | None = None,
        responsable_instalacion: str | None = None,
    ) -> dict:
        anterior = await self._device_repository.obtener(device_id)
        if anterior is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        if campos_enviados is not None:
            if "ubicacion" not in campos_enviados:
                ubicacion = anterior["ubicacion"]
            if "fecha_instalacion" not in campos_enviados:
                fecha_instalacion = anterior.get("fecha_instalacion")
            if "observaciones" not in campos_enviados:
                observaciones = anterior.get("observaciones_instalacion")
        if campos_enviados is None or "responsable_instalacion" not in campos_enviados:
            responsable_instalacion = anterior.get("responsable_instalacion")

        actualizado = await self._device_repository.actualizar_ubicacion_y_metadata(
            device_id, ubicacion, fecha_instalacion, instalado_por, observaciones,
            responsable_instalacion=responsable_instalacion,
        )

        if anterior["ubicacion"] != ubicacion:
            await self._device_repository.registrar_evento_config(
                device_id,
                campo="ubicacion",
                valor_anterior=anterior["ubicacion"],
                valor_nuevo=ubicacion,
                actor_id=instalado_por,
            )
        # HU-49 esc. 1: también fecha y observaciones de la instalación.
        for campo, nuevo in (
            ("fecha_instalacion", fecha_instalacion.isoformat() if fecha_instalacion else None),
            ("observaciones_instalacion", observaciones),
            ("responsable_instalacion", responsable_instalacion),
        ):
            previo = anterior.get(campo)
            previo = previo.isoformat() if hasattr(previo, "isoformat") else previo
            if previo != nuevo:
                await self._device_repository.registrar_evento_config(
                    device_id, campo=campo, valor_anterior=previo, valor_nuevo=nuevo, actor_id=instalado_por
                )

        await self._registrar_hash.execute(
            tipo_evento="INSTALACION_DISPOSITIVO_ACTUALIZADA",
            payload={
                "device_id": device_id,
                "ubicacion_anterior": anterior["ubicacion"],
                "ubicacion_nueva": ubicacion,
                "fecha_instalacion": fecha_instalacion.isoformat() if fecha_instalacion else None,
                "instalado_por": str(instalado_por),
                "observaciones": observaciones,
                "responsable_instalacion": responsable_instalacion,
            },
            device_id=device_id,
            usuario_id=instalado_por,
        )
        return actualizado


class ActualizarResponsableDispositivoUseCase:
    """HU-52: registra quién recibe el correo de excursión crítica de este
    dispositivo — reemplaza el destinatario único global (SMTP_TO) por uno
    propio de cada unidad monitoreada. HU-53 (v3.3): el SMS se retiró; el
    teléfono se sigue guardando solo por compatibilidad."""

    def __init__(
        self, device_repository: IDeviceRepository, registrar_hash: RegistrarHashEncadenadoUseCase
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        nombre: str | None,
        email: str | None,
        telefono: str | None,
        actor_id: UUID,
    ) -> dict:
        anterior = await self._device_repository.obtener(device_id)
        if anterior is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")

        actualizado = await self._device_repository.actualizar_responsable(
            device_id, nombre, email, telefono
        )
        if anterior.get("responsable_nombre") != nombre:
            # HU-49: el nombre del responsable no es un dato de contacto; se
            # historiza tal cual (el contacto, minimizado, va aparte).
            await self._device_repository.registrar_evento_config(
                device_id,
                campo="responsable_nombre",
                valor_anterior=anterior.get("responsable_nombre"),
                valor_nuevo=nombre,
                actor_id=actor_id,
            )
        if anterior["responsable_email"] != email or anterior["responsable_telefono"] != telefono:
            await self._device_repository.registrar_evento_config(
                device_id,
                campo="responsable_contacto",
                valor_anterior=_contacto_minimizado(anterior["responsable_email"], anterior["responsable_telefono"]),
                valor_nuevo=_contacto_minimizado(email, telefono),
                actor_id=actor_id,
            )

        await self._registrar_hash.execute(
            tipo_evento="RESPONSABLE_DISPOSITIVO_ACTUALIZADO",
            payload={
                "device_id": device_id,
                "responsable_nombre": nombre,
                # B-10 (Ley 29733): la cadena es inmutable, así que guarda el
                # contacto minimizado (inicial + dominio, últimos 3 dígitos):
                # basta para confirmar a quién se avisó. El valor completo vive
                # solo en `devices`, donde sí se puede rectificar o suprimir.
                "responsable_email": enmascarar_email(email) if email else None,
                "responsable_telefono": f"***{telefono[-3:]}" if telefono else None,
                "actor_id": str(actor_id),
            },
            device_id=device_id,
            usuario_id=actor_id,
        )
        return actualizado


# HU-43/HU-44: operaciones sobre el usuario del nodo en el broker.
OPERACION_BROKER_APROVISIONAR = "aprovisionar"
OPERACION_BROKER_RETIRAR = "retirar"
# Expulsión de la sesión MQTT abierta (`DELETE /clients/{id}`). En general solo
# se registra su resultado: la sesión ya no existe o el nodo se reconectará con
# la credencial vigente. HU-44 esc. 3: en una revocación, si el broker no la
# cerró (y no queda ya otro pendiente), queda pendiente; confirmarla la reintenta.
OPERACION_BROKER_EXPULSAR_SESION = "expulsar_sesion"


async def anular_aprovisionamiento_pendiente(
    device_repository: IDeviceRepository, device_id: str, dispositivo: dict
) -> str | None:
    """HU-44 esc. 3: revocar o dar de baja deja sin efecto un «aprovisionar»
    pendiente (alta en modo manual o rotación esperando el relevo): el token a
    cargar es justo el que se acaba de invalidar. Si siguiera pendiente,
    confirmarlo volvería a cargar en el broker un token revocado. Devuelve la
    operación anulada (para el eslabón de la revocación o la baja) o None.
    Una retención por compromiso en curso sigue: termina con la prueba de
    posesión de una rotación posterior, que cierra sus incidentes."""
    if dispositivo.get("broker_pendiente") != OPERACION_BROKER_APROVISIONAR:
        return None
    await device_repository.anular_pendiente_broker(device_id)
    return OPERACION_BROKER_APROVISIONAR

# Eventos (bitácora y cadena del dispositivo) del resultado de una llamada a la
# API del broker. BROKER_OPERACION_PENDIENTE (lo que el broker no confirmó)
# lo registra RegistrarResultadoBrokerUseCase.
EVENTO_BROKER_SINCRONIZADO = "BROKER_OPERACION_SINCRONIZADA"
EVENTO_BROKER_FALLIDO = "BROKER_OPERACION_FALLIDA"


class RegistrarSincronizacionBrokerUseCase:
    """HU-43 esc. 4 / HU-44 esc. 3: el resultado de una operación que la API del
    broker SÍ ejecutó (o que falló sin dejar nada pendiente, como una expulsión)
    queda como eslabón de la cadena del dispositivo, igual que
    BROKER_OPERACION_PENDIENTE y BROKER_CONSOLA_CONFIRMADA. Antes solo dejaba
    rastro lo que quedaba pendiente: un aprovisionamiento por API no tenía
    evidencia del resultado de sincronización que piden los criterios."""

    def __init__(self, registrar_hash: RegistrarHashEncadenadoUseCase) -> None:
        self._registrar_hash = registrar_hash

    async def execute(
        self, device_id: str, operacion: str, exitosa: bool, actor_id: UUID | None, detalle: dict
    ) -> str:
        """Devuelve la acción registrada (sincronizada o fallida)."""
        evento = EVENTO_BROKER_SINCRONIZADO if exitosa else EVENTO_BROKER_FALLIDO
        await self._registrar_hash.execute(
            tipo_evento=evento,
            payload={
                **detalle,
                "device_id": device_id,
                "operacion": operacion,
                "actor_id": str(actor_id) if actor_id else None,
            },
            device_id=device_id,
            usuario_id=actor_id,
            timestamp=datetime.now(tz=timezone.utc),
        )
        return evento


class RegistrarResultadoBrokerUseCase:
    """HU-44 Escenario 3: el backend no informa éxito en silencio. Si el broker
    no confirmó la operación (modo manual de EMQX Serverless, API sin
    configurar o con error), el dispositivo queda con la operación pendiente
    hasta que un administrador confirme que la hizo en la consola."""

    def __init__(
        self, device_repository: IDeviceRepository, registrar_hash: RegistrarHashEncadenadoUseCase
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        operacion: str,
        resultado: bool | None,
        motivo: str,
        actor_id: UUID | None,
        reemplaza: str | None = None,
    ) -> bool:
        """Devuelve True si la operación quedó pendiente.

        `reemplaza`: operación aún adeudada que este pendiente sustituye en
        `broker_pendiente` (p. ej. «expulsar_sesion» de una revocación). Va
        en el eslabón para que no se pierda en silencio."""
        if resultado is True:
            dispositivo = await self._device_repository.obtener(device_id)
            if dispositivo is not None and dispositivo.get("broker_pendiente") == operacion:
                await self._device_repository.limpiar_pendiente_broker(device_id)
            return False
        cuando = datetime.now(tz=timezone.utc)
        await self._device_repository.marcar_pendiente_broker(device_id, operacion, motivo, actor_id, cuando)
        payload = {
            "device_id": device_id,
            "operacion": operacion,
            "motivo": motivo,
            "actor_id": str(actor_id) if actor_id else None,
        }
        if reemplaza:
            payload["reemplaza"] = reemplaza
        await self._registrar_hash.execute(
            tipo_evento="BROKER_OPERACION_PENDIENTE",
            payload=payload,
            device_id=device_id,
            usuario_id=actor_id,
            timestamp=cuando,
        )
        return True


# HU-44 esc. 3: evento único (append-only, cadena del dispositivo) de cada
# rotación o revocación, con user_id, device_id, motivo, timestamp y el
# resultado de la operación en EMQX. Las filas enlazadas (ROTACION_/
# REVOCACION_CREDENCIAL_DISPOSITIVO, BROKER_OPERACION_*) se conservan; este
# evento las resume en una sola fila consultable.
EVENTO_OPERACION_CREDENCIAL = "OPERACION_CREDENCIAL_DISPOSITIVO"
RESULTADO_BROKER_SINCRONIZADO = "sincronizado"
RESULTADO_BROKER_PENDIENTE = "broker_pendiente"
RESULTADO_BROKER_ERROR = "error"


def resultado_operacion_broker(
    credencial: bool | None, sesion_cerrada: bool | None, broker_pendiente: str | None
) -> str:
    """«error» si el broker rechazó algo (False); «broker_pendiente» si queda
    una operación por hacer o no se pudo intentar; si no, «sincronizado»."""
    if credencial is False or sesion_cerrada is False:
        return RESULTADO_BROKER_ERROR
    if broker_pendiente or credencial is None:
        return RESULTADO_BROKER_PENDIENTE
    return RESULTADO_BROKER_SINCRONIZADO


class RegistrarOperacionCredencialUseCase:
    """HU-44 esc. 3: deja el evento unificado de una rotación o revocación
    DESPUÉS de conocer el resultado en el broker."""

    def __init__(self, registrar_hash: RegistrarHashEncadenadoUseCase) -> None:
        self._registrar_hash = registrar_hash

    async def execute(
        self,
        device_id: str,
        operacion: str,
        motivo: str,
        user_id: UUID,
        *,
        credencial: bool | None,
        sesion_cerrada: bool | None,
        broker_pendiente: str | None,
        broker_pendiente_motivo: str | None,
        extra: dict | None = None,
    ) -> tuple[UUID | None, str]:
        """Devuelve el id del eslabón y el resultado («sincronizado»,
        «broker_pendiente» o «error»)."""
        cuando = datetime.now(tz=timezone.utc)
        resultado = resultado_operacion_broker(credencial, sesion_cerrada, broker_pendiente)
        registro = await self._registrar_hash.execute(
            tipo_evento=EVENTO_OPERACION_CREDENCIAL,
            payload={
                "user_id": str(user_id),
                "device_id": device_id,
                "operacion": operacion,
                "motivo": motivo,
                "timestamp": cuando.isoformat(),
                "resultado": resultado,
                "broker": {
                    "credencial": credencial,
                    "sesion_cerrada": sesion_cerrada,
                    "broker_pendiente": broker_pendiente,
                    "broker_pendiente_motivo": broker_pendiente_motivo,
                },
                **(extra or {}),
            },
            device_id=device_id,
            usuario_id=user_id,
            timestamp=cuando,
        )
        return registro.id, resultado


class ConfirmarOperacionBrokerUseCase:
    """HU-43/HU-44: el administrador declara que ya creó, actualizó o retiró el
    usuario del nodo en la consola del broker. Queda en la cadena quién, cuándo
    y qué operación cerró; sin operación pendiente no hay nada que confirmar."""

    def __init__(
        self, device_repository: IDeviceRepository, registrar_hash: RegistrarHashEncadenadoUseCase
    ) -> None:
        self._device_repository = device_repository
        self._registrar_hash = registrar_hash
        self.ventana_s: float | None = None

    async def execute(self, device_id: str, admin_id: UUID, nota: str | None) -> tuple[dict, str]:
        dispositivo = await self._device_repository.obtener(device_id)
        if dispositivo is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        operacion = dispositivo.get("broker_pendiente")
        if not operacion:
            raise DomainError("El dispositivo no tiene ninguna operación pendiente en el broker")
        pendiente_desde = dispositivo.get("broker_pendiente_desde")
        cuando = datetime.now(tz=timezone.utc)
        actualizado = await self._device_repository.confirmar_broker(device_id, admin_id, cuando)
        # HU-44 esc. 1: ventana medida entre la operación en el backend y su
        # confirmación en el broker (segundos), para la evidencia.
        desde_utc = (
            pendiente_desde.replace(tzinfo=timezone.utc)
            if pendiente_desde is not None and pendiente_desde.tzinfo is None
            else pendiente_desde
        )
        ventana_s = round((cuando - desde_utc).total_seconds(), 1) if desde_utc is not None else None
        self.ventana_s = ventana_s
        await self._registrar_hash.execute(
            tipo_evento="BROKER_CONSOLA_CONFIRMADA",
            payload={
                "device_id": device_id,
                "operacion": operacion,
                "pendiente_desde": pendiente_desde.isoformat() if pendiente_desde else None,
                "ventana_s": ventana_s,
                "admin_id": str(admin_id),
                "nota": nota,
            },
            device_id=device_id,
            usuario_id=admin_id,
            timestamp=cuando,
        )
        return actualizado, operacion


class ActualizarIntervaloReporteUseCase:
    """HU-54: intervalo de captura del nodo. El umbral SIN_DATOS es N veces
    este valor, así que no puede quedar escrito en el código. Un cambio queda
    en el historial de configuración (HU-49)."""

    MINIMO_SEGUNDOS = 5
    MAXIMO_SEGUNDOS = 3600

    def __init__(self, device_repository: IDeviceRepository) -> None:
        self._device_repository = device_repository

    async def execute(self, device_id: str, segundos: int, actor_id: UUID | None, origen: str) -> dict | None:
        """Devuelve el dispositivo actualizado, o None si el valor no cambió."""
        if not self.MINIMO_SEGUNDOS <= segundos <= self.MAXIMO_SEGUNDOS:
            raise DomainError(
                f"El intervalo debe estar entre {self.MINIMO_SEGUNDOS} y {self.MAXIMO_SEGUNDOS} segundos"
            )
        dispositivo = await self._device_repository.obtener(device_id)
        if dispositivo is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        anterior = dispositivo.get("intervalo_reporte_segundos")
        if anterior == segundos:
            return None
        actualizado = await self._device_repository.actualizar_intervalo_reporte(device_id, segundos)
        await self._device_repository.registrar_evento_config(
            device_id,
            campo=f"intervalo_reporte_segundos ({origen})",
            valor_anterior=str(anterior) if anterior is not None else None,
            valor_nuevo=str(segundos),
            actor_id=actor_id,
        )
        return actualizado


def _modelo_sensor(nombre: str) -> str:
    """«ds18b20» → «DS18B20»; «mc38» → «MC-38»."""
    modelo = str(nombre).strip().upper()
    return "MC-38" if modelo in ("MC38", "MC-38") else modelo


class ActualizarSensoresHabilitadosUseCase:
    """HU-49 esc. 1: cambio de los sensores habilitados del nodo (p. ej. se
    instala o se retira el MC-38). Queda en el historial de configuración con
    valor anterior, valor nuevo, actor y hora; la telemetría previa no cambia."""

    SENSORES_VALIDOS = ("DS18B20", "SHT31", "MC-38")

    def __init__(self, device_repository: IDeviceRepository) -> None:
        self._device_repository = device_repository

    async def execute(self, device_id: str, sensores: list[str], actor_id: UUID | None) -> dict | None:
        """Devuelve el dispositivo actualizado, o None si no cambió nada."""
        # El alta histórica guardaba los modelos en minúsculas («ds18b20»).
        sensores = [_modelo_sensor(s) for s in sensores]
        desconocidos = sorted(set(sensores) - set(self.SENSORES_VALIDOS))
        if desconocidos:
            raise DomainError(f"Sensores no reconocidos: {', '.join(desconocidos)}")
        if "DS18B20" not in sensores:
            # La regla 2-8 °C depende de la temperatura interna: no se puede deshabilitar.
            raise DomainError("El DS18B20 (temperatura interna) es obligatorio")
        nuevos = [s for s in self.SENSORES_VALIDOS if s in sensores]
        dispositivo = await self._device_repository.obtener(device_id)
        if dispositivo is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        anteriores = list(dispositivo.get("sensores_habilitados") or [])
        if sorted(_modelo_sensor(s) for s in anteriores) == sorted(nuevos):
            return None
        actualizado = await self._device_repository.actualizar_sensores_habilitados(device_id, nuevos)
        await self._device_repository.registrar_evento_config(
            device_id,
            campo="sensores_habilitados (administrador)",
            valor_anterior=", ".join(anteriores) if anteriores else "ninguno",
            valor_nuevo=", ".join(nuevos),
            actor_id=actor_id,
        )
        return actualizado


# HU-49: grupo de cada campo del historial (filtro "instalación",
# "calibración", "responsable", "intervalo", "reemplazo" del auditor).
CATEGORIAS_HISTORIAL: dict[str, str] = {
    "ubicacion": "instalacion",
    "fecha_instalacion": "instalacion",
    "observaciones_instalacion": "instalacion",
    "fecha_ultima_calibracion": "calibracion",
    "numero_certificado_calibracion": "calibracion",
    "fecha_proxima_calibracion": "calibracion",
    "margen_aviso_calibracion_dias": "calibracion",
    "responsable_nombre": "responsable",
    "responsable_contacto": "responsable",
    "intervalo_reporte_segundos": "intervalo",
    "sensores_habilitados": "sensores",
    "baja": "reemplazo",
    "reemplazado_por": "reemplazo",
    "reemplaza_a": "reemplazo",
}
# "intervalo_reporte_segundos (administrador)": campo y origen del cambio.
_CAMPO_CON_ORIGEN = re.compile(r"^(?P<campo>[a-z_]+) \((?P<origen>[^)]+)\)$")


def _como_texto(valor: object) -> str | None:
    if valor is None:
        return None
    return valor.isoformat() if hasattr(valor, "isoformat") else str(valor)


def _como_utc(valor: datetime) -> datetime:
    return valor if valor.tzinfo is not None else valor.replace(tzinfo=timezone.utc)


def describir_historial(filas: list[dict]) -> list[dict]:
    """HU-49 esc. 2: a cada cambio le añade su campo base, origen, categoría y
    el intervalo en que estuvo vigente (desde su registro hasta el siguiente
    cambio del mismo campo; `vigente_hasta=None` si sigue vigente)."""
    descritas = []
    for fila in filas:
        coincidencia = _CAMPO_CON_ORIGEN.match(fila["campo"])
        campo_base = coincidencia["campo"] if coincidencia else fila["campo"]
        descritas.append(
            {
                **fila,
                "campo_base": campo_base,
                "origen": coincidencia["origen"] if coincidencia else None,
                "categoria": CATEGORIAS_HISTORIAL.get(campo_base, "otro"),
                "vigente_desde": fila["created_at"],
                "vigente_hasta": None,
            }
        )
    siguiente: dict[str, datetime] = {}
    for fila in sorted(descritas, key=lambda f: _como_utc(f["created_at"]), reverse=True):
        fila["vigente_hasta"] = siguiente.get(fila["campo_base"])
        siguiente[fila["campo_base"]] = fila["created_at"]
    return descritas


class ConsultarHistorialConfiguracionUseCase:
    """HU-49: historial de cambios de configuración/instalación/calibración/
    reemplazo de un dispositivo, de solo lectura, filtrable por categoría,
    campo y periodo."""

    def __init__(self, device_repository: IDeviceRepository) -> None:
        self._device_repository = device_repository

    async def execute(
        self,
        device_id: str,
        categoria: str | None = None,
        campo: str | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
    ) -> list[dict]:
        # Un device_id inexistente no es «sin cambios»: 404 (un dispositivo
        # dado de baja sigue existiendo y conserva su historial).
        if await self._device_repository.obtener(device_id) is None:
            raise RecursoNoEncontradoError(f"Dispositivo {device_id} no encontrado")
        filas = describir_historial(await self._device_repository.listar_historial_configuracion(device_id))
        if categoria is not None:
            filas = [f for f in filas if f["categoria"] == categoria]
        if campo is not None:
            filas = [f for f in filas if f["campo_base"] == campo]
        if desde is not None:
            filas = [f for f in filas if _como_utc(f["created_at"]) >= _como_utc(desde)]
        if hasta is not None:
            filas = [f for f in filas if _como_utc(f["created_at"]) <= _como_utc(hasta)]
        return filas
