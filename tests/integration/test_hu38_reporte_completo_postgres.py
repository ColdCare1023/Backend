"""HU-38 sobre PostgreSQL real: un reporte con MÁS de 10.000 lecturas en el
periodo es completo.

En producción el nodo reporta cada 10 s (~8.640 lecturas/día, ~60.000 por
semana). Con el resumen calculado sobre un listado recortado a 10.000 filas,
«Generar reporte» de 7 días decía «Reporte incompleto». Aquí se siembran
12.000 lecturas a 10 s (33 h) y se comprueba que:

- el JSON trae un `resumen` del periodo COMPLETO (totales, mín/máx/media,
  fuera de rango, tiempo en rango, curva) y lo declara completo; solo el
  listado por fila queda recortado y lo dice su propia bandera;
- el PDF no se declara incompleto y sus cifras cubren las 12.000 lecturas;
- el CSV se transmite completo, una fila por lectura.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, update

from src.application.use_cases import exportar_reporte_bpa_pdf
from src.domain.value_objects.rol import Rol
from src.infrastructure.database.models import DeviceModel, ThermalReadingModel
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from tests.api_postgres import api_postgres, usuario_con_token
from tests.postgres import base_migrada

DEV = "ESP32_REPORTE_COMPLETO"
N_LECTURAS = 12_000
CADENCIA_S = 10
SOBRE = range(1000, 1100)  # 100 lecturas a 9,5 °C
BAJO = range(5000, 5050)  # 50 lecturas a 1,0 °C


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


def _temperatura(i: int) -> float:
    if i in SOBRE:
        return 9.5
    if i in BAJO:
        return 1.0
    return 4.0 + (i % 7) * 0.5  # 4,0 … 7,0 °C


async def _sembrar(fabrica) -> datetime:
    fin = datetime.now(tz=timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
    inicio = fin - timedelta(seconds=CADENCIA_S * (N_LECTURAS - 1))
    async with fabrica() as session:
        await SQLAlchemyDeviceRepository(session).obtener_o_crear(DEV)
        # Equipo dado de alta antes de sus lecturas, como en producción.
        await session.execute(
            update(DeviceModel)
            .where(DeviceModel.id == DEV)
            .values(created_at=inicio - timedelta(days=1), intervalo_reporte_segundos=CADENCIA_S)
        )
        filas = []
        for i in range(N_LECTURAS):
            temperatura = _temperatura(i)
            filas.append({
                "device_id": DEV,
                "timestamp": inicio + timedelta(seconds=CADENCIA_S * i),
                "temperatura_interna": temperatura,
                "temperatura_ambiental": 21.0,
                "humedad_ambiental": 55.0,
                "apertura_refrigerador": False,
                "estado_conectividad": "online",
                "time_quality": "synced",
                "origen": "dispositivo",
                "boot_id": 1,
                "seq_no": i,
                "riesgo_efectivo": "normal" if 2.0 <= temperatura <= 8.0 else "excursion_critica",
            })
        for lote in range(0, len(filas), 2000):
            await session.execute(insert(ThermalReadingModel), filas[lote:lote + 2000])
        await session.commit()
    return fin


def _periodo(fin: datetime) -> dict:
    return {
        "fecha_desde": (fin - timedelta(days=2)).isoformat(),
        "fecha_hasta": (fin + timedelta(minutes=5)).isoformat(),
        "device_id": DEV,
    }


async def test_reporte_de_mas_de_10000_lecturas_es_completo(dsn, monkeypatch):
    capturado: dict = {}

    def generar_falso(self, **kwargs):
        capturado.update(kwargs)
        return b"%PDF-1.4 falso"

    monkeypatch.setattr(exportar_reporte_bpa_pdf.GeneradorReporteBPAPDF, "generar", generar_falso)

    async with api_postgres(dsn) as (cliente, fabrica):
        fin = await _sembrar(fabrica)
        cabecera = await usuario_con_token(cliente, fabrica, "farma.completo@farmacia.example.org", Rol.FARMACEUTICO)

        # ── JSON: resumen completo ───────────────────────────────────────
        r = await cliente.get("/api/reportes/bpa", params=_periodo(fin), headers=cabecera)
        assert r.status_code == 200, r.text
        cuerpo = r.json()
        resumen = cuerpo["resumen"]
        assert cuerpo["resumen_completo"] is True
        assert resumen["completo"] is True
        assert resumen["total_lecturas"] == N_LECTURAS
        assert resumen["lecturas_con_temperatura"] == N_LECTURAS
        assert resumen["lecturas_fuera_rango"] == len(SOBRE) + len(BAJO)
        assert resumen["lecturas_sobre_rango"] == len(SOBRE)
        assert resumen["lecturas_bajo_rango"] == len(BAJO)
        assert resumen["temp_minima"] == 1.0
        assert resumen["temp_maxima"] == 9.5
        esperado = sum(_temperatura(i) for i in range(N_LECTURAS)) / N_LECTURAS
        assert resumen["temp_promedio"] == pytest.approx(esperado, abs=0.001)
        # Tiempo ponderado: cada lectura cubre los 10 s hasta la siguiente.
        tiempo = resumen["tiempo"]
        assert tiempo["fuera_segundos"] == pytest.approx((len(SOBRE) + len(BAJO)) * CADENCIA_S)
        assert tiempo["en_rango_segundos"] == pytest.approx(
            (N_LECTURAS - len(SOBRE) - len(BAJO)) * CADENCIA_S, abs=CADENCIA_S * 3
        )
        # La curva agrega TODAS las lecturas.
        assert sum(p["lecturas"] for p in resumen["serie"]["puntos"]) == N_LECTURAS
        assert len(resumen["serie"]["puntos"]) <= 130
        assert [e["total_lecturas"] for e in resumen["por_equipo"]] == [N_LECTURAS]
        assert resumen["brechas"] is not None
        # Solo el listado por fila se recorta, y lo declara su propia bandera.
        assert cuerpo["lecturas_truncadas"] is True
        assert len(cuerpo["lecturas"]) == cuerpo["limite_por_coleccion"] == 10_000

        # ── PDF: no se declara incompleto ────────────────────────────────
        r = await cliente.get("/api/reportes/bpa/pdf", params=_periodo(fin), headers=cabecera)
        assert r.status_code == 200, r.text
        assert capturado["truncamiento"]["truncado"] is False
        estadisticas = capturado["estadisticas"]
        assert estadisticas["total_lecturas"] == N_LECTURAS
        assert estadisticas["lecturas_fuera_rango"] == len(SOBRE) + len(BAJO)
        assert estadisticas["temp_minima"] == 1.0 and estadisticas["temp_maxima"] == 9.5
        # Resumen diario: los días del periodo suman todas las lecturas.
        assert sum(d["lecturas"] for d in capturado["resumen_diario"]) == N_LECTURAS
        assert sum(d["fuera_de_rango"] for d in capturado["resumen_diario"]) == len(SOBRE) + len(BAJO)
        # El PDF lista una muestra pequeña; ya no carga 10.000 filas.
        assert len(capturado["lecturas"]) <= 250

        # ── CSV: completo, transmitido por lotes ─────────────────────────
        r = await cliente.get("/api/reportes/bpa/csv", params=_periodo(fin), headers=cabecera)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        assert "parcial" not in r.headers["content-disposition"]
        lineas = r.content.decode("utf-8-sig").split("\r\n")
        filas = [linea for linea in lineas[1:] if linea.startswith(("20", "19"))]
        assert len(filas) == N_LECTURAS
