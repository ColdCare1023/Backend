"""HU-22 esc. 2 sobre PostgreSQL: la clasificación IA se persiste junto a la
lectura (clase binaria, probabilidades de AMBAS clases, `modelo_version` y
hora de inferencia) SIN sustituir la telemetría original, y `modelo_version`
solo se guarda cuando un modelo clasificó de verdad la lectura
(`estado_inferencia='completada'`). Una lectura que el modelo no clasificó
(sin historial suficiente, excursión resuelta por la regla 2-8 °C) no puede
aparentar que la clasificó un modelo."""

import asyncio
import math
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from src.domain.value_objects.rol import Rol
from src.infrastructure.ai.random_forest_service import get_random_forest_service
from src.infrastructure.database.models import ThermalReadingModel
from tests.api_postgres import api_postgres, usuario_con_token
from tests.postgres import base_migrada

DEVICE = "FARM-HU22-PG"


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


def _payload(minutos_atras: float, **cambios) -> dict:
    base = {
        "device_id": DEVICE,
        # Microsegundos distintos de cero a propósito: la hora de captura
        # tampoco se redondea ni se sustituye.
        "timestamp": (datetime.now(tz=timezone.utc) - timedelta(minutes=minutos_atras)).isoformat(),
        "temperatura_interna": 5.137, "temperatura_ambiental": 21.42, "humedad_ambiental": 57.3,
        "apertura_refrigerador": False, "estado_conectividad": "online",
    }
    base.update(cambios)
    return base


def _ejecutar(dsn):
    # Como el arranque real (lifespan): el modelo cargado antes de la primera
    # lectura, para que su primera carga no consuma el tope de inferencia.
    assert get_random_forest_service().modelo_disponible is True

    async def flujo():
        async with api_postgres(dsn) as (cliente, fabrica):
            tecnico = await usuario_con_token(cliente, fabrica, "tecnico.hu22@farmacia.example.org", Rol.TECNICO)
            enviadas = {
                "sin_historial": _payload(30),
                "previa": _payload(25, temperatura_interna=5.02),
                "clasificada": _payload(20, temperatura_interna=5.211, humedad_ambiental=61.9),
                "excursion": _payload(15, temperatura_interna=9.4),
            }
            respuestas = {}
            for nombre, cuerpo in enviadas.items():
                respuesta = await cliente.post("/api/lecturas", json=cuerpo, headers=tecnico)
                assert respuesta.status_code == 201, respuesta.text
                respuestas[nombre] = respuesta.json()
            filas = {}
            async with fabrica() as session:
                for nombre, cuerpo in respuestas.items():
                    filas[nombre] = await session.get(ThermalReadingModel, UUID(cuerpo["id"]))
            return enviadas, respuestas, filas

    return asyncio.run(flujo())


@pytest.fixture(scope="module")
def corrida(dsn):
    return _ejecutar(dsn)


def test_la_lectura_clasificada_guarda_clase_probabilidades_version_y_hora_de_inferencia(corrida):
    _, respuestas, filas = corrida
    fila, cuerpo = filas["clasificada"], respuestas["clasificada"]

    assert fila.estado_inferencia == "completada"
    assert fila.nivel_riesgo in {"normal", "riesgo_preventivo"}
    assert fila.modelo_version == "4.0.0-binario"
    assert fila.inferido_en is not None
    # Probabilidades de las DOS clases binarias, que suman 1, y la confianza
    # es la de la clase elegida.
    assert set(fila.probabilidades_ia) == {"normal", "riesgo_preventivo"}
    assert math.isclose(sum(fila.probabilidades_ia.values()), 1.0, abs_tol=1e-6)
    assert all(0.0 <= p <= 1.0 for p in fila.probabilidades_ia.values())
    if fila.origen_clasificacion == "random_forest":
        assert fila.confianza_ia == pytest.approx(fila.probabilidades_ia[fila.nivel_riesgo], abs=1e-4)
    assert fila.vector_features_ia and fila.vector_features_ia["temperatura_interna"] == pytest.approx(5.211)
    # La API devuelve lo mismo que quedó en la base.
    assert cuerpo["modelo_version"] == fila.modelo_version
    assert cuerpo["estado_inferencia"] == "completada"


def test_la_telemetria_original_queda_intacta_en_cada_lectura(corrida):
    enviadas, _, filas = corrida
    for nombre, enviada in enviadas.items():
        fila = filas[nombre]
        assert fila.device_id == enviada["device_id"], nombre
        assert fila.timestamp == datetime.fromisoformat(enviada["timestamp"]), nombre
        assert fila.temperatura_interna == enviada["temperatura_interna"], nombre
        assert fila.temperatura_ambiental == enviada["temperatura_ambiental"], nombre
        assert fila.humedad_ambiental == enviada["humedad_ambiental"], nombre
        assert fila.apertura_refrigerador is enviada["apertura_refrigerador"], nombre
        assert fila.estado_conectividad == enviada["estado_conectividad"], nombre


@pytest.mark.parametrize("nombre", ["sin_historial", "excursion"])
def test_sin_inferencia_completada_no_se_atribuye_version_de_modelo(corrida, nombre):
    _, respuestas, filas = corrida
    fila = filas[nombre]

    assert fila.estado_inferencia != "completada"
    assert fila.modelo_version is None
    assert fila.inferido_en is None
    assert fila.confianza_ia is None
    assert respuestas[nombre]["modelo_version"] is None
