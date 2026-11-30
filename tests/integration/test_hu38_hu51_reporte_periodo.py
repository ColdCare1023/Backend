"""HU-38 y HU-51: el reporte PDF cubre el periodo completo.

HU-38 esc. 3: resumen y excursiones con agregados SQL sobre TODO el periodo,
con independencia del tope de filas del detalle; ninguna excursión crítica se
omite. Esc. 2: referencia reproducible completa (64 hex) y cita de la última
verificación HU-37 del periodo. HU-51 esc. 4: ubicación vigente DURANTE el
periodo reconstruida del historial, referencia al historial e instalador."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from src.application.use_cases import exportar_reporte_bpa, exportar_reporte_bpa_pdf
from src.application.use_cases.exportar_reporte_bpa_pdf import ExportarReporteBPAPDFUseCase
from src.application.use_cases.verificar_integridad_registro import (
    ProteccionDegradacion,
    VerificarIntegridadRegistroUseCase,
)
from src.infrastructure.database.models import (
    CorrectiveActionModel,
    DeviceModel,
    ThermalAlertModel,
    ThermalReadingModel,
)
from src.infrastructure.database.repositories.accion_correctiva_repository import (
    SQLAlchemyAccionCorrectivaRepository,
)
from src.infrastructure.database.repositories.alerta_repository import SQLAlchemyAlertaRepository
from src.infrastructure.database.repositories.checklist_repository import SQLAlchemyChecklistRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.lectura_repository import SQLAlchemyLecturaRepository
from src.infrastructure.database.repositories.reporte_repository import SQLAlchemyReporteRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.infrastructure.pdf import generador_pdf
from src.infrastructure.pdf.generador_pdf import GeneradorReporteBPAPDF
from src.interface.api.mappers import nombre_visible
from tests.conftest import auth_header

DEVICE = "FARM-HU38-01"
AHORA = datetime.now(tz=timezone.utc).replace(microsecond=0)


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


async def _reporte(fabrica, desde: datetime, hasta: datetime) -> dict:
    espia = _GeneradorEspia()
    async with fabrica() as session:
        trazabilidad = SQLAlchemyTrazabilidadRepository(session)
        usuarios = SQLAlchemyUsuarioRepository(session)

        async def nombre(usuario_id):
            return nombre_visible(await usuarios.obtener_por_id(usuario_id))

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
            nombre_de_usuario=nombre,
        ).execute(
            usuario_id=(await usuarios.obtener_por_email("farmaceutico@farmacia.example.org")).id,
            usuario_nombre="QF",
            fecha_desde=desde,
            fecha_hasta=hasta,
            device_id=DEVICE,
        )
        await session.rollback()
    return espia.datos


# ── HU-38 esc. 3: agregados del periodo completo ──────────────────────────


async def test_el_resumen_cubre_todo_el_periodo_aunque_el_detalle_se_recorte(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    temperaturas = [5.0, 6.0, 9.5, 10.0, 4.0, 1.0]
    for i, temperatura in enumerate(temperaturas):
        _ingestar(client, token_tecnico, temperatura, minutos_atras=60 - i * 5)
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 3)

    datos = await _reporte(db_session_factory, AHORA - timedelta(hours=2), AHORA + timedelta(minutes=1))

    assert len(datos["lecturas"]) == 3 and datos["truncamiento"]["lecturas_truncadas"] is True
    est = datos["estadisticas"]
    assert est["fuente"] == "periodo_completo"
    assert est["total_lecturas"] == 6
    assert est["lecturas_con_temperatura"] == 6
    assert est["temp_minima"] == 1.0 and est["temp_maxima"] == 10.0
    assert est["temp_promedio"] == pytest.approx(sum(temperaturas) / 6)
    assert est["porcentaje_en_rango"] == pytest.approx(50.0)
    assert est["alertas_criticas"] == 3  # lecturas en excursión crítica (riesgo efectivo)
    assert sum(est["por_nivel"].values()) == 6
    async with db_session_factory() as session:
        criticas = (
            await session.execute(
                select(ThermalAlertModel).where(
                    ThermalAlertModel.device_id == DEVICE, ThermalAlertModel.nivel_riesgo == "excursion_critica"
                )
            )
        ).scalars().all()
    assert est["episodios_criticos"] == len(criticas) >= 1


async def test_episodios_se_cuentan_por_instante_de_captura_no_de_insercion(
    client, token_tecnico, token_farmaceutico, db_session_factory
):
    """Ingesta tardía (buffer offline, cola MQTT): la alerta se inserta AHORA
    pero el episodio ocurrió hace una hora. Cuenta en el periodo de la captura
    y no en el de la inserción."""
    for i, temperatura in enumerate([5.0, 9.5, 10.0, 5.0]):
        _ingestar(client, token_tecnico, temperatura, minutos_atras=60 - i * 5)

    periodo_de_captura = await _reporte(db_session_factory, AHORA - timedelta(hours=2), AHORA - timedelta(minutes=30))
    assert periodo_de_captura["estadisticas"]["episodios_criticos"] >= 1

    periodo_de_insercion = await _reporte(db_session_factory, AHORA - timedelta(minutes=20), AHORA + timedelta(hours=1))
    assert periodo_de_insercion["estadisticas"]["episodios_criticos"] == 0


async def test_ninguna_excursion_critica_se_omite_si_las_alertas_se_recortan(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    _ingestar(client, token_tecnico, 5.0, minutos_atras=90)
    async with db_session_factory() as session:
        lectura = (await session.execute(select(ThermalReadingModel).limit(1))).scalar_one()
        for i, nivel in enumerate(["excursion_critica"] * 3 + ["riesgo_preventivo"] * 3):
            alerta = ThermalAlertModel(
                reading_id=lectura.id, device_id=DEVICE, nivel_riesgo=nivel, mensaje=f"{nivel}-{i}",
                lectura_inicial_id=lectura.id, lectura_mas_reciente_id=lectura.id,
                created_at=AHORA - timedelta(minutes=80 - i * 10),
            )
            session.add(alerta)
            await session.flush()
            alerta.episodio_abierto = None  # episodio cerrado: admite varios del mismo nivel
            await session.flush()
        await session.commit()
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 2)

    datos = await _reporte(db_session_factory, AHORA - timedelta(hours=2), AHORA + timedelta(minutes=1))

    assert datos["truncamiento"]["alertas_truncadas"] is True
    criticas = [a for a in datos["alertas"] if a["nivel_riesgo"] == "excursion_critica"]
    assert sorted(a["mensaje"] for a in criticas) == [f"excursion_critica-{i}" for i in range(3)]
    assert datos["estadisticas"]["episodios_criticos"] == 3
    assert datos["estadisticas"]["episodios_por_nivel"]["riesgo_preventivo"] == 3


async def test_con_recorte_las_criticas_recuperadas_se_ordenan_por_captura(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    """HU-38 esc. 3: el listado recortado y las críticas recuperadas se
    ordenan con la misma ancla que sin recorte (captura), no por llegada."""
    async with db_session_factory() as session:
        temprana = ThermalReadingModel(
            device_id=DEVICE, timestamp=AHORA - timedelta(minutes=90), temperatura_interna=9.5,
            estado_conectividad="online", apertura_refrigerador=False, riesgo_efectivo="excursion_critica",
        )
        tardia = ThermalReadingModel(
            device_id=DEVICE, timestamp=AHORA - timedelta(minutes=20), temperatura_interna=8.5,
            estado_conectividad="online", apertura_refrigerador=False, riesgo_efectivo="riesgo_preventivo",
        )
        session.add_all([temprana, tardia])
        await session.flush()
        for mensaje, nivel, lectura, creada in (
            ("p1", "riesgo_preventivo", tardia, AHORA - timedelta(minutes=20)),
            ("p2", "riesgo_preventivo", tardia, AHORA - timedelta(minutes=19)),
            ("c1", "excursion_critica", temprana, AHORA + timedelta(minutes=30)),  # llegó tarde
            ("p3", "riesgo_preventivo", temprana, AHORA - timedelta(minutes=85)),
        ):
            alerta = ThermalAlertModel(
                reading_id=lectura.id, device_id=DEVICE, nivel_riesgo=nivel, mensaje=mensaje,
                lectura_inicial_id=lectura.id, lectura_mas_reciente_id=lectura.id, created_at=creada,
            )
            session.add(alerta)
            await session.flush()
            alerta.episodio_abierto = None
            await session.flush()
        await session.commit()
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 2)

    datos = await _reporte(db_session_factory, AHORA - timedelta(hours=2), AHORA + timedelta(minutes=1))

    assert datos["truncamiento"]["alertas_truncadas"] is True
    assert [a["mensaje"] for a in datos["alertas"]] == ["p2", "p1", "c1"]


async def test_las_acciones_de_todas_las_alertas_del_periodo_se_incluyen_aunque_se_recorten(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    """HU-38 esc. 3: con volumen alto el listado de alertas se recorta, pero
    las acciones correctivas se cargan con una consulta propia sin tope: las
    de las preventivas que quedan fuera de la tabla también se declaran."""
    criticas, preventivas = 3, 120
    _ingestar(client, token_tecnico, 5.0, minutos_atras=90)
    alertas = [("excursion_critica", AHORA - timedelta(minutes=80, seconds=-i)) for i in range(criticas)]
    alertas += [("riesgo_preventivo", AHORA - timedelta(minutes=70, seconds=-i)) for i in range(preventivas)]
    # Crítica insertada tras el cierre (ingesta tardía): entra por su captura.
    alertas.append(("excursion_critica", AHORA + timedelta(minutes=30)))
    esperadas = len(alertas)
    alertas.append(("riesgo_preventivo", AHORA - timedelta(hours=5)))  # fuera del periodo
    async with db_session_factory() as session:
        lectura = (await session.execute(select(ThermalReadingModel).limit(1))).scalar_one()
        # La alerta de fuera del periodo nace de una lectura capturada fuera:
        # el periodo se ancla en la captura de la lectura inicial.
        lectura_fuera = ThermalReadingModel(
            device_id=DEVICE, timestamp=AHORA - timedelta(hours=5), temperatura_interna=8.5,
            estado_conectividad="online", apertura_refrigerador=False, riesgo_efectivo="riesgo_preventivo",
        )
        session.add(lectura_fuera)
        await session.flush()
        usuario = await SQLAlchemyUsuarioRepository(session).obtener_por_email("farmaceutico@farmacia.example.org")
        for i, (nivel, creada) in enumerate(alertas):
            origen = lectura if i < esperadas else lectura_fuera
            alerta = ThermalAlertModel(
                reading_id=origen.id, device_id=DEVICE, nivel_riesgo=nivel, mensaje=f"{nivel}-{i}",
                lectura_inicial_id=origen.id, lectura_mas_reciente_id=origen.id, created_at=creada,
            )
            session.add(alerta)
            await session.flush()
            alerta.episodio_abierto = None  # episodio cerrado: admite varios del mismo nivel
            session.add(CorrectiveActionModel(
                alert_id=alerta.id, usuario_id=usuario.id, descripcion=f"accion-{i}",
                decision="Inmovilizar", justificacion="Superó 8 °C",
            ))
            await session.flush()
        await session.commit()
    monkeypatch.setattr(exportar_reporte_bpa, "LIMITE_REGISTROS_REPORTE", 2)

    datos = await _reporte(db_session_factory, AHORA - timedelta(hours=2), AHORA + timedelta(minutes=1))

    assert datos["truncamiento"]["alertas_truncadas"] is True
    assert len(datos["alertas"]) < esperadas  # la tabla de alertas sigue recortada…
    descripciones = sorted(a["descripcion"] for a in datos["acciones"])
    assert descripciones == sorted(f"accion-{i}" for i in range(esperadas))  # …las acciones no
    assert {a["device_id"] for a in datos["acciones"]} == {DEVICE}
    assert all(a["vigente"] for a in datos["acciones"])


async def test_conteo_listado_y_acciones_se_anclan_en_la_captura_sin_recorte(
    client, token_farmaceutico, db_session_factory
):
    """HU-38 esc. 3, sin recorte: una crítica CAPTURADA dentro del periodo y
    RECIBIDA después de `hasta` (buffer offline) se cuenta, se lista y lleva
    sus acciones, en el PDF y en el JSON. Y una alerta recibida dentro pero
    capturada antes de `desde` no entra en ninguno de los tres."""
    desde, hasta = AHORA - timedelta(hours=2), AHORA - timedelta(minutes=10)
    async with db_session_factory() as session:
        session.add(DeviceModel(id=DEVICE, created_at=AHORA - timedelta(days=30)))
        await session.flush()
        dentro = ThermalReadingModel(
            device_id=DEVICE, timestamp=AHORA - timedelta(minutes=30), temperatura_interna=9.5,
            estado_conectividad="online", apertura_refrigerador=False, riesgo_efectivo="excursion_critica",
        )
        antes = ThermalReadingModel(
            device_id=DEVICE, timestamp=AHORA - timedelta(hours=5), temperatura_interna=8.5,
            estado_conectividad="online", apertura_refrigerador=False, riesgo_efectivo="riesgo_preventivo",
        )
        session.add_all([dentro, antes])
        await session.flush()
        usuario = await SQLAlchemyUsuarioRepository(session).obtener_por_email("farmaceutico@farmacia.example.org")
        for nivel, lectura, creada in (
            ("excursion_critica", dentro, AHORA),  # recibida después de `hasta`
            ("riesgo_preventivo", antes, AHORA - timedelta(hours=1)),  # recibida dentro, capturada antes
        ):
            alerta = ThermalAlertModel(
                reading_id=lectura.id, device_id=DEVICE, nivel_riesgo=nivel, mensaje=nivel,
                lectura_inicial_id=lectura.id, lectura_mas_reciente_id=lectura.id, created_at=creada,
            )
            session.add(alerta)
            await session.flush()
            alerta.episodio_abierto = None
            session.add(CorrectiveActionModel(
                alert_id=alerta.id, usuario_id=usuario.id, descripcion=f"accion-{nivel}",
                decision="Inmovilizar", justificacion="Superó 8 °C",
            ))
            await session.flush()
        await session.commit()

    datos = await _reporte(db_session_factory, desde, hasta)

    assert datos["truncamiento"]["alertas_truncadas"] is False
    assert datos["estadisticas"]["episodios_por_nivel"] == {"excursion_critica": 1}
    assert [a["mensaje"] for a in datos["alertas"]] == ["excursion_critica"]
    assert [a["descripcion"] for a in datos["acciones"]] == ["accion-excursion_critica"]
    _apertura_dentro_del_periodo(datos["alertas"][0], AHORA - timedelta(minutes=30), recibida=AHORA)

    respuesta = client.get(
        "/api/reportes/bpa",
        params={"fecha_desde": desde.isoformat(), "fecha_hasta": hasta.isoformat(), "device_id": DEVICE},
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == 200, respuesta.text
    assert [a["mensaje"] for a in respuesta.json()["alertas"]] == ["excursion_critica"]
    _capturada_en_json(respuesta.json()["alertas"][0], AHORA - timedelta(minutes=30))


def _apertura_dentro_del_periodo(alerta: dict, captura: datetime, recibida: datetime) -> None:
    """La tabla del PDF fecha la apertura por la CAPTURA de la lectura inicial
    (dentro del periodo), no por la llegada (`created_at`, después de `hasta`)."""
    assert alerta["capturada_en"].replace(tzinfo=timezone.utc) == captura
    texto = _textos(GeneradorReporteBPAPDF()._seccion_alertas([alerta]))
    assert captura.strftime("%Y-%m-%d %H:%M:%S") in texto
    assert recibida.strftime("%Y-%m-%d %H:%M:%S") not in texto


def _capturada_en_json(alerta: dict, captura: datetime) -> None:
    assert datetime.fromisoformat(alerta["capturada_en"]).replace(tzinfo=timezone.utc) == captura


async def test_una_unsynced_reanclada_se_ancla_en_su_hora_estimada(
    client, token_farmaceutico, db_session_factory
):
    """HU-38 esc. 3 + HU-31: la hora de captura de una lectura `unsynced`
    reanclada es `timestamp_estimado`; su `timestamp` es la LLEGADA. Una
    crítica capturada dentro del periodo y drenada del buffer después de
    `hasta` se cuenta, se lista y lleva sus acciones, igual que la lectura."""
    desde, hasta = AHORA - timedelta(hours=2), AHORA - timedelta(minutes=10)
    async with db_session_factory() as session:
        session.add(DeviceModel(id=DEVICE, created_at=AHORA - timedelta(days=30)))
        await session.flush()
        lectura = ThermalReadingModel(
            device_id=DEVICE, timestamp=AHORA, timestamp_estimado=AHORA - timedelta(minutes=30),
            time_quality="unsynced", temperatura_interna=9.5, estado_conectividad="online",
            apertura_refrigerador=False, riesgo_efectivo="excursion_critica",
        )
        session.add(lectura)
        await session.flush()
        alerta = ThermalAlertModel(
            reading_id=lectura.id, device_id=DEVICE, nivel_riesgo="excursion_critica", mensaje="drenada",
            lectura_inicial_id=lectura.id, lectura_mas_reciente_id=lectura.id, created_at=AHORA,
        )
        session.add(alerta)
        await session.flush()
        alerta.episodio_abierto = None
        usuario = await SQLAlchemyUsuarioRepository(session).obtener_por_email("farmaceutico@farmacia.example.org")
        session.add(CorrectiveActionModel(
            alert_id=alerta.id, usuario_id=usuario.id, descripcion="accion-drenada",
            decision="Inmovilizar", justificacion="Superó 8 °C",
        ))
        await session.commit()

    datos = await _reporte(db_session_factory, desde, hasta)

    assert datos["estadisticas"]["por_nivel"] == {"excursion_critica": 1}
    assert datos["estadisticas"]["episodios_por_nivel"] == {"excursion_critica": 1}
    assert [a["mensaje"] for a in datos["alertas"]] == ["drenada"]
    assert [a["descripcion"] for a in datos["acciones"]] == ["accion-drenada"]
    _apertura_dentro_del_periodo(datos["alertas"][0], AHORA - timedelta(minutes=30), recibida=AHORA)

    respuesta = client.get(
        "/api/reportes/bpa",
        params={"fecha_desde": desde.isoformat(), "fecha_hasta": hasta.isoformat(), "device_id": DEVICE},
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == 200, respuesta.text
    assert [a["mensaje"] for a in respuesta.json()["alertas"]] == ["drenada"]
    _capturada_en_json(respuesta.json()["alertas"][0], AHORA - timedelta(minutes=30))


async def test_las_acciones_salen_de_una_sola_consulta_del_periodo(
    client, token_farmaceutico, db_session_factory, monkeypatch
):
    """HU-38 esc. 3: el listado, las críticas recuperadas y la consulta de
    acciones comparten el filtro del periodo; no se consulta aparte, en
    lotes, por cada alerta listada que no tiene acciones."""
    consultas_por_alerta: list = []

    async def _espia(self, alert_ids):
        consultas_por_alerta.append(list(alert_ids))
        return []

    monkeypatch.setattr(SQLAlchemyAccionCorrectivaRepository, "listar_por_alertas", _espia)
    async with db_session_factory() as session:
        session.add(DeviceModel(id=DEVICE, created_at=AHORA - timedelta(days=30)))
        lectura = ThermalReadingModel(
            device_id=DEVICE, timestamp=AHORA - timedelta(minutes=30), temperatura_interna=9.5,
            estado_conectividad="online", apertura_refrigerador=False, riesgo_efectivo="excursion_critica",
        )
        session.add(lectura)
        await session.flush()
        usuario = await SQLAlchemyUsuarioRepository(session).obtener_por_email("farmaceutico@farmacia.example.org")
        for nivel, con_accion in (("excursion_critica", True), ("riesgo_preventivo", False)):
            alerta = ThermalAlertModel(
                reading_id=lectura.id, device_id=DEVICE, nivel_riesgo=nivel, mensaje=nivel,
                lectura_inicial_id=lectura.id, lectura_mas_reciente_id=lectura.id, created_at=AHORA,
            )
            session.add(alerta)
            await session.flush()
            alerta.episodio_abierto = None
            if con_accion:
                session.add(CorrectiveActionModel(
                    alert_id=alerta.id, usuario_id=usuario.id, descripcion="accion",
                    decision="Inmovilizar", justificacion="Superó 8 °C",
                ))
            await session.flush()
        await session.commit()

    datos = await _reporte(db_session_factory, AHORA - timedelta(hours=1), AHORA - timedelta(minutes=10))

    assert len(datos["alertas"]) == 2
    assert [a["descripcion"] for a in datos["acciones"]] == ["accion"]
    assert consultas_por_alerta == []


def test_las_acciones_correctivas_se_listan_todas_en_tablas_paginadas():
    n = generador_pdf.FILAS_POR_TABLA_EVENTOS * 2 + 7  # obliga a partir la tabla
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    bloques = GeneradorReporteBPAPDF()._seccion_acciones(
        [{"created_at": base + timedelta(minutes=k), "device_id": DEVICE, "decision": "Inmovilizar",
          "descripcion": f"accion-{k}", "justificacion": "Superó 8 °C", "vigente": True}
         for k in range(n)]
    )
    texto = _textos(bloques)

    assert all(f"accion-{k}" in texto for k in range(n))
    tablas = [b for b in bloques if hasattr(b, "_cellvalues")]
    assert len(tablas) == 3
    assert all(len(t._cellvalues) <= generador_pdf.FILAS_POR_TABLA_EVENTOS + 1 for t in tablas)
    assert all(t.repeatRows == 1 and t._cellvalues[0][0] == "Fecha" for t in tablas)


# ── HU-38 esc. 2: digest completo y última verificación HU-37 ─────────────


async def test_el_reporte_lleva_el_hash_final_completo_y_cita_la_verificacion_del_periodo(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    # La verificación del periodo debe recuperarse aunque esté en otra página.
    monkeypatch.setattr(exportar_reporte_bpa_pdf, "VERIFICACIONES_POR_PAGINA", 1)
    _ingestar(client, token_tecnico, 5.0, minutos_atras=30)
    desde, hasta = AHORA - timedelta(hours=1), AHORA + timedelta(minutes=1)
    for inicio, fin in ((desde, hasta), (AHORA - timedelta(days=9), AHORA - timedelta(days=8))):
        respuesta = client.get(
            "/api/trazabilidad/verificar-dispositivo",
            params={"device_id": DEVICE, "desde": inicio.isoformat(), "hasta": fin.isoformat()},
            headers=auth_header(token_farmaceutico),
        )
        assert respuesta.status_code == 200

    veredicto = (await _reporte(db_session_factory, desde, hasta))["veredicto_integridad"]

    assert len(veredicto["digest_cadena"]) == 64
    int(veredicto["digest_cadena"], 16)
    ultima = veredicto["ultima_verificacion"]
    # La verificación de hace 8 días es más reciente en la cadena, pero no cubre el periodo.
    assert datetime.fromisoformat(ultima["desde"]) == desde
    assert ultima["resultado"] == "integra"
    assert len(ultima["hash_eslabon"]) == 64
    texto = _textos(GeneradorReporteBPAPDF()._seccion_integridad(veredicto))
    assert veredicto["digest_cadena"] in texto
    assert ultima["hash_eslabon"] in texto
    assert "Última verificación por dispositivo y periodo" in texto


async def _verificar_y_citar(client, token, db_session_factory) -> dict:
    desde, hasta = AHORA - timedelta(hours=1), AHORA + timedelta(minutes=1)
    respuesta = client.get(
        "/api/trazabilidad/verificar-dispositivo",
        params={"device_id": DEVICE, "desde": desde.isoformat(), "hasta": hasta.isoformat()},
        headers=auth_header(token),
    )
    assert respuesta.status_code == 200
    return (await _reporte(db_session_factory, desde, hasta))["veredicto_integridad"]


async def test_la_constancia_citada_declara_la_proteccion_limitada_contra_la_degradacion(
    client, token_tecnico, token_farmaceutico, db_session_factory
):
    """D3: sin TRAZABILIDAD_V3_DESDE y con eslabones v2 admitidos, la
    constancia encadenada (y el PDF que la cita) no queda como «íntegra» a
    secas: lleva la protección limitada, como la respuesta en vivo."""
    _ingestar(client, token_tecnico, 5.0, minutos_atras=30)  # sin clave: v2

    veredicto = await _verificar_y_citar(client, token_farmaceutico, db_session_factory)

    ultima = veredicto["ultima_verificacion"]
    assert ultima["resultado"] == "integra"
    assert ultima["proteccion_degradacion"] == ProteccionDegradacion.LIMITADA.value
    assert ultima["trazabilidad_v3_desde"] is None
    # Sin el alcance de la verificación en vivo: lo que se lee es la constancia.
    texto = _textos(GeneradorReporteBPAPDF()._seccion_integridad({**veredicto, "alcance": None}))
    assert "Última verificación por dispositivo y periodo" in texto
    assert "Protección contra la degradación de versión limitada" in texto


async def test_la_constancia_citada_declara_el_corte_externo(
    client, token_tecnico, token_farmaceutico, db_session_factory, monkeypatch
):
    from src.infrastructure.config import get_settings

    _ingestar(client, token_tecnico, 5.0, minutos_atras=30)  # sin clave: v2
    corte = AHORA + timedelta(days=1)
    monkeypatch.setattr(get_settings(), "trazabilidad_hmac_key", "k" * 40)
    monkeypatch.setattr(get_settings(), "trazabilidad_v3_desde", corte)

    veredicto = await _verificar_y_citar(client, token_farmaceutico, db_session_factory)

    ultima = veredicto["ultima_verificacion"]
    assert ultima["proteccion_degradacion"] == ProteccionDegradacion.CORTE_EXTERNO.value
    assert datetime.fromisoformat(ultima["trazabilidad_v3_desde"]) == corte
    texto = _textos(GeneradorReporteBPAPDF()._seccion_integridad({**veredicto, "alcance": None}))
    assert "Protección contra la degradación de versión limitada" not in texto
    assert f"TRAZABILIDAD_V3_DESDE = {corte.isoformat()}" in texto


def test_una_constancia_anterior_a_d3_se_sigue_citando():
    """Las constancias ya encadenadas no llevan las claves nuevas."""
    texto = _textos(GeneradorReporteBPAPDF()._seccion_integridad(
        {"estado": "integra", "integra": True, "total_registros": 3, "verificado_en": "x", "digest_cadena": "a" * 64,
         "ultima_verificacion": {"resultado": "integra", "realizada_en": "y", "device_id": DEVICE,
                                 "desde": "d", "hasta": "h", "total_bloques_verificados": 2,
                                 "hash_eslabon": "b" * 64}}
    ))
    assert "Última verificación por dispositivo y periodo: <b>integra</b>" in texto
    assert "degradación" not in texto


def test_la_seccion_de_integridad_distingue_no_concluida_y_no_sobredeclara():
    generador = GeneradorReporteBPAPDF()
    digest = "a" * 64
    integra = _textos(generador._seccion_integridad(
        {"estado": "integra", "integra": True, "total_registros": 3, "verificado_en": "x", "digest_cadena": digest,
         "chain_id": DEVICE, "alcance": "No equivale a inmutabilidad. DIGEMID."}
    ))
    assert digest in integra
    assert "ningún registro del período fue alterado" not in integra  # sobredeclaración retirada
    assert "No se detectaron alteraciones" in integra
    no_concluida = _textos(generador._seccion_integridad(
        {"estado": "no_concluida", "integra": False, "total_no_verificables": 4, "verificado_en": "x",
         "digest_cadena": digest, "ultima_verificacion": None}
    ))
    assert "no concluida" in no_concluida.lower()
    assert "No consta una verificación por dispositivo y periodo" in no_concluida


def test_el_cierre_y_la_marca_son_coldcare():
    texto = _textos(GeneradorReporteBPAPDF()._cierre())
    assert "ColdCare" in texto and "ThermoTrace" not in texto
    assert "no es una declaración de cumplimiento sanitario integral ni de conformidad DIGEMID" in texto
    assert "DIGEMID" in texto
    checklist = _textos(GeneradorReporteBPAPDF()._seccion_checklist([]))
    assert "(HU-37)" not in checklist


# ── HU-51 esc. 4: ubicación vigente durante el periodo ────────────────────


async def test_un_cambio_posterior_al_periodo_no_altera_la_ubicacion_reportada(
    client, token_admin, token_farmaceutico, db_session_factory
):
    alta = client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE, "ubicacion": "Estante 1", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    assert alta.status_code == 201
    cambio = client.patch(
        f"/api/dispositivos/{DEVICE}/instalacion",
        json={"ubicacion": "Estante 2", "fecha_instalacion": "2026-11-01"},
        headers=auth_header(token_admin),
    )
    assert cambio.status_code == 200
    # El alta se fecha antes del periodo consultado (la API la sella ahora):
    # a un periodo anterior al alta no se le atribuye ubicación.
    async with db_session_factory() as session:
        await session.execute(
            update(DeviceModel).where(DeviceModel.id == DEVICE).values(created_at=AHORA - timedelta(days=10))
        )
        await session.commit()

    anterior = (await _reporte(db_session_factory, AHORA - timedelta(days=3), AHORA - timedelta(days=1)))["equipos"]
    [equipo] = anterior
    assert equipo["ubicacion"] == "Estante 2"  # la ficha actual…
    assert equipo["ubicacion_periodo"] == "Estante 1"  # …pero en el periodo regía la anterior
    assert equipo["sin_registro_hasta"] is None
    assert equipo["fecha_instalacion_periodo"] is None
    assert equipo["cambios_posteriores_al_periodo"] >= 1
    assert equipo["cambios_ubicacion"] == []

    [actual] = (await _reporte(db_session_factory, AHORA - timedelta(days=1), AHORA + timedelta(hours=1)))["equipos"]
    assert actual["ubicacion_inicio_periodo"] == "Estante 1"
    assert actual["ubicacion_periodo"] == "Estante 2"
    assert actual["fecha_instalacion_periodo"] == "2026-11-01"
    assert actual["instalado_por_nombre"] == "Admin Test"
    assert actual["cambios_historial_total"] >= 2

    texto = _textos(GeneradorReporteBPAPDF()._seccion_equipos([equipo, actual]))
    assert "Estante 1 → Estante 2" in texto
    assert "por Admin Test" in texto
    assert "historial-configuracion" in texto
    assert "cambió después del período" in texto


async def test_antes_del_alta_el_pdf_declara_sin_registro_y_no_atribuye_ubicacion(
    client, token_admin, token_farmaceutico, db_session_factory
):
    alta = client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE, "ubicacion": "Estante 1", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    assert alta.status_code == 201

    [antes] = (await _reporte(db_session_factory, AHORA - timedelta(days=3), AHORA - timedelta(days=1)))["equipos"]
    assert antes["ubicacion_periodo"] is None and antes["ubicacion_inicio_periodo"] is None
    assert antes["instalado_por_periodo"] is None
    assert antes["sin_registro_hasta"] > AHORA - timedelta(days=1)

    [cruza] = (await _reporte(db_session_factory, AHORA - timedelta(days=1), AHORA + timedelta(hours=1)))["equipos"]
    assert cruza["ubicacion_inicio_periodo"] == cruza["ubicacion_periodo"] == "Estante 1"
    assert cruza["sin_registro_hasta"] is not None

    texto_antes = _textos(GeneradorReporteBPAPDF()._seccion_equipos([antes]))
    assert "Sin registro" in texto_antes and "Estante 1" not in texto_antes
    texto_cruza = _textos(GeneradorReporteBPAPDF()._seccion_equipos([cruza]))
    assert "Sin registro hasta el alta" in texto_cruza and "Estante 1" in texto_cruza


async def test_tras_la_baja_el_pdf_declara_sin_registro_y_no_atribuye_ubicacion(
    client, token_admin, token_farmaceutico, db_session_factory
):
    alta = client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE, "ubicacion": "Estante 1", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    assert alta.status_code == 201
    baja = AHORA - timedelta(days=2)
    async with db_session_factory() as session:
        await session.execute(
            update(DeviceModel)
            .where(DeviceModel.id == DEVICE)
            .values(created_at=AHORA - timedelta(days=10), activo=False, dado_de_baja_en=baja)
        )
        await session.commit()

    [despues] = (await _reporte(db_session_factory, AHORA - timedelta(days=1), AHORA))["equipos"]
    assert despues["ubicacion_periodo"] is None and despues["ubicacion_inicio_periodo"] is None
    assert despues["instalado_por_periodo"] is None
    assert despues["sin_registro_desde"].replace(tzinfo=timezone.utc) == baja

    [cruza] = (await _reporte(db_session_factory, AHORA - timedelta(days=3), AHORA))["equipos"]
    assert cruza["ubicacion_periodo"] == "Estante 1"

    texto_despues = _textos(GeneradorReporteBPAPDF()._seccion_equipos([despues]))
    assert "Sin registro (baja del equipo el" in texto_despues and "Estante 1" not in texto_despues
    texto_cruza = _textos(GeneradorReporteBPAPDF()._seccion_equipos([cruza]))
    assert "Sin registro desde la baja" in texto_cruza and "Estante 1" in texto_cruza


@pytest.mark.parametrize("clave_en_la_descarga", [True, False])
def test_el_pdf_se_compone_con_las_secciones_nuevas(
    client, token_admin, token_tecnico, token_auditor, monkeypatch, clave_en_la_descarga
):
    """Maquetación real (ReportLab) con equipo, verificación HU-37 citada y,
    sin clave HMAC al descargar, el estado `no_concluida`."""
    from src.infrastructure.config import get_settings

    monkeypatch.setattr(get_settings(), "trazabilidad_hmac_key", "k" * 40)
    client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE, "ubicacion": "Estante <1>", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    client.patch(f"/api/dispositivos/{DEVICE}/instalacion", json={"ubicacion": "Estante 2"}, headers=auth_header(token_admin))
    _ingestar(client, token_tecnico, 9.0, minutos_atras=20)
    desde, hasta = AHORA - timedelta(hours=1), AHORA + timedelta(hours=1)
    client.get(
        "/api/trazabilidad/verificar-dispositivo",
        params={"device_id": DEVICE, "desde": desde.isoformat(), "hasta": hasta.isoformat()},
        headers=auth_header(token_auditor),
    )
    if not clave_en_la_descarga:
        monkeypatch.setattr(get_settings(), "trazabilidad_hmac_key", None)

    respuesta = client.get(
        "/api/reportes/bpa/pdf",
        params={"fecha_desde": desde.isoformat(), "fecha_hasta": hasta.isoformat(), "device_id": DEVICE},
        headers=auth_header(token_auditor),
    )

    assert respuesta.status_code == 200, respuesta.text
    assert respuesta.content.startswith(b"%PDF-")
