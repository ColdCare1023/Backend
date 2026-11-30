"""HU-54 / HU-55 (revisión de D2, 29-nov-2026): la ingesta caída no puede
dejar la cadena de frío sin vigilar en silencio.

Con D2 el silencio de un nodo solo corre con la ingesta MQTT escuchando. Si
la ingesta no vuelve (broker caído horas, credenciales o SUBACK rechazados,
`_ingesta_mqtt` que no arranca), ningún silencio contaba: ni incidente ni
correo, cuando antes el SIN_DATOS de cada nodo avisaba, de hecho, de que nadie
estaba midiendo. La excusa tiene un tope (`SIN_DATOS_TOPE_SIN_INGESTA_SEGUNDOS`):
pasado ese tiempo con el backend en marcha y sin escuchar, el SIN_DATOS se
abre igual, marcado con la causa probable para no culpar al nodo."""

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select

from src.infrastructure.database.models import (
    AuditLogModel,
    DeviceModel,
    IncidenteOperativoModel,
    ThermalReadingModel,
)
from src.infrastructure.mqtt.mqtt_client import EstadoConexionMQTT
from src.interface.tareas import VigilanteSinDatos

DEVICE_ID = "FARM-HU54-TOPE"
T0 = datetime(2026, 11, 30, 4, 0, 0, tzinfo=timezone.utc)
TOPE = 180


class _Broadcaster:
    def __init__(self) -> None:
        self.eventos: list[tuple[str, dict]] = []

    async def publicar(self, evento, tipo="lectura"):
        self.eventos.append((tipo, evento))


class _Despachador:
    def __init__(self) -> None:
        self.avisos = []

    def encolar_todos(self, avisos) -> None:
        self.avisos.extend(avisos)


@pytest_asyncio.fixture
async def nodo(db_session_factory):
    async with db_session_factory() as session:
        session.add(DeviceModel(id=DEVICE_ID, activo=True, intervalo_reporte_segundos=10))
        await session.flush()
        session.add(ThermalReadingModel(
            device_id=DEVICE_ID, timestamp=T0, received_at=T0,
            temperatura_interna=5.0, temperatura_ambiental=21.0, humedad_ambiental=50.0, origen="dispositivo",
        ))
        await session.commit()


def _vigilante(db_session_factory, ingesta, despachador=None, broadcaster=None) -> VigilanteSinDatos:
    return VigilanteSinDatos(
        db_session_factory, broadcaster or _Broadcaster(), despachador or _Despachador(),
        periodo_segundos=30, n_intervalos=3, ingesta=ingesta, tope_sin_ingesta_segundos=TOPE,
    )


async def _incidentes(db_session_factory) -> list[IncidenteOperativoModel]:
    async with db_session_factory() as session:
        return list((await session.execute(select(IncidenteOperativoModel))).scalars().all())


def _broker_caido_en(instante: datetime) -> EstadoConexionMQTT:
    ingesta = EstadoConexionMQTT()
    ingesta.marcar(True, cuando=T0 - timedelta(minutes=5))
    ingesta.marcar(False, cuando=instante)
    return ingesta


async def test_con_el_broker_caido_para_siempre_el_sin_datos_se_abre_al_vencer_el_tope(db_session_factory, nodo):
    despachador, broadcaster = _Despachador(), _Broadcaster()
    vigilante = _vigilante(db_session_factory, _broker_caido_en(T0 + timedelta(seconds=5)), despachador, broadcaster)
    arranque = T0 + timedelta(seconds=10)  # primera pasada: el vigilante empieza a observar

    assert await vigilante.ejecutar_una_vez(arranque) == []
    assert await vigilante.ejecutar_una_vez(arranque + timedelta(seconds=TOPE - 1)) == []
    cambios = await vigilante.ejecutar_una_vez(arranque + timedelta(seconds=TOPE))

    assert [c.tipo for c in cambios] == ["abierto"]
    [incidente] = await _incidentes(db_session_factory)
    assert incidente.ultimo_reporte_en.replace(tzinfo=timezone.utc) == T0
    assert incidente.detalle["causa_probable"] == "ingesta_mqtt_sin_escuchar"
    assert incidente.detalle["segundos_sin_escuchar"] == TOPE
    [aviso] = despachador.avisos
    assert aviso.detalle == incidente.detalle
    [(tipo, evento)] = broadcaster.eventos
    assert tipo == "sin_datos" and evento["detalle"]["causa_probable"] == "ingesta_mqtt_sin_escuchar"
    async with db_session_factory() as session:
        auditoria = (await session.execute(
            select(AuditLogModel.detalle).where(AuditLogModel.accion == "SIN_DATOS_DETECTADO")
        )).scalar_one()
    assert auditoria["causa_probable"] == "ingesta_mqtt_sin_escuchar"


