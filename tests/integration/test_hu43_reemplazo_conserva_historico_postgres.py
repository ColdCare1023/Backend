"""HU-43 esc. 2 sobre PostgreSQL: dar de baja un equipo con reemplazo vincula
el device_id nuevo con el anterior y deja INTACTO el histórico del anterior.

Se toma una foto, antes de la baja, de las lecturas del equipo anterior (filas
de `thermal_readings` y lo que devuelve GET /api/lecturas) y de los eslabones
de su cadena de hash; después de la baja se comparan campo a campo y la
verificación de la cadena sigue dando «íntegra»."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from src.domain.value_objects.rol import Rol
from src.infrastructure.database.models import DeviceModel, ThermalReadingModel, TraceabilityRecordModel
from tests.api_postgres import api_postgres, usuario_con_token
from tests.postgres import base_migrada

ANTERIOR, NUEVO = "FARM-HU43-VIEJO", "FARM-HU43-NUEVO"
COLUMNAS_LECTURA = (
    "id", "device_id", "timestamp", "temperatura_interna", "temperatura_ambiental", "humedad_ambiental",
    "apertura_refrigerador", "estado_conectividad", "nivel_riesgo", "modelo_version", "confianza_ia", "payload",
)
COLUMNAS_ESLABON = ("id", "chain_seq", "tipo_evento", "payload", "timestamp", "previous_hash", "hash_actual")


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


def _lectura(minutos_atras: int, temperatura: float) -> dict:
    return {
        "device_id": ANTERIOR,
        "timestamp": (datetime.now(tz=timezone.utc) - timedelta(minutes=minutos_atras)).isoformat(),
        "temperatura_interna": temperatura, "temperatura_ambiental": 21.0, "humedad_ambiental": 52.0,
        "apertura_refrigerador": False, "estado_conectividad": "online",
    }


async def _foto(fabrica) -> tuple[list[tuple], list[tuple]]:
    async with fabrica() as session:
        lecturas = (await session.scalars(
            select(ThermalReadingModel).where(ThermalReadingModel.device_id == ANTERIOR)
            .order_by(ThermalReadingModel.timestamp)
        )).all()
        eslabones = (await session.scalars(
            select(TraceabilityRecordModel).where(TraceabilityRecordModel.chain_id == ANTERIOR)
            .order_by(TraceabilityRecordModel.chain_seq)
        )).all()
        return (
            [tuple(getattr(f, c) for c in COLUMNAS_LECTURA) for f in lecturas],
            [tuple(getattr(e, c) for c in COLUMNAS_ESLABON) for e in eslabones],
        )


def test_la_baja_con_reemplazo_conserva_lecturas_y_cadena_del_equipo_anterior(dsn):
    async def flujo():
        async with api_postgres(dsn) as (cliente, fabrica):
            admin = await usuario_con_token(cliente, fabrica, "admin.hu43@farmacia.example.org", Rol.ADMINISTRADOR)
            tecnico = await usuario_con_token(cliente, fabrica, "tecnico.hu43@farmacia.example.org", Rol.TECNICO)
            auditor = await usuario_con_token(cliente, fabrica, "auditor.hu43@farmacia.example.org", Rol.AUDITOR)
            for i, temperatura in enumerate((4.8, 5.1, 9.3, 5.0)):
                respuesta = await cliente.post("/api/lecturas", json=_lectura(40 - 5 * i, temperatura), headers=tecnico)
                assert respuesta.status_code == 201, respuesta.text

            async def verificar():
                r = await cliente.get("/api/trazabilidad/verificar", params={"chain_id": ANTERIOR}, headers=auditor)
                assert r.status_code == 200, r.text
                return r.json()

            async def api_lecturas():
                r = await cliente.get("/api/lecturas", params={"device_id": ANTERIOR, "limite": 100}, headers=tecnico)
                assert r.status_code == 200, r.text
                return sorted(r.json(), key=lambda x: x["timestamp"])

            antes = (await _foto(fabrica), await api_lecturas(), await verificar())

            assert (await cliente.post("/api/dispositivos", json={"device_id": NUEVO}, headers=admin)).status_code in (200, 201)
            baja = await cliente.post(
                f"/api/dispositivos/{ANTERIOR}/baja",
                json={"motivo": "reemplazo", "descripcion": "Cambio de placa", "device_id_reemplazo": NUEVO},
                headers=admin,
            )
            assert baja.status_code == 200, baja.text

            despues = (await _foto(fabrica), await api_lecturas(), await verificar())
            async with fabrica() as session:
                nuevo = await session.get(DeviceModel, NUEVO)
                anterior = await session.get(DeviceModel, ANTERIOR)
                vinculo = (nuevo.reemplaza_a_device_id, anterior.activo)
            return antes, despues, vinculo

    antes, despues, vinculo = asyncio.run(flujo())
    (filas_antes, eslabones_antes), api_antes, verif_antes = antes
    (filas_despues, eslabones_despues), api_despues, verif_despues = despues

    # Vínculo de reemplazo y equipo anterior fuera de servicio.
    assert vinculo == (ANTERIOR, False)
    # Lecturas: las mismas filas, campo a campo, en la base y en la API.
    assert len(filas_antes) == 4
    assert filas_despues == filas_antes
    assert api_despues == api_antes
    # Cadena: los eslabones anteriores a la baja no cambian (la baja puede
    # añadir los suyos al final, nunca reescribir los previos).
    assert len(eslabones_antes) >= 4
    assert eslabones_despues[: len(eslabones_antes)] == eslabones_antes
    # La cadena del equipo anterior se verifica íntegra antes y después.
    assert verif_antes["integra"] is True and verif_antes["estado"] == "integra"
    assert verif_despues["integra"] is True and verif_despues["estado"] == "integra"
    assert verif_despues["total_registros"] == len(eslabones_despues)
