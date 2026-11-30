"""HU-20/HU-53: aviso temprano determinista cerca de los límites de 2-8 °C.

El dueño del producto pidió el correo también cuando el refrigerador está A
PUNTO de salir del rango. En producción no había ninguna alerta preventiva: el
modelo preventivo corre en sombra y el legado solo etiqueta lecturas. Esta
regla no depende de la IA: una temperatura interna válida dentro de 2-8 °C
pero a ALERTA_PROXIMIDAD_MARGEN_C o menos de un límite abre (o continúa) un
episodio RIESGO_PREVENTIVO con origen `proximidad_limite`, con un correo por
apertura. No cambia la clasificación de la lectura ni la regla 2-8 °C."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.application.use_cases.clasificar_riesgo_termico import ClasificarRiesgoTermicoUseCase
from src.application.use_cases.generar_alerta import ORIGEN_PROXIMIDAD_LIMITE
from src.application.use_cases.predecir_riesgo_preventivo import PredecirRiesgoPreventivoUseCase
from src.application.use_cases.registrar_lectura_termica import RegistrarLecturaTermicaUseCase
from src.domain.entities.lectura_termica import ORIGEN_MANUAL, LecturaTermica
from src.domain.value_objects.nivel_riesgo import NivelRiesgo
from src.infrastructure.ai.prediccion_preventiva.servicio import (
    MODO_ACTIVO,
    MODO_SOMBRA,
    ServicioPrediccionPreventiva,
)
from src.infrastructure.ai.random_forest_service import get_random_forest_service
from src.infrastructure.database.models import ThermalAlertModel, TraceabilityRecordModel
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.prediccion_preventiva_repository import (
    SQLAlchemyPrediccionPreventivaRepository,
)
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from src.interface import main
from tests.conftest import auth_header
from tests.integration import test_hu53_notificacion as hu53
from tests.integration.test_preventivo_integracion import VERSION, _registrar_modelo

DEV = "ESP32-PROX-01"
BASE = datetime.now(tz=timezone.utc).replace(microsecond=0) - timedelta(hours=2)


def _use_case(session, margen: float = 0.5, legado: str = "experimental", servicio=None):
    lecturas = SQLAlchemyLecturaRepository(session)
    return RegistrarLecturaTermicaUseCase(
        lecturas,
        SQLAlchemyAlertaRepository(session),
        SQLAlchemyTrazabilidadRepository(session),
        ClasificarRiesgoTermicoUseCase(get_random_forest_service(), legado),
        device_repository=SQLAlchemyDeviceRepository(session),
        registro_dispositivos_estricto=False,
        ia_legado_modo=legado,
        margen_proximidad_c=margen,
        prediccion_preventiva=(
            PredecirRiesgoPreventivoUseCase(servicio, lecturas, SQLAlchemyPrediccionPreventivaRepository(session))
            if servicio is not None
            else None
        ),
    )


def _lectura(t: datetime, temp: float | None, **extra) -> LecturaTermica:
    return LecturaTermica(
        device_id=DEV, timestamp=t, temperatura_ambiental=22.0, humedad_ambiental=50.0,
        temperatura_interna=temp, apertura_refrigerador=False, estado_conectividad="online",
        time_quality="synced", **extra,
    )


async def _serie(factory, temps, paso_s: int = 60, inicio: int = 0, **opciones):
    """Ingesta una lectura por sesión (como el consumidor MQTT). Devuelve, por
    lectura, la lectura guardada y los avisos que dejó para el despachador."""
    resultados = []
    for i, temp in enumerate(temps):
        async with factory() as session:
            use_case = _use_case(session, **opciones)
            lectura = await use_case.execute(_lectura(BASE + timedelta(seconds=paso_s * (inicio + i)), temp))
            await session.commit()
            resultados.append((lectura, list(use_case.avisos_pendientes)))
    return resultados


def _avisos(resultados) -> list:
    return [aviso for _, avisos in resultados for aviso in avisos]


async def _alertas(factory) -> list[ThermalAlertModel]:
    async with factory() as session:
        return list(
            (await session.execute(select(ThermalAlertModel).order_by(ThermalAlertModel.created_at))).scalars()
        )


async def _eventos(factory, tipo: str) -> list[dict]:
    async with factory() as session:
        filas = await session.execute(
            select(TraceabilityRecordModel)
            .where(TraceabilityRecordModel.tipo_evento == tipo)
            .order_by(TraceabilityRecordModel.timestamp)
        )
        return [f.payload for f in filas.scalars()]


# ── Apertura ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("temperatura", [7.6, 2.4])
async def test_cerca_de_un_limite_abre_alerta_preventiva_con_un_aviso(db_session_factory, temperatura):
    resultados = await _serie(db_session_factory, [5.0, temperatura])

    (alerta,) = await _alertas(db_session_factory)
    assert alerta.nivel_riesgo == NivelRiesgo.RIESGO_PREVENTIVO.value
    assert alerta.origen == ORIGEN_PROXIMIDAD_LIMITE
    assert alerta.episodio_abierto == 1
    assert "proximidad" in alerta.mensaje.lower()
    (aviso,) = _avisos(resultados)
    assert aviso.es_preventivo and aviso.alerta_id == alerta.id
    assert aviso.temperatura == temperatura
    # La lectura no cambia: sigue en rango, sin excursión, con su riesgo normal.
    lectura = resultados[-1][0]
    assert lectura.excursion_confirmada is False
    assert lectura.riesgo_efectivo == NivelRiesgo.NORMAL


@pytest.mark.parametrize(
    ("temperatura", "abre"),
    [(7.5, True), (7.49, False), (2.5, True), (2.51, False), (5.0, False), (8.0, True), (2.0, True)],
)
async def test_el_margen_se_mide_desde_cada_limite(db_session_factory, temperatura, abre):
    await _serie(db_session_factory, [temperatura])
    assert bool(await _alertas(db_session_factory)) is abre


async def test_un_episodio_sostenido_cerca_del_limite_avisa_una_sola_vez(db_session_factory):
    resultados = await _serie(db_session_factory, [7.6, 7.7, 7.8, 7.6, 7.9])
    assert len(await _alertas(db_session_factory)) == 1
    assert len(_avisos(resultados)) == 1


async def test_margen_cero_desactiva_el_aviso(db_session_factory):
    resultados = await _serie(db_session_factory, [7.9, 2.1], margen=0)
    assert await _alertas(db_session_factory) == []
    assert _avisos(resultados) == []


@pytest.mark.parametrize("margen", [0.3, 1.0])
async def test_el_margen_es_configurable(db_session_factory, margen):
    await _serie(db_session_factory, [7.4], margen=margen)
    assert bool(await _alertas(db_session_factory)) is (margen == 1.0)


# ── Lecturas que no cuentan ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "extra",
    [
        {"estado_temperatura_interna": "sensor_error"},
        {"payload": {"simulated": True}},
        {"origen": ORIGEN_MANUAL, "registrado_por": uuid4()},
    ],
    ids=["sensor_en_falla", "simulada", "manual"],
)
async def test_solo_cuenta_la_temperatura_valida_del_ds18b20(db_session_factory, extra):
    async with db_session_factory() as session:
        await _use_case(session).execute(_lectura(datetime.now(tz=timezone.utc) - timedelta(minutes=5), 7.8, **extra))
        await session.commit()
    assert await _alertas(db_session_factory) == []


async def test_sin_temperatura_interna_no_abre_nada(db_session_factory):
    await _serie(db_session_factory, [None, None])
    assert await _alertas(db_session_factory) == []


# ── Transiciones ─────────────────────────────────────────────────────────


async def test_de_preventiva_a_excursion_se_abre_la_critica_con_su_aviso(db_session_factory):
    resultados = await _serie(db_session_factory, [7.6, 8.4])

    preventiva, critica = await _alertas(db_session_factory)
    assert preventiva.nivel_riesgo == NivelRiesgo.RIESGO_PREVENTIVO.value and preventiva.episodio_abierto is None
    assert critica.nivel_riesgo == NivelRiesgo.EXCURSION_CRITICA.value and critica.episodio_abierto == 1
    assert critica.origen is None
    assert [a.nivel for a in _avisos(resultados)] == [NivelRiesgo.RIESGO_PREVENTIVO, NivelRiesgo.EXCURSION_CRITICA]
    lectura_critica = resultados[-1][0]
    assert lectura_critica.excursion_confirmada is True
    assert lectura_critica.riesgo_efectivo == NivelRiesgo.EXCURSION_CRITICA


async def test_volver_a_la_franja_segura_cierra_por_normalizacion(db_session_factory):
    """HU-20 esc. 3: el preventivo se resuelve tras la ventana completa en Normal (10 min por defecto)."""
    await _serie(db_session_factory, [7.6])
    await _serie(db_session_factory, [5.0] * 5, inicio=1)
    (alerta,) = await _alertas(db_session_factory)
    assert alerta.episodio_abierto == 1 and alerta.normalizacion_desde is not None

    await _serie(db_session_factory, [5.0] * 8, inicio=6)
    (alerta,) = await _alertas(db_session_factory)
    assert alerta.episodio_abierto is None
    (cierre,) = await _eventos(db_session_factory, "ALERTA_CERRADA")
    assert cierre["motivo_cierre"] == "ventana_normalizacion_cumplida"


async def test_volver_cerca_del_limite_reinicia_la_normalizacion(db_session_factory):
    await _serie(db_session_factory, [7.6, 5.0, 5.0, 5.0, 7.7])
    (alerta,) = await _alertas(db_session_factory)
    assert alerta.episodio_abierto == 1 and alerta.normalizacion_desde is None


async def test_la_recuperacion_de_una_excursion_no_abre_un_preventivo(db_session_factory):
    """Bajar de 9 °C pasa por 7.5-8 °C: el equipo se está recuperando, no a
    punto de salirse. La crítica se cierra por recuperación como siempre y no
    se manda un aviso preventivo encima del crítico."""
    resultados = await _serie(db_session_factory, [9.0, 7.8, 7.6, 7.5])

    (critica,) = await _alertas(db_session_factory)
    assert critica.nivel_riesgo == NivelRiesgo.EXCURSION_CRITICA.value
    assert critica.episodio_abierto is None
    (cierre,) = await _eventos(db_session_factory, "ALERTA_CERRADA")
    assert cierre["motivo_cierre"] == "recuperacion"
    assert [a.nivel for a in _avisos(resultados)] == [NivelRiesgo.EXCURSION_CRITICA]


async def test_pasada_la_ventana_tras_una_excursion_vuelve_a_avisar(db_session_factory):
    await _serie(db_session_factory, [9.0, 5.0])
    resultados = await _serie(db_session_factory, [7.7], inicio=30)  # 30 min después: fuera de la ventana de 15
    alertas = await _alertas(db_session_factory)
    assert [a.nivel_riesgo for a in alertas] == [
        NivelRiesgo.EXCURSION_CRITICA.value,
        NivelRiesgo.RIESGO_PREVENTIVO.value,
    ]
    assert len(_avisos(resultados)) == 1


# ── Independiente de la IA ───────────────────────────────────────────────


async def test_funciona_con_el_preventivo_en_sombra(db_session_factory, tmp_path):
    _registrar_modelo(tmp_path, aprobado=False)
    servicio = ServicioPrediccionPreventiva(MODO_SOMBRA, VERSION, raiz=tmp_path)
    resultados = await _serie(db_session_factory, [5.0, 7.7], servicio=servicio)
    (alerta,) = await _alertas(db_session_factory)
    assert alerta.origen == ORIGEN_PROXIMIDAD_LIMITE
    assert len(_avisos(resultados)) == 1


async def test_funciona_sin_modelo_disponible(db_session_factory, tmp_path):
    servicio = ServicioPrediccionPreventiva(MODO_ACTIVO, "version-inexistente", raiz=tmp_path)
    resultados = await _serie(db_session_factory, [5.0, 7.7], servicio=servicio)
    (alerta,) = await _alertas(db_session_factory)
    assert alerta.origen == ORIGEN_PROXIMIDAD_LIMITE
    assert len(_avisos(resultados)) == 1


# ── Evidencia y API ──────────────────────────────────────────────────────


async def test_la_cadena_registra_el_nivel_y_el_origen(db_session_factory):
    await _serie(db_session_factory, [5.0, 7.7])

    (evento,) = await _eventos(db_session_factory, "ALERTA_TERMICA")
    assert evento["nivel_riesgo"] == NivelRiesgo.RIESGO_PREVENTIVO.value
    assert evento["origen_alerta"] == ORIGEN_PROXIMIDAD_LIMITE
    assert evento["transicion"] == "creacion"
    (lectura_en_rango,) = [
        p for p in await _eventos(db_session_factory, "LECTURA_TERMICA") if p["temperatura_interna"] == 7.7
    ]
    assert lectura_en_rango["excursion_confirmada"] is False
    assert lectura_en_rango["riesgo_efectivo"] == NivelRiesgo.NORMAL.value


async def test_una_excursion_no_lleva_origen_en_la_cadena(db_session_factory):
    await _serie(db_session_factory, [9.0])
    (evento,) = await _eventos(db_session_factory, "ALERTA_TERMICA")
    assert "origen_alerta" not in evento


async def test_la_api_de_alertas_la_devuelve_con_su_origen(db_session_factory, client, token_farmaceutico):
    await _serie(db_session_factory, [5.0, 7.7])

    respuesta = client.get("/api/alertas", params={"estado": "pendiente"}, headers=auth_header(token_farmaceutico))

    assert respuesta.status_code == 200
    (alerta,) = respuesta.json()
    assert alerta["nivel_riesgo"] == "riesgo_preventivo"
    assert alerta["origen"] == ORIGEN_PROXIMIDAD_LIMITE
    assert "proximidad" in alerta["mensaje"].lower()


# ── Camino real: MQTT → COMMIT → despachador → correo ────────────────────


async def test_por_mqtt_el_aviso_preventivo_llega_al_responsable_y_las_copias(db_session_factory, monkeypatch):
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    async with db_session_factory() as session:
        await SQLAlchemyDeviceRepository(session).obtener_o_crear(hu53.DEVICE_ID)
        await session.commit()
    transporte = hu53._TransporteEspia()
    despachador = hu53._despachador(
        db_session_factory, transporte, email_destinos_copia="jefa@example.com",
        email_destino_respaldo="respaldo@example.com",
    )

    for temperatura, minutos in [(5.0, 4), (7.7, 3), (7.8, 2), (7.9, 1)]:
        await main._procesar_lectura_mqtt(
            hu53._lectura(temperatura, minutos), hu53._BroadcasterMudo(), None, despachador
        )

    assert await hu53._procesar_cola(despachador) == ["enviado"]
    assert [m.destinatario for m in transporte.enviados] == ["respaldo@example.com", "jefa@example.com"]
    assert all(m.asunto.startswith("Riesgo preventivo") for m in transporte.enviados)
    (alerta,) = await _alertas(db_session_factory)
    assert alerta.notificada_en is not None
