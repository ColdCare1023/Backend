import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.application.use_cases.clasificar_riesgo_termico import (
    LIMITE_HISTORIAL_IA,
    ClasificarRiesgoTermicoUseCase,
)
from src.application.use_cases.generar_alerta import AvisoExcursion, GenerarAlertaUseCase
from src.application.use_cases.incidentes_lectura import abrir_incidente, cerrar_incidente
from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.application.use_cases.vigilar_sin_datos import AvisoSinDatos, CambioIncidente
from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.exceptions import (
    CredencialEnCuarentenaError,
    CredencialRevocadaError,
    DispositivoNoAutorizadoError,
    LecturaInvalidaError,
)
from src.domain.repositories.i_alerta_repository import IAlertaRepository
from src.domain.repositories.i_audit_log_repository import IAuditLogRepository
from src.domain.repositories.i_device_repository import IDeviceRepository
from src.domain.repositories.i_incidente_repository import TIPO_SENSOR_FAULT, IIncidenteRepository
from src.domain.repositories.i_lectura_repository import ILecturaRepository
from src.domain.repositories.i_trazabilidad_repository import ITrazabilidadRepository
from src.domain.value_objects.hash_encadenado import timestamp_canonico
from src.domain.value_objects.nivel_riesgo import NivelRiesgo
from src.domain.value_objects.rango_termico import RANGO_TERMICO_BPA
from src.infrastructure.ai.prediccion_preventiva.configuracion import CALIDAD_MODELO_NO_DISPONIBLE
from src.infrastructure.ai.random_forest_service import (
    ESTADO_COMPLETADA,
    ESTADO_FALLIDA,
    ORIGEN_REGLA_SALVAGUARDA,
    ResultadoInferencia,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from src.application.use_cases.predecir_riesgo_preventivo import PredecirRiesgoPreventivoUseCase


async def credencial_revocada(device_repository: IDeviceRepository, device_id: str) -> bool:
    """HU-44: True si al dispositivo se le emitió una credencial MQTT y ya no está
    vigente. Un dispositivo al que nunca se le emitió una (hash ausente) no cuenta
    como revocado: ese caso lo gobierna el registro estricto."""
    credencial = await device_repository.obtener_credencial(device_id)
    return bool(credencial and credencial["mqtt_token_hash"] and not credencial["mqtt_token_activo"])


async def credencial_en_cuarentena(device_repository: IDeviceRepository, device_id: str) -> bool:
    """HU-44: True mientras dure una rotación por compromiso: desde que se rota
    hasta que, con la consola confirmada, el nodo prueba la posesión del token
    nuevo. En esa ventana el broker puede seguir aceptando el token anterior."""
    credencial = await device_repository.obtener_credencial(device_id)
    # La retención dura mientras la marca siga puesta: confirmar la consola no
    # basta, el nodo debe probar que tiene el token nuevo (prueba_posesion.py).
    return bool(credencial and credencial.get("rotacion_por_compromiso"))


def _a_utc(valor: datetime) -> datetime:
    return valor if valor.tzinfo is not None else valor.replace(tzinfo=timezone.utc)


def continua_excursion(lectura: LecturaTermica, historial: list, ventana_minutos: int) -> bool:
    """IA-D18: la lectura anterior del dispositivo (`historial`, de la más
    reciente a la más antigua) también estaba fuera de 2-8 °C con temperatura
    válida, y la separa de esta como mucho la ventana de normalización. Una
    lectura sin temperatura válida o un hueco más largo cortan la continuidad:
    no se sabe si la excursión terminó entre medio."""
    if not historial:
        return False
    previa = historial[0]
    return (
        previa.tiene_temperatura_interna_valida()
        and previa.es_excursion_confirmada()
        and _a_utc(lectura.timestamp) - _a_utc(previa.timestamp) <= timedelta(minutes=ventana_minutos)
    )


def _motivo_fallo_ia(exc: Exception) -> str:
    """Motivo breve, sin trazas ni mensajes del modelo (motivo_no_inferencia)."""
    return "timeout_inferencia" if isinstance(exc, asyncio.TimeoutError) else "excepcion_inferencia"


class RegistrarLecturaTermicaUseCase:
    """Orquesta el pipeline completo de una lectura entrante (ver README sección 15):
    autorizar dispositivo -> validar -> clasificar riesgo -> persistir ->
    generar alerta -> trazabilidad.

    Control de mínimo privilegio (RNF-05): en modo estricto solo los dispositivos
    provisionados en la tabla `devices` pueden registrar lecturas; un device_id
    desconocido se rechaza. En modo no estricto (desarrollo) el dispositivo se
    registra automáticamente, lo que además preserva la integridad referencial
    del FK `thermal_readings.device_id -> devices.id` en PostgreSQL.
    """

    def __init__(
        self,
        lectura_repository: ILecturaRepository,
        alerta_repository: IAlertaRepository,
        trazabilidad_repository: ITrazabilidadRepository,
        clasificar_riesgo_use_case: ClasificarRiesgoTermicoUseCase,
        device_repository: IDeviceRepository | None = None,
        registro_dispositivos_estricto: bool = False,
        audit_log_repository: IAuditLogRepository | None = None,
        ventana_normalizacion_alerta_minutos: int | None = None,
        prediccion_preventiva: "PredecirRiesgoPreventivoUseCase | None" = None,
        antiguedad_maxima_horas: int | None = None,
        ia_legado_modo: str = "activo",
        ia_timeout_s: float | None = None,
        ia_prueba_retardo_s: float = 0.0,
        ia_prueba_excepcion: bool = False,
        incidente_repository: IIncidenteRepository | None = None,
        minutos_normales_preventiva: int | None = None,
        margen_proximidad_c: float = 0.0,
    ) -> None:
        # HU-20/HU-53: ALERTA_PROXIMIDAD_MARGEN_C (0 = sin aviso temprano).
        self._margen_proximidad_c = margen_proximidad_c
        # Incidente `sensor_fault` (outcome 3): se abre/cierra con la telemetría.
        self._incidentes = incidente_repository
        self._trazabilidad = trazabilidad_repository
        self.cambios_incidente: list[CambioIncidente] = []
        # HU-22 esc. 4: lectura ya persistida con la misma identidad que `execute`
        # devolvió en lugar de crear una (consulta previa o carrera perdida en la
        # inserción). Quien acusa al nodo la compara con la recibida.
        self.lectura_existente: LecturaTermica | None = None
        self.avisos_incidente: list[AvisoSinDatos] = []
        # La alerta crítica no depende de la IA: tope de tiempo y excepciones
        # absorbidas (None = sin tope, el comportamiento anterior).
        self._ia_timeout_s = ia_timeout_s
        self._ia_prueba_retardo_s = ia_prueba_retardo_s
        self._ia_prueba_excepcion = ia_prueba_excepcion
        self._lectura_repository = lectura_repository
        self._antiguedad_maxima = timedelta(hours=antiguedad_maxima_horas) if antiguedad_maxima_horas else None
        self._generar_alerta = GenerarAlertaUseCase(
            alerta_repository,
            **(
                {"ventana_normalizacion_minutos": ventana_normalizacion_alerta_minutos}
                if ventana_normalizacion_alerta_minutos is not None
                else {}
            ),
            # HU-20 esc. 3: ALERTA_PREVENTIVA_MINUTOS_NORMALES.
            **(
                {"minutos_normales_preventiva": minutos_normales_preventiva}
                if minutos_normales_preventiva is not None
                else {}
            ),
        )
        self._registrar_hash = RegistrarHashEncadenadoUseCase(trazabilidad_repository)
        self._clasificar_riesgo = clasificar_riesgo_use_case
        self._device_repository = device_repository
        self._estricto = registro_dispositivos_estricto
        self._audit_log_repository = audit_log_repository
        # Modelo preventivo temporal (docs/ml/06_BACKEND_INTEGRATION.md).
        # None = desactivado: el flujo es exactamente el anterior.
        self._prediccion_preventiva = prediccion_preventiva
        # HU-20: IA_LEGADO_MODO (ver Settings.ia_legado_modo).
        self._ia_legado_modo = ia_legado_modo

    @property
    def avisos_pendientes(self) -> list[AvisoExcursion]:
        """HU-53: avisos de excursión crítica decididos en esta ejecución. Quien
        hace COMMIT los entrega al despachador DESPUÉS del commit (D2)."""
        return self._generar_alerta.avisos_pendientes

    async def autorizar(self, lectura: LecturaTermica) -> None:
        """HU-44 esc. 1: la misma comprobación con la que empieza `execute`,
        expuesta para que el consumidor MQTT la haga ANTES de buscar duplicados
        o conflictos. Lanza DispositivoNoAutorizadoError (o sus subclases)."""
        await self._autorizar_dispositivo(lectura.device_id, es_manual=lectura.es_manual)

    async def _autorizar_dispositivo(self, device_id: str, *, es_manual: bool = False) -> None:
        if self._device_repository is None:
            return
        if self._estricto:
            if not await self._device_repository.existe(device_id):
                raise DispositivoNoAutorizadoError(
                    f"El dispositivo '{device_id}' no está registrado; la lectura se rechaza."
                )
        else:
            await self._device_repository.obtener_o_crear(device_id)
        # BE-003: en ambos modos, un dispositivo dado de baja ya no aporta
        # evidencia (puede tratarse de un equipo retirado o sustraído).
        if not await self._device_repository.esta_activo(device_id):
            raise DispositivoNoAutorizadoError(
                f"El dispositivo '{device_id}' está dado de baja; la lectura se rechaza."
            )
        # HU-44: credencial revocada = la telemetría del nodo no se persiste, aunque
        # el broker todavía lo deje conectar. Una lectura manual la registra una
        # persona y no depende de la credencial del nodo.
        if not es_manual and await credencial_revocada(self._device_repository, device_id):
            raise CredencialRevocadaError(
                f"La credencial del dispositivo '{device_id}' está revocada; la lectura se rechaza."
            )
        if not es_manual and await credencial_en_cuarentena(self._device_repository, device_id):
            raise CredencialEnCuarentenaError(
                f"Rotación por compromiso de '{device_id}' pendiente en el broker; la lectura se retiene."
            )

    async def _evaluar_sensor_fault(self, lectura: LecturaTermica, historial: list) -> None:
        """Segunda lectura seguida con el DS18B20 en falla abre `sensor_fault`;
        la siguiente válida lo cierra. Las lecturas manuales no cuentan."""
        if self._incidentes is None or lectura.es_manual:
            return
        auditoria = AuditarAccionCriticaUseCase(self._audit_log_repository, self._trazabilidad)
        ahora = datetime.now(timezone.utc)
        if lectura.temperatura_interna is None:
            previa = historial[0] if historial else None  # la más reciente (orden descendente)
            if previa is None or previa.temperatura_interna is not None:
                return  # primera falla: puede ser aislada
            abierto = await abrir_incidente(
                self._incidentes, auditoria, lectura.device_id, TIPO_SENSOR_FAULT, ahora,
                {
                    "captured_at": lectura.timestamp.isoformat(),
                    "boot_id": lectura.boot_id,
                    "seq_no": lectura.seq_no,
                    "lecturas_seguidas": 2,
                },
                ultimo_reporte_en=lectura.timestamp,
            )
            if abierto is not None:
                self.cambios_incidente.append(abierto[0])
                self.avisos_incidente.append(abierto[1])
            return
        cierre = await cerrar_incidente(self._incidentes, auditoria, lectura.device_id, TIPO_SENSOR_FAULT, ahora)
        if cierre is not None:
            self.cambios_incidente.append(cierre)

    async def _con_limite(self, corrutina, inyectar: bool = True):
        """Espera `corrutina` como mucho `ia_timeout_s` y aplica la inyección de
        fallos de prueba (retardo o excepción) antes de ella."""
        async def _ejecutar():
            if inyectar and self._ia_prueba_retardo_s:
                await asyncio.sleep(self._ia_prueba_retardo_s)
            if inyectar and self._ia_prueba_excepcion:
                raise RuntimeError("fallo de inferencia inyectado")
            return await corrutina

        try:
            return await asyncio.wait_for(_ejecutar(), self._ia_timeout_s)
        finally:
            corrutina.close()  # no queda sin esperar si el fallo o el tope se adelantaron

    async def _clasificar_con_limite(
        self, lectura: LecturaTermica, historial: list, solo_regla: bool = False
    ) -> ResultadoInferencia:
        """Clasifica en un hilo, con tope de tiempo. Si vence o lanza, la lectura
        queda `fallida` y la regla determinista sigue decidiendo la excursión."""
        async def _en_hilo():
            return await asyncio.to_thread(self._clasificar_riesgo.execute, lectura, historial, solo_regla)

        try:
            return await self._con_limite(_en_hilo(), inyectar=not solo_regla)
        except Exception as exc:
            motivo = _motivo_fallo_ia(exc)
            logger.warning("Clasificación fallida para %s: %s", lectura.device_id, motivo)
            return ResultadoInferencia(
                nivel=None,
                confianza=None,
                origen=ORIGEN_REGLA_SALVAGUARDA,
                estado_inferencia=ESTADO_FALLIDA,
                motivo_no_inferencia=motivo,
            )

    def _normal_confirmado(self, lectura: LecturaTermica, prediccion) -> bool:
        """HU-20 esc. 3 / HU-34 esc. 4: ¿cuenta esta lectura en rango para la
        ventana de normalización de un episodio preventivo?

        Si un modelo decide el riesgo (preventivo activo con modelo cargado, o
        legado activo), solo cuenta la lectura que el tablero muestra como
        Normal: «Sin clasificación IA» (historial insuficiente, reloj sin
        sincronizar, inferencia fallida o tiempo agotado) no es Normal, y el
        episodio no se cierra con una ventana que el modelo no observó.

        Sin modelo que decida (línea base: preventivo desactivado, en sombra o
        sin modelo cargado —sin versión activa, artefacto rechazado—, con el
        legado experimental o desactivado) decide la regla 2-8 °C, como antes:
        si no, una alerta preventiva abierta antes de la vuelta atrás no se
        cerraría nunca."""
        preventivo = self._prediccion_preventiva
        modelo_decide = self._ia_legado_modo == "activo" or (
            preventivo is not None
            and preventivo.modo == "activo"
            # None en modo activo = la predicción falló o agotó el tiempo.
            and (prediccion is None or prediccion.estado != CALIDAD_MODELO_NO_DISPONIBLE)
        )
        return not modelo_decide or lectura.estado_riesgo() == NivelRiesgo.NORMAL.value

    def _cerca_del_limite(self, lectura: LecturaTermica) -> bool:
        """HU-20/HU-53: aviso temprano determinista, independiente de la IA.

        Solo cuenta la temperatura interna válida del DS18B20 de telemetría
        real: con el sensor en falla, una lectura simulada (equipo demo) o una
        carga manual no se abre un preventivo. Dentro de 2-8 °C (la excursión
        sigue siendo de la regla 2-8 °C) y a `margen` o menos de un límite."""
        margen = self._margen_proximidad_c
        if margen <= 0 or lectura.es_manual or not lectura.tiene_temperatura_interna_valida():
            return False
        if lectura.estado_temperatura_interna not in (None, "ok"):
            return False
        if (lectura.payload or {}).get("simulated"):
            return False
        temperatura = lectura.temperatura_interna
        rango = RANGO_TERMICO_BPA
        return rango.contiene(temperatura) and (
            temperatura >= rango.maximo_celsius - margen or temperatura <= rango.minimo_celsius + margen
        )

    async def execute(self, lectura: LecturaTermica) -> LecturaTermica:
        # HU-05: received_at es el instante en que EL BACKEND recibió el
        # mensaje, distinto de `timestamp` (captured_at, declarado por el
        # nodo). Se estampa aquí porque este use case es el único punto de
        # entrada compartido por el consumidor MQTT y la ingesta REST.
        if lectura.received_at is None:
            lectura.received_at = datetime.now(tz=timezone.utc)

        await self.autorizar(lectura)

        # B-10: un instante implausible se rechaza ANTES de persistir. Aceptar
        # timestamps futuros permitiría insertar registros que alteran el orden
        # temporal de la evidencia térmica.
        timestamp_valido, motivo = LecturaTermica.es_timestamp_valido(
            lectura.timestamp, origen=lectura.origen, antiguedad_maxima=self._antiguedad_maxima
        )
        if not timestamp_valido:
            if self._audit_log_repository is not None:
                # HU-42 esc. 2: el rechazo también se encadena (eslabón
                # AUDIT_LOG de la cadena de SISTEMA, como las anomalías de
                # reloj): la lectura no existe, así que la cadena del
                # dispositivo no recibe nada que aparente una lectura.
                await AuditarAccionCriticaUseCase(self._audit_log_repository, self._trazabilidad).execute(
                    usuario_id=lectura.registrado_por if lectura.es_manual else None,
                    accion="LECTURA_RECHAZADA_TIMESTAMP",
                    recurso=f"lecturas/{lectura.device_id}",
                    detalle={
                        "motivo": motivo,
                        "timestamp_recibido": lectura.timestamp.isoformat(),
                        "servidor_utc": datetime.now(tz=timezone.utc).isoformat(),
                    },
                )
            raise LecturaInvalidaError(
                f"Timestamp rechazado para device {lectura.device_id}: {motivo}"
            )

        if not lectura.es_lectura_valida():
            raise LecturaInvalidaError(
                f"Lectura fuera de rango físico plausible para device {lectura.device_id}"
            )

        # Deduplicación/idempotencia (corrige hallazgo B-04, HU-11): un reenvío
        # MQTT (PUBACK perdido, QoS1) con la misma identidad lógica no debe
        # generar una lectura, alerta ni eslabón de hash duplicados. Con
        # boot_id+seq_no (firmware nuevo) esa es la clave real de idempotencia;
        # sin ellos (firmware anterior) se conserva device_id+timestamp.
        #
        # BE-001: una lectura manual nunca participa de esta idempotencia. Su
        # identidad la genera el servidor, y los repositorios solo comparan
        # contra telemetría de dispositivo: una persona no puede ocupar por
        # adelantado la identidad de una lectura real del nodo.
        existente = None
        if not lectura.es_manual:
            if lectura.boot_id is not None and lectura.seq_no is not None:
                existente = await self._lectura_repository.obtener_por_device_boot_seq(
                    lectura.device_id, lectura.boot_id, lectura.seq_no
                )
            else:
                existente = await self._lectura_repository.obtener_por_device_y_timestamp(
                    lectura.device_id, lectura.timestamp
                )
        if existente is not None:
            self.lectura_existente = existente
            return existente

        # HU-17: solo lecturas capturadas antes de esta (una lectura reenviada
        # desde el buffer no ve las posteriores) y suficientes para cubrir la
        # ventana de features a la cadencia mínima del nodo.
        historial = await self._lectura_repository.listar_recientes_por_device(
            lectura.device_id, limite=LIMITE_HISTORIAL_IA, solo_dispositivo=not lectura.es_manual,
            hasta=lectura.timestamp,
        )
        # La clasificación con el modelo no corre si la regla directa ya declaró la
        # excursión (RF-08): el aviso no gasta su presupuesto de tiempo en ella.
        fuera_de_rango = lectura.es_excursion_confirmada()
        clasificacion = await self._clasificar_con_limite(lectura, historial, solo_regla=fuera_de_rango)
        lectura.nivel_riesgo = clasificacion.nivel
        # Hallazgo AI-06: la versión del modelo y la confianza quedan en la
        # propia lectura, no solo en el payload de trazabilidad, para poder
        # auditar retroactivamente con qué modelo se clasificó cada registro.
        # HU-22 esc. 2: solo si un modelo la clasificó de verdad; sin inferencia
        # completada (sin historial, regla 2-8 °C, modelo rechazado) la versión
        # daría a entender que un modelo decidió.
        lectura.modelo_version = (
            self._clasificar_riesgo.modelo_version
            if clasificacion.estado_inferencia == ESTADO_COMPLETADA else None
        )
        # AIV-07: confianza_ia nunca es 0.0 como valor centinela cuando no
        # hubo inferencia real — se persiste NULL, distinguible de una
        # inferencia real con confianza matemática 0.
        lectura.confianza_ia = None if clasificacion.confianza is None else round(clasificacion.confianza, 4)
        lectura.origen_clasificacion = clasificacion.origen
        lectura.estado_inferencia = clasificacion.estado_inferencia
        # HU-22 esc. 2: hora real de la inferencia; solo si hubo modelo.
        lectura.inferido_en = (
            datetime.now(tz=timezone.utc) if clasificacion.estado_inferencia == ESTADO_COMPLETADA else None
        )
        lectura.motivo_no_inferencia = clasificacion.motivo_no_inferencia
        # HU-47: evidencia completa de la inferencia (probabilidad por clase
        # y vector de features), para la vista de auditoría por lectura.
        lectura.probabilidades_ia = clasificacion.probabilidades_por_clase
        lectura.vector_features_ia = clasificacion.vector_features

        # Predicción preventiva temporal: en sombra solo se registra; en modo
        # activo (modelo aprobado) reemplaza la clasificación anterior. Nunca
        # interviene en la excursión confirmada, que se calcula justo abajo.
        prediccion = None
        reemplazada = False
        if self._prediccion_preventiva is not None:
            try:
                # Fuera de rango el servicio responde `excursion_en_curso` sin invocar al
                # modelo; solo se conserva el tope de tiempo (sin inyección de pruebas).
                prediccion = await self._con_limite(
                    self._prediccion_preventiva.predecir(lectura), inyectar=not fuera_de_rango
                )
            except Exception as exc:  # nunca propagar: la regla 2-8 °C no espera al modelo
                prediccion = None
                motivo = _motivo_fallo_ia(exc)
                logger.warning("Predicción preventiva fallida para %s: %s", lectura.device_id, motivo)
                if self._prediccion_preventiva.modo == "activo":
                    lectura.nivel_riesgo = None
                    lectura.estado_inferencia = ESTADO_FALLIDA
                    lectura.motivo_no_inferencia = f"preventivo_{motivo}"[:100]
            reemplazada = self._prediccion_preventiva.aplicar_a_lectura(lectura, prediccion)

        # HU-18/21/34: excursión confirmada y riesgo efectivo se calculan
        # SIEMPRE aquí, sobre la lectura ya validada como físicamente
        # plausible — independientemente de si la IA pudo clasificar o no.
        # Esto es lo que garantiza que HU-21 sea "independiente de la
        # predicción del modelo": aunque nivel_riesgo (model_class) quede en
        # None por no_clasificable, una temperatura fuera de 2-8 °C sigue
        # marcando excursion_confirmada=True y riesgo_efectivo=critica.
        #
        # IA-D18 (P-8): cuando el modelo no da clase —omitida (historial o reloj
        # insuficiente), fallida, tiempo agotado o modelo no disponible, con el
        # preventivo activo, el legado activo o ambos—, decide la regla 2-8 °C:
        # una lectura válida EN rango es normal. Así siempre llega a la gestión
        # de alertas y cierra por recuperación el episodio crítico abierto
        # (también el ATENDIDO); la excursión siguiente abre una alerta
        # PENDIENTE nueva con su aviso. Sin temperatura válida queda None.
        lectura.excursion_confirmada = lectura.es_excursion_confirmada()
        lectura.riesgo_efectivo = lectura.calcular_riesgo_efectivo()
        # HU-20: el modelo legado (datos sintéticos) en modo experimental deja su
        # clase como evidencia marcada, pero no abre alertas preventivas: sin
        # excursión, el riesgo efectivo es el de la salvaguarda determinista.
        if (
            not reemplazada
            and self._ia_legado_modo == "experimental"
            and clasificacion.probabilidades_por_clase is not None
        ):
            lectura.payload = {**(lectura.payload or {}), "ia_experimental": True}

        # Sin un modelo aprobado (legado experimental o desactivado, y el preventivo no activo)
        # solo opera la regla 2-8 °C: una lectura válida EN rango es normal, aunque el modelo o la
        # salvaguarda sugieran un riesgo preventivo. Una lectura sin temperatura válida (sensor en
        # falla, nula) NO pasa a normal: conserva lo que ya tenía (None). Con el preventivo activo
        # y aprobado, o el legado activo, manda la clase del modelo cuando la hay (sin clase, la
        # regla ya la dejó en normal arriba).
        sin_modelo_aprobado = not reemplazada and self._ia_legado_modo != "activo"
        if (
            sin_modelo_aprobado
            and lectura.tiene_temperatura_interna_valida()
            and RANGO_TERMICO_BPA.contiene(lectura.temperatura_interna)
        ):
            lectura.riesgo_efectivo = NivelRiesgo.NORMAL

        lectura_guardada, creada = await self._lectura_repository.agregar_si_no_existe(lectura)
        if not creada:
            # Otra transacción persistió la misma lectura entre la consulta y
            # la inserción: ya tiene su eslabón y su alerta; esta no agrega nada.
            self.lectura_existente = lectura_guardada
            return lectura_guardada
        if prediccion is not None and lectura_guardada.id is not None:
            await self._prediccion_preventiva.registrar(prediccion, lectura_guardada.id)

        await self._registrar_hash.execute(
            tipo_evento="LECTURA_TERMICA",
            payload={
                "device_id": lectura_guardada.device_id,
                "temperatura_ambiental": lectura_guardada.temperatura_ambiental,
                "humedad_ambiental": lectura_guardada.humedad_ambiental,
                "temperatura_interna": lectura_guardada.temperatura_interna,
                "apertura_refrigerador": lectura_guardada.apertura_refrigerador,
                # None (sensor caído, hallazgo B-05) se serializa explícitamente
                # como tal, nunca como un nivel de riesgo inventado.
                "nivel_riesgo": lectura_guardada.nivel_riesgo.value
                if lectura_guardada.nivel_riesgo is not None
                else None,
                # HU-05: identidad lógica de la lectura declarada por el
                # firmware (None en dispositivos aún no actualizados).
                "reading_id": lectura_guardada.reading_id,
                "boot_id": lectura_guardada.boot_id,
                "seq_no": lectura_guardada.seq_no,
                "time_quality": lectura_guardada.time_quality,
                # HU-37 esc. 2: con él se juzga la hora reanclada
                # (`timestamp_estimado`), que no se encadena.
                "uptime_ms": lectura_guardada.uptime_ms,
                # HU-18/21/34: model_class (arriba) vs. los dos conceptos
                # distintos que exige el backlog — nunca se colapsan en uno.
                "excursion_confirmada": lectura_guardada.excursion_confirmada,
                "riesgo_efectivo": lectura_guardada.riesgo_efectivo.value
                if lectura_guardada.riesgo_efectivo is not None
                else None,
                # Evidencia de la inferencia (RNF-04 / supervisión de la IA).
                "confianza_ia": lectura_guardada.confianza_ia,
                "origen_clasificacion": clasificacion.origen,
                "modelo_version": lectura_guardada.modelo_version,
                "estado_inferencia": clasificacion.estado_inferencia,
                "motivo_no_inferencia": clasificacion.motivo_no_inferencia,
                "ia_experimental": bool((lectura_guardada.payload or {}).get("ia_experimental")),
                # BE-001: la evidencia declara si la lectura es telemetría del
                # nodo o una carga manual, y quién la hizo.
                "origen": lectura_guardada.origen,
                "registrado_por": str(lectura_guardada.registrado_por)
                if lectura_guardada.registrado_por is not None
                else None,
                # HU-37 esc. 2: lo que la API de lecturas muestra desde la fila
                # y antes no se encadenaba. Sin esto, alterarlo en
                # thermal_readings no se detectaba. Los eslabones anteriores no
                # llevan estas claves y se verifican como antes.
                "estado_conectividad": lectura_guardada.estado_conectividad,
                "estado_temperatura_interna": lectura_guardada.estado_temperatura_interna,
                "estado_temperatura_ambiental": lectura_guardada.estado_temperatura_ambiental,
                "estado_humedad_ambiental": lectura_guardada.estado_humedad_ambiental,
                "mc38_status": lectura_guardada.mc38_status,
                "schema_version": lectura_guardada.schema_version,
                "received_at": timestamp_canonico(lectura_guardada.received_at)
                if lectura_guardada.received_at is not None
                else None,
                "duracion_apertura_segundos": (lectura_guardada.payload or {}).get("duracion_apertura_segundos"),
                "door_open_streak_s": (lectura_guardada.payload or {}).get("door_open_streak_s"),
                "ia_sombra": (lectura_guardada.payload or {}).get("ia_sombra"),
                # Las claves sin sufijo (arriba) son la clasificación del modelo
                # legado; el preventivo activo puede reemplazarla en la fila.
                # Estas son las de la fila, que es lo que se muestra.
                "origen_clasificacion_lectura": lectura_guardada.origen_clasificacion,
                "estado_inferencia_lectura": lectura_guardada.estado_inferencia,
                "motivo_no_inferencia_lectura": lectura_guardada.motivo_no_inferencia,
                # HU-47: lo que /api/ia/inferencia/{id} muestra desde la fila.
                "probabilidades_ia": lectura_guardada.probabilidades_ia,
                "vector_features_ia": lectura_guardada.vector_features_ia,
                "inferido_en": timestamp_canonico(lectura_guardada.inferido_en)
                if lectura_guardada.inferido_en is not None
                else None,
                "puntuacion_calibrada": (lectura_guardada.payload or {}).get("puntuacion_calibrada"),
            },
            device_id=lectura_guardada.device_id,
            usuario_id=lectura_guardada.registrado_por,
            timestamp=lectura_guardada.timestamp,
        )

        # AIV-02 + HU-21: se evalúa el episodio de alerta para TODA lectura
        # con riesgo_efectivo resuelto (incluido "normal", que puede cerrar
        # un episodio abierto como evento de recuperación) — no solo para las
        # críticas. Se usa riesgo_efectivo, NO nivel_riesgo/model_class: una
        # excursión confirmada por rango debe generar alerta crítica aunque
        # la IA no haya podido clasificar (no_clasificable, nivel_riesgo=None)
        # — es precisamente lo que hace a HU-21 independiente de la IA.
        if lectura_guardada.riesgo_efectivo is not None and lectura_guardada.id is not None:
            alerta = await self._generar_alerta.execute(
                reading_id=lectura_guardada.id,
                device_id=lectura_guardada.device_id,
                nivel_riesgo=lectura_guardada.riesgo_efectivo,
                timestamp=lectura_guardada.timestamp,
                temperatura_interna=lectura_guardada.temperatura_interna,
                received_at=lectura_guardada.received_at,
                time_quality=lectura_guardada.time_quality,
                # IA-D18: un episodio crítico ATENDIDO solo absorbe la excursión
                # que continúa la anterior; si no, se abre una alerta nueva.
                continua_excursion=continua_excursion(
                    lectura_guardada, historial, self._generar_alerta.ventana_normalizacion_minutos
                ),
                normal_confirmado=self._normal_confirmado(lectura_guardada, prediccion),
                # HU-20/HU-53: no cambia la lectura (sigue normal, sin excursión);
                # solo puede abrir o continuar el episodio preventivo.
                proximidad_limite=self._cerca_del_limite(lectura_guardada),
            )
            if alerta is not None:
                await self._registrar_hash.execute(
                    tipo_evento="ALERTA_TERMICA",
                    payload={
                        "reading_id": str(lectura_guardada.id),
                        "device_id": lectura_guardada.device_id,
                        # El nivel del episodio. Coincide con el riesgo efectivo
                        # de la lectura salvo en el aviso por proximidad
                        # (lectura normal, episodio preventivo).
                        "nivel_riesgo": alerta.nivel_riesgo.value,
                        "excursion_confirmada": lectura_guardada.excursion_confirmada,
                        "mensaje": alerta.mensaje,
                        "modelo_version": lectura_guardada.modelo_version,
                        "confianza_ia": lectura_guardada.confianza_ia,
                        "episodio_abierto": alerta.episodio_abierto,
                        # HU-20 esc. 4: transición y proceso que la originó.
                        "estado_anterior": self._generar_alerta.estado_anterior,
                        "estado_nuevo": alerta.estado.value,
                        "origen_transicion": "motor_riesgo",
                        # creacion | actualizacion | reapertura
                        "transicion": self._generar_alerta.transicion,
                        "alerta_id": str(alerta.id) if alerta.id is not None else None,
                    }
                    # Solo cuando hay origen: los eslabones de siempre no cambian.
                    | ({"origen_alerta": alerta.origen} if alerta.origen else {}),
                    device_id=lectura_guardada.device_id,
                )

        for cerrada in self._generar_alerta.cierres:
            preventiva = cerrada.nivel_riesgo == NivelRiesgo.RIESGO_PREVENTIVO
            await self._registrar_hash.execute(
                tipo_evento="ALERTA_CERRADA",
                payload={
                    "alerta_id": str(cerrada.id),
                    "device_id": cerrada.device_id,
                    "nivel_riesgo": cerrada.nivel_riesgo.value,
                    "iniciada_en": cerrada.iniciada_en.isoformat() if cerrada.iniciada_en else None,
                    "cerrada_en": cerrada.cerrada_en.isoformat() if cerrada.cerrada_en else None,
                    "duracion_s": cerrada.duracion_s,
                    "temperatura_pico": cerrada.temperatura_pico,
                    "historica": cerrada.historica,
                    "estado_anterior": "episodio_abierto",
                    "estado_nuevo": "episodio_cerrado",
                    "origen_transicion": "motor_riesgo",
                    # HU-20 esc. 3: recuperacion | ventana_normalizacion_cumplida | cambio_de_nivel
                    "motivo_cierre": self._generar_alerta.motivos_cierre.get(cerrada.id),
                    "normalizacion_desde": (
                        cerrada.normalizacion_desde.isoformat() if cerrada.normalizacion_desde else None
                    ),
                    "minutos_normales_requeridos": (
                        self._generar_alerta.minutos_normales_preventiva if preventiva else None
                    ),
                },
                device_id=cerrada.device_id,
            )
        self._generar_alerta.cierres.clear()
        self._generar_alerta.motivos_cierre.clear()
        await self._evaluar_sensor_fault(lectura_guardada, historial)
        return lectura_guardada
