"""HU-26 esc. 3 sobre PostgreSQL con ingesta concurrente: una verificación
INTERRUMPIDA a mitad del recorrido se reinicia de forma controlada y no
bloquea la ingesta normal.

La verificación recorre la cadena con un cursor del servidor (BE-019). Aquí se
la detiene después de leer dos eslabones, de dos maneras reales:

- cancelación (el cliente cierra la conexión o el proceso cancela la tarea);
- fallo de la conexión a mitad del cursor (excepción en el recorrido).

Mientras la verificación está detenida con el cursor abierto llegan lecturas
por POST /api/lecturas: deben confirmarse (201) sin esperar a que la
verificación termine. Tras la interrupción, el reintento no queda vetado por
el tope de operaciones costosas (BE-019), empieza desde el principio y da la
cadena por íntegra con TODOS los eslabones; no se registra ninguna corrupción
por la verificación abortada."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from src.domain.value_objects.rol import Rol
from src.infrastructure.config import get_settings
from src.infrastructure.database.models import ThermalReadingModel, TraceabilityRecordModel
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from tests.api_postgres import api_postgres, usuario_con_token
from tests.postgres import base_migrada

N_PREVIAS, N_DURANTE = 4, 6
# Tope holgado: con la verificación detenida, cada lectura tarda milisegundos;
# si la verificación retuviera un bloqueo, las lecturas esperarían sin fin.
SEGUNDOS_MAX_INGESTA = 10.0


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


def _lectura(device: str, minutos_atras: float) -> dict:
    return {
        "device_id": device,
        "timestamp": (datetime.now(tz=timezone.utc) - timedelta(minutes=minutos_atras)).isoformat(),
        "temperatura_interna": 4.6, "temperatura_ambiental": 21.0, "humedad_ambiental": 50.0,
        "apertura_refrigerador": False, "estado_conectividad": "online",
    }


def _recorrido_que_se_detiene(monkeypatch, modo: str) -> asyncio.Event:
    """Sustituye el recorrido de la cadena por uno que, tras dos eslabones,
    se queda esperando (modo «cancelacion») o falla como una conexión caída
    (modo «fallo»). Solo afecta a la PRIMERA verificación."""
    original = SQLAlchemyTrazabilidadRepository.iterar_todos_ordenados
    detenida = asyncio.Event()
    continuar_y_fallar = asyncio.Event()
    usos = {"n": 0}

    async def recorrido(self, chain_id=None):
        usos["n"] += 1
        primera = usos["n"] == 1
        leidos = 0
        async for registro in original(self, chain_id):
            yield registro
            leidos += 1
            if primera and leidos == 2:
                detenida.set()
                if modo == "cancelacion":
                    await asyncio.sleep(3600)
                await continuar_y_fallar.wait()
                raise ConnectionResetError("conexión con la base perdida a mitad del recorrido")

    monkeypatch.setattr(SQLAlchemyTrazabilidadRepository, "iterar_todos_ordenados", recorrido)
    detenida.continuar_y_fallar = continuar_y_fallar  # type: ignore[attr-defined]
    return detenida


@pytest.mark.parametrize("modo", ["cancelacion", "fallo"])
def test_verificacion_interrumpida_se_reinicia_sin_bloquear_la_ingesta(dsn, monkeypatch, modo):
    device = f"FARM-HU26-INT-{modo.upper()}"
    # Una sola plaza para operaciones costosas: si la verificación abortada no
    # devolviera la suya, el reintento recibiría 503. Con las 2 plazas por
    # defecto una plaza perdida pasaba inadvertida.
    monkeypatch.setattr(get_settings(), "operaciones_costosas_concurrentes", 1)

    async def flujo():
        detenida = _recorrido_que_se_detiene(monkeypatch, modo)
        async with api_postgres(dsn, pool_size=N_DURANTE + 6) as (cliente, fabrica):
            tecnico = await usuario_con_token(cliente, fabrica, f"tecnico.{modo}@farmacia.example.org", Rol.TECNICO)
            auditor = await usuario_con_token(cliente, fabrica, f"auditor.{modo}@farmacia.example.org", Rol.AUDITOR)
            for i in range(N_PREVIAS):
                assert (await cliente.post("/api/lecturas", json=_lectura(device, 40 - i), headers=tecnico)).status_code == 201

            async def verificar():
                return await cliente.get("/api/trazabilidad/verificar", params={"chain_id": device}, headers=auditor)

            primera = asyncio.create_task(verificar())
            await asyncio.wait_for(detenida.wait(), timeout=10)

            # Con la verificación detenida a mitad del cursor, la ingesta sigue.
            inicio = asyncio.get_running_loop().time()
            durante = await asyncio.wait_for(
                asyncio.gather(*(cliente.post("/api/lecturas", json=_lectura(device, 20 - i), headers=tecnico)
                                 for i in range(N_DURANTE))),
                timeout=SEGUNDOS_MAX_INGESTA,
            )
            segundos_ingesta = asyncio.get_running_loop().time() - inicio
            assert not primera.done(), "la verificación seguía detenida mientras entraban las lecturas"

            # Interrupción.
            if modo == "cancelacion":
                primera.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await primera
                resultado_primera = "cancelada"
            else:
                detenida.continuar_y_fallar.set()
                try:
                    respuesta = await primera
                    resultado_primera = respuesta.status_code
                except ConnectionResetError:
                    resultado_primera = "excepcion"

            # Reintento controlado: desde el principio y completo.
            reintento = await verificar()
            repeticion = await verificar()
            # Y la ingesta sigue después de la interrupción.
            posterior = await cliente.post("/api/lecturas", json=_lectura(device, 5), headers=tecnico)
            final = await verificar()
            eventos = await cliente.get(
                "/api/trazabilidad", params={"tipo_evento": "CORRUPCION_CADENA_DETECTADA"}, headers=auditor
            )

            async with fabrica() as session:
                lecturas = await session.scalar(
                    select(func.count()).select_from(ThermalReadingModel).where(ThermalReadingModel.device_id == device)
                )
                eslabones_final = await session.scalar(
                    select(func.count()).select_from(TraceabilityRecordModel)
                    .where(TraceabilityRecordModel.chain_id == device)
                )
            return (durante, segundos_ingesta, resultado_primera, reintento, repeticion, posterior, final,
                    eventos, lecturas, eslabones_final)

    (durante, segundos_ingesta, resultado_primera, reintento, repeticion, posterior, final,
     eventos, lecturas, eslabones_final) = asyncio.run(flujo())

    assert [r.status_code for r in durante] == [201] * N_DURANTE
    assert segundos_ingesta < SEGUNDOS_MAX_INGESTA
    assert resultado_primera in ("cancelada", 500, "excepcion")
    # El reintento no queda vetado (503 «operación en curso») por la verificación abortada.
    assert reintento.status_code == 200, reintento.text
    assert repeticion.status_code == 200, repeticion.text
    cuerpo, repetido = reintento.json(), repeticion.json()
    assert cuerpo["integra"] is True and cuerpo["estado"] == "integra"
    assert cuerpo["total_registros"] >= N_PREVIAS + N_DURANTE
    assert (repetido["total_registros"], repetido["hash_final"]) == (cuerpo["total_registros"], cuerpo["hash_final"])
    assert posterior.status_code == 201
    assert lecturas == N_PREVIAS + N_DURANTE + 1
    final = final.json()
    assert final["integra"] is True and final["total_registros"] == eslabones_final
    # La verificación abortada no deja rastro de corrupción.
    assert eventos.status_code == 200 and eventos.json() == []
