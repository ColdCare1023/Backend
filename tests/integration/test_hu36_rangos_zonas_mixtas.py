"""HU-36 esc. 3: el rango temporal se valida en FastAPI aunque la llamada
directa mezcle una fecha sin zona y otra con zona.

Sin normalizar, `desde > hasta` entre un datetime naive y uno aware lanza
TypeError (HTTP 500) en vez de la validación 422. Sin zona se interpreta como
UTC, igual que `normalizar_rango` de /api/lecturas/serie."""

import pytest

from tests.conftest import auth_header

NAIVE_POSTERIOR = "2026-09-02T00:00:00"
AWARE_ANTERIOR = "2026-09-01T00:00:00Z"
NAIVE_ANTERIOR = "2026-09-01T00:00:00"
AWARE_POSTERIOR = "2026-09-02T00:00:00-05:00"


@pytest.mark.parametrize(
    ("desde", "hasta", "esperado"),
    [
        (NAIVE_POSTERIOR, AWARE_ANTERIOR, 422),
        (AWARE_POSTERIOR, NAIVE_ANTERIOR, 422),
        (NAIVE_ANTERIOR, AWARE_POSTERIOR, 200),
        # Mismo instante: 2026-09-01T05:00Z expresado en Lima y sin zona (UTC).
        ("2026-09-01T00:00:00-05:00", "2026-09-01T05:00:00", 200),
    ],
    ids=["invertido_naive_aware", "invertido_aware_naive", "valido_naive_aware", "mismo_instante"],
)
def test_historial_con_zonas_mixtas(client, token_tecnico, desde, hasta, esperado):
    respuesta = client.get(
        "/api/lecturas", params={"desde": desde, "hasta": hasta}, headers=auth_header(token_tecnico)
    )
    assert respuesta.status_code == esperado
    if esperado == 422:
        assert respuesta.json()["detail"] == "desde no puede ser posterior a hasta"


def test_historial_compara_el_instante_no_la_hora_de_pared(client, token_tecnico):
    """01:00-05:00 es 06:00Z, posterior a 05:30 sin zona (UTC): rango invertido."""
    respuesta = client.get(
        "/api/lecturas",
        params={"desde": "2026-09-01T01:00:00-05:00", "hasta": "2026-09-01T05:30:00"},
        headers=auth_header(token_tecnico),
    )
    assert respuesta.status_code == 422


@pytest.mark.parametrize(
    ("desde", "hasta", "esperado"),
    [(NAIVE_POSTERIOR, AWARE_ANTERIOR, 422), (NAIVE_ANTERIOR, AWARE_POSTERIOR, 200)],
    ids=["invertido", "valido"],
)
def test_reporte_bpa_con_zonas_mixtas(client, token_farmaceutico, desde, hasta, esperado):
    respuesta = client.get(
        "/api/reportes/bpa",
        params={"fecha_desde": desde, "fecha_hasta": hasta},
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == esperado


def test_reporte_bpa_con_zonas_mixtas_aplica_el_tope_de_dias(client, token_farmaceutico):
    respuesta = client.get(
        "/api/reportes/bpa",
        params={"fecha_desde": "2020-01-01T00:00:00", "fecha_hasta": AWARE_POSTERIOR},
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == 422
    assert "no puede superar" in respuesta.json()["detail"]


def test_reporte_bpa_pdf_con_rango_invertido_de_zonas_mixtas(client, token_farmaceutico):
    respuesta = client.get(
        "/api/reportes/bpa/pdf",
        params={"fecha_desde": NAIVE_POSTERIOR, "fecha_hasta": AWARE_ANTERIOR},
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == 422


@pytest.mark.parametrize(
    ("desde", "hasta", "esperado"),
    [(NAIVE_POSTERIOR, AWARE_ANTERIOR, 422), (NAIVE_ANTERIOR, AWARE_POSTERIOR, 200)],
    ids=["invertido", "valido"],
)
def test_verificacion_por_dispositivo_con_zonas_mixtas(client, token_auditor, desde, hasta, esperado):
    respuesta = client.get(
        "/api/trazabilidad/verificar-dispositivo",
        params={"device_id": "ESP32_ZONAS_01", "desde": desde, "hasta": hasta},
        headers=auth_header(token_auditor),
    )
    assert respuesta.status_code == esperado


@pytest.mark.parametrize("ruta", ["/api/auditoria", "/api/trazabilidad"])
def test_listados_con_zonas_mixtas_no_fallan(client, token_auditor, ruta):
    """Estos listados no comparan el rango en Python: con zonas mixtas
    responden 200 (no 500)."""
    respuesta = client.get(
        ruta, params={"desde": NAIVE_ANTERIOR, "hasta": AWARE_POSTERIOR}, headers=auth_header(token_auditor)
    )
    assert respuesta.status_code == 200
