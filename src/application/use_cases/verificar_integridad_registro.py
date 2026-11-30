import json
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum, StrEnum
from numbers import Number
from uuid import UUID

from src.application.use_cases.registrar_hash_encadenado import (
    RegistrarHashEncadenadoUseCase,
    clave_hmac_trazabilidad,
    corte_v3_trazabilidad,
)
from src.domain.entities.lectura_termica import ORIGEN_DISPOSITIVO, ORIGEN_MANUAL, LecturaTermica
from src.domain.entities.registro_trazabilidad import RegistroTrazabilidad
from src.domain.repositories.i_corrupcion_repository import ICorrupcionRepository
from src.domain.repositories.i_lectura_repository import ILecturaRepository
from src.domain.repositories.i_trazabilidad_repository import ITrazabilidadRepository
from src.domain.value_objects.hash_encadenado import (
    GENESIS_HASH,
    HASH_FORMULA_VERSION_HMAC,
    hash_esperado,
    timestamp_canonico,
)

_MENSAJE_SIN_CLAVE = (
    "Eslabón HMAC (v3) no verificable: TRAZABILIDAD_HMAC_KEY no está configurada. "
    "La verificación no concluye: no se informa como íntegra ni como alterada."
)
_MENSAJE_PAYLOAD_ALTERADO = "Alteración detectada: el payload fue modificado post-registro"
_MENSAJE_ENLACE_ROTO = "Enlace roto: previous_hash no coincide con el hash almacenado del eslabón anterior"
_MENSAJE_DEGRADACION = (
    "Degradación de versión de hash: eslabón sin HMAC (v1/v2) posterior a un eslabón v3 de la misma "
    "cadena; tras el primer v3, todo eslabón debe ser v3"
)
_MENSAJE_TRAS_CORTE = (
    "Versión de hash no admitida: eslabón sin HMAC (v1/v2) con hora igual o posterior al corte "
    "TRAZABILIDAD_V3_DESDE, desde el cual todo eslabón debe ser v3"
)

# HU-26 escenario 4: qué comprueba (y qué no) el resultado de la verificación.
# Redacción del criterio de aceptación: comprueba consistencia y detecta las
# alteraciones identificables bajo el mecanismo empleado; no certifica.
ALCANCE_BASE = (
    "Esta verificación comprueba la consistencia de la cadena de trazabilidad y detecta las "
    "alteraciones identificables bajo el mecanismo de encadenamiento y las condiciones de seguridad "
    "empleados; de existir una ruptura, informa en qué punto ocurrió. El resultado no equivale a "
    "inmutabilidad, no certifica por sí mismo toda la historia del dato y no constituye una "
    "certificación sanitaria, regulatoria ni de conformidad DIGEMID sobre la conservación de los "
    "medicamentos."
)
ALCANCE_SIN_CLAVE = (
    "Eslabones v1/v2 (SHA-256 sin clave): una reescritura completa de la cadena, con recálculo de "
    "todos los hashes posteriores, podría no detectarse."
)
ALCANCE_HMAC = (
    "Eslabones v3 (HMAC-SHA256): la protección supone que la clave de trazabilidad, guardada fuera "
    "de la base de datos, se mantenga secreta."
)
# D3: sin un corte externo a la base, la monotonía por cadena no distingue los
# eslabones v1/v2 anteriores al primer v3 (ni una cadena reescrita entera sin
# ningún v3) de una reescritura hecha sin la clave.
ALCANCE_DEGRADACION_LIMITADA = (
    "Protección contra la degradación de versión limitada: no hay un corte TRAZABILIDAD_V3_DESDE "
    "configurado fuera de la base de datos. Tras el primer eslabón v3 de una cadena, uno con versión "
    "anterior se informa como ruptura; pero los eslabones v1/v2 anteriores a ese primer v3, o una "
    "cadena reescrita por completo sin ningún v3, no se distinguen de una reescritura hecha sin la clave."
)
ALCANCE_CORTE_V3 = (
    "Corte de versión configurado fuera de la base de datos (TRAZABILIDAD_V3_DESDE = {corte}): desde "
    "esa hora todo eslabón debe ser v3 y uno con versión anterior se informa como ruptura. Los "
    "eslabones v1/v2 con hora anterior al corte se verifican con SHA-256 sin clave: una reescritura "
    "completa de una cadena sin ningún v3 y con horas anteriores al corte podría no detectarse."
)
# Texto completo (ambos mecanismos): el que se declara cuando no se sabe qué
# versiones intervienen. Se conserva el nombre por compatibilidad.
ALCANCE_VERIFICACION = f"{ALCANCE_BASE} {ALCANCE_SIN_CLAVE} {ALCANCE_HMAC}"


def alcance_para_versiones(versiones: Iterable[int]) -> str:
    """HU-26 esc. 4: alcance según las versiones de hash de los eslabones
    realmente verificados (sin eslabones, se declaran ambos mecanismos)."""
    presentes = set(versiones)
    if not presentes:
        return ALCANCE_VERIFICACION
    partes = [ALCANCE_BASE]
    if any(v < HASH_FORMULA_VERSION_HMAC for v in presentes):
        partes.append(ALCANCE_SIN_CLAVE)
    if any(v >= HASH_FORMULA_VERSION_HMAC for v in presentes):
        partes.append(ALCANCE_HMAC)
    return " ".join(partes)


class MotivoRuptura(StrEnum):
    """D3: por qué un eslabón cuyo sello y enlace cuadran es aun así una
    ruptura. Se informa junto a `tipo_discrepancia`, que conserva sus valores
    (el frontend desplegado los traduce): el sello almacenado no es el que el
    sistema escribió, así que el contenido sellado se modificó tras registrarse."""

    # Regla 1: v1/v2 posterior (por chain_seq) al primer v3 de su cadena.
    DEGRADACION_VERSION_HASH = "degradacion_version_hash"
    # Regla 2: v1/v2 con timestamp >= TRAZABILIDAD_V3_DESDE.
    VERSION_HASH_TRAS_CORTE = "version_hash_tras_corte"


class ProteccionDegradacion(StrEnum):
    """D3: cuánto protege la verificación contra una degradación de versión."""

    # Todos los eslabones admitidos son v3 (o no hubo eslabones).
    NO_APLICA = "no_aplica"
    # Hay eslabones v1/v2 admitidos, todos con hora anterior al corte externo.
    CORTE_EXTERNO = "corte_externo"
    # Hay eslabones v1/v2 admitidos y no hay corte externo configurado.
    LIMITADA = "limitada"


def _motivo_degradacion(
    registro: RegistroTrazabilidad, hay_v3_previo: bool, corte: datetime | None
) -> MotivoRuptura | None:
    """D3: la versión de un eslabón la escribe quien escribe en la base, así
    que no basta con verificar cada uno con la fórmula de SU versión."""
    if registro.hash_version >= HASH_FORMULA_VERSION_HMAC:
        return None
    if hay_v3_previo:
        return MotivoRuptura.DEGRADACION_VERSION_HASH
    if corte is not None and _a_utc(registro.timestamp) >= corte:
        return MotivoRuptura.VERSION_HASH_TRAS_CORTE
    return None


def _proteccion(hay_inferior_admitido: bool, corte: datetime | None) -> ProteccionDegradacion:
    if not hay_inferior_admitido:
        return ProteccionDegradacion.NO_APLICA
    return ProteccionDegradacion.CORTE_EXTERNO if corte is not None else ProteccionDegradacion.LIMITADA


def _alcance(versiones: Iterable[int], proteccion: ProteccionDegradacion, corte: datetime | None) -> str:
    """HU-26 esc. 4 + D3: alcance por versión y límite frente a la degradación."""
    texto = alcance_para_versiones(versiones)
    if proteccion == ProteccionDegradacion.LIMITADA:
        return f"{texto} {ALCANCE_DEGRADACION_LIMITADA}"
    if proteccion == ProteccionDegradacion.CORTE_EXTERNO and corte is not None:
        return f"{texto} {ALCANCE_CORTE_V3.format(corte=corte.isoformat())}"
    return texto


EVENTO_CORRUPCION_DETECTADA = "CORRUPCION_CADENA_DETECTADA"
EVENTO_REGISTRO_AISLADO = "REGISTRO_AISLADO_CORRUPCION"

