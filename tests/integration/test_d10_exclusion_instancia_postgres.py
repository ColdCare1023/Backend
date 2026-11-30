"""D10 (HU-12 esc. 1 y 4, HU-55): una sola instancia efectiva del consumidor MQTT.

El `client_id` es fijo (HU-12 esc. 1): si dos procesos del backend se conectan
a la vez, el broker expulsa al que ya consumía. En el banco local, una segunda
instancia que ni siquiera logró abrir el puerto HTTP expulsó al consumidor
activo (`datos/logs/backend.log`, 03:13:29-03:13:33). Antes de conectar al
broker, cada proceso toma un candado advisory de sesión en PostgreSQL con una
clave fija, en una conexión dedicada que mantiene mientras vive; sin el
candado no conecta y espera. Se simulan dos instancias con dos motores
distintos sobre la misma base (tests/postgres.py: pgserver o
TEST_POSTGRES_URL)."""

import asyncio
import contextlib

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from src.infrastructure.config import Settings
from src.infrastructure.database.exclusion_instancia import ExclusionInstancia
from src.infrastructure.mqtt import mqtt_client
from tests.postgres import _servidor, a_asyncpg

CLAVE = 4242_0001
REINTENTO_S = 0.05


@pytest.fixture(scope="module")
def dsn():
    with _servidor() as valor:
        yield a_asyncpg(valor)


def _settings(reintento_s: float = REINTENTO_S) -> Settings:
    return Settings(
        environment="test", mqtt_host="broker.ejemplo.test", mqtt_password="clave-de-broker",
        mqtt_client_id="backend-pruebas", mqtt_exclusion_reintento_segundos=reintento_s,
    )


async def _esperar(condicion, limite_s: float = 5.0) -> None:
    fin = asyncio.get_running_loop().time() + limite_s
    while not condicion():
        assert asyncio.get_running_loop().time() < fin, "la condición no se cumplió a tiempo"
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_solo_una_instancia_obtiene_el_candado_y_al_soltarlo_otra_lo_toma(dsn):
    a = ExclusionInstancia(dsn, CLAVE)
    b = ExclusionInstancia(dsn, CLAVE)
    try:
        assert await a.adquirir() is True
        assert await b.adquirir() is False
        assert a.estado()["lock_adquirido"] is True
        assert b.estado()["lock_adquirido"] is False
        assert await a.vigente() is True

        await a.liberar()

        assert await b.adquirir() is True
        assert await a.adquirir() is False
    finally:
        await a.liberar()
        await b.liberar()


@pytest.mark.asyncio
async def test_la_segunda_instancia_no_conecta_al_broker_hasta_que_la_primera_cierra(dsn, monkeypatch):
    conectadas: list[str] = []

    async def consumidor_falso(settings, manejador):
        conectadas.append(manejador.__name__)
        await asyncio.sleep(3600)

    monkeypatch.setattr(mqtt_client, "consumir_con_reconexion", consumidor_falso)

    async def instancia_a(client, message):  # pragma: no cover - no llegan mensajes
        return None

    async def instancia_b(client, message):  # pragma: no cover
        return None

    a = ExclusionInstancia(dsn, CLAVE)
    b = ExclusionInstancia(dsn, CLAVE)
    try:
        async with contextlib.AsyncExitStack() as pila_b:
            async with mqtt_client.mqtt_session(_settings(), instancia_a, a):
                await _esperar(lambda: conectadas == ["instancia_a"])
                tarea_b = await pila_b.enter_async_context(mqtt_client.mqtt_session(_settings(), instancia_b, b))
                # Varios reintentos de B: sigue sin conectar al broker.
                await asyncio.sleep(REINTENTO_S * 6)
                assert conectadas == ["instancia_a"]
                assert not tarea_b.done()
                assert b.estado()["lock_adquirido"] is False
            # Cierre ordenado de A (lifespan): primero suelta el broker, luego el candado.
            await a.liberar()
            await _esperar(lambda: conectadas == ["instancia_a", "instancia_b"])
            assert b.estado()["lock_adquirido"] is True
    finally:
        await a.liberar()
        await b.liberar()


