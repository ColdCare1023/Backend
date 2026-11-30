"""HU-16 / HU-46: qué artefacto aprueba el registro de versiones de la base.

El registro (`ai_model_versions`) tiene UNA versión activa. Esa versión
aprueba el artefacto que realmente clasifica:

- con `IA_PREVENTIVO_MODO=activo`, el modelo preventivo de
  `models/preventivo/<IA_PREVENTIVO_VERSION>/` (solo carga si la versión y el
  SHA-256 configurados son los de la versión activa);
- en otro caso, el Random Forest legado (`random_forest_termico.pkl`).

Con el preventivo activo, el legado queda como respaldo experimental (no
abre alertas preventivas con `IA_LEGADO_MODO=experimental`) y se verifica con
su metadata externa, como hoy en producción: el hash de la versión activa no
es el suyo y aplicárselo lo rechazaría sin motivo.
"""

import asyncio
import logging
from collections.abc import Callable

from src.domain.entities.version_modelo_ia import VersionModeloIA
from src.domain.value_objects.motivo_bloqueo import MotivoBloqueo
from src.infrastructure.ai.prediccion_preventiva.servicio import (
    ACTIVACION_ARTEFACTO_DISTINTO,
    MODO_ACTIVO,
    MOTIVO_ARTEFACTO_DISTINTO,
    ServicioPrediccionPreventiva,
    es_rechazo_critico,
    obtener_servicio_preventivo,
)
from src.infrastructure.ai.random_forest_service import CODIGOS_RECHAZO as CODIGOS_RECHAZO_LEGADO
from src.infrastructure.ai.random_forest_service import get_random_forest_service

logger = logging.getLogger("infrastructure.ai.gobierno")

MODELO_PREVENTIVO = "preventivo"
MODELO_LEGADO = "legado"


def modelo_gobernado(settings) -> str:
    """Qué modelo aprueba la versión activa del registro."""
    return MODELO_PREVENTIVO if settings.ia_preventivo_modo == MODO_ACTIVO else MODELO_LEGADO


def modo_legado_efectivo(settings) -> str:
    """HU-46 («solo modelos aprobados clasifiquen en producción») y HU-16.

    `IA_LEGADO_MODO=activo` deja que el Random Forest legado decida el riesgo
    efectivo y abra alertas preventivas SOLO si es el modelo que gobierna el
    registro y la versión activa registrada fijó su hash aprobado. En otro caso
    (el preventivo es el gobernado, o no hay versión activa registrada) se
    degrada a `experimental`: su clase queda como evidencia marcada y no
    decide. Los modos `experimental` y `desactivado` no cambian."""
    modo = settings.ia_legado_modo
    if modo != "activo":
        return modo
    if modelo_gobernado(settings) == MODELO_PREVENTIVO:
        return "experimental"
    if get_random_forest_service().hash_aprobado is None:
        return "experimental"
    return modo


def rechazo_es_critico(settings, modelo: str, codigo: str | None) -> bool:
    """HU-46 esc. 3: ¿el rechazo de este modelo al arrancar es un error crítico?
    Mismo criterio que el log de cada servicio, para que el mismo rechazo no
    salga con dos niveles:

    - preventivo (`es_rechazo_critico`): el RECHAZO del artefacto (alterado,
      otro hash u otra versión, no aprobado, incompatible) en modo activo. Sin
      versión activa (p. ej. tras /desactivar), sin variables o en sombra es
      un aviso;
    - legado: todo rechazo del artefacto (CODIGOS_RECHAZO), en cualquier modo
      en que se cargue. En `experimental` su clase sigue quedando como
      evidencia de cada lectura: un artefacto alterado o que no es el aprobado
      es un error crítico (HU-16 / HU-46 esc. 3), como ya lo registra
      random_forest_service al cargarlo."""
    if modelo == MODELO_PREVENTIVO:
        return es_rechazo_critico(settings.ia_preventivo_modo, codigo)
    return codigo in CODIGOS_RECHAZO_LEGADO


def servicio_preventivo(settings) -> ServicioPrediccionPreventiva:
    return obtener_servicio_preventivo(
        settings.ia_preventivo_modo, settings.ia_preventivo_version, settings.ia_preventivo_sha256
    )