# Detalle por ruptura que se devuelve; el total se informa siempre completo.
MAX_RUPTURAS_DETALLADAS = 50


class EstadoCadena(StrEnum):
    INTEGRA = "integra"
    # Hubo rupturas, todas aisladas por un administrador (HU-47): la cadena
    # vuelve a ser verificable desde el bloque génesis del aislamiento.
    RUPTURA_AISLADA = "ruptura_aislada"
    RUPTURA_DETECTADA = "ruptura_detectada"
    # HU-26 esc. 1: algún eslabón v3 no pudo verificarse (sin clave HMAC) y no
    # hay rupturas demostradas. No es íntegra ni corrupta: no concluyó.
    NO_CONCLUIDA = "no_concluida"


class TipoDiscrepancia(StrEnum):
    PAYLOAD_ALTERADO = "payload_alterado"
    ENLACE_ROTO = "enlace_roto"
    NO_VERIFICABLE = "no_verificable"
    # HU-37 esc. 2: contraste de thermal_readings (lo que muestran dashboard,
    # historial y reportes) con el payload LECTURA_TERMICA encadenado.
    LECTURA_DIFIERE_DE_CADENA = "lectura_difiere_de_cadena"
    # El eslabón existe, pero su lectura no aparece en thermal_readings dentro
    # del periodo (borrada, o con su identidad u hora cambiadas).
    LECTURA_AUSENTE = "lectura_ausente"
    # Una fila de thermal_readings sin eslabón: toda lectura válida se encadena
    # en la misma transacción en que se persiste (RegistrarLecturaTermicaUseCase).
    LECTURA_SIN_ESLABON = "lectura_sin_eslabon"
    # HU-37 esc. 2 (decisión provisional R5): eslabón LECTURA_TERMICA anterior
    # a encadenar los campos que hoy muestra la API (migración 0047) o
    # uptime_ms. Lo que sí encadena cuadra con la fila, pero el resto no se
    # puede contrastar: no se da por íntegro.
    CAMPOS_NO_ENCADENADOS = "campos_no_encadenados"


