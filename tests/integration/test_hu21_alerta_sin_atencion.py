"""HU-21 esc. 3: la excursión que sigue sin atención más allá del tiempo
operativo configurado (ALERTA_SIN_ATENCION_MINUTOS) queda marcada como
vencida en la API y sigue pendiente de acción. Prueba por tiempo: se
envejece la alerta en la base y se vuelve a consultar."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from src.infrastructure.config import get_settings
from src.infrastructure.database.models import ThermalAlertModel
from tests.conftest import auth_header

DEVICE_ID = "FARM-HU21-03"


def _crear_alerta_critica(client, token) -> dict:
    respuesta = client.post(
        "/api/lecturas",
        json={
            "device_id": DEVICE_ID,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "temperatura_interna": 15.0,
            "temperatura_ambiental": 21.0,
            "humedad_ambiental": 55.0,
            "apertura_refrigerador": False,
            "estado_conectividad": "online",
        },
        headers=auth_header(token),
    )
    assert respuesta.status_code == 201
    return _alerta(client, token)


def _alerta(client, token) -> dict:
    alertas = client.get("/api/alertas", params={"device_id": DEVICE_ID}, headers=auth_header(token)).json()
    assert len(alertas) == 1
    return alertas[0]


async def _envejecer(db_session_factory, minutos: float) -> None:
    async with db_session_factory() as session:
        await session.execute(
            update(ThermalAlertModel).values(created_at=datetime.now(tz=timezone.utc) - timedelta(minutes=minutos))
        )
        await session.commit()


def test_el_parametro_por_defecto_es_30_minutos():
    assert get_settings().alerta_sin_atencion_minutos == 30


def test_alerta_reciente_no_esta_vencida(client, token_tecnico):
    alerta = _crear_alerta_critica(client, token_tecnico)
    assert alerta["estado"] == "pendiente"
    assert alerta["atencion_vencida"] is False
    assert alerta["atencion_vence_en"] is not None
    assert alerta["sin_atencion_minutos"] == 30


@pytest.mark.asyncio
async def test_alerta_sin_atencion_mas_alla_del_plazo_queda_vencida_y_pendiente(
    client, token_tecnico, db_session_factory
):
    _crear_alerta_critica(client, token_tecnico)
    await _envejecer(db_session_factory, 31)

    alerta = _alerta(client, token_tecnico)
    assert alerta["atencion_vencida"] is True
    # Sigue pendiente de acción: el vencimiento no cambia el estado.
    assert alerta["estado"] == "pendiente"
    assert alerta["atendida_en"] is None


@pytest.mark.asyncio
async def test_justo_antes_del_plazo_no_esta_vencida(client, token_tecnico, db_session_factory):
    _crear_alerta_critica(client, token_tecnico)
    await _envejecer(db_session_factory, 29)
    assert _alerta(client, token_tecnico)["atencion_vencida"] is False


@pytest.mark.asyncio
async def test_reconocida_sin_accion_tambien_vence(client, token_tecnico, token_farmaceutico, db_session_factory):
    """Reconocer no es atender (HU-23 esc. 2): sin acción correctiva sigue
    pendiente de atención y vence igual."""
    alerta = _crear_alerta_critica(client, token_tecnico)
    client.patch(f"/api/alertas/{alerta['id']}/revisar", headers=auth_header(token_farmaceutico))
    await _envejecer(db_session_factory, 45)

    alerta = _alerta(client, token_tecnico)
    assert alerta["estado"] == "reconocida"
    assert alerta["atencion_vencida"] is True


@pytest.mark.asyncio
async def test_alerta_atendida_nunca_queda_vencida(client, token_tecnico, token_farmaceutico, db_session_factory):
    alerta = _crear_alerta_critica(client, token_tecnico)
    client.patch(f"/api/alertas/{alerta['id']}/revisar", headers=auth_header(token_farmaceutico))
    respuesta = client.post(
        f"/api/alertas/{alerta['id']}/acciones-correctivas",
        json={"decision": "Trasladar", "descripcion": "Se trasladó el lote.", "justificacion": "Fuera de rango"},
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == 201
    await _envejecer(db_session_factory, 120)

    alerta = _alerta(client, token_tecnico)
    assert alerta["estado"] == "atendida"
    assert alerta["atencion_vencida"] is False


@pytest.mark.asyncio
async def test_el_plazo_es_configurable(client, token_tecnico, db_session_factory, monkeypatch):
    monkeypatch.setattr(get_settings(), "alerta_sin_atencion_minutos", 5)
    _crear_alerta_critica(client, token_tecnico)
    await _envejecer(db_session_factory, 6)

    alerta = _alerta(client, token_tecnico)
    assert alerta["sin_atencion_minutos"] == 5
    assert alerta["atencion_vencida"] is True


@pytest.mark.asyncio
async def test_plazo_cero_desactiva_la_marca(client, token_tecnico, db_session_factory, monkeypatch):
    """0 = sin plazo (la alerta queda pendiente hasta una acción humana, sin
    marca de vencida): la decisión es reversible por configuración."""
    monkeypatch.setattr(get_settings(), "alerta_sin_atencion_minutos", 0)
    _crear_alerta_critica(client, token_tecnico)
    await _envejecer(db_session_factory, 600)

    alerta = _alerta(client, token_tecnico)
    assert alerta["atencion_vencida"] is False
    assert alerta["atencion_vence_en"] is None
    assert alerta["estado"] == "pendiente"
