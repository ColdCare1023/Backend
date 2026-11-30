"""HU-46 (gobierno y versionado del modelo IA) y HU-47 (consulta de
trazabilidad de la inferencia) del backlog de 51 HU finales."""

from datetime import datetime, timedelta, timezone

from src.infrastructure.ai.random_forest_service import RandomForestRiesgoService, get_random_forest_service
from tests.conftest import auth_header

DEVICE_ID = "FARM-HU46-01"
# HU-16 esc. 4: solo se activa la versión cuyo hash es el del artefacto desplegado.
HASH_VALIDO = RandomForestRiesgoService().hash_artefacto()


def _version_payload(**overrides) -> dict:
    base = {
        "version": "3.1.0-test",
        "model_hash": HASH_VALIDO,
        "feature_schema_version": "1",
        "dataset_version": "dataset-2026-08",
        "scikit_learn_version": "1.5.0",
        "python_version": "3.12.0",
        "trained_at": "2026-08-01T00:00:00Z",
        # HU-46: evidencia de evaluación que exige la activación.
        "horizonte_min": 30,
        "metricas": _METRICAS_QUE_CUMPLEN,
        "particiones": {"entrenamiento": "2024-09-01/2024-09-05", "prueba": "2024-09-09/2024-09-12",
                        "separacion_min": 30},
    }
    base.update(overrides)
    return base


_METRICAS_QUE_CUMPLEN = {
    "f1_macro": 0.88, "incidentes_evaluables": 12, "sensibilidad_incidente": 0.92,
    "ic95_inferior_sensibilidad": 0.62, "falsas_alarmas_por_dia_sensor": 1.1,
    "mediana_anticipacion_min": 9.0, "ap_random_forest": 0.71, "ap_mejor_baseline": 0.55,
}


def test_activar_sin_metricas_se_bloquea(client, token_admin):
    client.post(
        "/api/ia/modelo/versiones",
        json=_version_payload(metricas=None, particiones=None, horizonte_min=None),
        headers=auth_header(token_admin),
    )
    respuesta = client.post("/api/ia/modelo/versiones/3.1.0-test/activar", headers=auth_header(token_admin))

    assert respuesta.status_code == 409
    assert "horizonte" in respuesta.json()["detail"] and "particiones" in respuesta.json()["detail"]
    version = client.get("/api/ia/modelo/versiones", headers=auth_header(token_admin)).json()[0]
    assert version["activa"] is False and version["activable"] is False


def test_activar_si_no_cumple_el_criterio_principal_se_bloquea(client, token_admin):
    malas = {**_METRICAS_QUE_CUMPLEN, "incidentes_evaluables": 5}  # 5 incidentes: no concluyente
    client.post("/api/ia/modelo/versiones", json=_version_payload(metricas=malas), headers=auth_header(token_admin))

    respuesta = client.post("/api/ia/modelo/versiones/3.1.0-test/activar", headers=auth_header(token_admin))
    assert respuesta.status_code == 409
    assert "no cumple el criterio principal (por_incidente)" in respuesta.json()["detail"]


def test_la_respuesta_reporta_los_dos_juegos_de_criterios(client, token_admin):
    cuerpo = client.post(
        "/api/ia/modelo/versiones", json=_version_payload(metricas={**_METRICAS_QUE_CUMPLEN, "f1_macro": 0.7}),
        headers=auth_header(token_admin),
    ).json()

    assert cuerpo["evaluacion_criterios"]["f1"]["cumple"] is False
    assert cuerpo["evaluacion_criterios"]["por_incidente"]["cumple"] is True
    assert cuerpo["criterio_principal"] == "por_incidente" and cuerpo["activable"] is True


def test_separacion_menor_que_h_bloquea(client, token_admin):
    particiones = {"entrenamiento": "a", "prueba": "b", "separacion_min": 10}
    client.post(
        "/api/ia/modelo/versiones", json=_version_payload(particiones=particiones), headers=auth_header(token_admin)
    )
    respuesta = client.post("/api/ia/modelo/versiones/3.1.0-test/activar", headers=auth_header(token_admin))
    assert respuesta.status_code == 409 and "menor que H" in respuesta.json()["detail"]


