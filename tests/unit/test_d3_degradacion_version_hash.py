"""D3 (HU-24/HU-26/HU-37, BE-007): degradación de la versión de hash.

La verificación tomaba la fórmula del `hash_version` guardado en cada
eslabón. Con escritura en la base pero sin la clave HMAC, bastaba reescribir
los eslabones v3 como v2 (SHA-256 sin clave, fórmula pública) desde cualquier
punto para que la cadena verificara como «íntegra» (banco de integración,
paso T3). Dos reglas lo impiden:

1. Monotonía por cadena: tras el primer eslabón v3 de una cadena (en orden de
   chain_seq), todo eslabón posterior con versión menor es ruptura.
2. Corte externo TRAZABILIDAD_V3_DESDE (fuera de la base): desde esa hora,
   todo eslabón debe ser v3.

Sin corte, la verificación declara que la protección contra la degradación es
limitada si admite eslabones v1/v2."""

from datetime import datetime, timedelta

import pytest

from src.application.use_cases.verificar_integridad_registro import (
    ALCANCE_DEGRADACION_LIMITADA,
    EVENTO_CORRUPCION_DETECTADA,
    EVENTO_REGISTRO_AISLADO,
    EstadoCadena,
    EstadoRegistro,
    EstadoSegmento,
    MotivoRuptura,
    ProteccionDegradacion,
    TipoDiscrepancia,
    VerificarIntegridadPorDispositivoYPeriodoUseCase,
    VerificarIntegridadRegistroUseCase,
)
from src.domain.value_objects.hash_encadenado import GENESIS_HASH
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from tests.unit._cadena_degradada import (
    CLAVE,
    DEVICE,
    T0,
    alterar_payload,
    fijar_clave,
    fijar_corte,
    forjar_bloque_v2,
    hash_en,
    reescribir_como_v2,
    registrar,
)


@pytest.fixture
def con_clave(monkeypatch):
    fijar_clave(monkeypatch, CLAVE)
    fijar_corte(monkeypatch, None)


async def _verificar(session):
    return await VerificarIntegridadRegistroUseCase(SQLAlchemyTrazabilidadRepository(session)).execute(DEVICE)


async def _segmento(session, desde: datetime = T0, hasta: datetime = T0 + timedelta(hours=1)):
    return await VerificarIntegridadPorDispositivoYPeriodoUseCase(SQLAlchemyTrazabilidadRepository(session)).execute(
        DEVICE, desde, hasta
    )


# ── Regla 1: monotonía por cadena ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_reescribir_v3_como_v2_desde_un_eslabon_es_ruptura(con_clave, db_session):
    """Reproduce el paso T3 del banco: antes verificaba como «íntegra»."""
    await registrar(db_session, 0, 4)
    await reescribir_como_v2(db_session, desde_seq=3, alterar={"i": 999})

    resultado = await _verificar(db_session)

    assert resultado.integra is False
    assert resultado.estado == EstadoCadena.RUPTURA_DETECTADA
    assert resultado.total_rupturas == 2
    assert resultado.primer_registro_inconsistente == 2
    detalle = resultado.detalle_inconsistencia
    assert detalle.motivo == MotivoRuptura.DEGRADACION_VERSION_HASH
    assert detalle.tipo_discrepancia == TipoDiscrepancia.PAYLOAD_ALTERADO
    assert "Degradación de versión de hash" in detalle.mensaje
    # El sello esperado es el HMAC (v3), no el SHA-256 que el atacante guardó.
    assert detalle.hash_esperado != detalle.hash_almacenado
    assert {r.motivo for r in resultado.rupturas} == {MotivoRuptura.DEGRADACION_VERSION_HASH}


@pytest.mark.asyncio
async def test_degradar_sin_cambiar_el_contenido_tambien_es_ruptura(con_clave, db_session):
    await registrar(db_session, 0, 3)
    await reescribir_como_v2(db_session, desde_seq=3)

    resultado = await _verificar(db_session)

    assert resultado.estado == EstadoCadena.RUPTURA_DETECTADA
    assert resultado.total_rupturas == 1
    assert resultado.rupturas[0].motivo == MotivoRuptura.DEGRADACION_VERSION_HASH


@pytest.mark.asyncio
async def test_la_monotonia_no_necesita_la_clave(con_clave, db_session, monkeypatch):
    """Sin la clave los v3 no concluyen, pero un v2 tras un v3 sí es ruptura."""
    await registrar(db_session, 0, 3)
    await reescribir_como_v2(db_session, desde_seq=3)
    fijar_clave(monkeypatch, None)

    resultado = await _verificar(db_session)

    assert resultado.estado == EstadoCadena.RUPTURA_DETECTADA
    assert resultado.rupturas[0].motivo == MotivoRuptura.DEGRADACION_VERSION_HASH


