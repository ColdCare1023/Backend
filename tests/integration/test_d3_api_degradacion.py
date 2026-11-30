"""D3: la API de verificación informa el motivo de la degradación de versión
y la protección vigente, sin cambiar los valores de `tipo_discrepancia` que el
frontend desplegado ya traduce."""

from datetime import timedelta

import pytest

from tests.conftest import auth_header
from tests.unit._cadena_degradada import (
    CLAVE,
    DEVICE,
    T0,
    fijar_clave,
    fijar_corte,
    reescribir_como_v2,
    registrar,
)


@pytest.fixture
def con_clave(monkeypatch):
    fijar_clave(monkeypatch, CLAVE)
    fijar_corte(monkeypatch, None)


async def test_api_informa_motivo_y_proteccion(client, token_tecnico, db_session_factory, monkeypatch, con_clave):
    async with db_session_factory() as session:
        await registrar(session, 0, 3)
        await reescribir_como_v2(session, desde_seq=3)

    cuerpo = client.get(
        "/api/trazabilidad/verificar", params={"chain_id": DEVICE}, headers=auth_header(token_tecnico)
    ).json()

    assert cuerpo["estado"] == "ruptura_detectada"
    assert cuerpo["rupturas"][0]["motivo"] == "degradacion_version_hash"
    # Compatibilidad con el frontend desplegado: tipo conocido y traducido.
    assert cuerpo["rupturas"][0]["tipo_discrepancia"] == "payload_alterado"
    assert cuerpo["proteccion_degradacion"] == "no_aplica"
    assert cuerpo["trazabilidad_v3_desde"] is None

    segmento = client.get(
        "/api/trazabilidad/verificar-dispositivo",
        params={"device_id": DEVICE, "desde": T0.isoformat(), "hasta": (T0 + timedelta(hours=1)).isoformat()},
        headers=auth_header(token_tecnico),
    ).json()
    assert segmento["estado"] == "corrupta"
    corruptos = [r for r in segmento["registros_del_dispositivo"] if r["estado"] == "corrupto"]
    assert [r["motivo"] for r in corruptos] == ["degradacion_version_hash"]
    assert segmento["proteccion_degradacion"] == "no_aplica"
