"""HU-38 esc. 3: con un volumen alto, el PDF pagina o resume sin omitir los
eventos operativos relevantes del periodo.

Las excursiones críticas ya se recuperaban todas aunque el detalle se
recortara. Faltaban los eventos que explican los periodos sin registro: los
incidentes operativos (SIN_DATOS, falla de sensor), las lecturas con el sensor
en falla, los episodios de buffer saturado y las brechas de la serie. Cada uno
se consulta sin tope propio (como `listar_por_nivel` para las críticas) y las
cantidades sembradas superan a propósito los topes de las vistas en vivo: 100
incidentes (`/api/dispositivos/incidentes`), 200 episodios y 500 brechas
(`consultar_serie_termica`). El tope de 10 000 del detalle se rebaja para no
insertar 10 001 lecturas, igual que en `test_reporte_truncamiento.py`.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from src.application.use_cases import exportar_reporte_bpa
from src.application.use_cases.consultar_serie_termica import CAUSA_BUFFER_AGOTADO, MAX_BRECHAS
from src.application.use_cases.exportar_reporte_bpa_pdf import ExportarReporteBPAPDFUseCase
from src.application.use_cases.verificar_integridad_registro import VerificarIntegridadRegistroUseCase
from src.infrastructure.database.models import (
    DeviceModel,
    EpisodioBufferSaturadoModel,
    IncidenteOperativoModel,
    ThermalReadingModel,
    TraceabilityRecordModel,
)
from src.infrastructure.database.repositories.accion_correctiva_repository import (
    SQLAlchemyAccionCorrectivaRepository,
)
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.checklist_repository import SQLAlchemyChecklistRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.estado_nodo_repository import SQLAlchemyEstadoNodoRepository
from src.infrastructure.database.repositories.incidente_repository import SQLAlchemyIncidenteRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.reporte_repository import SQLAlchemyReporteRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.infrastructure.pdf import generador_pdf
from src.infrastructure.pdf.generador_pdf import GeneradorReporteBPAPDF
from tests.conftest import auth_header

DEVICE = "FARM-HU38-EV-01"
AHORA = datetime.now(tz=timezone.utc).replace(microsecond=0)
INICIO_SERIE = AHORA - timedelta(hours=10)
# Fin del periodo posterior al reloj real aunque la suite tarde en llegar a
# esta prueba (AHORA se fija al importar): la brecha final queda «en curso».
HASTA_FUTURO = AHORA + timedelta(days=1)

# Volumen sembrado: por encima de los topes de las vistas en vivo.
LECTURAS = 521  # una por minuto: 520 brechas internas (umbral 3 x 10 s)
SIN_DATOS = 150
EPISODIOS_BUFFER = 250


class _GeneradorEspia:
    """Captura lo que el caso de uso entrega al maquetador."""

    def __init__(self) -> None:
        self.datos: dict = {}

    def generar(self, **datos) -> bytes:
        self.datos = datos
        return b"%PDF-1.4"


def _textos(flowables) -> str:
    salida = []
    for f in flowables:
        for fila in getattr(f, "_cellvalues", []):
            salida.extend(getattr(c, "text", str(c)) for c in fila)
        if hasattr(f, "text"):
            salida.append(f.text)
    return " ".join(salida)


def _falla_ds18b20(i: int) -> bool:
    # Pares de lecturas seguidas con el DS18B20 en falla: 130 tramos de 2.
    return i % 4 in (1, 2)


def _alta(client, token_admin) -> None:
    respuesta = client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE, "ubicacion": "Cámara 1", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 201, respuesta.text


async def _sembrar_volumen_alto(fabrica) -> None:
    async with fabrica() as session:
        session.add_all(
            ThermalReadingModel(
                device_id=DEVICE,
                timestamp=INICIO_SERIE + timedelta(minutes=i),
                temperatura_interna=None if _falla_ds18b20(i) else 5.0,
                temperatura_ambiental=21.0,
                humedad_ambiental=None if i % 100 == 7 else 50.0,
                apertura_refrigerador=False,
                estado_conectividad="online",
                boot_id=1,
                seq_no=i + 1,
            )
            for i in range(LECTURAS)
        )
        session.add_all(
            IncidenteOperativoModel(
                device_id=DEVICE, tipo="sin_datos",
                abierto_en=AHORA - timedelta(hours=9) + timedelta(minutes=2 * k),
                ultimo_reporte_en=AHORA - timedelta(hours=9) + timedelta(minutes=2 * k, seconds=-30),
                resuelto_en=AHORA - timedelta(hours=9) + timedelta(minutes=2 * k + 1),
                umbral_segundos=30,
            )
            for k in range(SIN_DATOS)
        )
        # Fuera del periodo: no debe aparecer.
        session.add(IncidenteOperativoModel(
            device_id=DEVICE, tipo="sin_datos", abierto_en=AHORA - timedelta(days=3),
            resuelto_en=AHORA - timedelta(days=3) + timedelta(minutes=5), umbral_segundos=30,
        ))
        # Abierto antes del periodo y aún activo: se solapa con él.
        session.add(IncidenteOperativoModel(
            device_id=DEVICE, tipo="sensor_fault", abierto_en=AHORA - timedelta(days=2),
            ultimo_reporte_en=AHORA - timedelta(days=2), umbral_segundos=0,
        ))
        session.add_all(
            EpisodioBufferSaturadoModel(
                device_id=DEVICE, causa="capacidad_agotada", perdidas=2, abierto=False,
                desde=INICIO_SERIE + timedelta(minutes=k, seconds=10),
                hasta=INICIO_SERIE + timedelta(minutes=k, seconds=40),
                desde_boot_id=1, desde_seq_no=1000 + k,
                registrado_en=AHORA, actualizado_en=AHORA,
            )
            for k in range(EPISODIOS_BUFFER)
        )
        session.add(EpisodioBufferSaturadoModel(
            device_id=DEVICE, causa="capacidad_agotada", perdidas=9, abierto=False,
            desde=AHORA - timedelta(days=5), hasta=AHORA - timedelta(days=5) + timedelta(minutes=1),
            desde_boot_id=1, desde_seq_no=99_999, registrado_en=AHORA, actualizado_en=AHORA,
        ))
        await session.commit()


async def _reporte(fabrica, desde: datetime, hasta: datetime, device_id: str | None = DEVICE) -> dict:
    espia = _GeneradorEspia()
    async with fabrica() as session:
        trazabilidad = SQLAlchemyTrazabilidadRepository(session)
        usuarios = SQLAlchemyUsuarioRepository(session)
        await ExportarReporteBPAPDFUseCase(
            SQLAlchemyLecturaRepository(session),
            SQLAlchemyAlertaRepository(session),
            trazabilidad,
            SQLAlchemyReporteRepository(session),
            SQLAlchemyChecklistRepository(session),
            VerificarIntegridadRegistroUseCase(trazabilidad),
            generador=espia,
            accion_repository=SQLAlchemyAccionCorrectivaRepository(session),
            device_repository=SQLAlchemyDeviceRepository(session),
            incidente_repository=SQLAlchemyIncidenteRepository(session),
            estado_nodo_repository=SQLAlchemyEstadoNodoRepository(session),
        ).execute(
            usuario_id=(await usuarios.obtener_por_email("farmaceutico@farmacia.example.org")).id,
            usuario_nombre="QF",
            fecha_desde=desde,
            fecha_hasta=hasta,
            device_id=device_id,
        )
        await session.rollback()
    return espia.datos


# ── Caso de uso: todos los eventos, sin tope ──────────────────────────────


async def test_hu38_esc3_el_reporte_trae_todos_los_eventos_operativos_con_volumen_alto(
    client, token_admin, token_farmaceutico, db_session_factory, monkeypatch
):
    _alta(client, token_admin)
    await _sembrar_volumen_alto(db_session_factory)
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 3)

    datos = await _reporte(db_session_factory, AHORA - timedelta(days=1), HASTA_FUTURO)

    assert datos["truncamiento"]["lecturas_truncadas"] is True  # el detalle sí se recorta…
    eventos = datos["eventos_operativos"]  # …los eventos operativos no

    sin_datos = [i for i in eventos["incidentes"] if i["tipo"] == "sin_datos"]
    assert len(sin_datos) == SIN_DATOS, "ningún incidente SIN_DATOS del periodo se omite"
    assert all(i["abierto_en"] >= AHORA - timedelta(days=1) for i in sin_datos)
    [sensor] = [i for i in eventos["incidentes"] if i["tipo"] == "sensor_fault"]
    assert sensor["resuelto_en"] is None  # abierto antes del periodo y aún activo

    fallas = [i for i in range(LECTURAS) if _falla_ds18b20(i)]
    [ds] = [r for r in eventos["resumen_fallas_sensor"] if r["sensor"] == "ds18b20"]
    assert ds["lecturas"] == len(fallas) == 260
    assert ds["tramos"] == 130
    assert ds["primera"] == INICIO_SERIE + timedelta(minutes=fallas[0])
    assert ds["ultima"] == INICIO_SERIE + timedelta(minutes=fallas[-1])
    tramos_ds = [t for t in eventos["fallas_sensor"] if t["sensor"] == "ds18b20"]
    assert len(tramos_ds) == 130 and sum(t["lecturas"] for t in tramos_ds) == 260
    assert tramos_ds[0]["desde"] == INICIO_SERIE + timedelta(minutes=1)
    assert tramos_ds[0]["hasta"] == INICIO_SERIE + timedelta(minutes=2)
    [humedad] = [r for r in eventos["resumen_fallas_sensor"] if r["sensor"] == "sht31_humedad"]
    assert humedad["lecturas"] == 6 and humedad["tramos"] == 6

    assert len(eventos["buffer_saturado"]) == EPISODIOS_BUFFER, "más de los 200 de la serie en vivo"
    assert all(e["perdidas"] == 2 for e in eventos["buffer_saturado"])

    brechas = eventos["brechas"]
    assert len(brechas) > MAX_BRECHAS
    internas = [b for b in brechas if not b["abierta"]]
    assert len(internas) == LECTURAS - 1
    assert sum(1 for b in brechas if b["causa"] == CAUSA_BUFFER_AGOTADO) == EPISODIOS_BUFFER
    [en_curso] = [b for b in brechas if b["abierta"]]
    assert en_curso["desde"] == INICIO_SERIE + timedelta(minutes=LECTURAS - 1)


async def test_hu38_esc3_sin_eventos_el_reporte_lo_declara_vacio(
    client, token_admin, token_farmaceutico, db_session_factory
):
    _alta(client, token_admin)

    eventos = (await _reporte(db_session_factory, AHORA - timedelta(hours=1), AHORA))["eventos_operativos"]

    assert eventos["incidentes"] == [] and eventos["buffer_saturado"] == []
    assert eventos["fallas_sensor"] == [] and eventos["resumen_fallas_sensor"] == []
    texto = _textos(GeneradorReporteBPAPDF()._seccion_eventos_operativos(eventos))
    assert "Eventos operativos del período" in texto
    assert "No se registraron incidentes operativos" in texto


DEVICE_MUDO = "FARM-HU38-EV-02"


async def _registrado_hace(fabrica, device_id: str, antiguedad: timedelta) -> None:
    async with fabrica() as session:
        (await session.get(DeviceModel, device_id)).created_at = AHORA - antiguedad
        await session.commit()


async def _sembrar_lecturas(fabrica, device_id: str, inicio: datetime, n: int) -> None:
    async with fabrica() as session:
        session.add_all(
            ThermalReadingModel(
                device_id=device_id, timestamp=inicio + timedelta(seconds=10 * i),
                temperatura_interna=5.0, temperatura_ambiental=21.0, humedad_ambiental=50.0,
                apertura_refrigerador=False, estado_conectividad="online", boot_id=1, seq_no=i + 1,
            )
            for i in range(n)
        )
        await session.commit()


async def test_hu38_esc3_un_equipo_sin_telemetria_en_todo_el_periodo_es_una_brecha(
    client, token_admin, token_farmaceutico, db_session_factory
):
    """HU-38 esc. 3: el nodo registrado que no envió nada en todo el período es
    la brecha más larga posible; el reporte sin dispositivo no puede decir que
    la serie no presenta brechas."""
    _alta(client, token_admin)
    respuesta = client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE_MUDO, "ubicacion": "Cámara 2", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 201, respuesta.text
    await _registrado_hace(db_session_factory, DEVICE, timedelta(hours=12))
    await _registrado_hace(db_session_factory, DEVICE_MUDO, timedelta(hours=12))
    await _sembrar_lecturas(db_session_factory, DEVICE, AHORA - timedelta(hours=12), 6)

    eventos = (
        await _reporte(db_session_factory, AHORA - timedelta(days=1), HASTA_FUTURO, device_id=None)
    )["eventos_operativos"]

    [mudo] = [b for b in eventos["brechas"] if b["device_id"] == DEVICE_MUDO]
    assert mudo["desde"] == AHORA - timedelta(hours=12)  # desde el alta, no desde el inicio del período
    assert mudo["hasta"] >= AHORA and mudo["abierta"] is True  # sigue sin datos
    assert mudo["causa"] == "sin_datos"
    [con_datos] = [b for b in eventos["brechas"] if b["device_id"] == DEVICE]
    assert con_datos["desde"] == AHORA - timedelta(hours=12) + timedelta(seconds=50)  # tras su última lectura
    texto = _textos(GeneradorReporteBPAPDF()._seccion_eventos_operativos(eventos))
    assert "no presenta brechas" not in texto
    assert DEVICE_MUDO in texto


async def test_hu38_esc3_un_nodo_sin_hora_que_reporto_no_es_una_brecha_de_todo_el_periodo(
    client, token_admin, token_farmaceutico, db_session_factory
):
    """HU-38 esc. 3 / HU-07: un nodo sin hora NTP que reportó todo el periodo
    con lecturas `unsynced` aún no reancladas no las ubica en la serie, pero
    sí envió telemetría: el PDF no puede declarar el periodo completo como
    «tramo sin telemetría del nodo» mientras cuenta esas lecturas aparte."""
    _alta(client, token_admin)
    await _registrado_hace(db_session_factory, DEVICE, timedelta(days=3))
    inicio = AHORA - timedelta(hours=4)
    async with db_session_factory() as session:
        session.add_all(
            ThermalReadingModel(
                device_id=DEVICE, timestamp=inicio + timedelta(minutes=i), time_quality="unsynced",
                uptime_ms=i * 60_000, timestamp_estimado=None,
                temperatura_interna=5.0, temperatura_ambiental=21.0, humedad_ambiental=50.0,
                apertura_refrigerador=False, estado_conectividad="online", boot_id=1, seq_no=i + 1,
            )
            for i in range(100)
        )
        await session.commit()

    datos = await _reporte(db_session_factory, inicio, inicio + timedelta(minutes=100))

    assert datos["eventos_operativos"]["brechas"] == []


DEVICE_RETIRADO = "FARM-HU38-EV-03"


async def _dado_de_baja(fabrica, device_id: str, cuando: datetime) -> None:
    async with fabrica() as session:
        modelo = await session.get(DeviceModel, device_id)
        modelo.activo, modelo.dado_de_baja_en, modelo.motivo_baja = False, cuando, "averia"
        await session.commit()


async def test_hu38_esc3_el_silencio_tras_la_baja_del_equipo_no_es_una_brecha(
    client, token_admin, token_farmaceutico, db_session_factory
):
    """HU-38 esc. 3 / HU-43: un nodo dado de baja deja de reportar a propósito;
    el silencio posterior a la baja no es una brecha (ni «en curso»), y un
    equipo retirado antes del período no aporta ninguna."""
    _alta(client, token_admin)
    for device_id in (DEVICE_MUDO, DEVICE_RETIRADO):
        respuesta = client.post(
            "/api/dispositivos",
            json={"device_id": device_id, "ubicacion": "Cámara 2", "sensores_habilitados": ["ds18b20"]},
            headers=auth_header(token_admin),
        )
        assert respuesta.status_code == 201, respuesta.text
    for device_id in (DEVICE, DEVICE_MUDO, DEVICE_RETIRADO):
        await _registrado_hace(db_session_factory, device_id, timedelta(days=3))
    inicio = AHORA - timedelta(hours=12)
    await _sembrar_lecturas(db_session_factory, DEVICE, inicio, 6)
    baja = inicio + timedelta(hours=2)
    await _dado_de_baja(db_session_factory, DEVICE, baja)  # a mitad del período
    await _dado_de_baja(db_session_factory, DEVICE_RETIRADO, AHORA - timedelta(days=2))  # antes del período

    eventos = (
        await _reporte(db_session_factory, AHORA - timedelta(days=1), HASTA_FUTURO, device_id=None)
    )["eventos_operativos"]

    del_retirado_a_mitad = [b for b in eventos["brechas"] if b["device_id"] == DEVICE]
    assert del_retirado_a_mitad, "el silencio antes de la primera lectura y hasta la baja sí cuenta"
    assert all(b["hasta"] <= baja and not b["abierta"] for b in del_retirado_a_mitad)
    [final] = [b for b in del_retirado_a_mitad if b["desde"] == inicio + timedelta(seconds=50)]
    assert final["hasta"] == baja  # de su última lectura a la baja, no hasta ahora
    assert not [b for b in eventos["brechas"] if b["device_id"] == DEVICE_RETIRADO]
    [mudo] = [b for b in eventos["brechas"] if b["device_id"] == DEVICE_MUDO]
    assert mudo["abierta"] is True  # el equipo activo sigue contando


async def test_hu38_esc3_las_fallas_de_sensor_sin_hora_de_captura_se_declaran_aparte(
    client, token_admin, token_farmaceutico, db_session_factory
):
    """HU-38 esc. 3 / HU-07: un nodo sin hora NTP envía lecturas `unsynced`
    que no se pueden ubicar en la serie; si llegan con un sensor en falla, la
    sección 6.2 las cuenta aparte (por hora de llegada) en vez de afirmar que
    ninguna lectura llegó en falla."""
    _alta(client, token_admin)
    llegada = AHORA - timedelta(hours=2)
    async with db_session_factory() as session:
        session.add_all(
            ThermalReadingModel(
                device_id=DEVICE, timestamp=llegada + timedelta(seconds=10 * i), time_quality="unsynced",
                temperatura_interna=None, temperatura_ambiental=21.0, humedad_ambiental=50.0,
                apertura_refrigerador=False, estado_conectividad="online", boot_id=1, seq_no=i + 1,
            )
            for i in range(3)
        )
        await session.commit()

    eventos = (await _reporte(db_session_factory, AHORA - timedelta(days=1), HASTA_FUTURO))["eventos_operativos"]

    assert eventos["fallas_sensor"] == []  # no se pueden ubicar en tramos de la serie…
    [sin_hora] = eventos["fallas_sensor_sin_hora"]  # …pero no se omiten
    assert (sin_hora["device_id"], sin_hora["sensor"], sin_hora["lecturas"]) == (DEVICE, "ds18b20", 3)
    assert sin_hora["primera"] == llegada and sin_hora["ultima"] == llegada + timedelta(seconds=20)
    texto = _textos(GeneradorReporteBPAPDF()._seccion_eventos_operativos(eventos))
    assert "6.2 Lecturas con un sensor en falla (3)" in texto
    assert "Ninguna lectura del nodo llegó con un sensor en falla" not in texto
    assert "sin hora de captura" in texto


async def test_hu38_esc3_el_total_de_6_2_cuenta_lecturas_no_magnitudes(
    client, token_admin, token_farmaceutico, db_session_factory
):
    """HU-38 esc. 3: una falla del SHT31 deja nulas temperatura y humedad
    (contrato v1) y aparece en dos tramos, uno por magnitud. El título de la
    sección 6.2 habla de lecturas: cada lectura afectada cuenta una vez,
    aunque falle más de un sensor o no tenga hora de captura."""
    _alta(client, token_admin)
    captura = AHORA - timedelta(hours=3)
    llegada = AHORA - timedelta(hours=2)
    comunes = {"apertura_refrigerador": False, "estado_conectividad": "online", "boot_id": 1}
    async with db_session_factory() as session:
        session.add_all([
            # Solo el SHT31: dos magnitudes nulas, una lectura.
            ThermalReadingModel(
                device_id=DEVICE, timestamp=captura, temperatura_interna=5.0,
                temperatura_ambiental=None, humedad_ambiental=None, seq_no=1, **comunes,
            ),
            # SHT31 y DS18B20: tres magnitudes nulas, una lectura.
            ThermalReadingModel(
                device_id=DEVICE, timestamp=captura + timedelta(seconds=10), temperatura_interna=None,
                temperatura_ambiental=None, humedad_ambiental=None, seq_no=2, **comunes,
            ),
            # Sin hora de captura y con el SHT31 en falla: una lectura más.
            ThermalReadingModel(
                device_id=DEVICE, timestamp=llegada, time_quality="unsynced", temperatura_interna=5.0,
                temperatura_ambiental=None, humedad_ambiental=None, seq_no=3, **comunes,
            ),
        ])
        await session.commit()

    eventos = (await _reporte(db_session_factory, AHORA - timedelta(days=1), HASTA_FUTURO))["eventos_operativos"]

    assert eventos["lecturas_con_falla_sensor"] == 3
    texto = _textos(GeneradorReporteBPAPDF()._seccion_eventos_operativos(eventos))
    assert "6.2 Lecturas con un sensor en falla (3)" in texto


# ── Maquetación: todas las filas, en tablas paginadas ─────────────────────


def _eventos_sinteticos(n: int) -> dict:
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    return {
        "incidentes": [
            {"device_id": DEVICE, "tipo": "sin_datos", "abierto_en": base + timedelta(minutes=k),
             "resuelto_en": base + timedelta(minutes=k, seconds=40), "ultimo_reporte_en": None,
             "umbral_segundos": 30}
            for k in range(n)
        ],
        "resumen_fallas_sensor": [
            {"device_id": DEVICE, "sensor": "ds18b20", "lecturas": 2 * n, "tramos": n,
             "primera": base, "ultima": base + timedelta(hours=n)},
        ],
        "fallas_sensor": [
            {"device_id": DEVICE, "sensor": "ds18b20", "desde": base + timedelta(hours=k),
             "hasta": base + timedelta(hours=k, seconds=10), "lecturas": 2}
            for k in range(n)
        ],
        "buffer_saturado": [
            {"device_id": DEVICE, "desde": base + timedelta(days=k), "hasta": None, "perdidas": k,
             "abierto": False, "causa": "capacidad_agotada"}
            for k in range(n)
        ],
        "brechas": [
            {"device_id": DEVICE, "desde": base + timedelta(minutes=3 * k), "hasta": base + timedelta(minutes=3 * k + 2),
             "causa": "sin_datos", "perdidas": None, "abierta": False}
            for k in range(n)
        ],
    }


def test_hu38_esc3_la_seccion_lista_cada_evento_en_tablas_paginadas():
    n = generador_pdf.FILAS_POR_TABLA_EVENTOS * 2 + 7  # obliga a partir cada tabla
    bloques = GeneradorReporteBPAPDF()._seccion_eventos_operativos(_eventos_sinteticos(n))
    texto = _textos(bloques)

    assert "6. Eventos operativos del período" in texto
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for k in range(n):  # ninguna fila se recorta
        assert (base + timedelta(minutes=k)).strftime("%Y-%m-%d %H:%M:%S") in texto
        assert (base + timedelta(days=k)).strftime("%Y-%m-%d %H:%M:%S") in texto
        assert (base + timedelta(minutes=3 * k)).strftime("%Y-%m-%d %H:%M:%S") in texto
    tablas = [b for b in bloques if hasattr(b, "_cellvalues")]
    assert all(len(t._cellvalues) <= generador_pdf.FILAS_POR_TABLA_EVENTOS + 1 for t in tablas)
    assert all(t.repeatRows == 1 for t in tablas)
    assert f"{2 * n} lecturas" in texto  # resumen agregado de la falla de sensor


def test_hu38_esc3_el_pdf_se_maqueta_con_miles_de_eventos():
    eventos = _eventos_sinteticos(1200)
    pdf = GeneradorReporteBPAPDF().generar(
        lecturas=[], alertas=[], trazabilidad=[], checklists=[],
        estadisticas={"total_lecturas": 0, "porcentaje_en_rango": 0.0, "alertas_criticas": 0, "por_nivel": {},
                      "temp_promedio": None, "temp_minima": None, "temp_maxima": None},
        veredicto_integridad={"estado": "integra", "integra": True, "verificado_en": "x", "digest_cadena": "a" * 64},
        fecha_desde="2026-11-01", fecha_hasta="2026-11-29", usuario="QF", device_id=DEVICE,
        eventos_operativos=eventos,
    )
    assert pdf.startswith(b"%PDF-")


# ── Trazabilidad: el recorte se declara con el total ──────────────────────


async def test_hu38_esc3_la_trazabilidad_recortada_declara_el_total_y_la_verificacion_completa(
    client, token_admin, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    _alta(client, token_admin)
    for i in range(6):
        respuesta = client.post(
            "/api/lecturas",
            json={"device_id": DEVICE, "timestamp": (AHORA - timedelta(minutes=30 - i)).isoformat(),
                  "temperatura_interna": 5.0, "temperatura_ambiental": 21.0, "humedad_ambiental": 50.0,
                  "apertura_refrigerador": False, "estado_conectividad": "online"},
            headers=auth_header(token_tecnico),
        )
        assert respuesta.status_code == 201, respuesta.text
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 3)
    desde, hasta = AHORA - timedelta(hours=1), AHORA + timedelta(minutes=1)

    datos = await _reporte(db_session_factory, desde, hasta)

    async with db_session_factory() as session:
        total = (
            await session.execute(
                select(func.count()).select_from(TraceabilityRecordModel).where(
                    TraceabilityRecordModel.device_id == DEVICE,
                    TraceabilityRecordModel.timestamp >= desde,
                    TraceabilityRecordModel.timestamp <= hasta,
                )
            )
        ).scalar_one()
    truncamiento = datos["truncamiento"]
    # HU-38: la sección 7 es una muestra con el total contado sobre el periodo
    # completo; eso no hace al documento incompleto.
    assert truncamiento["trazabilidad_truncada"] is True
    assert truncamiento["truncado"] is False
    assert truncamiento["trazabilidad_total"] == total > 3

    texto = _textos(GeneradorReporteBPAPDF()._seccion_trazabilidad(
        datos["trazabilidad"], truncamiento=truncamiento, device_id=DEVICE,
        fecha_desde=truncamiento["periodo_desde"], fecha_hasta=truncamiento["periodo_hasta"],
    ))
    assert f"de un total de {total}" in texto
    assert "/api/trazabilidad/verificar-dispositivo" in texto
    assert truncamiento["periodo_desde"] in texto  # el periodo exacto, para reproducirla
    assert GeneradorReporteBPAPDF()._aviso_truncamiento(truncamiento) == []
    # Si además se recortan las alertas, el aviso cita el total de eslabones.
    aviso = _textos(GeneradorReporteBPAPDF()._aviso_truncamiento(
        {**truncamiento, "truncado": True, "alertas_truncadas": True}
    ))
    assert f"<b>{total}</b> eslabones" in aviso and "sección 7" in aviso


def test_hu38_esc3_la_trazabilidad_declara_el_total_aunque_solo_se_muestren_60():
    registros = [
        {"timestamp": datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(seconds=k), "tipo_evento": "LECTURA",
         "previous_hash": "0" * 64, "hash_actual": "1" * 64}
        for k in range(generador_pdf.MAX_FILAS_TRAZABILIDAD + 15)
    ]
    texto = _textos(GeneradorReporteBPAPDF()._seccion_trazabilidad(
        registros, truncamiento={"trazabilidad_truncada": False, "trazabilidad_total": len(registros)},
        device_id=DEVICE, fecha_desde="2026-11-01", fecha_hasta="2026-11-02",
    ))
    assert f"{generador_pdf.MAX_FILAS_TRAZABILIDAD} eslabones más recientes de un total de {len(registros)}" in texto
    assert "/api/trazabilidad/verificar-dispositivo" in texto


async def test_hu38_esc3_el_listado_que_cita_el_pdf_cuadra_con_el_total_del_periodo(
    client, token_admin, token_tecnico, token_farmaceutico, token_auditor, db_session_factory, monkeypatch
):
    """HU-38 esc. 3: el listado completo que ofrece el aviso de trazabilidad
    parcial se acota al mismo período, así que devuelve exactamente el total
    declarado (no el historial entero del dispositivo)."""
    _alta(client, token_admin)
    for minutos in (180, 170, 30, 25, 20, 15, 10):  # los dos primeros, fuera del período
        respuesta = client.post(
            "/api/lecturas",
            json={"device_id": DEVICE, "timestamp": (AHORA - timedelta(minutes=minutos)).isoformat(),
                  "temperatura_interna": 5.0, "temperatura_ambiental": 21.0, "humedad_ambiental": 50.0,
                  "apertura_refrigerador": False, "estado_conectividad": "online"},
            headers=auth_header(token_tecnico),
        )
        assert respuesta.status_code == 201, respuesta.text
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 3)

    truncamiento = (
        await _reporte(db_session_factory, AHORA - timedelta(hours=1), AHORA + timedelta(minutes=1))
    )["truncamiento"]
    texto = _textos(GeneradorReporteBPAPDF()._seccion_trazabilidad(
        [{"timestamp": AHORA, "tipo_evento": "LECTURA", "previous_hash": "0" * 64, "hash_actual": "1" * 64}],
        truncamiento=truncamiento, device_id=DEVICE,
        fecha_desde=truncamiento["periodo_desde"], fecha_hasta=truncamiento["periodo_hasta"],
    ))
    periodo = f"desde={truncamiento['periodo_desde']}&amp;hasta={truncamiento['periodo_hasta']}"
    assert f"GET /api/trazabilidad?device_id={DEVICE}&amp;{periodo}&amp;limite=1000&amp;offset=0" in texto

    listado = client.get(
        "/api/trazabilidad",
        params={"device_id": DEVICE, "desde": truncamiento["periodo_desde"],
                "hasta": truncamiento["periodo_hasta"], "limite": 1000, "offset": 0},
        headers=auth_header(token_auditor),
    )
    assert listado.status_code == 200, listado.text
    assert len(listado.json()) == truncamiento["trazabilidad_total"]
    historial = client.get("/api/trazabilidad", params={"device_id": DEVICE, "limite": 1000},
                           headers=auth_header(token_auditor))
    assert len(historial.json()) > truncamiento["trazabilidad_total"]  # el filtro sí acota


# ── API: el endpoint entrega los eventos al documento ─────────────────────


@pytest.mark.parametrize("con_dispositivo", [True, False])
async def test_hu38_esc3_la_descarga_del_pdf_incluye_los_eventos_operativos(
    client, token_admin, token_auditor, db_session_factory, monkeypatch, con_dispositivo
):
    _alta(client, token_admin)
    await _sembrar_volumen_alto(db_session_factory)
    capturado: dict = {}
    original = GeneradorReporteBPAPDF.generar

    def espia(self, **datos):
        capturado.update(datos)
        return original(self, **datos)

    monkeypatch.setattr(GeneradorReporteBPAPDF, "generar", espia)
    params = {
        "fecha_desde": (AHORA - timedelta(days=1)).isoformat(),
        "fecha_hasta": HASTA_FUTURO.isoformat(),
    }
    if con_dispositivo:
        params["device_id"] = DEVICE

    respuesta = client.get("/api/reportes/bpa/pdf", params=params, headers=auth_header(token_auditor))

    assert respuesta.status_code == 200, respuesta.text
    assert respuesta.content.startswith(b"%PDF-")
    eventos = capturado["eventos_operativos"]
    assert sum(1 for i in eventos["incidentes"] if i["tipo"] == "sin_datos") == SIN_DATOS
    assert len(eventos["buffer_saturado"]) == EPISODIOS_BUFFER
    assert len([b for b in eventos["brechas"] if not b["abierta"]]) == LECTURAS - 1
