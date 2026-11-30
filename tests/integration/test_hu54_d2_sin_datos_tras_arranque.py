"""HU-54 / HU-55 (D2 del banco de integración local, 29-nov-2026): el silencio
de un nodo solo cuenta mientras la ingesta MQTT del backend escucha.

Al arrancar, el vigilante hacía su primera pasada antes de que la ingesta
consumiera lo que la sesión persistente del broker tenía encolado: tras un
reinicio del backend de más de 30 s abría un SIN_DATOS falso y mandaba el correo
(`g_backend_resumen.json`: detectado 03:16:47.806, correo 03:16:47.90, primera
lectura 03:16:47.926). Lo mismo pasaba al volver el broker tras una caída.

Semántica: el umbral N x intervalo se mide sobre el tiempo con la ingesta
conectada desde la última lectura. Un corte del backend o del broker no se le
atribuye al nodo; un nodo de verdad mudo se detecta en cuanto el backend lleva
el umbral escuchando sin recibir nada de él."""

from datetime import datetime, timedelta, timezone

import pytest_asyncio
from sqlalchemy import select

from src.infrastructure.database.models import DeviceModel, IncidenteOperativoModel, ThermalReadingModel
from src.infrastructure.mqtt.mqtt_client import EstadoConexionMQTT
from src.interface.tareas import VigilanteSinDatos

DEVICE_ID = "FARM-HU54-D2"
T0 = datetime(2026, 11, 30, 3, 15, 58, tzinfo=timezone.utc)  # última lectura antes del corte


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
    """Nodo con intervalo de 10 s (umbral 30 s) cuya última lectura es T0."""
    async with db_session_factory() as session:
        session.add(DeviceModel(id=DEVICE_ID, activo=True, intervalo_reporte_segundos=10))
        await session.flush()
        session.add(ThermalReadingModel(
            device_id=DEVICE_ID, timestamp=T0, received_at=T0,
            temperatura_interna=5.0, temperatura_ambiental=21.0, humedad_ambiental=50.0, origen="dispositivo",
        ))
        await session.commit()


def _vigilante(db_session_factory, ingesta, despachador=None) -> VigilanteSinDatos:
    return VigilanteSinDatos(
        db_session_factory, _Broadcaster(), despachador or _Despachador(), periodo_segundos=30, n_intervalos=3,
        ingesta=ingesta,
    )


async def _incidentes(db_session_factory) -> list[IncidenteOperativoModel]:
    async with db_session_factory() as session:
        return list((await session.execute(select(IncidenteOperativoModel))).scalars().all())


def _conectada_desde(instante: datetime) -> EstadoConexionMQTT:
    estado = EstadoConexionMQTT()
    estado.marcar(True, cuando=instante)
    return estado


async def test_reinicio_del_backend_mas_largo_que_el_umbral_no_abre_sin_datos(db_session_factory, nodo):
    """Backend caído 45 s (caso `backend` del banco): al volver, la ingesta lleva
    segundos conectada y aún no consumió la cola. No hay incidente ni correo."""
    conexion = T0 + timedelta(seconds=49)
    despachador = _Despachador()
    vigilante = _vigilante(db_session_factory, _conectada_desde(conexion), despachador)

    # Primera pasada inmediata al arrancar (antes de conectar, la ingesta ni existía).
    assert await vigilante.ejecutar_una_vez(conexion - timedelta(seconds=1)) == []
    assert await vigilante.ejecutar_una_vez(conexion) == []
    assert await vigilante.ejecutar_una_vez(conexion + timedelta(seconds=29)) == []

    assert await _incidentes(db_session_factory) == []
    assert despachador.avisos == []


async def test_sin_ingesta_conectada_la_primera_pasada_no_culpa_al_nodo(db_session_factory, nodo):
    """El vigilante arranca antes que la ingesta: con el consumidor aún sin
    conectar, ningún silencio es atribuible al nodo."""
    vigilante = _vigilante(db_session_factory, EstadoConexionMQTT())

    assert await vigilante.ejecutar_una_vez(T0 + timedelta(minutes=10)) == []
    assert vigilante.en_espera_de_ingesta is True
    assert await _incidentes(db_session_factory) == []


async def test_un_nodo_mudo_se_detecta_tras_el_umbral_desde_la_conexion(db_session_factory, nodo):
    conexion = T0 + timedelta(seconds=49)
    despachador = _Despachador()
    vigilante = _vigilante(db_session_factory, _conectada_desde(conexion), despachador)

    cambios = await vigilante.ejecutar_una_vez(conexion + timedelta(seconds=30))

    assert [c.tipo for c in cambios] == ["abierto"]
    assert vigilante.en_espera_de_ingesta is False
    [incidente] = await _incidentes(db_session_factory)
    # La ausencia se sigue midiendo desde la última lectura real del nodo.
    assert incidente.ultimo_reporte_en.replace(tzinfo=timezone.utc) == T0
    assert [a.device_id for a in despachador.avisos] == [DEVICE_ID]


async def _lectura(db_session_factory, recibida_en: datetime) -> None:
    async with db_session_factory() as session:
        session.add(ThermalReadingModel(
            device_id=DEVICE_ID, timestamp=recibida_en, received_at=recibida_en,
            temperatura_interna=5.0, temperatura_ambiental=21.0, humedad_ambiental=50.0, origen="dispositivo",
        ))
        await session.commit()


