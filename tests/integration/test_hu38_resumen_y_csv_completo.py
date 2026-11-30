"""HU-38: resumen del periodo completo en el JSON y CSV completo por streaming.

El tope de 10.000 filas del JSON solo recorta el listado por fila. Aquí se
rebaja a 3 para no sembrar miles de lecturas en SQLite: el resumen y el CSV
deben seguir cubriendo las 8 lecturas del periodo. La prueba sobre
PostgreSQL con 12.000 lecturas reales está en
test_hu38_reporte_completo_postgres.py."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from src.application.use_cases import exportar_reporte_bpa
from src.infrastructure.database.models import AuditLogModel, ThermalReadingModel
from tests.conftest import auth_header

DEVICE = "FARM-HU38-CSV"
AHORA = datetime.now(tz=timezone.utc).replace(microsecond=0)
TEMPERATURAS = [5.0, 6.0, 9.5, 10.0, 4.0, 1.0, 5.5]
NODO = 3


def _ingestar(client, token, temperatura: float, minutos_atras: int) -> None:
    respuesta = client.post(
        "/api/lecturas",
        json={
            "device_id": DEVICE,
            "timestamp": (AHORA - timedelta(minutes=minutos_atras)).isoformat(),
            "temperatura_interna": temperatura,
            "temperatura_ambiental": 21.0,
            "humedad_ambiental": 50.0,
            "apertura_refrigerador": False,
            "estado_conectividad": "online",
        },
        headers=auth_header(token),
    )
    assert respuesta.status_code == 201, respuesta.text


def _periodo() -> dict:
    return {
        "fecha_desde": (AHORA - timedelta(hours=2)).isoformat(),
        "fecha_hasta": (AHORA + timedelta(minutes=1)).isoformat(),
        "device_id": DEVICE,
    }


def _sembrar(client, token_tecnico) -> list[float]:
    temperaturas = list(TEMPERATURAS)
    for i, temperatura in enumerate(temperaturas):
        _ingestar(client, token_tecnico, temperatura, minutos_atras=70 - i * 5)
    return temperaturas


async def test_el_resumen_del_json_cubre_todo_el_periodo_aunque_el_listado_se_recorte(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    temperaturas = _sembrar(client, token_tecnico)
    async with db_session_factory() as session:  # lecturas del nodo (las del API son manuales)
        for i in range(NODO):
            session.add(ThermalReadingModel(
                device_id=DEVICE, timestamp=AHORA - timedelta(minutes=30 - i), temperatura_interna=5.0,
                estado_conectividad="online", apertura_refrigerador=False, riesgo_efectivo="normal",
                origen="dispositivo", time_quality="synced",
            ))
        await session.commit()
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 3)

    cuerpo = client.get("/api/reportes/bpa", params=_periodo(), headers=auth_header(token_farmaceutico)).json()

    assert cuerpo["lecturas_truncadas"] is True and len(cuerpo["lecturas"]) == 3
    assert cuerpo["resumen_completo"] is True
    resumen = cuerpo["resumen"]
    assert resumen["total_lecturas"] == len(temperaturas) + NODO
    assert resumen["lecturas_fuera_rango"] == 3
    assert resumen["lecturas_bajo_rango"] == 1 and resumen["lecturas_sobre_rango"] == 2
    assert resumen["temp_minima"] == 1.0 and resumen["temp_maxima"] == 10.0
    assert resumen["total_alertas"] == sum(resumen["alertas_por_nivel"].values()) >= 1
    assert resumen["total_registros_trazabilidad"] >= len(temperaturas)
    # La curva es la del nodo (como Historial): las lecturas manuales cuentan
    # en los totales, no en la serie.
    assert sum(p["lecturas"] for p in resumen["serie"]["puntos"]) == NODO == resumen["total_lecturas"] - 7
    assert resumen["brechas"] is not None and resumen["incidentes"] is not None
    assert resumen["acciones_correctivas"] == 0
    tiempo = resumen["tiempo"]
    # Tiempo ponderado sobre las lecturas del nodo: 3 seguidas, 1 min cada una.
    assert tiempo["en_rango_segundos"] > 0 and tiempo["fuera_segundos"] == 0
    assert tiempo["sin_datos_segundos"] >= 0


async def test_el_csv_lleva_todas_las_lecturas_y_alertas_y_queda_auditado(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    temperaturas = _sembrar(client, token_tecnico)
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 3)

    respuesta = client.get(
        "/api/reportes/bpa/csv",
        params={**_periodo(), "zona": "America/Lima"},
        headers=auth_header(token_farmaceutico),
    )

    assert respuesta.status_code == 200, respuesta.text
    assert respuesta.headers["content-type"].startswith("text/csv")
    assert respuesta.headers["content-disposition"].endswith('.csv"')
    lineas = respuesta.content.decode("utf-8").split("\r\n")
    assert lineas[0].startswith("﻿Fecha y hora;Equipo;Temp. interna (°C)")
    filas = lineas[1:lineas.index("")]  # sección de lecturas, antes de la de alertas
    assert len(filas) == len(temperaturas)  # ninguna recortada
    # Orden cronológico y hora local pedida (Lima, UTC-5).
    primera = (AHORA - timedelta(minutes=70)).astimezone(timezone(timedelta(hours=-5)))
    assert filas[0].startswith(primera.strftime("%Y-%m-%d %H:%M:%S") + f";{DEVICE};5.0;21.0;50;Cerrada")
    assert "Alertas del periodo" in lineas
    async with db_session_factory() as session:
        acciones = (await session.execute(select(AuditLogModel.accion))).scalars().all()
    assert "EXPORTAR_REPORTE_BPA_CSV" in acciones


async def test_el_csv_en_ingles_y_solo_para_roles_del_reporte(
    client, token_tecnico, token_auditor
):
    _sembrar(client, token_tecnico)
    en = client.get("/api/reportes/bpa/csv", params={**_periodo(), "idioma": "en"}, headers=auth_header(token_auditor))
    assert en.status_code == 200
    assert en.content.decode("utf-8").startswith("﻿Date & time;Device;")
    prohibido = client.get("/api/reportes/bpa/csv", params=_periodo(), headers=auth_header(token_tecnico))
    assert prohibido.status_code == 403


def test_el_csv_neutraliza_formulas():
    from src.application.use_cases.exportar_reporte_bpa_csv import texto_csv

    assert texto_csv("=1+1") == "'=1+1"
    assert texto_csv("FARM;01") == '"FARM;01"'
    assert texto_csv("Normal") == "Normal"
