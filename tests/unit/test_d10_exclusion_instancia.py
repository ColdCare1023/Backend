"""D10 (HU-12 esc. 4): exclusión de instancia antes de conectar el consumidor
MQTT. En SQLite (pruebas, desarrollo) no hay otra instancia que excluir: el
candado es un no-op. Las pruebas con dos instancias reales están en
tests/integration/test_d10_exclusion_instancia_postgres.py."""

import asyncio
import logging

import pytest

from src.infrastructure.config import Settings
from src.infrastructure.database.exclusion_instancia import ExclusionInstancia
from src.infrastructure.mqtt import mqtt_client


def _settings(**extra) -> Settings:
    base = {"environment": "test", "mqtt_host": "broker.ejemplo.test", "mqtt_password": "clave-de-broker",
            "mqtt_client_id": "backend-pruebas", "mqtt_exclusion_reintento_segundos": 0.01}
    base.update(extra)
    return Settings(**base)


@pytest.mark.asyncio
async def test_en_sqlite_la_exclusion_es_un_no_op():
    exclusion = ExclusionInstancia("sqlite+aiosqlite:///:memory:", 1)

    assert await exclusion.adquirir() is True
    assert await exclusion.vigente() is True
    assert exclusion.estado()["mecanismo"] == "no_aplica"
    await exclusion.liberar()