def _broker_caido_y_vuelto(vuelta: datetime) -> EstadoConexionMQTT:
    """Conectada desde antes de T0, el broker cae en T0+5 y el backend vuelve en `vuelta`."""
    ingesta = EstadoConexionMQTT()
    ingesta.marcar(True, cuando=T0 - timedelta(minutes=5))
    ingesta.marcar(False, cuando=T0 + timedelta(seconds=5))
    ingesta.marcar(True, cuando=vuelta)
    return ingesta


async def test_caida_del_broker_no_se_atribuye_al_nodo(db_session_factory, nodo):
    """Caso `broker` del banco: 45 s sin broker y 17,8 s hasta reconectar.
    Durante el corte el silencio no corre (5 s atribuibles)."""
    ingesta = EstadoConexionMQTT()
    ingesta.marcar(True, cuando=T0 - timedelta(minutes=5))
    ingesta.marcar(False, cuando=T0 + timedelta(seconds=5))
    vigilante = _vigilante(db_session_factory, ingesta)

    assert await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=60)) == []
    assert vigilante.en_espera_de_ingesta is True

    ingesta.marcar(True, cuando=T0 + timedelta(seconds=63))
    # Antes la reconexión del nodo se le cargaba: incidente a los 26 s de volver.
    assert await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=89)) == []
    assert await _incidentes(db_session_factory) == []


async def test_tras_la_caida_del_broker_el_nodo_que_reconecta_tarde_no_abre_sin_datos(db_session_factory, nodo):
    """Revisión D2: broker caído ~90 s; el backend vuelve en T0+96, pero el nodo
    va por su backoff (+10, +20, +40, +80 s) y no reintenta hasta ~T0+140. Antes
    la pasada de T0+121 sumaba 5 + 25 s escuchando y abría un SIN_DATOS falso."""
    despachador = _Despachador()
    vigilante = _vigilante(db_session_factory, _broker_caido_y_vuelto(T0 + timedelta(seconds=96)), despachador)

    assert await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=121)) == []
    assert await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=151)) == []
    await _lectura(db_session_factory, T0 + timedelta(seconds=145))  # el nodo reconecta y drena
    assert await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=181)) == []

    assert await _incidentes(db_session_factory) == []
    assert despachador.avisos == []


async def test_tras_la_caida_del_broker_un_nodo_mudo_se_detecta_pasada_la_gracia(db_session_factory, nodo):
    """La gracia no oculta un nodo de verdad mudo: tras ella cuenta lo
    escuchado antes del corte (5 s) y lo que falta hasta el umbral (25 s)."""
    from src.infrastructure.mqtt.mqtt_client import GRACIA_RECONEXION_NODO_SEGUNDOS as GRACIA

    vuelta = T0 + timedelta(seconds=96)
    vigilante = _vigilante(db_session_factory, _broker_caido_y_vuelto(vuelta))
    deteccion = vuelta + timedelta(seconds=GRACIA + 25)

    assert await vigilante.ejecutar_una_vez(deteccion - timedelta(seconds=1)) == []
    cambios = await vigilante.ejecutar_una_vez(deteccion)

    assert [c.tipo for c in cambios] == ["abierto"]


async def test_una_conexion_inestable_no_oculta_un_nodo_mudo(db_session_factory, nodo):
    """Dos instancias con el mismo client_id se expulsan cada pocos segundos
    (D10). Si cada reconexión reiniciara la cuenta, el SIN_DATOS no saltaría
    nunca: se acumula el tiempo escuchando."""
    ingesta = EstadoConexionMQTT()
    instante = T0
    for _ in range(20):  # 2 s conectado, 1 s fuera
        ingesta.marcar(True, cuando=instante)
        ingesta.marcar(False, cuando=instante + timedelta(seconds=2))
        instante += timedelta(seconds=3)
    vigilante = _vigilante(db_session_factory, ingesta)

    cambios = await vigilante.ejecutar_una_vez(instante)

    assert [c.tipo for c in cambios] == ["abierto"]


async def test_tras_el_arranque_un_incidente_previo_sigue_abierto_hasta_que_vuelvan_lecturas(
    db_session_factory, nodo
):
    """La cuenta de tiempo escuchando solo decide la apertura. Un SIN_DATOS
    legítimo de antes del reinicio no se da por resuelto por arrancar."""
    await _vigilante(db_session_factory, None).ejecutar_una_vez(T0 + timedelta(seconds=40))
    conexion = T0 + timedelta(minutes=5)

    cambios = await _vigilante(db_session_factory, _conectada_desde(conexion)).ejecutar_una_vez(
        conexion + timedelta(seconds=5)
    )

    assert cambios == []
    [incidente] = await _incidentes(db_session_factory)
    assert incidente.resuelto_en is None


def test_el_lifespan_conecta_el_vigilante_con_el_estado_de_la_ingesta(app, client):
    from src.infrastructure.mqtt import mqtt_client

    assert app.state.vigilante_sin_datos.ingesta is mqtt_client.ESTADO_CONEXION


def test_health_detalle_informa_si_la_vigilancia_espera_a_la_ingesta(client, token_admin):
    from tests.conftest import auth_header

    cuerpo = client.get("/health/detalle", headers=auth_header(token_admin)).json()

    # En pruebas la ingesta MQTT no arranca: la vigilancia no atribuye silencios.
    assert cuerpo["vigilancia_sin_datos"]["en_espera_de_ingesta"] is True
