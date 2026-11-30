"""HU-16 esc. 3 por el camino de producción: con el artefacto del modelo
ALTERADO (la IA no disponible), las lecturas que llegan por MQTT se validan,
se persisten, la regla directa 2-8 °C las clasifica, la excursión abre su
alerta crítica y sale por SSE, y el histórico las devuelve por
GET /api/lecturas (y la alerta por GET /api/alertas).

Los mensajes entran por `mqtt_client.consumir_mensajes` con el manejador real
de `interface/main.py` (ver test_mqtt_pipeline_e2e)."""

import shutil
from datetime import datetime, timedelta, timezone

import pytest

from src.infrastructure.ai import random_forest_service as rf
from src.infrastructure.ai.random_forest_service import (
    DEFAULT_METADATA_PATH,
    DEFAULT_MODEL_PATH,
    MOTIVO_MODELO_RECHAZADO,
    RandomForestRiesgoService,
)
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.mqtt import mqtt_client
from src.interface import main
from tests.conftest import auth_header
from tests.integration.test_mqtt_pipeline_e2e import (
    _BroadcasterEspia,
    _BrokerFalso,
    _MensajeFalso,
    _payload_firmware,
)

DEVICE = "FARM-HU16-MQTT"
TOPIC = f"farmacias/{DEVICE}/lecturas"


@pytest.fixture
def modelo_alterado(tmp_path, monkeypatch):
    modelo, metadata = tmp_path / "random_forest_termico.pkl", tmp_path / "model_metadata.json"
    shutil.copyfile(DEFAULT_MODEL_PATH, modelo)
    shutil.copyfile(DEFAULT_METADATA_PATH, metadata)
    contenido = bytearray(modelo.read_bytes())
    contenido[len(contenido) // 2] ^= 0xFF  # un byte alterado
    modelo.write_bytes(bytes(contenido))
    servicio = RandomForestRiesgoService(model_path=modelo, metadata_path=metadata)
    monkeypatch.setattr(rf, "_instancia", servicio)
    return servicio


async def test_con_la_ia_alterada_la_ingesta_mqtt_la_regla_y_el_historico_siguen(
    client, token_tecnico, db_session_factory, monkeypatch, modelo_alterado
):
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    async with db_session_factory() as session:
        await SQLAlchemyDeviceRepository(session).obtener_o_crear(DEVICE)
        await session.commit()

    ahora = datetime.now(tz=timezone.utc).replace(microsecond=0)
    temperaturas = [(-20, 5.0), (-15, 5.2), (-10, 9.4), (-5, 4.9)]
    mensajes = [
        _MensajeFalso(TOPIC, _payload_firmware(
            device_id=DEVICE, temperatura_interna=t,
            timestamp=(ahora + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ))
        for m, t in temperaturas
    ]
    broadcaster = _BroadcasterEspia()
    broker = _BrokerFalso(mensajes)

    async def manejador(cliente, mensaje):
        await main._procesar_mensaje_mqtt(mensaje, broadcaster, cliente)

    await mqtt_client.consumir_mensajes(broker, manejador)

    # La IA quedó no disponible por la verificación, no por otra cosa.
    assert modelo_alterado.modelo_disponible is False
    assert modelo_alterado.motivo_codigo() == "checksum_invalido"

    # Histórico por la API: las cuatro lecturas, con su telemetría.
    respuesta = client.get("/api/lecturas", params={"device_id": DEVICE}, headers=auth_header(token_tecnico))
    assert respuesta.status_code == 200, respuesta.text
    assert respuesta.headers["X-Total-Count"] == "4"
    por_temperatura = {lectura["temperatura_interna"]: lectura for lectura in respuesta.json()}
    assert set(por_temperatura) == {5.0, 5.2, 9.4, 4.9}
    for lectura in por_temperatura.values():
        assert lectura["estado_inferencia"] != "completada"
        assert lectura["modelo_version"] is None and lectura["confianza_ia"] is None
    # Con historial suficiente, el modelo no corre porque la verificación lo rechazó.
    assert (por_temperatura[4.9]["estado_inferencia"], por_temperatura[4.9]["motivo_no_inferencia"]) == (
        "modelo_no_disponible", MOTIVO_MODELO_RECHAZADO,
    )
    # Regla directa 2-8 °C sin IA.
    assert por_temperatura[9.4]["riesgo_efectivo"] == "excursion_critica"
    assert por_temperatura[9.4]["excursion_confirmada"] is True
    assert {por_temperatura[t]["riesgo_efectivo"] for t in (5.0, 5.2, 4.9)} == {"normal"}

    # Alerta crítica basada en rango, consultable.
    alertas = client.get("/api/alertas", params={"device_id": DEVICE}, headers=auth_header(token_tecnico))
    assert alertas.status_code == 200, alertas.text
    criticas = [a for a in alertas.json() if a["nivel_riesgo"] == "excursion_critica"]
    assert len(criticas) == 1

    # Y en tiempo real: la excursión y su alerta salieron por SSE.
    publicados = broadcaster.publicados
    assert any(tipo == "alerta" for _, tipo in publicados), [t for _, t in publicados]
    temperaturas_sse = {e.get("temperatura_interna") for e, tipo in publicados if tipo == "lectura"}
    assert 9.4 in temperaturas_sse