def test_registrar_version_no_la_activa(client, token_admin):
    respuesta = client.post(
        "/api/ia/modelo/versiones", json=_version_payload(), headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 201
    cuerpo = respuesta.json()
    assert cuerpo["version"] == "3.1.0-test"
    assert cuerpo["activa"] is False


def test_registrar_version_duplicada_es_conflicto(client, token_admin):
    client.post("/api/ia/modelo/versiones", json=_version_payload(), headers=auth_header(token_admin))
    respuesta = client.post(
        "/api/ia/modelo/versiones", json=_version_payload(), headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 409


def test_activar_version_no_registrada_se_rechaza(client, token_admin):
    respuesta = client.post(
        "/api/ia/modelo/versiones/no-existe-9.9.9/activar", headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 404


def test_activar_version_registrada_la_marca_activa(client, token_admin):
    client.post("/api/ia/modelo/versiones", json=_version_payload(), headers=auth_header(token_admin))

    respuesta = client.post(
        "/api/ia/modelo/versiones/3.1.0-test/activar", headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 200
    assert respuesta.json()["activa"] is True
    assert respuesta.json()["activada_en"] is not None


def test_activar_una_version_desactiva_la_anterior(client, token_admin):
    client.post(
        "/api/ia/modelo/versiones",
        json=_version_payload(version="3.1.0-test"),
        headers=auth_header(token_admin),
    )
    client.post(
        "/api/ia/modelo/versiones",
        json=_version_payload(version="3.2.0-test"),
        headers=auth_header(token_admin),
    )
    client.post("/api/ia/modelo/versiones/3.1.0-test/activar", headers=auth_header(token_admin))
    client.post("/api/ia/modelo/versiones/3.2.0-test/activar", headers=auth_header(token_admin))

    versiones = {
        v["version"]: v
        for v in client.get("/api/ia/modelo/versiones", headers=auth_header(token_admin)).json()
    }
    assert versiones["3.1.0-test"]["activa"] is False
    assert versiones["3.1.0-test"]["desactivada_en"] is not None
    assert versiones["3.2.0-test"]["activa"] is True


def test_no_admin_no_puede_registrar_version(client, token_farmaceutico):
    respuesta = client.post(
        "/api/ia/modelo/versiones", json=_version_payload(), headers=auth_header(token_farmaceutico)
    )
    assert respuesta.status_code == 403


def test_registro_y_activacion_quedan_encadenados(client, token_admin):
    client.post("/api/ia/modelo/versiones", json=_version_payload(), headers=auth_header(token_admin))
    client.post("/api/ia/modelo/versiones/3.1.0-test/activar", headers=auth_header(token_admin))

    trazabilidad = client.get("/api/trazabilidad", headers=auth_header(token_admin)).json()
    tipos = [r["tipo_evento"] for r in trazabilidad]
    assert "MODELO_IA_VERSION_REGISTRADA" in tipos
    assert "MODELO_IA_VERSION_ACTIVADA" in tipos


def test_consultar_inferencia_de_lectura_devuelve_evidencia(client, token_tecnico, token_farmaceutico):
    # Como el arranque real (HU-16 esc. 1, lifespan): el modelo se carga antes
    # de la primera lectura. Sin esto, la primera carga (≈0,3 s en reposo)
    # podía vencer el tope de inferencia (IA_INFERENCIA_TIMEOUT_S=1 s) con la
    # suite completa en marcha y la lectura quedaba `fallida`.
    assert get_random_forest_service().modelo_disponible is True
    # Dos lecturas previas para que la tercera SÍ tenga inferencia completa.
    # Relativas a "ahora": el backend rechaza lecturas de más de 48 h, así que
    # una fecha fija hacía fallar la prueba dos días después de escribirla.
    base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=20)
    for minutos, temp in ((10, 5.0), (5, 5.0)):
        client.post(
            "/api/lecturas",
            json={
                "device_id": DEVICE_ID,
                "timestamp": (base + timedelta(minutes=minutos)).isoformat(),
                "temperatura_interna": temp,
                "temperatura_ambiental": 21.0,
                "humedad_ambiental": 55.0,
                "apertura_refrigerador": False,
                "estado_conectividad": "online",
            },
            headers=auth_header(token_tecnico),
        )
    tercera = client.post(
        "/api/lecturas",
        json={
            "device_id": DEVICE_ID,
            "timestamp": (base + timedelta(minutes=15)).isoformat(),
            "temperatura_interna": 5.0,
            "temperatura_ambiental": 21.0,
            "humedad_ambiental": 55.0,
            "apertura_refrigerador": False,
            "estado_conectividad": "online",
        },
        headers=auth_header(token_tecnico),
    ).json()

    respuesta = client.get(
        f"/api/ia/inferencia/{tercera['id']}", headers=auth_header(token_farmaceutico)
    )
    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert cuerpo["lectura_id"] == tercera["id"]
    assert cuerpo["device_id"] == DEVICE_ID
    # B-13: el panel de evidencia muestra también el riesgo efectivo.
    assert cuerpo["excursion_confirmada"] is False
    assert cuerpo["riesgo_efectivo"] == tercera["riesgo_efectivo"]
    assert cuerpo["estado_inferencia"] == tercera["estado_inferencia"]
    assert cuerpo["ia_experimental"] is tercera["ia_experimental"]
    # HU-47 esc. 1, sin condiciones: el artefacto legado del repositorio se
    # carga en las pruebas (metadata externa), así que la evidencia completa
    # tiene que estar: versión, vector de entrada, probabilidades de AMBAS
    # clases binarias, clasificación final y hora de la inferencia.
    assert cuerpo["estado_inferencia"] == "completada"
    assert cuerpo["modelo_version"] == "4.0.0-binario"
    probabilidades = cuerpo["probabilidades_por_clase"]
    assert set(probabilidades) == {"normal", "riesgo_preventivo"}
    assert abs(sum(probabilidades.values()) - 1.0) < 1e-6
    assert cuerpo["vector_features"]["temperatura_interna"] == 5.0
    assert cuerpo["clasificacion_final"] in {"normal", "riesgo_preventivo"}
    assert cuerpo["timestamp_inferencia"] is not None


def test_inferencia_de_una_excursion_confirmada_la_muestra_aparte_y_no_como_probabilidad(
    client, token_tecnico, token_farmaceutico
):
    """HU-47 esc. 1: `excursion_critica` sale de la regla determinista 2-8 °C
    como resultado independiente; nunca aparece como clase ni probabilidad
    del modelo, ni se le atribuye una versión de modelo."""
    base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=20)
    lectura = {
        "device_id": DEVICE_ID, "temperatura_ambiental": 21.0, "humedad_ambiental": 55.0,
        "apertura_refrigerador": False, "estado_conectividad": "online",
    }
    for minutos in (5, 10):
        client.post(
            "/api/lecturas",
            json={**lectura, "timestamp": (base + timedelta(minutes=minutos)).isoformat(), "temperatura_interna": 5.0},
            headers=auth_header(token_tecnico),
        )
    excursion = client.post(
        "/api/lecturas",
        json={**lectura, "timestamp": (base + timedelta(minutes=15)).isoformat(), "temperatura_interna": 9.6},
        headers=auth_header(token_tecnico),
    ).json()

    cuerpo = client.get(f"/api/ia/inferencia/{excursion['id']}", headers=auth_header(token_farmaceutico)).json()

    assert cuerpo["excursion_confirmada"] is True
    assert cuerpo["riesgo_efectivo"] == "excursion_critica"
    # La regla decidió: no hay inferencia de modelo que mostrar como tal.
    assert cuerpo["estado_inferencia"] != "completada"
    assert cuerpo["modelo_version"] is None
    assert cuerpo["confianza"] is None
    assert "excursion_critica" not in (cuerpo["probabilidades_por_clase"] or {})


def test_consultar_inferencia_de_lectura_inexistente_da_404(client, token_farmaceutico):
    respuesta = client.get(
        "/api/ia/inferencia/00000000-0000-0000-0000-000000000000",
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == 404


def test_consultar_inferencia_no_es_de_escritura(client, token_farmaceutico):
    """HU-47 criterio 3: no existe ningún verbo de escritura para este
    recurso — se comprueba negativamente contra el esquema OpenAPI."""
    esquema = client.get("/openapi.json").json()
    ruta = esquema["paths"].get("/api/ia/inferencia/{lectura_id}", {})
    assert set(ruta.keys()) == {"get"}
