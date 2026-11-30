"""HU-44: la retención por compromiso termina con una prueba de posesión, no
con la confirmación del administrador, y no deja de vigilar la temperatura.

Pruebas C (excursión durante la ventana), D (atacante con el token viejo) y
E (confirmar sin cambiar la consola) de la revisión del 27/10, a nivel de
backend. El banco con el nodo físico y EMQX está en
`docs/evidencias/HU-44_evidencia.md`."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from src.application.use_cases.prueba_posesion import clave_posesion, firma_esperada
from src.infrastructure.config import get_settings
from src.infrastructure.database.models import (
    AuditLogModel,
    DeviceModel,
    IncidenteOperativoModel,
    ThermalReadingModel,
)
from src.interface import main
from src.interface.api.dispositivos_router import get_broker_admin, get_publicador_desafios
from src.interface.limitador_auditoria import LIMITE_AUDITORIA
from src.interface.tareas import VigilanteSinDatos
from tests.conftest import auth_header

DEVICE_ID = "FARM-HU44POP"


class _Espia:
    configurado = True

    def __init__(self) -> None:
        self.acuses: list[dict] = []
        self.desafios: list[dict] = []
        self.expulsados: list[str] = []

    async def publish(self, topic, payload=None, qos=0, **_kwargs):
        mensaje = json.loads(payload)
        (self.desafios if mensaje.get("tipo") == "desafio_posesion" else self.acuses).append(mensaje)

    async def publicar(self, device_id: str, mensaje: str) -> bool:
        self.desafios.append(json.loads(mensaje))
        return True

    async def aprovisionar_credencial(self, device_id: str, token: str):
        return None  # modo manual (EMQX Serverless)

    async def eliminar_credencial(self, device_id: str):
        return None

    async def desconectar_cliente(self, client_id: str) -> bool:
        self.expulsados.append(client_id)
        return True


class _Broadcaster:
    def __init__(self) -> None:
        self.eventos: list[tuple[str, dict]] = []

    async def publicar(self, datos, tipo=None):
        self.eventos.append((tipo, datos))


class _Notificaciones:
    def __init__(self) -> None:
        self.avisos: list = []

    def encolar(self, aviso) -> bool:
        self.avisos.append(aviso)
        return True

    def encolar_todos(self, avisos) -> None:
        self.avisos.extend(avisos)

    async def iniciar(self) -> None:
        return None

    async def detener(self) -> None:
        return None


class _Mensaje:
    def __init__(self, sufijo: str, payload: dict) -> None:
        self.topic = f"farmacias/{DEVICE_ID}/{sufijo}"
        self.payload = json.dumps(payload).encode()


@pytest.fixture
def espia(app, monkeypatch, db_session_factory):
    get_settings.cache_clear()
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    doble = _Espia()
    monkeypatch.setattr(main, "BrokerAdmin", lambda _settings: doble)
    app.dependency_overrides[get_broker_admin] = lambda: doble
    app.dependency_overrides[get_publicador_desafios] = lambda: doble
    yield doble
    get_settings.cache_clear()


def _alta(client, token_admin) -> None:
    cabecera = auth_header(token_admin)
    assert client.post("/api/dispositivos", json={"device_id": DEVICE_ID}, headers=cabecera).status_code == 201
    assert client.post(f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={}, headers=cabecera).status_code == 200


def _rotar_por_compromiso(client, token_admin) -> str:
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar",
        json={"motivo": "token visto en un log", "causa": "compromiso"},
        headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 200 and respuesta.json()["telemetria_retenida"] is True
    return respuesta.json()["token"]


def _confirmar(client, token_admin) -> dict:
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"nota": "consola"}, headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 200
    return respuesta.json()


def _telemetria(reading_id: str, temperatura: float = 4.0) -> dict:
    return {
        "device_id": DEVICE_ID, "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        "temperatura_interna": temperatura, "temperatura_ambiental": 20.0, "humedad_ambiental": 50.0,
        "apertura_refrigerador": False, "estado_conectividad": "online", "reading_id": reading_id,
    }


def _evento(event_type: str, detail: dict | None = None) -> dict:
    cuerpo = {
        "schema_version": "1.0", "device_id": DEVICE_ID, "event_type": event_type, "boot_id": 687,
        "time_quality": "sntp_synced",
    }
    if detail is not None:
        cuerpo["detail"] = detail
    return cuerpo


def _respuesta(token: str, nonce: str) -> dict:
    return _evento("prueba_posesion", {"nonce": nonce, "hmac": firma_esperada(clave_posesion(token), nonce, DEVICE_ID)})


async def _filas(db_session_factory, modelo, *condiciones):
    async with db_session_factory() as session:
        return (await session.execute(select(modelo).where(*condiciones))).scalars().all()


async def _acciones(db_session_factory) -> list[str]:
    return [a.accion for a in await _filas(db_session_factory, AuditLogModel)]


async def _incidentes_abiertos(db_session_factory) -> set[str]:
    filas = await _filas(
        db_session_factory, IncidenteOperativoModel,
        IncidenteOperativoModel.device_id == DEVICE_ID, IncidenteOperativoModel.resuelto_en.is_(None),
    )
    return {f.tipo for f in filas}


async def test_la_rotacion_por_compromiso_abre_monitoreo_suspendido_y_lo_avisa(
    client, token_admin, espia, db_session_factory, app
):
    notificaciones = _Notificaciones()
    app.state.notificaciones = notificaciones
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)

    assert await _incidentes_abiertos(db_session_factory) == {"monitoreo_suspendido"}
    assert [a.tipo for a in notificaciones.avisos] == ["monitoreo_suspendido"]
    estado = client.get("/api/dispositivos/estado-operativo", headers=auth_header(token_admin)).json()
    nodo = next(e for e in estado if e["id"] == DEVICE_ID)
    assert nodo["estado_operativo"] == "MONITOREO_SUSPENDIDO"
    assert [i["tipo"] for i in nodo["incidencias_operativas"]] == ["monitoreo_suspendido"]


async def test_sin_datos_no_se_abre_durante_la_retencion(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("antes")), _Broadcaster(), espia)
    _rotar_por_compromiso(client, token_admin)

    vigilante = VigilanteSinDatos(db_session_factory, _Broadcaster(), None, 30, 3)
    await vigilante.ejecutar_una_vez(datetime.now(tz=timezone.utc) + timedelta(minutes=10))

    assert "sin_datos" not in await _incidentes_abiertos(db_session_factory)


async def test_c_excursion_en_lectura_retenida_alerta_con_origen_no_verificado(
    client, token_admin, espia, db_session_factory
):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    notificaciones, broadcaster = _Notificaciones(), _Broadcaster()

    for _ in range(3):  # el nodo reintenta la misma lectura: un solo episodio
        await main._procesar_lectura_mqtt(
            _Mensaje("lecturas", _telemetria("calor", 11.5)), broadcaster, espia, notificaciones
        )

    assert await _filas(db_session_factory, ThermalReadingModel) == []  # sigue sin persistirse
    incidente = (await _filas(
        db_session_factory, IncidenteOperativoModel, IncidenteOperativoModel.tipo == "excursion_no_verificada"
    ))[0]
    assert incidente.detalle["temperatura_interna"] == 11.5
    assert incidente.detalle["origen_verificado"] is False
    assert [a.tipo for a in notificaciones.avisos] == ["excursion_no_verificada"]
    assert ("excursion_no_verificada" in [t for t, _ in broadcaster.eventos])
    assert (await _acciones(db_session_factory)).count("EXCURSION_NO_VERIFICADA_DETECTADA") == 1


def _telemetria_simulada(temperatura: float = 12.5) -> dict:
    cuerpo = json.loads(
        (Path(__file__).resolve().parent.parent / "fixtures" / "contrato_v1"
         / "telemetria_demo_excursion_simulada.json").read_text(encoding="utf-8")
    )
    cuerpo.update(
        device_id=DEVICE_ID, temp_ds18b20=temperatura,
        captured_at=datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
    )
    return cuerpo


async def test_lectura_simulada_retenida_de_un_equipo_no_demo_no_abre_excursion(
    client, token_admin, espia, db_session_factory
):
    """BE-015 dentro de la retención (HU-44): la autorización va antes que la
    marca `simulated`, pero una lectura que el propio equipo declara simulada
    no es evidencia; en un equipo no demo no abre `excursion_no_verificada`,
    ni avisa por correo ni por SSE. La retención y el desafío siguen."""
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    notificaciones, broadcaster = _Notificaciones(), _Broadcaster()

    await main._procesar_lectura_mqtt(
        _Mensaje("lecturas", _telemetria_simulada(12.5)), broadcaster, espia, notificaciones
    )

    assert "excursion_no_verificada" not in await _incidentes_abiertos(db_session_factory)
    assert notificaciones.avisos == []
    assert "excursion_no_verificada" not in [t for t, _ in broadcaster.eventos]
    acciones = await _acciones(db_session_factory)
    assert "EXCURSION_NO_VERIFICADA_DETECTADA" not in acciones
    assert "LECTURA_RETENIDA_ROTACION_COMPROMISO" in acciones
    retenida = [
        a for a in await _filas(db_session_factory, AuditLogModel)
        if a.accion == "LECTURA_RETENIDA_ROTACION_COMPROMISO"
    ][-1]
    assert retenida.detalle.get("simulated") is True
    assert await _filas(db_session_factory, ThermalReadingModel) == []
    assert espia.acuses == []  # rechazo transitorio de la retención: sin acuse
    dispositivo = (await _filas(db_session_factory, DeviceModel, DeviceModel.id == DEVICE_ID))[0]
    assert dispositivo.rotacion_por_compromiso is True  # la retención sigue
    assert dispositivo.pop_nonce is not None and espia.desafios  # y el desafío de posesión también


async def test_lectura_simulada_retenida_de_un_equipo_demo_si_vigila_la_temperatura(
    client, token_admin, espia, db_session_factory
):
    """En un equipo demo las lecturas simuladas son su operación normal: la
    regla 2-8 °C de la retención se aplica igual que a las demás."""
    _alta(client, token_admin)
    async with db_session_factory() as session:
        dispositivo = await session.get(DeviceModel, DEVICE_ID)
        dispositivo.es_demo = True
        await session.commit()
    _rotar_por_compromiso(client, token_admin)
    notificaciones = _Notificaciones()

    await main._procesar_lectura_mqtt(
        _Mensaje("lecturas", _telemetria_simulada(12.5)), _Broadcaster(), espia, notificaciones
    )

    assert "excursion_no_verificada" in await _incidentes_abiertos(db_session_factory)
    assert [a.tipo for a in notificaciones.avisos] == ["excursion_no_verificada"]


async def test_c_la_muestra_vigente_detecta_la_excursion_aunque_la_cola_este_detenida(
    client, token_admin, espia, db_session_factory
):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    notificaciones = _Notificaciones()
    captura = datetime.now(tz=timezone.utc).isoformat()

    await main._procesar_evento_mqtt(
        _Mensaje("eventos", _evento("lectura_vigente", {"seq_no": 95, "temperatura_interna": 1.2, "captured_at": captura})),
        _Broadcaster(), espia, notificaciones,
    )
    # Un sensor en falla nunca dispara la regla (P3).
    await main._procesar_evento_mqtt(
        _Mensaje("eventos", _evento("lectura_vigente", {"seq_no": 96, "temperatura_interna": None})),
        _Broadcaster(), espia, notificaciones,
    )

    assert "excursion_no_verificada" in await _incidentes_abiertos(db_session_factory)
    assert len(notificaciones.avisos) == 1


async def test_la_muestra_vigente_se_ignora_fuera_de_la_retencion(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    await main._procesar_evento_mqtt(
        _Mensaje("eventos", _evento("lectura_vigente", {"seq_no": 5, "temperatura_interna": 12.0})), _Broadcaster(), espia
    )
    assert await _incidentes_abiertos(db_session_factory) == set()


async def test_prueba_de_posesion_valida_termina_la_retencion(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    token = _rotar_por_compromiso(client, token_admin)
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("r1", 11.0)), _Broadcaster(), espia)
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]
    broadcaster = _Broadcaster()

    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(token, nonce)), broadcaster, espia)
    # El nodo reenvía desde LittleFS lo retenido: ahora sí se persiste y acusa.
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("r1", 11.0)), _Broadcaster(), espia)

    dispositivo = (await _filas(db_session_factory, DeviceModel, DeviceModel.id == DEVICE_ID))[0]
    assert dispositivo.rotacion_por_compromiso is False and dispositivo.pop_nonce is None
    assert len(await _filas(db_session_factory, ThermalReadingModel)) == 1
    assert espia.acuses[-1]["estado"] == "commit_confirmado"
    assert await _incidentes_abiertos(db_session_factory) == set()
    acciones = await _acciones(db_session_factory)
    assert "CREDENCIAL_POSESION_VERIFICADA" in acciones
    assert {"MONITOREO_SUSPENDIDO_RESUELTO", "EXCURSION_NO_VERIFICADA_RESUELTO"} <= set(acciones)
    assert ("prueba_posesion", {"device_id": DEVICE_ID, "verificada": True, "motivo": "verificada"}) in broadcaster.eventos


async def test_e_confirmar_sin_cambiar_la_consola_no_sale_de_la_retencion(
    client, token_admin, espia, db_session_factory
):
    """El broker rechazó el relevo (la contraseña no cambió) y el nodo volvió
    con el token anterior: firma con él y la retención sigue."""
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]

    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta("token-anterior-filtrado", nonce)), _Broadcaster(), espia)
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("e1")), _Broadcaster(), espia)

    assert await _filas(db_session_factory, ThermalReadingModel) == []
    falla = [a for a in await _filas(db_session_factory, AuditLogModel) if a.accion == "PRUEBA_POSESION_FALLIDA"]
    assert falla and falla[0].detalle["motivo"] == "firma_invalida"


async def test_d_el_atacante_no_puede_reutilizar_ni_inventar_un_nonce(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    token = _rotar_por_compromiso(client, token_admin)
    # Antes de confirmar la consola no hay prueba posible.
    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(token, "ab" * 16)), _Broadcaster(), espia)
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]
    # Un nonce que el backend no emitió.
    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(token, "cd" * 16)), _Broadcaster(), espia)

    motivos = [a.detalle["motivo"] for a in await _filas(db_session_factory, AuditLogModel)
               if a.accion == "PRUEBA_POSESION_FALLIDA"]
    assert motivos == ["consola_pendiente", "nonce_desconocido"]

    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(token, nonce)), _Broadcaster(), espia)
    # El mismo nonce ya no sirve para una segunda rotación ni para repetir la respuesta.
    dispositivo = (await _filas(db_session_factory, DeviceModel, DeviceModel.id == DEVICE_ID))[0]
    assert dispositivo.rotacion_por_compromiso is False and dispositivo.pop_nonce is None


async def test_el_nonce_caduca(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    token = _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]
    async with db_session_factory() as session:
        dispositivo = await session.get(DeviceModel, DEVICE_ID)
        dispositivo.pop_nonce_emitido_en = datetime.now(tz=timezone.utc) - timedelta(minutes=11)
        await session.commit()

    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(token, nonce)), _Broadcaster(), espia)

    motivos = [a.detalle["motivo"] for a in await _filas(db_session_factory, AuditLogModel)
               if a.accion == "PRUEBA_POSESION_FALLIDA"]
    assert motivos == ["nonce_caducado"]


async def test_una_sesion_nueva_recibe_otra_vez_el_mismo_desafio(client, token_admin, espia, db_session_factory):
    """El desafío enviado al confirmar puede perderse con la sesión expulsada: el
    `online` de la reconexión lo reenvía enseguida, con EL MISMO nonce."""
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    primero = espia.desafios[-1]["nonce"]

    await main._procesar_evento_mqtt(_Mensaje("eventos", _evento("online", {"rssi_dbm": -60})), _Broadcaster(), espia)
    # Una lectura retenida inmediatamente después no lo reenvía otra vez (≥ 30 s).
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("s1")), _Broadcaster(), espia)

    assert [d["nonce"] for d in espia.desafios] == [primero, primero]


async def test_la_respuesta_al_primer_desafio_sirve_aunque_se_haya_reenviado(
    client, token_admin, espia, db_session_factory
):
    """Confirmar → `online` → respuesta al nonce de la API: verificada y sin
    fallos espurios en la bitácora."""
    _alta(client, token_admin)
    token = _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    primero = espia.desafios[0]["nonce"]
    await main._procesar_evento_mqtt(_Mensaje("eventos", _evento("online", {"rssi_dbm": -60})), _Broadcaster(), espia)

    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(token, primero)), _Broadcaster(), espia)

    acciones = await _acciones(db_session_factory)
    assert "CREDENCIAL_POSESION_VERIFICADA" in acciones
    assert "PRUEBA_POSESION_FALLIDA" not in acciones


async def test_respuestas_falsas_en_bucle_dejan_una_sola_fila_por_minuto(
    client, token_admin, espia, db_session_factory
):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]
    for _ in range(20):
        await main._procesar_evento_mqtt(
            _Mensaje("eventos", _respuesta("token-anterior-filtrado", nonce)), _Broadcaster(), espia
        )
    for n in range(10):
        await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria(f"falsa-{n}")), _Broadcaster(), espia)

    acciones = await _acciones(db_session_factory)
    assert acciones.count("PRUEBA_POSESION_FALLIDA") == 1
    assert acciones.count("LECTURA_RETENIDA_ROTACION_COMPROMISO") == 1


async def test_los_fallos_en_bucle_solo_avisan_una_vez_por_sse(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]
    sse = _Broadcaster()
    for _ in range(5):
        await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta("token-anterior-filtrado", nonce)), sse, espia)

    assert [d["motivo"] for tipo, d in sse.eventos if tipo == "prueba_posesion"] == ["firma_invalida"]


async def test_al_verificar_se_auditan_los_intentos_que_solo_se_contaron(
    client, token_admin, espia, db_session_factory
):
    _alta(client, token_admin)
    token = _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]
    for _ in range(4):
        await main._procesar_evento_mqtt(
            _Mensaje("eventos", _respuesta("token-anterior-filtrado", nonce)), _Broadcaster(), espia
        )
    for n in range(3):
        await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria(f"falsa-{n}")), _Broadcaster(), espia)

    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(token, nonce)), _Broadcaster(), espia)

    cierre = [a for a in await _filas(db_session_factory, AuditLogModel) if a.accion == "RETENCION_INTENTOS_SUPRIMIDOS"]
    assert len(cierre) == 1
    assert cierre[0].detalle["suprimidos_sin_auditar"] == {"pop_fallida:firma_invalida": 3, "lectura_retenida": 2}


async def _respuestas_falsas(espia, n: int) -> None:
    nonce = espia.desafios[-1]["nonce"]
    for _ in range(n):
        await main._procesar_evento_mqtt(
            _Mensaje("eventos", _respuesta("token-anterior-filtrado", nonce)), _Broadcaster(), espia
        )


async def _filas_suprimidos(db_session_factory) -> list:
    return [a for a in await _filas(db_session_factory, AuditLogModel) if a.accion == "RETENCION_INTENTOS_SUPRIMIDOS"]


async def test_si_el_atacante_deja_de_publicar_el_vigilante_audita_lo_contado(
    client, token_admin, espia, db_session_factory, monkeypatch
):
    """5 respuestas falsas y nada más: sin el vigilante, las 4 que solo se
    contaron no saldrían nunca en la bitácora."""
    reloj = [1000.0]
    monkeypatch.setattr(LIMITE_AUDITORIA, "_reloj", lambda: reloj[0])
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    await _respuestas_falsas(espia, 5)
    vigilante = VigilanteSinDatos(db_session_factory, _Broadcaster(), None, 30, 3)

    await vigilante.ejecutar_una_vez()
    assert await _filas_suprimidos(db_session_factory) == []  # la ventana sigue abierta

    reloj[0] += 61
    await vigilante.ejecutar_una_vez()
    volcado = await _filas_suprimidos(db_session_factory)
    assert len(volcado) == 1
    assert volcado[0].detalle == {
        "suprimidos_sin_auditar": {"pop_fallida:firma_invalida": 4}, "cierre": "ventana_vencida",
    }


async def test_revocar_durante_la_retencion_audita_lo_contado(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    await _respuestas_falsas(espia, 3)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "token filtrado"},
        headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200  # HU-44 esc. 3: ahora con el resultado en el cuerpo
    cierre = await _filas_suprimidos(db_session_factory)
    assert len(cierre) == 1
    assert cierre[0].detalle == {"suprimidos_sin_auditar": {"pop_fallida:firma_invalida": 2}, "cierre": "revocacion"}


async def test_revocar_con_la_consola_pendiente_no_termina_la_retencion_en_silencio(
    client, token_admin, espia, db_session_factory
):
    """HU-44 esc. 3: revocar anula el «aprovisionar» pendiente de una rotación
    por compromiso, pero no la retención: sin cierre auditado, el incidente
    monitoreo_suspendido quedaba abierto para siempre y la prueba de posesión
    de una rotación posterior ya no podía cerrarlo."""
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "token filtrado"},
        headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200
    dispositivo = (await _filas(db_session_factory, DeviceModel, DeviceModel.id == DEVICE_ID))[0]
    assert dispositivo.rotacion_por_compromiso is True
    assert await _incidentes_abiertos(db_session_factory) == {"monitoreo_suspendido"}

    # Una rotación posterior (aunque sea preventiva) termina con la prueba de
    # posesión, que cierra la retención y sus incidentes.
    rotada = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": "nuevo token"},
        headers=auth_header(token_admin),
    )
    assert rotada.status_code == 200
    assert _confirmar(client, token_admin)["posesion_pendiente"] is True
    nonce = espia.desafios[-1]["nonce"]
    await main._procesar_evento_mqtt(_Mensaje("eventos", _respuesta(rotada.json()["token"], nonce)), _Broadcaster(), espia)

    assert await _incidentes_abiertos(db_session_factory) == set()
    assert "MONITOREO_SUSPENDIDO_RESUELTO" in await _acciones(db_session_factory)


async def test_una_rotacion_nueva_audita_lo_contado_en_la_retencion_anterior(
    client, token_admin, espia, db_session_factory
):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    await _respuestas_falsas(espia, 3)

    _rotar_por_compromiso(client, token_admin)

    cierre = await _filas_suprimidos(db_session_factory)
    assert len(cierre) == 1
    assert cierre[0].detalle == {"suprimidos_sin_auditar": {"pop_fallida:firma_invalida": 2}, "cierre": "rotacion"}


async def test_un_nonce_a_punto_de_caducar_no_se_reenvia(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    _confirmar(client, token_admin)
    viejo = espia.desafios[-1]["nonce"]
    async with db_session_factory() as session:
        dispositivo = await session.get(DeviceModel, DEVICE_ID)
        dispositivo.pop_nonce_emitido_en = datetime.now(tz=timezone.utc) - timedelta(minutes=9, seconds=30)
        await session.commit()

    await main._procesar_evento_mqtt(_Mensaje("eventos", _evento("online", {"rssi_dbm": -60})), _Broadcaster(), espia)

    assert espia.desafios[-1]["nonce"] != viejo


async def test_reenviar_desafio_expulsa_la_sesion_y_reenvia_el_nonce(client, token_admin, espia, db_session_factory):
    """Caso E: tras corregir la consola, el administrador fuerza la reconexión."""
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    antes = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/reenviar-desafio", headers=auth_header(token_admin)
    )
    assert antes.status_code == 409  # consola aún pendiente: no hay prueba que pedir
    _confirmar(client, token_admin)
    nonce = espia.desafios[-1]["nonce"]
    espia.expulsados.clear()

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/reenviar-desafio", headers=auth_header(token_admin)
    )

    assert respuesta.status_code == 200 and respuesta.json()["posesion_pendiente"] is True
    assert espia.expulsados == [DEVICE_ID]
    assert espia.desafios[-1]["nonce"] == nonce
    assert "DESAFIO_POSESION_REENVIADO" in await _acciones(db_session_factory)
    dispositivo = (await _filas(db_session_factory, DeviceModel, DeviceModel.id == DEVICE_ID))[0]
    assert dispositivo.sesion_expulsada_motivo == "reenvio_desafio"


async def test_la_excursion_abierta_guarda_la_ultima_lectura(client, token_admin, espia, db_session_factory):
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    for temperatura, seq in ((11.5, 1), (5.0, 2)):
        await main._procesar_evento_mqtt(
            _Mensaje("eventos", _evento("lectura_vigente", {"seq_no": seq, "temperatura_interna": temperatura})),
            _Broadcaster(), espia,
        )

    incidente = (await _filas(
        db_session_factory, IncidenteOperativoModel, IncidenteOperativoModel.tipo == "excursion_no_verificada"
    ))[0]
    assert incidente.resuelto_en is None  # un episodio por ventana
    assert incidente.detalle["temperatura_interna"] == 11.5
    assert incidente.detalle["ultima_temperatura_interna"] == 5.0 and incidente.detalle["ultima_en_rango"] is True


async def test_una_lectura_retenida_anterior_no_pisa_la_ultima_lectura(
    client, token_admin, espia, db_session_factory
):
    """El drenaje FIFO reintenta la lectura más antigua: si llega después de la
    muestra vigente, no debe presentarse como la temperatura actual."""
    _alta(client, token_admin)
    _rotar_por_compromiso(client, token_admin)
    t0 = datetime.now(tz=timezone.utc) - timedelta(minutes=3)
    for temperatura, seq, captura in ((12.0, 1, t0), (5.0, 3, t0 + timedelta(minutes=2))):
        await main._procesar_evento_mqtt(
            _Mensaje("eventos", _evento("lectura_vigente", {
                "seq_no": seq, "temperatura_interna": temperatura, "captured_at": captura.isoformat(),
            })),
            _Broadcaster(), espia,
        )
    retenida = {**_telemetria("cola-2", 11.0), "timestamp": (t0 + timedelta(minutes=1)).isoformat()}
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", retenida), _Broadcaster(), espia)

    incidente = (await _filas(
        db_session_factory, IncidenteOperativoModel, IncidenteOperativoModel.tipo == "excursion_no_verificada"
    ))[0]
    assert incidente.detalle["ultima_temperatura_interna"] == 5.0
    assert incidente.detalle["ultima_captura"] == (t0 + timedelta(minutes=2)).isoformat()


async def test_el_par_lwt_online_de_una_rotacion_se_audita_como_reconexion(
    client, token_admin, espia, db_session_factory
):
    """El LWT y el `online` que siguen a la expulsión de la sesión no son una
    caída del nodo: la bitácora los marca como reconexión por rotación."""
    _alta(client, token_admin)
    await main._procesar_evento_mqtt(_Mensaje("eventos", _evento("online", {"rssi_dbm": -60})), _Broadcaster(), espia)
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar",
        json={"motivo": "rotación programada", "causa": "preventiva"}, headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 200

    lwt = {"schema_version": "1.0", "device_id": DEVICE_ID, "event_type": "lwt_offline", "boot_id": 687}
    await main._procesar_evento_mqtt(_Mensaje("eventos", lwt), _Broadcaster(), espia)
    await main._procesar_evento_mqtt(_Mensaje("eventos", _evento("online", {"rssi_dbm": -60})), _Broadcaster(), espia)

    filas = [a for a in await _filas(db_session_factory, AuditLogModel)
             if a.accion in ("DISPOSITIVO_OFFLINE", "DISPOSITIVO_ONLINE")]
    motivos = [(a.accion, (a.detalle or {}).get("motivo")) for a in filas]
    # El alta también confirma la consola y expulsa la sesión.
    assert motivos[0] == ("DISPOSITIVO_ONLINE", "reconexion_por_confirmacion_consola")
    assert motivos[-2:] == [("DISPOSITIVO_OFFLINE", "reconexion_por_rotacion"),
                            ("DISPOSITIVO_ONLINE", "reconexion_por_rotacion")]