@pytest.mark.asyncio
async def test_v2_legado_anterior_al_primer_v3_sigue_integro_pero_declara_limite(db_session, monkeypatch):
    """Una cadena que empezó sin clave y luego pasó a v3 es legítima; sin corte
    externo, la verificación declara que la protección es limitada."""
    fijar_corte(monkeypatch, None)
    fijar_clave(monkeypatch, None)
    await registrar(db_session, 0, 2)
    fijar_clave(monkeypatch, CLAVE)
    await registrar(db_session, 2, 2)

    resultado = await _verificar(db_session)

    assert resultado.integra is True
    assert resultado.estado == EstadoCadena.INTEGRA
    assert resultado.versiones_hash == (2, 3)
    assert resultado.proteccion_degradacion == ProteccionDegradacion.LIMITADA
    assert resultado.trazabilidad_v3_desde is None
    assert ALCANCE_DEGRADACION_LIMITADA in resultado.alcance


@pytest.mark.asyncio
async def test_cadena_solo_v3_no_declara_limite_de_degradacion(con_clave, db_session):
    await registrar(db_session, 0, 3)

    resultado = await _verificar(db_session)

    assert resultado.integra is True
    assert resultado.proteccion_degradacion == ProteccionDegradacion.NO_APLICA
    assert ALCANCE_DEGRADACION_LIMITADA not in resultado.alcance


# ── Regla 1 sobre los bloques que ancla el sistema (HU-47) ────────────────
# La génesis de aislamiento y el aviso de corrupción se aceptan fuera de la
# secuencia normal. Si un v2 forjado tras un v3 pasara por esas ramas, quien
# escribe sin la clave podría dar por aislada una ruptura real.


async def _cadena_v3_con_ruptura_real(session):
    await registrar(session, 0, 3)
    corrupto = await alterar_payload(session, 3, {"i": 999})
    return str(corrupto.id)


@pytest.mark.asyncio
async def test_genesis_de_aislamiento_v2_forjada_tras_un_v3_es_ruptura(con_clave, db_session):
    corrupto = await _cadena_v3_con_ruptura_real(db_session)
    forjada = await forjar_bloque_v2(
        db_session,
        4,
        EVENTO_REGISTRO_AISLADO,
        GENESIS_HASH,
        {"registro_corrupto_id": corrupto},
        T0 + timedelta(minutes=3),
    )

    resultado = await _verificar(db_session)

    assert resultado.estado == EstadoCadena.RUPTURA_DETECTADA
    assert resultado.integra_desde is None
    assert resultado.total_rupturas == 2
    por_id = {str(r.id): r for r in resultado.rupturas}
    assert por_id[corrupto].aislada is False
    assert por_id[str(forjada.id)].motivo == MotivoRuptura.DEGRADACION_VERSION_HASH

    segmento = await _segmento(db_session)
    marcado = next(r for r in segmento.registros_del_dispositivo if r.id == forjada.id)
    assert (marcado.estado, marcado.motivo) == (EstadoRegistro.CORRUPTO, MotivoRuptura.DEGRADACION_VERSION_HASH)


@pytest.mark.asyncio
async def test_aviso_de_corrupcion_v2_forjado_tras_un_v3_es_ruptura(con_clave, db_session):
    corrupto = await _cadena_v3_con_ruptura_real(db_session)
    # Anclado como lo ancla el sistema: al último eslabón íntegro.
    forjado = await forjar_bloque_v2(
        db_session,
        4,
        EVENTO_CORRUPCION_DETECTADA,
        await hash_en(db_session, 2),
        {"registro_corrupto_id": corrupto},
        T0 + timedelta(minutes=3),
    )

    resultado = await _verificar(db_session)

    assert resultado.estado == EstadoCadena.RUPTURA_DETECTADA
    assert resultado.total_rupturas == 2
    por_id = {str(r.id): r for r in resultado.rupturas}
    assert por_id[corrupto].aislada is False
    assert por_id[str(forjado.id)].motivo == MotivoRuptura.DEGRADACION_VERSION_HASH

    segmento = await _segmento(db_session)
    marcado = next(r for r in segmento.registros_del_dispositivo if r.id == forjado.id)
    assert (marcado.estado, marcado.motivo) == (EstadoRegistro.CORRUPTO, MotivoRuptura.DEGRADACION_VERSION_HASH)


# ── Regla 2: corte externo TRAZABILIDAD_V3_DESDE ──────────────────────────


@pytest.mark.asyncio
async def test_con_corte_se_admite_el_v2_anterior_al_corte(db_session, monkeypatch):
    fijar_clave(monkeypatch, None)
    fijar_corte(monkeypatch, None)
    await registrar(db_session, 0, 2)
    fijar_clave(monkeypatch, CLAVE)
    await registrar(db_session, 2, 2)
    corte = T0 + timedelta(minutes=2)
    fijar_corte(monkeypatch, corte)

    resultado = await _verificar(db_session)

    assert resultado.integra is True
    assert resultado.proteccion_degradacion == ProteccionDegradacion.CORTE_EXTERNO
    assert resultado.trazabilidad_v3_desde == corte
    assert "TRAZABILIDAD_V3_DESDE" in resultado.alcance
    assert ALCANCE_DEGRADACION_LIMITADA not in resultado.alcance