def _a_utc(valor: datetime) -> datetime:
    """SQLite devuelve datetimes naive aunque la columna sea timezone=True;
    se asumen UTC (mismo criterio que timestamp_canonico y LecturaTermica)."""
    return valor if valor.tzinfo is not None else valor.replace(tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class DetalleInconsistencia:
    id: UUID
    tipo_evento: str
    timestamp: datetime
    hash_esperado: str
    hash_almacenado: str
    mensaje: str = _MENSAJE_PAYLOAD_ALTERADO
    chain_id: str = ""
    indice: int = 0
    tipo_discrepancia: TipoDiscrepancia = TipoDiscrepancia.PAYLOAD_ALTERADO
    aislada: bool = False
    # D3: degradación de versión (sello y enlace pueden cuadrar igual).
    motivo: MotivoRuptura | None = None


@dataclass(frozen=True, slots=True)
class ResultadoVerificacion:
    integra: bool
    total_registros: int
    primer_registro_inconsistente: int | None
    detalle_inconsistencia: DetalleInconsistencia | None = None
    registros_posteriores_afectados: int = 0
    # HU-38 criterio 2: referencia/digest reproducible del estado de la
    # cadena al momento de verificar — el hash_actual (64 hex) del último
    # registro examinado. None si no había registros que verificar.
    hash_final: str | None = None
    # HU-26 escenario 2: todas las rupturas, no solo la primera.
    estado: EstadoCadena = EstadoCadena.INTEGRA
    total_rupturas: int = 0
    rupturas: tuple[DetalleInconsistencia, ...] = ()
    # Posteriores a la primera ruptura que verifican contra su propio eslabón
    # anterior: una alteración puntual no invalida lo que vino después.
    registros_posteriores_consistentes: int = 0
    # Con todas las rupturas aisladas: desde cuándo la cadena vuelve a ser íntegra.
    integra_desde: datetime | None = None
    alcance: str = ALCANCE_VERIFICACION
    # HU-26 esc. 1: eslabones v3 que no se pudieron verificar (sin clave).
    total_no_verificables: int = 0
    no_verificables: tuple[DetalleInconsistencia, ...] = ()
    # Versiones de hash de los eslabones examinados (alcance por versión).
    versiones_hash: tuple[int, ...] = ()
    chain_id: str | None = None
    # D3: protección frente a la degradación de versión y corte externo vigente.
    proteccion_degradacion: ProteccionDegradacion = ProteccionDegradacion.NO_APLICA
    trazabilidad_v3_desde: datetime | None = None


@dataclass(slots=True)
class _EstadoPorCadena:
    anterior: str = GENESIS_HASH
    rupturas: int = 0
    posteriores: int = 0
    posteriores_consistentes: int = 0
    # Hash del eslabón previo a cada ruptura: el evento de emergencia se ancla ahí.
    anclas: dict[str, str] = field(default_factory=dict)
    integra_desde: datetime | None = None
    # D3: la cadena ya tuvo un eslabón v3 (en orden de chain_seq).
    hay_v3: bool = False


def _detalle(
    registro: RegistroTrazabilidad,
    calculado: str | None,
    indice: int,
    tipo: TipoDiscrepancia,
    motivo: MotivoRuptura | None = None,
) -> DetalleInconsistencia:
    mensaje = {
        TipoDiscrepancia.NO_VERIFICABLE: _MENSAJE_SIN_CLAVE,
        TipoDiscrepancia.ENLACE_ROTO: _MENSAJE_ENLACE_ROTO,
        TipoDiscrepancia.PAYLOAD_ALTERADO: _MENSAJE_PAYLOAD_ALTERADO,
    }[tipo]
    if motivo is not None and tipo == TipoDiscrepancia.PAYLOAD_ALTERADO:
        # Un enlace roto se explica por sí mismo; si el enlace cuadra, la
        # ruptura es la degradación.
        mensaje = {
            MotivoRuptura.DEGRADACION_VERSION_HASH: _MENSAJE_DEGRADACION,
            MotivoRuptura.VERSION_HASH_TRAS_CORTE: _MENSAJE_TRAS_CORTE,
        }[motivo]
    return DetalleInconsistencia(
        id=registro.id,
        tipo_evento=registro.tipo_evento,
        timestamp=registro.timestamp,
        hash_esperado=calculado or "",
        hash_almacenado=registro.hash_actual,
        mensaje=mensaje,
        chain_id=registro.chain_id,
        indice=indice,
        tipo_discrepancia=tipo,
        motivo=motivo,
    )


def _anotar_no_verificable(
    detalles: list[DetalleInconsistencia], registro: RegistroTrazabilidad, indice: int
) -> None:
    if len(detalles) < MAX_RUPTURAS_DETALLADAS:
        detalles.append(_detalle(registro, None, indice, TipoDiscrepancia.NO_VERIFICABLE))


class VerificarIntegridadRegistroUseCase:
    """RF-15/HU-26: verificación O(n) de la cadena de hashes.

    Recorre cada cadena en orden de chain_seq siguiendo su curso REAL: cada
    eslabón se compara con el hash almacenado del anterior. Así una alteración
    puntual se localiza en su registro sin ocultar el estado de los
    posteriores (escenario 2), y los bloques que el propio sistema ancla fuera
    de la secuencia se reconocen como válidos:

    - CORRUPCION_CADENA_DETECTADA (HU-47): anclado al último eslabón íntegro
      previo a la ruptura que notifica.
    - REGISTRO_AISLADO_CORRUPCION (HU-47, aislamiento): bloque génesis de un
      tramo nuevo; si todas las rupturas están aisladas, la cadena se informa
      como `ruptura_aislada` e íntegra desde ese bloque.

    D3: la versión de hash la guarda cada eslabón, y quien escribe en la base
    puede cambiarla. Por eso, además de la fórmula de su versión, un eslabón
    v1/v2 es ruptura si sigue (por chain_seq) al primer v3 de su cadena, o si
    su hora es igual o posterior al corte externo TRAZABILIDAD_V3_DESDE. Sin
    corte, y con eslabones v1/v2 admitidos, se declara la protección limitada.

    Un eslabón v3 sin clave HMAC disponible NO es una ruptura: su enlace se
    comprueba igual, pero su sello no; la verificación se informa como
    `no_concluida` (HU-26 esc. 1) y no dispara la notificación de corrupción.

    Si detecta una ruptura no aislada, además de reportarla notifica UNA sola
    vez por registro (flag global, snapshot forense y evento de emergencia):
    reintentar la verificación (escenario 3) no duplica avisos y no bloquea la
    ingesta, porque solo lee.
    """

    def __init__(
        self,
        trazabilidad_repository: ITrazabilidadRepository,
        corrupcion_repository: ICorrupcionRepository | None = None,
        registrar_hash: RegistrarHashEncadenadoUseCase | None = None,
    ) -> None:
        self._trazabilidad_repository = trazabilidad_repository
        self._corrupcion_repository = corrupcion_repository
        self._registrar_hash = registrar_hash

    async def execute(self, chain_id: str | None = None) -> ResultadoVerificacion:
        """HU-26: sin chain_id, recorre TODAS las cadenas a la vez (vista de
        administrador); con chain_id, verifica solo esa cadena de unidad
        monitoreada — es la forma que exige literalmente el criterio de
        aceptación ("verificación completa de una cadena... identificada por
        chain_id"). Cada registro se compara con la fórmula de su propio
        hash_version, así los registros anteriores a la introducción de
        chain_id (hash_version=1) siguen siendo verificables sin recálculo."""
        # BE-019: recorrido en streaming, sin materializar la cadena entera en
        # memoria (es una tabla que solo crece, en una instancia de 512 MB).
        clave = clave_hmac_trazabilidad()
        corte = corte_v3_trazabilidad()
        hay_inferior_admitido = False
        cadenas: dict[str, _EstadoPorCadena] = {}
        rupturas: list[DetalleInconsistencia] = []
        no_verificables: list[DetalleInconsistencia] = []
        total_rupturas = 0
        total_no_verificables = 0
        notificadas: set[str] = set()
        aisladas: set[str] = set()
        versiones: set[int] = set()
        total = 0
        ultimo_hash: str | None = None
        async for registro in self._trazabilidad_repository.iterar_todos_ordenados(chain_id):
            indice = total
            total += 1
            ultimo_hash = registro.hash_actual
            versiones.add(registro.hash_version)
            cadena = cadenas.setdefault(registro.chain_id, _EstadoPorCadena())
            calculado = hash_esperado(
                registro.hash_version,
                registro.chain_id,
                registro.previous_hash,
                timestamp_canonico(registro.timestamp),
                registro.payload,
                clave,
            )
            # True: sello verificado; False: sello alterado; None: sin clave.
            sello = None if calculado is None else calculado == registro.hash_actual
            # D3: degradación de versión (regla 1, monotonía; regla 2, corte).
            motivo = _motivo_degradacion(registro, cadena.hay_v3, corte)
            if registro.hash_version >= HASH_FORMULA_VERSION_HMAC:
                cadena.hay_v3 = True
            elif motivo is None:
                hay_inferior_admitido = True
            # Como antes: todo lo que sigue a la primera ruptura de su cadena.
            tras_ruptura = cadena.rupturas > 0
            if tras_ruptura:
                cadena.posteriores += 1
            referido = str(registro.payload.get("registro_corrupto_id", ""))

            if (
                sello is not False
                and motivo is None
                and registro.tipo_evento == EVENTO_REGISTRO_AISLADO
                and registro.previous_hash == GENESIS_HASH
            ):
                aisladas.add(referido)
                cadena.integra_desde = _a_utc(registro.timestamp)
                cadena.anterior = registro.hash_actual
                if sello is None:
                    _anotar_no_verificable(no_verificables, registro, indice)
                    total_no_verificables += 1
                else:
                    cadena.posteriores_consistentes += tras_ruptura
                continue
            if (
                sello is not False
                and motivo is None
                and registro.tipo_evento == EVENTO_CORRUPCION_DETECTADA
                and cadena.anclas.get(referido) == registro.previous_hash
            ):
                notificadas.add(referido)
                cadena.anterior = registro.hash_actual
                if sello is None:
                    _anotar_no_verificable(no_verificables, registro, indice)
                    total_no_verificables += 1
                else:
                    cadena.posteriores_consistentes += tras_ruptura
                continue

            enlace_ok = registro.previous_hash == cadena.anterior
            if enlace_ok and sello is True and motivo is None:
                cadena.posteriores_consistentes += tras_ruptura
                cadena.anterior = registro.hash_actual
                continue
            if enlace_ok and sello is None and motivo is None:
                # El enlace con lo almacenado se comprobó; el sello HMAC no se
                # puede comprobar sin la clave: no se da por íntegro ni por roto.
                _anotar_no_verificable(no_verificables, registro, indice)
                total_no_verificables += 1
                cadena.anterior = registro.hash_actual
                continue

            # Un enlace roto se detecta aunque falte la clave: no depende del sello.
            tipo = TipoDiscrepancia.ENLACE_ROTO if not enlace_ok else TipoDiscrepancia.PAYLOAD_ALTERADO
            cadena.rupturas += 1
            total_rupturas += 1
            cadena.anclas[str(registro.id)] = cadena.anterior
            if motivo is not None:
                # El sello que debería tener: el HMAC (v3) de lo almacenado.
                calculado = hash_esperado(
                    HASH_FORMULA_VERSION_HMAC,
                    registro.chain_id,
                    registro.previous_hash,
                    timestamp_canonico(registro.timestamp),
                    registro.payload,
                    clave,
                )
            if len(rupturas) < MAX_RUPTURAS_DETALLADAS:
                rupturas.append(_detalle(registro, calculado, indice, tipo, motivo))
            # El curso real continúa desde el hash almacenado: el siguiente
            # eslabón se compara con lo que quedó guardado, no con lo ideal.
            cadena.anterior = registro.hash_actual

        proteccion = _proteccion(hay_inferior_admitido, corte)
        comunes = {
            "total_registros": total,
            "hash_final": ultimo_hash,
            "alcance": _alcance(versiones, proteccion, corte),
            "proteccion_degradacion": proteccion,
            "trazabilidad_v3_desde": corte,
            "total_no_verificables": total_no_verificables,
            "no_verificables": tuple(no_verificables),
            "versiones_hash": tuple(sorted(versiones)),
            "chain_id": chain_id,
        }

        if total_rupturas == 0:
            if total_no_verificables == 0:
                return ResultadoVerificacion(integra=True, primer_registro_inconsistente=None, **comunes)
            primero = no_verificables[0]
            return ResultadoVerificacion(
                integra=False,
                primer_registro_inconsistente=primero.indice,
                detalle_inconsistencia=primero,
                estado=EstadoCadena.NO_CONCLUIDA,
                **comunes,
            )

        rupturas = [replace(r, aislada=str(r.id) in aisladas) for r in rupturas]
        pendientes = [r for r in rupturas if not r.aislada]
        todas_aisladas = not pendientes and total_rupturas == len(rupturas)
        principal = pendientes[0] if pendientes else rupturas[0]
        estado_principal = cadenas[principal.chain_id]

        if pendientes and str(principal.id) not in notificadas:
            await self._notificar_corrupcion(
                principal.id,
                principal.chain_id,
                principal,
                estado_principal.anclas[str(principal.id)],
                estado_principal.posteriores,
            )

        if pendientes or not todas_aisladas:
            estado = EstadoCadena.RUPTURA_DETECTADA
        elif total_no_verificables:
            # Rupturas aisladas, pero el tramo posterior no se pudo verificar.
            estado = EstadoCadena.NO_CONCLUIDA
        else:
            estado = EstadoCadena.RUPTURA_AISLADA

        integra_desde = None
        if estado == EstadoCadena.RUPTURA_AISLADA:
            # Íntegra desde el aislamiento más reciente de las cadenas afectadas.
            integra_desde = max(
                (c.integra_desde for c in cadenas.values() if c.rupturas and c.integra_desde), default=None
            )
        return ResultadoVerificacion(
            integra=False,
            primer_registro_inconsistente=principal.indice,
            detalle_inconsistencia=principal,
            registros_posteriores_afectados=estado_principal.posteriores,
            estado=estado,
            total_rupturas=total_rupturas,
            rupturas=tuple(rupturas),
            registros_posteriores_consistentes=estado_principal.posteriores_consistentes,
            integra_desde=integra_desde,
            **comunes,
        )

    async def _notificar_corrupcion(
        self,
        registro_id: UUID,
        chain_id: str,
        detalle: DetalleInconsistencia,
        ultimo_hash_integro: str,
        posteriores: int,
    ) -> None:
        if self._corrupcion_repository is None or self._registrar_hash is None:
            return  # modo solo-lectura (p. ej. reintentos de verificación tras aislar)
        await self._corrupcion_repository.marcar_comprometida()
        await self._corrupcion_repository.guardar_snapshot_forense(
            registro_id,
            {
                "id": str(detalle.id),
                "tipo_evento": detalle.tipo_evento,
                "timestamp": detalle.timestamp.isoformat(),
                "hash_esperado": detalle.hash_esperado,
                "hash_almacenado": detalle.hash_almacenado,
                "tipo_discrepancia": detalle.tipo_discrepancia.value,
                "motivo": detalle.motivo.value if detalle.motivo else None,
                "registros_posteriores_afectados": posteriores,
            },
        )
        await self._registrar_hash.execute(
            tipo_evento=EVENTO_CORRUPCION_DETECTADA,
            payload={
                "registro_corrupto_id": str(detalle.id),
                "hash_esperado": detalle.hash_esperado,
                "hash_almacenado": detalle.hash_almacenado,
                "registros_posteriores_afectados": posteriores,
            },
            timestamp=datetime.now(tz=timezone.utc),
            previous_hash_forzado=ultimo_hash_integro,
            chain_id=chain_id,
        )


class EstadoSegmento(StrEnum):
    INTEGRA = "integra"
    CORRUPTA = "corrupta"
    NO_CONCLUIDA = "no_concluida"


class EstadoRegistro(StrEnum):
    INTEGRO = "integro"
    CORRUPTO = "corrupto"
    NO_VERIFICABLE = "no_verificable"


ORIGEN_ID_ESLABON = "eslabon"
ORIGEN_ID_LECTURA = "lectura"


@dataclass(frozen=True, slots=True)
class EstadoRegistroSegmento:
    id: UUID
    tipo_evento: str
    timestamp: datetime
    device_id: str | None
    integro: bool
    # HU-37 esc. 2: "Corrupta" con su ID y timestamp; sin clave, no verificable.
    estado: EstadoRegistro = EstadoRegistro.INTEGRO
    tipo_discrepancia: TipoDiscrepancia | None = None
    chain_seq: int | None = None
    # D3: degradación de versión de hash.
    motivo: MotivoRuptura | None = None
    # HU-37 esc. 2: fila de thermal_readings contrastada con este eslabón (o
    # la propia fila, si no tiene eslabón) y campos en que difiere de él.
    lectura_id: UUID | None = None
    campos_discrepantes: tuple[str, ...] = ()
    # A qué tabla pertenece `id`: un eslabón de traceability_records (lo que
    # se puede aislar, HU-47) o, sin eslabón, la fila de thermal_readings.
    origen_id: str = ORIGEN_ID_ESLABON
    # HU-37 esc. 2: campos que la fila muestra y este eslabón (antiguo) no
    # encadena, así que no se pudieron contrastar.
    campos_no_verificables: tuple[str, ...] = ()


EVENTO_LECTURA_TERMICA = "LECTURA_TERMICA"

# HU-37 esc. 2: campos del payload LECTURA_TERMICA que la ingesta toma de la
# lectura YA persistida (registrar_lectura_termica.py), y que por tanto deben
# coincidir con su fila de thermal_readings. Quedan fuera
# origen_clasificacion, estado_inferencia y motivo_no_inferencia: se
# encadenan desde la clasificación del modelo legado, que el preventivo activo
# puede reemplazar en la fila sin que eso sea una alteración. La hora de
# captura (`timestamp`) se contrasta aparte con la del propio eslabón.
_CAMPOS_ENCADENADOS: dict[str, Callable[[LecturaTermica], object]] = {
    "device_id": lambda lectura: lectura.device_id,
    "temperatura_ambiental": lambda lectura: lectura.temperatura_ambiental,
    "humedad_ambiental": lambda lectura: lectura.humedad_ambiental,
    "temperatura_interna": lambda lectura: lectura.temperatura_interna,
    "apertura_refrigerador": lambda lectura: lectura.apertura_refrigerador,
    "nivel_riesgo": lambda lectura: lectura.nivel_riesgo,
    "reading_id": lambda lectura: lectura.reading_id,
    "boot_id": lambda lectura: lectura.boot_id,
    "seq_no": lambda lectura: lectura.seq_no,
    "time_quality": lambda lectura: lectura.time_quality,
    "uptime_ms": lambda lectura: lectura.uptime_ms,
    "excursion_confirmada": lambda lectura: lectura.excursion_confirmada,
    "riesgo_efectivo": lambda lectura: lectura.riesgo_efectivo,
    "confianza_ia": lambda lectura: lectura.confianza_ia,
    "modelo_version": lambda lectura: lectura.modelo_version,
    "ia_experimental": lambda lectura: bool((lectura.payload or {}).get("ia_experimental")),
    "origen": lambda lectura: lectura.origen,
    "registrado_por": lambda lectura: lectura.registrado_por,
    # Desde la migración 0047: lo que la API de lecturas muestra desde la fila.
    # Los eslabones anteriores no llevan estas claves, así que no se comparan
    # (ver `_campos_discrepantes`): su verificación no cambia.
    "estado_conectividad": lambda lectura: lectura.estado_conectividad,
    "estado_temperatura_interna": lambda lectura: lectura.estado_temperatura_interna,
    "estado_temperatura_ambiental": lambda lectura: lectura.estado_temperatura_ambiental,
    "estado_humedad_ambiental": lambda lectura: lectura.estado_humedad_ambiental,
    "mc38_status": lambda lectura: lectura.mc38_status,
    "schema_version": lambda lectura: lectura.schema_version,
    "received_at": lambda lectura: lectura.received_at,
    "duracion_apertura_segundos": lambda lectura: (lectura.payload or {}).get("duracion_apertura_segundos"),
    "door_open_streak_s": lambda lectura: (lectura.payload or {}).get("door_open_streak_s"),
    "ia_sombra": lambda lectura: (lectura.payload or {}).get("ia_sombra"),
    # La clasificación que quedó en la fila (la que se muestra), no la del
    # modelo legado que llevan las claves sin sufijo.
    "origen_clasificacion_lectura": lambda lectura: lectura.origen_clasificacion,
    "estado_inferencia_lectura": lambda lectura: lectura.estado_inferencia,
    "motivo_no_inferencia_lectura": lambda lectura: lectura.motivo_no_inferencia,
    # HU-47: la evidencia de la inferencia que muestra /api/ia/inferencia/{id}.
    "probabilidades_ia": lambda lectura: lectura.probabilidades_ia,
    "vector_features_ia": lambda lectura: lectura.vector_features_ia,
    "inferido_en": lambda lectura: lectura.inferido_en,
    "puntuacion_calibrada": lambda lectura: (lectura.payload or {}).get("puntuacion_calibrada"),
}
# Encadenados como texto ISO 8601 (timestamp_canonico): se comparan como instantes.
_CAMPOS_HORA = frozenset({"received_at", "inferido_en"})


def _normalizar(valor: object) -> tuple[str, object] | None:
    """Valor comparable entre la fila (float8, Boolean, UUID, enums) y el
    payload (JSON/JSONB: float o Decimal, str). bool se separa de los números
    porque en Python True == 1.0."""
    if valor is None:
        return None
    if isinstance(valor, bool):
        return ("bool", valor)
    if isinstance(valor, Number):
        return ("num", float(valor))
    if isinstance(valor, Enum):
        return ("txt", str(valor.value))
    if isinstance(valor, datetime):
        return ("hora", _a_utc(valor))
    if isinstance(valor, dict):
        # Evidencia anidada (ia_sombra): independiente del orden de las claves.
        return ("json", json.dumps(valor, sort_keys=True, default=str))
    return ("txt", str(valor))


def _hora_encadenada(valor: object) -> object:
    """Instante encadenado como texto ISO 8601; si no se interpreta, se compara
    tal cual (y difiere de la hora de la fila)."""
    if isinstance(valor, str):
        try:
            return datetime.fromisoformat(valor)
        except ValueError:
            return valor
    return valor


def _base_de_arranque(timestamp: datetime, uptime_ms: int) -> datetime:
    """Hora real del instante 0 del arranque, la misma cuenta que
    `reanclar_no_sincronizadas`: timestamp - uptime_ms."""
    return _a_utc(timestamp) - timedelta(milliseconds=uptime_ms)


@dataclass(frozen=True, slots=True)
class _Arranques:
    """Lo que hace falta para juzgar `timestamp_estimado` en un periodo.

    - bases: bases (timestamp - uptime_ms) de las lecturas `synced` de cada arranque.
    - anclados: arranques con una lectura `synced` con uptime_ms cuyo eslabón está en
      la cadena leída ANTES que las filas. La ingesta reancla en la misma
      transacción que persiste cada lectura del arranque (main.py, HU-06), así
      que con ese ancla confirmado toda `unsynced` con uptime_ms ya visible
      tiene su hora estimada."""

    bases: dict[int, set[datetime]] = field(default_factory=dict)
    anclados: frozenset[int] = frozenset()


def _null_ilegitimo(registro: RegistroTrazabilidad, arranques: _Arranques) -> bool:
    """HU-37 esc. 2: `timestamp_estimado` puesto a NULL en una lectura reanclada.
    Se juzga con lo encadenado (time_quality, uptime_ms, boot_id) y solo en los
    eslabones que encadenan uptime_ms (f606eb5): los anteriores conservan su
    verificación."""
    payload = registro.payload or {}
    return (
        payload.get("time_quality") == "unsynced"
        and payload.get("uptime_ms") is not None
        and payload.get("boot_id") in arranques.anclados
    )


@dataclass(frozen=True, slots=True)
class _HoraReconstruida:
    eslabon: RegistroTrazabilidad
    hora: datetime
    # Bases encadenadas (timestamp - uptime_ms) de las `synced` del arranque.
    bases: frozenset[datetime]


def _horas_reconstruidas_encadenadas(cadena: list[RegistroTrazabilidad]) -> list[_HoraReconstruida]:
    """Hora reconstruida de cada `unsynced` encadenada, calculada SOLO con la
    cadena, para verificar el periodo de esa hora aunque la fila ya no aparezca
    en él (timestamp_estimado a NULL o desplazado).

    Repite `reanclar_no_sincronizadas` en el orden de la cadena: la ingesta
    reancla en la misma transacción que encadena cada lectura del arranque
    (main.py, HU-06), con la `synced` de menor seq_no presente en ese momento.
    Solo eslabones que encadenan uptime_ms (f606eb5); un arranque con alguna
    `synced` sin esa clave se omite: su ancla no se puede calcular de la cadena."""
    anclas: dict[int, tuple[int, datetime]] = {}
    bases: dict[int, set[datetime]] = defaultdict(set)
    pendientes: dict[int, list[RegistroTrazabilidad]] = defaultdict(list)
    inciertos: set[int] = set()
    esperadas: dict[int, list[tuple[RegistroTrazabilidad, datetime]]] = defaultdict(list)
    for registro in cadena:
        if registro.tipo_evento != EVENTO_LECTURA_TERMICA:
            continue
        payload = registro.payload or {}
        boot_id, seq_no = payload.get("boot_id"), payload.get("seq_no")
        if boot_id is None or seq_no is None or payload.get("origen", ORIGEN_DISPOSITIVO) != ORIGEN_DISPOSITIVO:
            continue
        uptime_ms = payload.get("uptime_ms")
        if payload.get("time_quality") == "synced":
            if "uptime_ms" not in payload:
                inciertos.add(boot_id)
            elif uptime_ms is not None:
                base = _base_de_arranque(registro.timestamp, int(uptime_ms))
                bases[boot_id].add(base)
                if boot_id not in anclas or seq_no < anclas[boot_id][0]:
                    anclas[boot_id] = (seq_no, base)
        elif payload.get("time_quality") == "unsynced" and uptime_ms is not None:
            pendientes[boot_id].append(registro)
        if boot_id in anclas:
            base = anclas[boot_id][1]
            for pendiente in pendientes.pop(boot_id, []):
                hora = base + timedelta(milliseconds=int((pendiente.payload or {})["uptime_ms"]))
                esperadas[boot_id].append((pendiente, hora))
    return [
        _HoraReconstruida(eslabon=eslabon, hora=hora, bases=frozenset(bases[boot_id]))
        for boot_id, lista in esperadas.items()
        if boot_id not in inciertos
        for eslabon, hora in lista
    ]


def _reanclaje_ilegitimo(lectura: LecturaTermica, bases: dict[int, set[datetime]]) -> bool:
    """HU-37 esc. 2: `timestamp_estimado` no se encadena, el trigger de la 0018
    lo deja modificar a cualquier rol, y es la hora que muestran dashboard,
    historial y reportes. Solo es legítimo si reproduce el reanclaje: lectura
    `unsynced` con uptime_ms cuya base coincide con la de alguna lectura
    `synced` del mismo arranque (el ancla puede cambiar si el drenaje trae una
    sincronizada anterior; las filas no se borran, así que la usada sigue)."""
    if lectura.timestamp_estimado is None:
        return False
    if lectura.time_quality != "unsynced" or lectura.uptime_ms is None or lectura.boot_id is None:
        return True
    base = _base_de_arranque(lectura.timestamp_estimado, lectura.uptime_ms)
    return base not in bases.get(lectura.boot_id, set())


def _campos_discrepantes(
    registro: RegistroTrazabilidad, lectura: LecturaTermica, arranques: _Arranques
) -> tuple[str, ...]:
    """Campos encadenados en que la fila difiere del eslabón. Solo se comparan
    los que el payload contiene: los eslabones antiguos no llevan todos."""
    payload = registro.payload or {}
    distintos = [
        campo
        for campo, de_la_fila in _CAMPOS_ENCADENADOS.items()
        if campo in payload
        and _normalizar(_hora_encadenada(payload[campo]) if campo in _CAMPOS_HORA else payload[campo])
        != _normalizar(de_la_fila(lectura))
    ]
    if _a_utc(lectura.timestamp) != _a_utc(registro.timestamp):
        distintos.append("timestamp")
    if lectura.timestamp_estimado is None:
        if _null_ilegitimo(registro, arranques):
            distintos.append("timestamp_estimado")
    elif _reanclaje_ilegitimo(lectura, arranques.bases):
        distintos.append("timestamp_estimado")
    return tuple(sorted(distintos))


def _campos_no_encadenados(registro: RegistroTrazabilidad, lectura: LecturaTermica) -> tuple[str, ...]:
    """HU-37 esc. 2 (decisión provisional R5): campos de la fila que el eslabón
    no encadena (eslabones anteriores a la migración 0047 o a encadenar
    uptime_ms). La ingesta actual escribe todas las claves de
    `_CAMPOS_ENCADENADOS`, así que en un eslabón nuevo la tupla es vacía. Sin
    uptime_ms encadenado tampoco se puede juzgar la hora reanclada de una
    `unsynced` (`timestamp_estimado`)."""
    payload = registro.payload or {}
    faltan = [campo for campo in _CAMPOS_ENCADENADOS if campo not in payload]
    if "uptime_ms" not in payload and lectura.time_quality == "unsynced":
        faltan.append("timestamp_estimado")
    return tuple(sorted(faltan))


def _clave(
    boot_id: object, seq_no: object, origen: object, reading_id: object, timestamp: datetime
) -> tuple:
    """Identidad de la lectura, la misma que usa la ingesta para no
    duplicarla: boot_id + seq_no (firmware nuevo); reading_id generado por el
    servidor (lectura manual); hora de captura (firmware anterior)."""
    if boot_id is not None and seq_no is not None:
        return ("boot_seq", boot_id, seq_no)
    if origen == ORIGEN_MANUAL:
        return ("manual", reading_id)
    return ("hora", _a_utc(timestamp))


def _clave_eslabon(registro: RegistroTrazabilidad) -> tuple:
    payload = registro.payload or {}
    return _clave(
        payload.get("boot_id"),
        payload.get("seq_no"),
        payload.get("origen", ORIGEN_DISPOSITIVO),
        payload.get("reading_id"),
        registro.timestamp,
    )


def _clave_lectura(lectura: LecturaTermica) -> tuple:
    return _clave(lectura.boot_id, lectura.seq_no, lectura.origen, lectura.reading_id, lectura.timestamp)


@dataclass(frozen=True, slots=True)
class ResultadoVerificacionSegmento:
    device_id: str
    desde: datetime
    hasta: datetime
    integra: bool
    total_bloques_verificados: int
    registros_del_dispositivo: list[EstadoRegistroSegmento]
    # Primer eslabón (traceability_records) inconsistente, en orden de cadena.
    primer_registro_inconsistente: UUID | None = None
    estado: EstadoSegmento = EstadoSegmento.INTEGRA
    total_corruptos: int = 0
    total_no_verificables: int = 0
    versiones_hash: tuple[int, ...] = ()
    # Hash del eslabón inmediatamente anterior al periodo (o génesis).
    hash_ancla: str = GENESIS_HASH
    alcance: str = ALCANCE_VERIFICACION
    # HU-37 esc. 2: primera fila de thermal_readings sin eslabón (no es un
    # registro de trazabilidad: no se mezcla con primer_registro_inconsistente).
    primer_lectura_sin_eslabon: UUID | None = None
    # D3: protección frente a la degradación de versión y corte externo vigente.
    proteccion_degradacion: ProteccionDegradacion = ProteccionDegradacion.NO_APLICA
    trazabilidad_v3_desde: datetime | None = None


class VerificarIntegridadPorDispositivoYPeriodoUseCase:
    """HU-37: a diferencia de VerificarIntegridadRegistroUseCase (cadena
    completa), esta verificación se acota a un dispositivo y periodo.

    Con chain_id=device_id (HU-25), la cadena de ese dispositivo ya no
    entrelaza eventos de otras unidades monitoreadas ni de sistema: el
    segmento se resuelve dentro de listar_todos_ordenados(chain_id), sin la
    limitación previa de "puede incluir bloques intermedios de otro
    dispositivo". Ancla en el registro de esa MISMA cadena inmediatamente
    anterior al periodo (o génesis si el periodo empieza en el primer
    registro de la cadena) y verifica secuencialmente todos los bloques del
    periodo, en orden de chain_seq.

    D3: aplica las mismas reglas de degradación de versión que la
    verificación completa (monotonía sobre la cadena entera y corte externo).

    Igual que la verificación completa, reconoce los bloques que el propio
    sistema ancla fuera de la secuencia (aviso de corrupción anclado al último
    eslabón íntegro y génesis de aislamiento), para no marcarlos como corruptos.

    HU-37 esc. 2: con el repositorio de lecturas, además contrasta cada fila
    de thermal_readings del periodo (lo que muestran dashboard, historial y
    reportes) con su eslabón LECTURA_TERMICA, por la misma identidad que usa
    la ingesta. Recalcular solo el hash del eslabón no ve una fila alterada
    con el trigger de solo anexado desactivado. Cualquier diferencia, una
    lectura encadenada que falta o una fila sin eslabón se señala "corrupta"
    con su ID y timestamp, y el resto del segmento se sigue evaluando. La
    cadena no está en orden temporal (drenaje del buffer, HU-07; lecturas
    manuales retroactivas): entre dos eslabones del periodo puede haber
    eslabones con hora fuera de él, que no se contrastan con las filas del
    periodo salvo que una de ellas tenga su identidad.
    """

    def __init__(
        self,
        trazabilidad_repository: ITrazabilidadRepository,
        lectura_repository: ILecturaRepository | None = None,
    ) -> None:
        self._trazabilidad_repository = trazabilidad_repository
        self._lectura_repository = lectura_repository

    async def execute(
        self, device_id: str, desde: datetime, hasta: datetime
    ) -> ResultadoVerificacionSegmento:
        cadena = await self._trazabilidad_repository.listar_todos_ordenados(chain_id=device_id)
        desde, hasta = _a_utc(desde), _a_utc(hasta)
        lecturas = (
            await self._lectura_repository.listar_por_device_y_periodo(device_id, desde, hasta)
            if self._lectura_repository is not None
            else []
        )

        def en_periodo(registro: RegistroTrazabilidad) -> bool:
            return desde <= _a_utc(registro.timestamp) <= hasta

        # HU-37 esc. 2: lecturas que la cadena ubica en el periodo por su hora
        # reconstruida, con el eslabón fuera de él (hora de recepción) y sin
        # fila entre las del periodo: su `timestamp_estimado` se borró o se movió.
        claves_filas = {_clave_lectura(lectura) for lectura in lecturas}
        desaparecidas = (
            [
                reconstruida
                for reconstruida in _horas_reconstruidas_encadenadas(cadena)
                if desde <= _a_utc(reconstruida.hora) <= hasta
                and not en_periodo(reconstruida.eslabon)
                and _clave_eslabon(reconstruida.eslabon) not in claves_filas
            ]
            if self._lectura_repository is not None
            else []
        )

        corte = corte_v3_trazabilidad()
        indices_en_rango = [i for i, r in enumerate(cadena) if en_periodo(r)]
        if not indices_en_rango and not lecturas and not desaparecidas:
            return ResultadoVerificacionSegmento(
                device_id=device_id,
                desde=desde,
                hasta=hasta,
                integra=True,
                total_bloques_verificados=0,
                registros_del_dispositivo=[],
                trazabilidad_v3_desde=corte,
            )
        if indices_en_rango:
            inicio, fin = indices_en_rango[0], indices_en_rango[-1]
        else:
            # Lecturas sin ningún eslabón en el periodo: no hay bloques que
            # recorrer; el ancla es el eslabón previo a la posición del periodo.
            inicio = next((i for i, r in enumerate(cadena) if _a_utc(r.timestamp) > hasta), len(cadena))
            fin = inicio - 1
        # HU-37 esc. 2: filas del periodo por identidad; cada eslabón consume la suya.
        filas_por_clave: dict[tuple, list[LecturaTermica]] = defaultdict(list)
        for lectura in lecturas:
            filas_por_clave[_clave_lectura(lectura)].append(lectura)
        arranques = await self._bases_de_arranque(device_id, lecturas, cadena)

        # Ancla: el hash del registro INMEDIATAMENTE ANTERIOR al segmento
        # dentro de esta misma cadena (o génesis si el segmento empieza en el
        # primer registro de la cadena del dispositivo).
        ancla = cadena[inicio - 1].hash_actual if inicio > 0 else GENESIS_HASH
        previous_hash = ancla
        # Aviso de corrupción: se ancla al eslabón previo al registro corrupto.
        posicion = {str(r.id): i for i, r in enumerate(cadena)}

        clave = clave_hmac_trazabilidad()
        # D3: la monotonía se evalúa sobre la cadena completa: el primer v3
        # puede quedar antes del periodo.
        primer_v3 = next(
            (i for i, r in enumerate(cadena) if r.hash_version >= HASH_FORMULA_VERSION_HMAC), len(cadena)
        )
        hay_inferior_admitido = False
        registros_dispositivo: list[EstadoRegistroSegmento] = []
        corruptos = no_verificables = 0
        versiones: set[int] = set()
        for indice in range(inicio, fin + 1):
            registro = cadena[indice]
            versiones.add(registro.hash_version)
            calculado = hash_esperado(
                registro.hash_version,
                registro.chain_id,
                registro.previous_hash,
                timestamp_canonico(registro.timestamp),
                registro.payload,
                clave,
            )
            sello = None if calculado is None else calculado == registro.hash_actual
            motivo = _motivo_degradacion(registro, indice > primer_v3, corte)
            if registro.hash_version < HASH_FORMULA_VERSION_HMAC and motivo is None:
                hay_inferior_admitido = True
            enlace_ok = registro.previous_hash == previous_hash or self._anclaje_del_sistema(
                registro, cadena, posicion
            )
            if not enlace_ok:
                estado, tipo = EstadoRegistro.CORRUPTO, TipoDiscrepancia.ENLACE_ROTO
            elif sello is False or motivo is not None:
                # D3: un v1/v2 degradado se informa como sello alterado (más
                # el motivo), aunque su SHA-256 sin clave cuadre.
                estado, tipo = EstadoRegistro.CORRUPTO, TipoDiscrepancia.PAYLOAD_ALTERADO
            elif sello is None:
                estado, tipo = EstadoRegistro.NO_VERIFICABLE, TipoDiscrepancia.NO_VERIFICABLE
            else:
                estado, tipo = EstadoRegistro.INTEGRO, None
            lectura_id: UUID | None = None
            campos: tuple[str, ...] = ()
            no_encadenados: tuple[str, ...] = ()
            # Solo los eslabones con hora en el periodo tienen su fila entre
            # las cargadas: el drenaje del buffer (HU-07) y las lecturas
            # manuales retroactivas encadenan, entre dos eslabones del
            # periodo, lecturas con hora fuera de él (se contrastan aparte).
            if (
                registro.tipo_evento == EVENTO_LECTURA_TERMICA
                and self._lectura_repository is not None
                and en_periodo(registro)
            ):
                candidatas = filas_por_clave.get(_clave_eslabon(registro))
                lectura = candidatas.pop(0) if candidatas else None
                if lectura is None:
                    discrepancia = TipoDiscrepancia.LECTURA_AUSENTE
                else:
                    lectura_id = lectura.id
                    campos = _campos_discrepantes(registro, lectura, arranques)
                    no_encadenados = _campos_no_encadenados(registro, lectura)
                    discrepancia = TipoDiscrepancia.LECTURA_DIFIERE_DE_CADENA if campos else None
                # Un enlace roto o un sello alterado ya explican el registro;
                # si no, la diferencia con la fila basta para darlo por
                # corrupto, aunque el sello v3 no se pueda comprobar sin clave.
                if discrepancia is not None and estado != EstadoRegistro.CORRUPTO:
                    estado, tipo = EstadoRegistro.CORRUPTO, discrepancia
                elif no_encadenados and estado == EstadoRegistro.INTEGRO:
                    # Decisión provisional R5: lo encadenado cuadra, pero la
                    # fila muestra campos que este eslabón no cubre.
                    estado, tipo = EstadoRegistro.NO_VERIFICABLE, TipoDiscrepancia.CAMPOS_NO_ENCADENADOS
            if estado == EstadoRegistro.CORRUPTO:
                corruptos += 1
            elif estado == EstadoRegistro.NO_VERIFICABLE:
                no_verificables += 1
            registros_dispositivo.append(
                EstadoRegistroSegmento(
                    id=registro.id,
                    tipo_evento=registro.tipo_evento,
                    timestamp=registro.timestamp,
                    device_id=registro.device_id,
                    integro=estado == EstadoRegistro.INTEGRO,
                    estado=estado,
                    tipo_discrepancia=tipo,
                    chain_seq=registro.chain_seq,
                    motivo=motivo,
                    lectura_id=lectura_id,
                    campos_discrepantes=campos,
                    campos_no_verificables=no_encadenados,
                )
            )
            # La cadena sigue su curso real independientemente de si el bloque
            # resultó corrupto: cada eslabón se ancla al anterior tal como fue
            # almacenado, no al que "debería" haber sido.
            previous_hash = registro.hash_actual

        # HU-37 esc. 2: filas del periodo que ningún eslabón del periodo reclamó.
        restantes = sorted(
            (lectura for filas in filas_por_clave.values() for lectura in filas),
            key=lambda lectura: _a_utc(lectura.timestamp),
        )
        fuera_del_periodo = {
            _clave_eslabon(r): r for r in cadena if r.tipo_evento == EVENTO_LECTURA_TERMICA and not en_periodo(r)
        }
        sin_eslabon = [lectura for lectura in restantes if _clave_lectura(lectura) not in fuera_del_periodo]
        posteriores_al_corte = await self._claves_posteriores_al_corte(device_id, cadena) if sin_eslabon else set()
        en_resultado = {r.id: i for i, r in enumerate(registros_dispositivo)}
        primera_sin_eslabon: UUID | None = None
        for lectura in restantes:
            clave_fila = _clave_lectura(lectura)
            eslabon = fuera_del_periodo.get(clave_fila)
            if eslabon is not None:
                # Su eslabón tiene la hora fuera del periodo: o la fila se
                # movió hacia dentro (difiere), o entró por su hora reanclada.
                campos = _campos_discrepantes(eslabon, lectura, arranques)
                if not campos:
                    no_encadenados = _campos_no_encadenados(eslabon, lectura)
                    if no_encadenados and eslabon.id not in en_resultado:
                        # Entró por su hora reanclada con un eslabón antiguo:
                        # lo no encadenado tampoco se puede contrastar.
                        en_resultado[eslabon.id] = len(registros_dispositivo)
                        no_verificables += 1
                        registros_dispositivo.append(
                            EstadoRegistroSegmento(
                                id=eslabon.id,
                                tipo_evento=eslabon.tipo_evento,
                                timestamp=eslabon.timestamp,
                                device_id=eslabon.device_id,
                                integro=False,
                                estado=EstadoRegistro.NO_VERIFICABLE,
                                tipo_discrepancia=TipoDiscrepancia.CAMPOS_NO_ENCADENADOS,
                                chain_seq=eslabon.chain_seq,
                                lectura_id=lectura.id,
                                campos_no_verificables=no_encadenados,
                            )
                        )
                    continue
                corruptos, no_verificables = self._marcar_eslabon_discrepante(
                    registros_dispositivo, en_resultado, eslabon, lectura, campos, corruptos, no_verificables
                )
            elif clave_fila in posteriores_al_corte:
                # Fila y eslabón se confirmaron juntos DESPUÉS de leer la
                # cadena: fuera del corte de esta verificación.
                continue
            else:
                corruptos += 1
                primera_sin_eslabon = primera_sin_eslabon or lectura.id
                registros_dispositivo.append(
                    EstadoRegistroSegmento(
                        id=lectura.id,
                        tipo_evento=EVENTO_LECTURA_TERMICA,
                        timestamp=lectura.timestamp,
                        device_id=lectura.device_id,
                        integro=False,
                        estado=EstadoRegistro.CORRUPTO,
                        tipo_discrepancia=TipoDiscrepancia.LECTURA_SIN_ESLABON,
                        lectura_id=lectura.id,
                        origen_id=ORIGEN_ID_LECTURA,
                    )
                )
        for reconstruida in desaparecidas:
            corruptos, no_verificables = await self._contrastar_hora_reconstruida(
                device_id, reconstruida, registros_dispositivo, en_resultado, corruptos, no_verificables
            )

        primer_inconsistente = min(
            (
                r.id
                for r in registros_dispositivo
                if r.estado == EstadoRegistro.CORRUPTO and r.origen_id == ORIGEN_ID_ESLABON
            ),
            key=lambda id_eslabon: posicion[str(id_eslabon)],
            default=None,
        )
        if corruptos:
            estado_segmento = EstadoSegmento.CORRUPTA
        elif no_verificables:
            estado_segmento = EstadoSegmento.NO_CONCLUIDA
        else:
            estado_segmento = EstadoSegmento.INTEGRA
        proteccion = _proteccion(hay_inferior_admitido, corte)
        return ResultadoVerificacionSegmento(
            device_id=device_id,
            desde=desde,
            hasta=hasta,
            integra=estado_segmento == EstadoSegmento.INTEGRA,
            total_bloques_verificados=fin - inicio + 1,
            registros_del_dispositivo=registros_dispositivo,
            primer_registro_inconsistente=primer_inconsistente,
            estado=estado_segmento,
            total_corruptos=corruptos,
            total_no_verificables=no_verificables,
            versiones_hash=tuple(sorted(versiones)),
            hash_ancla=ancla,
            alcance=_alcance(versiones, proteccion, corte),
            primer_lectura_sin_eslabon=primera_sin_eslabon,
            proteccion_degradacion=proteccion,
            trazabilidad_v3_desde=corte,
        )

    async def _bases_de_arranque(
        self, device_id: str, lecturas: list[LecturaTermica], cadena: list[RegistroTrazabilidad]
    ) -> _Arranques:
        """Bases (timestamp - uptime_ms) de las lecturas `synced` de cada
        arranque con alguna fila reanclada en el periodo, o `unsynced` con
        uptime_ms sin reanclar (para juzgar un NULL). El ancla puede tener su
        hora fuera del periodo, por eso se consulta aparte.

        La fila del ancla fuera del periodo no se contrasta con su eslabón:
        alterar su uptime_ms fabricaba una base a medida. La base sale por eso
        del eslabón (hora y uptime_ms encadenados). Solo los eslabones
        anteriores a encadenar uptime_ms, y los confirmados después de leer
        la cadena, dejan la base a la fila. Estos últimos no cuentan como
        `anclados`: su reanclaje pudo confirmarse después de leer las filas."""
        arranques = {
            lectura.boot_id
            for lectura in lecturas
            if lectura.boot_id is not None
            and (
                lectura.timestamp_estimado is not None
                or (lectura.time_quality == "unsynced" and lectura.uptime_ms is not None)
            )
        }
        if not arranques or self._lectura_repository is None:
            return _Arranques()
        eslabones = {_clave_eslabon(r): r for r in cadena if r.tipo_evento == EVENTO_LECTURA_TERMICA}
        bases: dict[int, set[datetime]] = defaultdict(set)
        anclados: set[int] = set()
        sin_eslabon: list[LecturaTermica] = []
        for sincronizada in await self._lectura_repository.listar_sincronizadas_con_uptime(device_id, arranques):
            if sincronizada.boot_id is None or sincronizada.uptime_ms is None:
                continue
            eslabon = eslabones.get(_clave_lectura(sincronizada))
            payload = (eslabon.payload or {}) if eslabon is not None else {}
            if eslabon is None:
                sin_eslabon.append(sincronizada)
                continue
            if payload.get("time_quality") == "synced" and payload.get("uptime_ms", sincronizada.uptime_ms) is not None:
                anclados.add(sincronizada.boot_id)
            if "uptime_ms" not in payload:
                bases[sincronizada.boot_id].add(_base_de_arranque(sincronizada.timestamp, sincronizada.uptime_ms))
            elif payload["uptime_ms"] is not None and payload.get("time_quality") == "synced":
                bases[sincronizada.boot_id].add(_base_de_arranque(eslabon.timestamp, int(payload["uptime_ms"])))
        if sin_eslabon:
            posteriores = await self._claves_posteriores_al_corte(device_id, cadena)
            for sincronizada in sin_eslabon:
                if _clave_lectura(sincronizada) in posteriores:
                    bases[sincronizada.boot_id].add(
                        _base_de_arranque(sincronizada.timestamp, sincronizada.uptime_ms)
                    )
        return _Arranques(bases=dict(bases), anclados=frozenset(anclados))

    async def _contrastar_hora_reconstruida(
        self,
        device_id: str,
        reconstruida: _HoraReconstruida,
        registros: list[EstadoRegistroSegmento],
        en_resultado: dict[UUID, int],
        corruptos: int,
        no_verificables: int,
    ) -> tuple[int, int]:
        """La fila de una lectura que la cadena ubica en el periodo por su hora
        reconstruida y que no apareció en él: se busca por su identidad y se
        contrasta con su eslabón (NULL o una base distinta de las encadenadas
        del arranque es `timestamp_estimado` alterado)."""
        assert self._lectura_repository is not None
        eslabon = reconstruida.eslabon
        payload = eslabon.payload or {}
        boot_id = payload["boot_id"]
        fila = await self._lectura_repository.obtener_por_device_boot_seq(device_id, boot_id, payload["seq_no"])
        if fila is None:
            return self._marcar_eslabon_discrepante(
                registros, en_resultado, eslabon, None, (), corruptos, no_verificables,
                tipo=TipoDiscrepancia.LECTURA_AUSENTE,
            )
        arranque = _Arranques(bases={boot_id: set(reconstruida.bases)}, anclados=frozenset({boot_id}))
        campos = _campos_discrepantes(eslabon, fila, arranque)
        if not campos:
            # Reanclada con otra base encadenada del arranque: está en su sitio.
            return corruptos, no_verificables
        return self._marcar_eslabon_discrepante(
            registros, en_resultado, eslabon, fila, campos, corruptos, no_verificables
        )

    async def _claves_posteriores_al_corte(
        self, device_id: str, cadena: list[RegistroTrazabilidad]
    ) -> set[tuple]:
        """Identidades de las lecturas encadenadas después de leer `cadena`.

        La cadena y las filas se leen en dos consultas (READ COMMITTED): una
        ingesta confirmada entre ambas deja su fila visible sin su eslabón en
        la cadena ya leída. Como fila y eslabón se confirman en la misma
        transacción, releer la cadena después de las filas encuentra el
        eslabón de toda fila confirmada a tiempo; una fila sin eslabón ni en
        esa relectura es una alteración."""
        leidos = {r.id for r in cadena}
        return {
            _clave_eslabon(r)
            for r in await self._trazabilidad_repository.listar_todos_ordenados(chain_id=device_id)
            if r.tipo_evento == EVENTO_LECTURA_TERMICA and r.id not in leidos
        }

    @staticmethod
    def _marcar_eslabon_discrepante(
        registros: list[EstadoRegistroSegmento],
        en_resultado: dict[UUID, int],
        eslabon: RegistroTrazabilidad,
        lectura: LecturaTermica | None,
        campos: tuple[str, ...],
        corruptos: int,
        no_verificables: int,
        tipo: TipoDiscrepancia = TipoDiscrepancia.LECTURA_DIFIERE_DE_CADENA,
    ) -> tuple[int, int]:
        """Eslabón con hora fuera del periodo cuya fila aparece en él con otros
        valores: se señala sobre el propio eslabón (una sola entrada por ID),
        o se agrega si quedó fuera del rango de bloques recorrido."""
        marcado = EstadoRegistroSegmento(
            id=eslabon.id,
            tipo_evento=eslabon.tipo_evento,
            timestamp=eslabon.timestamp,
            device_id=eslabon.device_id,
            integro=False,
            estado=EstadoRegistro.CORRUPTO,
            tipo_discrepancia=tipo,
            chain_seq=eslabon.chain_seq,
            lectura_id=lectura.id if lectura is not None else None,
            campos_discrepantes=campos,
        )
        indice = en_resultado.get(eslabon.id)
        if indice is None:
            en_resultado[eslabon.id] = len(registros)
            registros.append(marcado)
            return corruptos + 1, no_verificables
        previo = registros[indice]
        if previo.estado == EstadoRegistro.CORRUPTO:
            # Un enlace roto o un sello alterado ya lo explican.
            registros[indice] = replace(previo, lectura_id=marcado.lectura_id, campos_discrepantes=campos)
            return corruptos, no_verificables
        registros[indice] = marcado
        return corruptos + 1, no_verificables - (previo.estado == EstadoRegistro.NO_VERIFICABLE)

    @staticmethod
    def _anclaje_del_sistema(
        registro: RegistroTrazabilidad, cadena: list[RegistroTrazabilidad], posicion: dict[str, int]
    ) -> bool:
        """HU-47: bloques que el sistema ancla fuera de la secuencia normal.

        - Génesis de aislamiento: previous_hash = génesis.
        - Aviso de corrupción: anclado al eslabón inmediatamente anterior al
          registro corrupto que cita (el último íntegro conocido).
        El sello de estos bloques se sigue comprobando aparte."""
        if registro.tipo_evento == EVENTO_REGISTRO_AISLADO:
            return registro.previous_hash == GENESIS_HASH
        if registro.tipo_evento == EVENTO_CORRUPCION_DETECTADA:
            i = posicion.get(str(registro.payload.get("registro_corrupto_id", "")))
            if i is None:
                return False
            anterior = cadena[i - 1].hash_actual if i > 0 else GENESIS_HASH
            return registro.previous_hash == anterior
        return False
