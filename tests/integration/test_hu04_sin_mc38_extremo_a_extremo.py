"""HU-04 esc. 4: dispositivo sin MC-38 de extremo a extremo.

Telemetría v1 con mc38_status=not_installed y door_open=null por la ingesta
MQTT real (`_procesar_lectura_mqtt`): la captura térmica, el ACK MQTT, la
regla 2-8 °C y lo que muestra el dashboard (API de lecturas y alertas) no se
ven afectados; el legado (que no requiere puerta) sigue clasificando; y el
modelo preventivo que usa la puerta (`termico_puerta`) registra el estado
explícito NO_APLICA_SIN_PUERTA en vez de fallar o quedar como «historial
insuficiente» (decisión provisional R5, pendiente de ratificar con el asesor).
"""

from datetime import timedelta

import numpy as np
import pytest
import sklearn
from sklearn.ensemble import RandomForestClassifier
from sqlalchemy import select

from src.infrastructure.ai.prediccion_preventiva import registro
from src.infrastructure.ai.prediccion_preventiva.configuracion import (
    CALIDAD_NO_APLICA_SIN_PUERTA,
    ConfiguracionPreventiva,
)
from src.infrastructure.ai.prediccion_preventiva.features import CONJUNTO_TERMICO_PUERTA, nombres_features
from src.infrastructure.ai.prediccion_preventiva.servicio import MODO_SOMBRA, ServicioPrediccionPreventiva
from src.infrastructure.database.models import PrediccionPreventivaModel, ThermalReadingModel
from src.interface import main
from tests.conftest import auth_header
from tests.integration.test_hu22_estados_sensor import DEV, _ahora, _enviar, _v1, ingesta  # noqa: F401

VERSION = "rf-puerta-hu04-1.0.0"
CONFIG = ConfiguracionPreventiva()


def _modelo_con_puerta(raiz) -> None:
    nombres = nombres_features(CONFIG, CONJUNTO_TERMICO_PUERTA)
    rng = np.random.default_rng(0)
    x = rng.normal(0, 1, (200, len(nombres)))
    modelo = RandomForestClassifier(n_estimators=5, random_state=0).fit(x, (x[:, 0] > 0).astype(int))
    registro.registrar(modelo, {
        "version": VERSION, "estado": "EXPERIMENTAL", "conjunto_features": CONJUNTO_TERMICO_PUERTA,
        "features": nombres, "configuracion": CONFIG.como_dict(), "umbral_decision": 0.5,
        "puntuacion_calibrada": False, "versiones": {"scikit_learn": sklearn.__version__},
    }, raiz)


@pytest.fixture
def preventivo_con_puerta(tmp_path, monkeypatch, ingesta):  # noqa: F811
    _modelo_con_puerta(tmp_path)
    servicio = ServicioPrediccionPreventiva(MODO_SOMBRA, VERSION, raiz=tmp_path)
    assert servicio.disponible
    monkeypatch.setattr(main, "obtener_servicio_preventivo", lambda *a, **k: servicio)
    return ingesta


def _captura(minutos_atras: int) -> str:
    return (_ahora() - timedelta(minutes=minutos_atras)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _serie_sin_mc38(n: int, boot_id: int = 404) -> list[dict]:
    acks = []
    for seq_no in range(1, n + 1):
        acks.append(await _enviar(_v1("telemetria_sin_mc38", boot_id=boot_id, seq_no=seq_no, captured_at=_captura(n + 1 - seq_no))))
    return acks


async def _filas(fabrica) -> list[ThermalReadingModel]:
    async with fabrica() as session:
        return (
            await session.execute(
                select(ThermalReadingModel).where(ThermalReadingModel.device_id == DEV).order_by(ThermalReadingModel.seq_no)
            )
        ).scalars().all()


async def _predicciones(fabrica) -> list[PrediccionPreventivaModel]:
    async with fabrica() as session:
        return (
            await session.execute(select(PrediccionPreventivaModel).where(PrediccionPreventivaModel.device_id == DEV))
        ).scalars().all()


async def test_sin_mc38_captura_mqtt_regla_ia_y_dashboard(preventivo_con_puerta, client, token_farmaceutico):
    fabrica = preventivo_con_puerta
    acks = await _serie_sin_mc38(6)

    # MQTT: todas confirmadas con su ACK.
    assert [a["status"] for a in acks] == ["committed"] * 6

    # Captura térmica intacta; puerta null y estado del MC-38 explícito.
    filas = await _filas(fabrica)
    assert len(filas) == 6
    assert all(f.temperatura_interna == 4.25 and f.temperatura_ambiental == 21.10 for f in filas)
    assert all(f.apertura_refrigerador is None and f.mc38_status == "not_installed" for f in filas)

    # IA: el legado (no requiere puerta) sigue clasificando con historial.
    assert filas[-1].estado_inferencia == "completada"
    assert filas[-1].origen_clasificacion == "random_forest"

    # IA preventiva: estado explícito y documentado, sin clase inventada.
    preds = await _predicciones(fabrica)
    assert len(preds) == 6
    assert {p.estado for p in preds} == {CALIDAD_NO_APLICA_SIN_PUERTA}
    assert all(p.clase is None and p.puntuacion is None for p in preds)
    assert all(p.motivo == "dispositivo_sin_mc38" for p in preds)

    # Dashboard: la API de lecturas las muestra con la puerta «sin sensor».
    lecturas = client.get("/api/lecturas", params={"device_id": DEV}, headers=auth_header(token_farmaceutico))
    assert lecturas.status_code == 200
    cuerpo = lecturas.json()
    assert len(cuerpo) == 6
    assert all(lectura["apertura_refrigerador"] is None and lectura["mc38_status"] == "not_installed" for lectura in cuerpo)

    # Evidencia por lectura: la predicción preventiva con su estado explícito.
    evidencia = client.get(f"/api/ia/inferencia/{filas[-1].id}", headers=auth_header(token_farmaceutico)).json()
    assert evidencia["prediccion_preventiva"]["estado"] == CALIDAD_NO_APLICA_SIN_PUERTA


async def test_sin_mc38_la_regla_2_8_abre_la_excursion(preventivo_con_puerta, client, token_farmaceutico):
    fabrica = preventivo_con_puerta
    await _serie_sin_mc38(3, boot_id=405)
    ack = await _enviar(_v1("telemetria_sin_mc38", boot_id=405, seq_no=4, captured_at=_captura(0), temp_ds18b20=9.4))
    assert ack["status"] == "committed"

    fila = (await _filas(fabrica))[-1]
    assert fila.excursion_confirmada is True and fila.apertura_refrigerador is None

    alertas = client.get("/api/alertas", params={"device_id": DEV}, headers=auth_header(token_farmaceutico)).json()
    assert len(alertas) == 1 and alertas[0]["nivel_riesgo"] == "excursion_critica"
    assert alertas[0]["estado"] == "pendiente"