@pytest.mark.asyncio
async def test_si_pierde_el_candado_y_otra_lo_toma_deja_de_consumir(dsn, monkeypatch):
    """La conexión del candado se corta (reinicio de PostgreSQL, red) y otra
    instancia lo toma: esta desconecta su consumidor en vez de pelear por el
    mismo client_id."""
    activos: dict[str, bool] = {}

    async def consumidor_falso(settings, manejador):
        activos[manejador.__name__] = True
        try:
            await asyncio.sleep(3600)
        finally:
            activos[manejador.__name__] = False

    monkeypatch.setattr(mqtt_client, "consumir_con_reconexion", consumidor_falso)

    async def instancia_a(client, message):  # pragma: no cover
        return None

    a = ExclusionInstancia(dsn, CLAVE)
    b = ExclusionInstancia(dsn, CLAVE)
    motor = create_async_engine(dsn)
    try:
        # A revisa su candado cada 0,5 s: B lo toma antes de que A lo recupere.
        async with mqtt_client.mqtt_session(_settings(0.5), instancia_a, a):
            await _esperar(lambda: activos.get("instancia_a") is True)
            async with motor.connect() as admin:
                await admin.execute(
                    text("SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND objid = :k"),
                    {"k": CLAVE},
                )
                await admin.commit()
            await _esperar_candado(b)
            await _esperar(lambda: activos.get("instancia_a") is False)
            assert a.estado()["lock_adquirido"] is False
            # A nunca termina la sesión de otra instancia: B conserva el candado.
            await asyncio.sleep(0.6)
            assert await b.vigente() is True
            assert a.estado()["situacion"] == "ocupado"
    finally:
        await a.liberar()
        await b.liberar()
        await motor.dispose()


class _ConexionRota:
    """Lado cliente de una conexión cortada (red, half-open): falla al usarla,
    pero el servidor no se enteró y su sesión sigue reteniendo el candado."""

    async def execute(self, *_a, **_k):
        raise ConnectionResetError("conexión cortada")

    async def commit(self) -> None:  # pragma: no cover
        return None

    async def invalidate(self) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_si_el_candado_lo_retiene_su_propia_sesion_zombi_la_termina_y_sigue_consumiendo(dsn, monkeypatch):
    """La conexión del candado de A se corta del lado de A, pero el servidor
    mantiene la sesión (keepalive TCP de 2 h): sin esto nadie podía consumir.
    A reconoce su propia sesión (pid y backend_start), la termina y recupera
    el candado sin desconectar el consumidor."""
    arranques: list[str] = []

    async def consumidor_falso(settings, manejador):
        arranques.append(manejador.__name__)
        await asyncio.sleep(3600)

    monkeypatch.setattr(mqtt_client, "consumir_con_reconexion", consumidor_falso)

    async def instancia_a(client, message):  # pragma: no cover
        return None

    a = ExclusionInstancia(dsn, CLAVE)
    b = ExclusionInstancia(dsn, CLAVE)
    zombi = None
    try:
        async with mqtt_client.mqtt_session(_settings(0.1), instancia_a, a) as tarea:
            await _esperar(lambda: arranques == ["instancia_a"] and a.estado()["lock_adquirido"])
            zombi, a._conexion = a._conexion, _ConexionRota()
            # A comprueba, ve la conexión rota y recupera el candado.
            await _esperar(lambda: a._conexion is not None and a._conexion is not zombi
                           and not isinstance(a._conexion, _ConexionRota))
            await asyncio.sleep(0.3)
            assert a.estado()["lock_adquirido"] is True
            assert arranques == ["instancia_a"]  # el consumidor nunca se cortó
            assert not tarea.done()
            assert await b.adquirir() is False
            with pytest.raises(DBAPIError):
                await zombi.execute(text("SELECT 1"))  # la sesión zombi fue terminada
    finally:
        if zombi is not None:
            with contextlib.suppress(Exception):
                await zombi.invalidate()
        await a.liberar()
        await b.liberar()


async def _esperar_candado(exclusion: ExclusionInstancia, limite_s: float = 5.0) -> None:
    fin = asyncio.get_running_loop().time() + limite_s
    while not await exclusion.adquirir():
        assert asyncio.get_running_loop().time() < fin, "no se obtuvo el candado a tiempo"
        await asyncio.sleep(0.005)