def verificador_de_activacion(settings) -> Callable[[VersionModeloIA], list[str]]:
    """HU-16 esc. 4: motivos por los que el artefacto que se cargará NO es el
    de la versión que se quiere activar (lista vacía = es el mismo)."""
    if modelo_gobernado(settings) == MODELO_PREVENTIVO:
        preventivo = servicio_preventivo(settings)
        # IA-B05 v6: H, la versión de scikit-learn y el esquema de features
        # que digitó el admin se contrastan con el manifiesto que de verdad se
        # cargará (la evidencia de HU-47 los toma del registro).
        return lambda version: preventivo.motivos_activacion(
            version.version, version.model_hash,
            horizonte_min=version.horizonte_min, scikit_learn_version=version.scikit_learn_version,
            feature_schema_version=version.feature_schema_version,
        )
    legado = get_random_forest_service()
    return lambda version: (
        [] if legado.hash_artefacto() == version.model_hash
        else [MotivoBloqueo(ACTIVACION_ARTEFACTO_DISTINTO, MOTIVO_ARTEFACTO_DISTINTO)]
    )


def aplicar_version_activa(
    settings, activa: VersionModeloIA | None, registrada_legado: VersionModeloIA | None = None
) -> None:
    """Al arrancar, tras cada activación y tras desactivar: desde aquí solo se
    carga el artefacto de la versión activa (HU-46 esc. 3).

    Sin versión activa (`activa=None`, p. ej. después de
    POST /desactivar) el preventivo en modo activo no carga
    (`sin_version_activa_registrada`) y el legado deja de exigir el hash de la
    versión activa.

    `registrada_legado`: la fila de `ai_model_versions` de la versión que
    declara el artefacto legado (None si no está registrada). Cuando el legado
    no es el modelo que gobierna la versión activa, y con
    IA_LEGADO_EXIGIR_VERSION_REGISTRADA (por defecto), su SHA-256 se compara
    con ESE hash registrado antes de deserializarlo; sin fila, no se
    deserializa. Con la exigencia desactivada se verifica con su metadata
    externa, como antes (P-12). Decisión provisional: ver README."""
    servicio_preventivo(settings).fijar_version_activa(
        (activa.version, activa.model_hash) if activa is not None else None
    )
    legado = get_random_forest_service()
    if modelo_gobernado(settings) == MODELO_LEGADO and activa is not None:
        legado.fijar_hash_aprobado(activa.model_hash)
        return
    if legado.hash_aprobado is not None:
        legado.fijar_hash_aprobado(None)
    if getattr(settings, "ia_legado_exigir_version_registrada", False):
        hash_registrado = registrada_legado.model_hash if registrada_legado is not None else None
        legado.exigir_version_registrada(hash_registrado)
        if hash_registrado is None and settings.ia_legado_modo != "desactivado" and legado.hash_artefacto():
            logger.warning(
                "Modelo legado sin versión registrada (%s): no se deserializa hasta registrar su versión "
                "en ai_model_versions. La regla 2-8 °C sigue operando.",
                legado.version_declarada() or "sin versión declarada",
            )
    else:
        legado.no_exigir_version_registrada()


async def aplicar_desde_registro(settings, repositorio, activa: VersionModeloIA | None = None) -> None:
    """Lee del registro la versión activa (si no se pasa) y la versión
    registrada del artefacto legado (por la versión que declara su metadata,
    sin deserializarlo) y las aplica (ver aplicar_version_activa)."""
    if activa is None:
        activa = await repositorio.obtener_activa()
    registrada = None
    version = get_random_forest_service().version_declarada()
    if version is not None:
        registrada = await repositorio.obtener_por_version(version)
    aplicar_version_activa(settings, activa, registrada)
    # CPU y disco: en un hilo, para no bloquear el bucle de eventos.
    await asyncio.to_thread(precargar, settings)


def precargar(settings) -> None:
    """Verifica y deserializa YA lo que el estado recién aplicado permite
    cargar (al arrancar y tras registrar, activar o desactivar). Aplicar un
    estado vacía el modelo para reverificarlo; sin esto la primera lectura
    lo deserializaba dentro de IA_INFERENCIA_TIMEOUT_S y podía quedar
    `fallida`. Nunca lanza: un rechazo queda recordado por cada servicio
    (y en su log), como si lo hubiera encontrado esa lectura."""
    if settings.ia_legado_modo != "desactivado":
        get_random_forest_service().modelo_disponible  # noqa: B018 (carga perezosa)
    preventivo = servicio_preventivo(settings)
    if preventivo.habilitado:
        preventivo.disponible  # noqa: B018 (carga perezosa)