class _Ocupada:
    """Otra instancia tiene el candado."""

    def __init__(self) -> None:
        self.intentos = 0

    async def adquirir(self) -> bool:
        self.intentos += 1
        return False

    async def vigente(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_sin_candado_no_conecta_al_broker_y_lo_avisa_una_vez(monkeypatch, caplog):
    conexiones = []

    async def consumidor(settings, manejador):  # pragma: no cover - no debe llamarse
        conexiones.append(1)

    monkeypatch.setattr(mqtt_client, "consumir_con_reconexion", consumidor)
    # alembic.fileConfig (test_migraciones) deshabilita los loggers existentes
    # y corta la propagación: sin esto la prueba depende del orden.
    monkeypatch.setattr(mqtt_client.logger, "disabled", False)
    monkeypatch.setattr(mqtt_client.logger, "propagate", True)
    exclusion = _Ocupada()

    async def manejador(client, message):  # pragma: no cover
        return None

    with caplog.at_level(logging.WARNING, logger="infrastructure.mqtt.mqtt_client"):
        async with mqtt_client.mqtt_session(_settings(), manejador, exclusion) as tarea:
            while exclusion.intentos < 5:
                await asyncio.sleep(0.01)
            assert not tarea.done()

    assert conexiones == []
    avisos = [r for r in caplog.records if r.levelno == logging.WARNING and "otra instancia" in r.getMessage()]
    assert len(avisos) == 1


@pytest.mark.asyncio
async def test_un_fallo_al_consultar_el_candado_no_conecta_y_reintenta(monkeypatch):
    """Sin poder comprobar el candado (PostgreSQL caído al arrancar) lo seguro
    es no conectar: otra instancia podría tenerlo."""
    conexiones = []

    async def consumidor(settings, manejador):  # pragma: no cover
        conexiones.append(1)

    monkeypatch.setattr(mqtt_client, "consumir_con_reconexion", consumidor)

    class _BdCaida:
        intentos = 0

        async def adquirir(self) -> bool:
            self.intentos += 1
            raise ConnectionRefusedError("sin base")

        async def vigente(self) -> bool:  # pragma: no cover
            return False

    exclusion = _BdCaida()

    async def manejador(client, message):  # pragma: no cover
        return None

    async with mqtt_client.mqtt_session(_settings(), manejador, exclusion) as tarea:
        while exclusion.intentos < 3:
            await asyncio.sleep(0.01)
        assert not tarea.done()

    assert conexiones == []


@pytest.mark.asyncio
async def test_el_lifespan_suelta_el_candado_despues_de_desconectar_del_broker(monkeypatch):
    """D10: el candado se suelta solo cuando el consumidor ya cerró su sesión
    con el broker; al revés, la instancia nueva conectaría mientras la vieja
    sigue dentro y la expulsaría (o sería expulsada)."""
    import contextlib
    from types import SimpleNamespace

    from fastapi import FastAPI

    from src.interface import main

    orden: list[str] = []

    class _Exclusion:
        def __init__(self, url) -> None:
            self.url = url

        async def liberar(self) -> None:
            orden.append("liberar")

    @contextlib.asynccontextmanager
    async def sesion_falsa(settings, manejador, exclusion):
        orden.append("conectar" if exclusion is not None else "conectar_sin_exclusion")
        try:
            yield SimpleNamespace(done=lambda: False)
        finally:
            orden.append("desconectar")

    monkeypatch.setattr(main, "ExclusionInstancia", _Exclusion)
    monkeypatch.setattr(main, "mqtt_session", sesion_falsa)
    ajustes = SimpleNamespace(mqtt_enabled=True, environment="development", mqtt_exclusion_instancia=True,
                              database_url="postgresql+asyncpg://u:p@db/x")
    app = FastAPI()
    async with main._ingesta_mqtt(app, ajustes):
        assert isinstance(app.state.exclusion_mqtt, _Exclusion)
        assert app.state.exclusion_mqtt.url == ajustes.database_url

    assert orden == ["conectar", "desconectar", "liberar"]


@pytest.mark.asyncio
async def test_si_pierde_el_candado_y_postgres_no_responde_deja_de_consumir(monkeypatch):
    """D10: con la conexión del candado perdida y PostgreSQL sin responder no
    se sabe quién lo tiene (en una partición parcial, otra instancia pudo
    tomarlo y conectarse con el mismo client_id). Sin candado comprobado no se
    consume: se desconecta y se vuelve a la espera."""
    activos: list[bool] = []

    async def consumidor(settings, manejador):
        activos.append(True)
        try:
            await asyncio.sleep(3600)
        finally:
            activos[-1] = False

    monkeypatch.setattr(mqtt_client, "consumir_con_reconexion", consumidor)

    class _PierdePostgres:
        def __init__(self) -> None:
            self.intentos = 0

        async def adquirir(self) -> bool:
            self.intentos += 1
            if self.intentos == 1:
                return True
            raise ConnectionRefusedError("sin base")

        async def vigente(self) -> bool:
            return False

    exclusion = _PierdePostgres()

    async def manejador(client, message):  # pragma: no cover
        return None

    async with mqtt_client.mqtt_session(_settings(), manejador, exclusion) as tarea:
        while exclusion.intentos < 4:
            await asyncio.sleep(0.01)
        assert not tarea.done()
        assert activos == [False]


class _ConexionColgada:
    """Conexión half-open: la consulta no vuelve nunca."""

    def __init__(self) -> None:
        self.invalidada = False

    async def execute(self, *_a, **_k):
        await asyncio.sleep(3600)

    async def commit(self) -> None:  # pragma: no cover
        return None

    async def invalidate(self) -> None:
        self.invalidada = True

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_comprobar_el_candado_en_una_conexion_colgada_vence_el_tiempo_maximo():
    exclusion = ExclusionInstancia("postgresql+asyncpg://u:p@127.0.0.1:1/x", 1, timeout_s=0.05)
    colgada = _ConexionColgada()
    exclusion._conexion = colgada
    exclusion._marcar("adquirido")

    assert await asyncio.wait_for(exclusion.vigente(), timeout=2) is False
    assert colgada.invalidada is True
    assert exclusion.estado()["lock_adquirido"] is False
    assert exclusion.estado()["situacion"] == "sin_conexion"
    await exclusion.liberar()


@pytest.mark.asyncio
async def test_tomar_el_candado_con_postgres_sin_responder_vence_el_tiempo_maximo():
    from types import SimpleNamespace

    exclusion = ExclusionInstancia("postgresql+asyncpg://u:p@127.0.0.1:1/x", 1, timeout_s=0.05)
    await exclusion._motor.dispose()

    async def conectar_colgado():
        await asyncio.sleep(3600)

    async def desechar() -> None:
        return None

    exclusion._motor = SimpleNamespace(connect=conectar_colgado, dispose=desechar)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(exclusion.adquirir(), timeout=2)
    assert exclusion.estado()["situacion"] == "sin_conexion"
    await exclusion.liberar()


@pytest.mark.asyncio
async def test_con_postgres_caido_avisa_una_vez_y_sin_culpar_a_otra_instancia(monkeypatch, caplog):
    """Con PostgreSQL caído nadie tiene el candado: un solo WARNING por cambio
    de estado, y no el de «otra instancia» (con 5 s de reintento eran ~1440
    avisos falsos por hora). Al volver a estar ocupado, ese aviso sí sale."""
    monkeypatch.setattr(mqtt_client, "consumir_con_reconexion", None)  # no debe llamarse
    monkeypatch.setattr(mqtt_client.logger, "disabled", False)
    monkeypatch.setattr(mqtt_client.logger, "propagate", True)

    class _CaidaLuegoOcupada:
        intentos = 0

        async def adquirir(self) -> bool:
            self.intentos += 1
            if self.intentos <= 5:
                raise ConnectionRefusedError("sin base")
            return False

        async def vigente(self) -> bool:  # pragma: no cover
            return False

    exclusion = _CaidaLuegoOcupada()

    async def manejador(client, message):  # pragma: no cover
        return None

    with caplog.at_level(logging.WARNING, logger="infrastructure.mqtt.mqtt_client"):
        async with mqtt_client.mqtt_session(_settings(), manejador, exclusion):
            while exclusion.intentos < 10:
                await asyncio.sleep(0.01)

    avisos = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(avisos) == 2, avisos
    assert "PostgreSQL" in avisos[0] and "otra instancia" not in avisos[0]
    assert "otra instancia" in avisos[1]


@pytest.mark.asyncio
async def test_antes_del_primer_intento_el_candado_esta_pendiente():
    exclusion = ExclusionInstancia("postgresql+asyncpg://u:p@127.0.0.1:1/x", 1)

    assert exclusion.estado() == {"mecanismo": "pg_advisory_lock", "lock_adquirido": False,
                                  "situacion": "pendiente", "desde": None}
    await exclusion.liberar()