async def test_una_ingesta_que_nunca_conecta_tampoco_calla_el_sin_datos(db_session_factory, nodo):
    """Credenciales o SUBACK rechazados desde el arranque: `marcar` no llega a
    llamarse nunca."""
    vigilante = _vigilante(db_session_factory, EstadoConexionMQTT())
    arranque = T0 + timedelta(minutes=10)

    assert await vigilante.ejecutar_una_vez(arranque) == []
    cambios = await vigilante.ejecutar_una_vez(arranque + timedelta(seconds=TOPE))

    assert [c.tipo for c in cambios] == ["abierto"]


async def test_un_reinicio_largo_del_backend_no_agota_el_tope(db_session_factory, nodo):
    """El tope cuenta el tiempo con el backend en marcha y sin escuchar, no el
    silencio del nodo: tras 10 min caído, el backend que conecta enseguida no
    abre nada antes de consumir la cola."""
    arranque = T0 + timedelta(minutes=10)
    ingesta = EstadoConexionMQTT()
    vigilante = _vigilante(db_session_factory, ingesta)

    assert await vigilante.ejecutar_una_vez(arranque) == []
    ingesta.marcar(True, cuando=arranque + timedelta(seconds=2))
    assert await vigilante.ejecutar_una_vez(arranque + timedelta(seconds=29)) == []
    assert await _incidentes(db_session_factory) == []


async def test_un_corte_del_broker_mas_corto_que_el_tope_no_abre_por_tope(db_session_factory, nodo):
    """Broker caído 90 s y gracia de reconexión del nodo: 160 s sin poder
    atribuir silencio, por debajo del tope. El nodo reconecta y no se abre nada."""
    ingesta = _broker_caido_en(T0 + timedelta(seconds=5))
    vigilante = _vigilante(db_session_factory, ingesta)

    assert await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=6)) == []
    ingesta.marcar(True, cuando=T0 + timedelta(seconds=96))
    assert await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=160)) == []
    assert await _incidentes(db_session_factory) == []


def test_el_lifespan_toma_el_tope_de_la_configuracion(app, client):
    from src.infrastructure.config import get_settings

    assert app.state.vigilante_sin_datos.tope_sin_ingesta_segundos == get_settings().sin_datos_tope_sin_ingesta_segundos
    assert get_settings().sin_datos_tope_sin_ingesta_segundos == TOPE


def _mensajes(caplog) -> list[tuple[str, str]]:
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "interface.tareas"]


@pytest.fixture
def caplog_tareas(caplog, monkeypatch):
    from src.interface import tareas

    # alembic.fileConfig (test_migraciones) deshabilita los loggers existentes.
    monkeypatch.setattr(tareas.logger, "disabled", False)
    monkeypatch.setattr(tareas.logger, "propagate", True)
    caplog.set_level("INFO", logger="interface.tareas")
    return caplog


async def test_un_arranque_normal_no_deja_warning(db_session_factory, caplog_tareas):
    """Revisión de D2: la primera pasada siempre llega antes de que la ingesta
    conecte; eso no es un corte y no debe disparar alertas por log."""
    ingesta = EstadoConexionMQTT()
    vigilante = _vigilante(db_session_factory, ingesta)

    await vigilante.ejecutar_una_vez(T0)
    ingesta.marcar(True, cuando=T0 + timedelta(seconds=2))
    await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=30))

    niveles = [nivel for nivel, _ in _mensajes(caplog_tareas)]
    assert niveles == ["INFO", "INFO"]


async def test_una_ingesta_que_sigue_caida_escala_a_warning_y_a_critical_una_vez(db_session_factory, caplog_tareas):
    vigilante = _vigilante(db_session_factory, EstadoConexionMQTT())

    for segundos in range(0, TOPE + 61, 30):
        await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=segundos))

    niveles = [nivel for nivel, _ in _mensajes(caplog_tareas)]
    assert niveles == ["INFO", "WARNING", "CRITICAL"]
    assert "180 s" in _mensajes(caplog_tareas)[-1][1]
