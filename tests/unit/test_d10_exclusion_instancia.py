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