@pytest.mark.asyncio
async def test_reescritura_completa_sin_v3_con_horas_desde_el_corte_es_ruptura(con_clave, db_session, monkeypatch):
    """Reescribir TODA la cadena como v2 evita la regla 1 (no queda ningún
    v3); el corte externo la detecta igual."""
    await registrar(db_session, 0, 3)
    await reescribir_como_v2(db_session, desde_seq=1, alterar={"i": 999})
    fijar_corte(monkeypatch, T0 - timedelta(days=1))

    resultado = await _verificar(db_session)

    assert resultado.estado == EstadoCadena.RUPTURA_DETECTADA
    assert resultado.total_rupturas == 3
    assert resultado.primer_registro_inconsistente == 0
    assert {r.motivo for r in resultado.rupturas} == {MotivoRuptura.VERSION_HASH_TRAS_CORTE}
    assert "TRAZABILIDAD_V3_DESDE" in resultado.detalle_inconsistencia.mensaje


@pytest.mark.asyncio
async def test_v2_con_hora_igual_al_corte_es_ruptura(con_clave, db_session, monkeypatch):
    await registrar(db_session, 0, 1)
    await reescribir_como_v2(db_session, desde_seq=1)
    fijar_corte(monkeypatch, T0)

    resultado = await _verificar(db_session)

    assert resultado.estado == EstadoCadena.RUPTURA_DETECTADA
    assert resultado.rupturas[0].motivo == MotivoRuptura.VERSION_HASH_TRAS_CORTE


@pytest.mark.asyncio
async def test_limite_residual_reescritura_completa_sin_v3_y_anterior_al_corte(con_clave, db_session, monkeypatch):
    """Límite residual documentado: una cadena reescrita por completo, sin
    ningún v3 y con horas anteriores al corte, no se distingue de una cadena
    legada. La verificación no la da por íntegra «a secas»: declara el corte
    y su límite (sin corte, declara la protección limitada)."""
    await registrar(db_session, 0, 3)
    await reescribir_como_v2(db_session, desde_seq=1, alterar={"i": 999})

    sin_corte = await _verificar(db_session)
    assert sin_corte.integra is True
    assert sin_corte.proteccion_degradacion == ProteccionDegradacion.LIMITADA
    assert ALCANCE_DEGRADACION_LIMITADA in sin_corte.alcance

    fijar_corte(monkeypatch, T0 + timedelta(days=1))
    con_corte = await _verificar(db_session)
    assert con_corte.integra is True
    assert con_corte.proteccion_degradacion == ProteccionDegradacion.CORTE_EXTERNO
    assert "reescritura completa" in con_corte.alcance


# ── HU-37: verificación por dispositivo y periodo ─────────────────────────


@pytest.mark.asyncio
async def test_segmento_marca_corrupto_el_eslabon_degradado(con_clave, db_session):
    await registrar(db_session, 0, 4)
    await reescribir_como_v2(db_session, desde_seq=3, alterar={"i": 999})

    resultado = await _segmento(db_session)

    assert resultado.integra is False
    assert resultado.estado == EstadoSegmento.CORRUPTA
    assert resultado.total_corruptos == 2
    degradados = [r for r in resultado.registros_del_dispositivo if r.estado == EstadoRegistro.CORRUPTO]
    assert [r.chain_seq for r in degradados] == [3, 4]
    assert {r.motivo for r in degradados} == {MotivoRuptura.DEGRADACION_VERSION_HASH}
    assert {r.tipo_discrepancia for r in degradados} == {TipoDiscrepancia.PAYLOAD_ALTERADO}


@pytest.mark.asyncio
async def test_segmento_ve_el_v3_anterior_al_periodo(con_clave, db_session):
    """El primer v3 puede quedar fuera del periodo: la monotonía se evalúa
    sobre la cadena completa, no solo sobre el segmento."""
    await registrar(db_session, 0, 4)
    await reescribir_como_v2(db_session, desde_seq=3)

    resultado = await _segmento(db_session, desde=T0 + timedelta(minutes=2))

    assert resultado.versiones_hash == (2,)
    assert resultado.estado == EstadoSegmento.CORRUPTA
    assert resultado.total_corruptos == 2


@pytest.mark.asyncio
async def test_segmento_aplica_el_corte_y_declara_la_proteccion(db_session, monkeypatch):
    fijar_clave(monkeypatch, None)
    fijar_corte(monkeypatch, None)
    await registrar(db_session, 0, 2)
    fijar_clave(monkeypatch, CLAVE)

    sin_corte = await _segmento(db_session)
    assert sin_corte.integra is True
    assert sin_corte.proteccion_degradacion == ProteccionDegradacion.LIMITADA
    assert ALCANCE_DEGRADACION_LIMITADA in sin_corte.alcance

    fijar_corte(monkeypatch, T0 + timedelta(minutes=1))
    con_corte = await _segmento(db_session)
    assert con_corte.estado == EstadoSegmento.CORRUPTA
    assert con_corte.trazabilidad_v3_desde == T0 + timedelta(minutes=1)
    corrupto = [r for r in con_corte.registros_del_dispositivo if r.estado == EstadoRegistro.CORRUPTO]
    assert [(r.chain_seq, r.motivo) for r in corrupto] == [(2, MotivoRuptura.VERSION_HASH_TRAS_CORTE)]
