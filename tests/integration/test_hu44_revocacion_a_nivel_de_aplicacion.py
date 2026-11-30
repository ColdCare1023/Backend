"""HU-44: revocar la credencial corta el aporte de evidencia del nodo en el
backend aunque el broker todavía lo deje conectar.

Con EMQX Serverless el usuario del broker se retira a mano en la consola
(`BROKER_USUARIOS_MODO=manual`), así que entre la revocación y ese retiro el nodo
comprometido puede reconectarse con el token anterior. El backend no persiste su
telemetría, audita cada intento y expulsa la sesión."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from src.infrastructure.config import get_settings
from src.infrastructure.database.models import AuditLogModel, IncidenteOperativoModel, ThermalReadingModel
from src.interface import main
from src.interface.api.dispositivos_router import get_broker_admin
from tests.conftest import auth_header

DEVICE_ID = "FARM-HU44APP"


class _Espia:
    configurado = True

    def __init__(self) -> None:
        self.acuses: list[dict] = []
        self.expulsados: list[str] = []
        self.orden: list[str] = []

    async def publish(self, topic, payload=None, qos=0, **_kwargs):
        self.acuses.append(json.loads(payload))
        self.orden.append("acuse")

    async def aprovisionar_credencial(self, device_id: str, token: str):
        return None  # modo manual: el usuario se crea a mano en la consola

    async def eliminar_credencial(self, device_id: str):
        return None  # modo manual: el usuario sigue vivo en el broker

    async def desconectar_cliente(self, client_id: str) -> bool:
        self.expulsados.append(client_id)
        self.orden.append("expulsion")
        return True


class _Broadcaster:
    async def publicar(self, *_a, **_k):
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
    yield doble
    get_settings.cache_clear()


def _alta_y_rotacion(client, token_admin) -> None:
    cabecera = auth_header(token_admin)
    assert client.post("/api/dispositivos", json={"device_id": DEVICE_ID}, headers=cabecera).status_code == 201
    assert client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": "alta"}, headers=cabecera
    ).status_code == 200


def _revocar(client, token_admin) -> None:
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar",
        json={"motivo": "token expuesto"},
        headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 200  # HU-44 esc. 3: ahora con el resultado en el cuerpo


def _telemetria(reading_id: str) -> dict:
    return {
        "device_id": DEVICE_ID, "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        "temperatura_interna": 4.0, "temperatura_ambiental": 20.0, "humedad_ambiental": 50.0,
        "apertura_refrigerador": False, "estado_conectividad": "online", "reading_id": reading_id,
    }


async def _lecturas(db_session_factory) -> list:
    async with db_session_factory() as session:
        return (
            await session.execute(select(ThermalReadingModel).where(ThermalReadingModel.device_id == DEVICE_ID))
        ).all()


async def _acciones(db_session_factory) -> list[str]:
    async with db_session_factory() as session:
        return list((await session.execute(select(AuditLogModel.accion))).scalars().all())


async def test_credencial_vigente_acepta_la_lectura(client, token_admin, espia, db_session_factory):
    _alta_y_rotacion(client, token_admin)

    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("r1")), _Broadcaster(), espia)

    assert espia.acuses[-1]["estado"] != "dispositivo_no_autorizado"
    assert len(await _lecturas(db_session_factory)) == 1


async def test_lectura_con_credencial_revocada_no_se_persiste_y_se_audita(
    client, token_admin, espia, db_session_factory
):
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)  # el usuario sigue en el broker (modo manual): el nodo aún puede publicar

    await main._procesar_lectura_mqtt(
        _Mensaje("lecturas", {**_telemetria("r2"), "boot_id": 1, "seq_no": 5}), _Broadcaster(), espia
    )

    assert espia.acuses[-1]["estado"] == "dispositivo_no_autorizado"
    # `revoked`, no `rejected`: el firmware lo ignora y conserva la lectura en su cola.
    assert espia.acuses[-1]["status"] == "revoked"
    assert await _lecturas(db_session_factory) == []
    assert "LECTURA_RECHAZADA_CREDENCIAL_REVOCADA" in await _acciones(db_session_factory)
    assert espia.expulsados[-1] == DEVICE_ID


@pytest.mark.parametrize("temperatura_reenviada", [4.0, 9.5], ids=["mismo_contenido", "contenido_distinto"])
async def test_reenvio_de_identidad_ya_guardada_con_credencial_revocada_se_rechaza(
    client, token_admin, espia, db_session_factory, temperatura_reenviada
):
    """HU-44 esc. 1 (y HU-22 esc. 4, orden): tras revocar, TODA telemetría del
    nodo se rechaza y audita con `dispositivo_no_autorizado`, también la que
    reutiliza una identidad (boot_id, seq_no) ya persistida. La credencial se
    comprueba antes de buscar duplicados: un reenvío idéntico no recibe
    `duplicate` y uno con otro contenido no abre LECTURA_CONFLICTO ni el
    incidente `colision_clave` (con su correo)."""
    _alta_y_rotacion(client, token_admin)
    identidad = {"boot_id": 3, "seq_no": 7}
    original = {**_telemetria("r-ident"), **identidad}
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", original), _Broadcaster(), espia)
    assert espia.acuses[-1]["estado"] == "commit_confirmado"
    _revocar(client, token_admin)

    reenvio = {**original, "temperatura_interna": temperatura_reenviada}
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", reenvio), _Broadcaster(), espia)

    assert espia.acuses[-1]["estado"] == "dispositivo_no_autorizado"
    assert espia.acuses[-1]["status"] == "revoked"
    acciones = await _acciones(db_session_factory)
    assert "LECTURA_RECHAZADA_CREDENCIAL_REVOCADA" in acciones
    assert "LECTURA_CONFLICTO" not in acciones
    assert "COLISION_CLAVE_DETECTADA" not in acciones
    async with db_session_factory() as session:
        assert (await session.execute(select(IncidenteOperativoModel))).all() == []
    lecturas = await _lecturas(db_session_factory)
    assert len(lecturas) == 1 and lecturas[0][0].temperatura_interna == 4.0
    assert espia.expulsados[-1] == DEVICE_ID


async def test_lectura_simulada_con_credencial_revocada_se_rechaza_como_no_autorizada(
    client, token_admin, espia, db_session_factory
):
    """HU-44 esc. 1 frente a BE-015: la credencial se comprueba ANTES que la
    marca `simulated`. Un equipo revocado que publique simulated=true recibe
    `dispositivo_no_autorizado`/`revoked`, se audita como credencial revocada
    y se expulsa su sesión; no `payload_rechazado` sin expulsión."""
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)
    simulada = json.loads(
        (Path(__file__).resolve().parent.parent / "fixtures" / "contrato_v1"
         / "telemetria_demo_excursion_simulada.json").read_text(encoding="utf-8")
    )
    simulada.update(
        device_id=DEVICE_ID, captured_at=datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
    )

    await main._procesar_lectura_mqtt(_Mensaje("lecturas", simulada), _Broadcaster(), espia)

    assert espia.acuses[-1]["estado"] == "dispositivo_no_autorizado"
    assert espia.acuses[-1]["status"] == "revoked"
    acciones = await _acciones(db_session_factory)
    assert "LECTURA_RECHAZADA_CREDENCIAL_REVOCADA" in acciones
    assert "LECTURA_SIMULADA_RECHAZADA" not in acciones
    assert await _lecturas(db_session_factory) == []
    assert espia.expulsados[-1] == DEVICE_ID


async def test_revocada_publica_el_acuse_antes_de_expulsar_y_expulsa_una_vez(
    client, token_admin, espia, db_session_factory
):
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)
    espia.orden.clear()

    for n in range(3):
        await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria(f"r{n}")), _Broadcaster(), espia)

    # El acuse sale antes de la expulsión (que se lo llevaría) y en cada intento;
    # la expulsión, una sola vez por ventana.
    assert espia.orden == ["acuse", "expulsion", "acuse", "acuse"]
    filas = [a for a in await _acciones(db_session_factory) if a == "LECTURA_RECHAZADA_CREDENCIAL_REVOCADA"]
    assert len(filas) == 1  # tope de auditoría: el resto solo se cuenta


async def test_evento_con_credencial_revocada_no_altera_el_estado(client, token_admin, espia, db_session_factory):
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)

    evento = {"device_id": DEVICE_ID, "tipo_evento": "lwt_online", "timestamp": datetime.now(tz=timezone.utc).isoformat()}
    await main._procesar_evento_mqtt(_Mensaje("eventos", evento), _Broadcaster())

    acciones = await _acciones(db_session_factory)
    assert "EVENTO_CREDENCIAL_REVOCADA" in acciones
    assert "DISPOSITIVO_ONLINE" not in acciones


async def test_rotar_despues_de_revocar_no_reactiva_la_sesion_revocada(
    client, token_admin, espia, db_session_factory
):
    """HU-44 esc. 1 (decisión provisional R5): en modo manual el broker sigue
    aceptando el token revocado hasta que se edite la consola. Una rotación
    posterior a la revocación no puede reabrir la ingesta a esa sesión: se
    trata como rotación por compromiso y la telemetría queda retenida (sin
    persistir ni acusar) hasta la confirmación de la consola y la prueba de
    posesión del token nuevo."""
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": "reemplazo"}, headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 200
    assert respuesta.json()["telemetria_retenida"] is True
    acuses_antes = len(espia.acuses)

    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("r3")), _Broadcaster(), espia)

    assert await _lecturas(db_session_factory) == []
    assert len(espia.acuses) == acuses_antes
    acciones = await _acciones(db_session_factory)
    assert "LECTURA_RETENIDA_ROTACION_COMPROMISO" in acciones


async def test_rotar_despues_de_revocar_con_broker_por_api_restablece_la_ingesta(
    client, token_admin, espia, db_session_factory, monkeypatch
):
    """Si el broker confirma por API el token nuevo y expulsa la sesión, el
    token revocado ya no entra: no hay sesión revocada que reactivar."""
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)

    async def _aprovisionada(device_id, token):
        return True

    monkeypatch.setattr(espia, "aprovisionar_credencial", _aprovisionada)
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": "reemplazo"}, headers=auth_header(token_admin)
    )
    assert respuesta.json()["telemetria_retenida"] is False

    await main._procesar_lectura_mqtt(_Mensaje("lecturas", _telemetria("r4")), _Broadcaster(), espia)

    assert espia.acuses[-1]["estado"] == "commit_confirmado"
    assert len(await _lecturas(db_session_factory)) == 1


@pytest.mark.parametrize(
    "invalido",
    [
        {"temperatura_interna": "no-es-numero"},
        {"estado_conectividad": "desconocido", "humedad_ambiental": 500.0},
    ],
)
async def test_payload_invalido_de_un_equipo_revocado_recibe_no_autorizado(
    client, token_admin, espia, db_session_factory, invalido
):
    """HU-44 esc. 1 (decisión provisional R5): la autorización precede a la
    validación del esquema en el acuse. Un equipo revocado que publica un
    payload inválido recibe `dispositivo_no_autorizado`/`revoked`, se audita
    como credencial revocada, no se persiste y se expulsa su sesión (no
    `payload_rechazado`, que el nodo trataría como un error de formato)."""
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)
    espia.expulsados.clear()

    mensaje = {**_telemetria("r-malo"), "boot_id": 9, "seq_no": 1, **invalido}
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", mensaje), _Broadcaster(), espia)

    assert espia.acuses[-1]["estado"] == "dispositivo_no_autorizado"
    assert espia.acuses[-1]["status"] == "revoked"
    acciones = await _acciones(db_session_factory)
    assert "LECTURA_RECHAZADA_CREDENCIAL_REVOCADA" in acciones
    assert "LECTURA_RECHAZADA_ESQUEMA" not in acciones
    assert await _lecturas(db_session_factory) == []
    assert espia.expulsados == [DEVICE_ID]


async def test_payload_invalido_de_un_equipo_vigente_sigue_siendo_payload_rechazado(
    client, token_admin, espia, db_session_factory
):
    _alta_y_rotacion(client, token_admin)
    mensaje = {**_telemetria("r-malo"), "boot_id": 9, "seq_no": 1, "temperatura_interna": "x"}
    await main._procesar_lectura_mqtt(_Mensaje("lecturas", mensaje), _Broadcaster(), espia)

    assert espia.acuses[-1]["estado"] == "payload_rechazado"
    assert "LECTURA_RECHAZADA_ESQUEMA" in await _acciones(db_session_factory)


class _MensajeCrudo:
    def __init__(self, sufijo: str, payload: bytes) -> None:
        self.topic = f"farmacias/{DEVICE_ID}/{sufijo}"
        self.payload = payload


@pytest.mark.parametrize(
    "crudo",
    [
        # v1.0 con un event_type fuera del contrato.
        json.dumps({"schema_version": "1.0", "device_id": DEVICE_ID, "event_type": "no-existe"}).encode(),
        # Formato anterior al contrato con un tipo inválido.
        json.dumps({"device_id": DEVICE_ID, "tipo_evento": "xx", "timestamp": "ayer"}).encode(),
        # Ni siquiera es JSON.
        b"{no-json",
        # Excede el techo de bytes antes de deserializar.
        b"x" * (6 * 1024),
    ],
    ids=["v1_invalido", "legado_invalido", "no_json", "desmesurado"],
)
async def test_evento_invalido_de_un_equipo_revocado_se_audita_y_se_expulsa(
    client, token_admin, espia, db_session_factory, crudo
):
    """HU-44 esc. 1: «rechaza y audita toda telemetría y todo evento
    posterior». Un evento inválido de un equipo revocado no puede quedar solo
    en el log: se audita como evento de credencial revocada y se expulsa la
    sesión, igual que una lectura inválida."""
    _alta_y_rotacion(client, token_admin)
    _revocar(client, token_admin)
    espia.expulsados.clear()
    antes = await _acciones(db_session_factory)

    await main._procesar_evento_mqtt(_MensajeCrudo("eventos", crudo), _Broadcaster(), espia)

    nuevas = (await _acciones(db_session_factory))[len(antes):]
    assert nuevas == ["EVENTO_CREDENCIAL_REVOCADA"]
    assert espia.expulsados == [DEVICE_ID]


async def test_evento_invalido_de_un_equipo_vigente_no_se_audita_como_revocado(
    client, token_admin, espia, db_session_factory
):
    _alta_y_rotacion(client, token_admin)
    espia.expulsados.clear()
    crudo = json.dumps({"schema_version": "1.0", "device_id": DEVICE_ID, "event_type": "no-existe"}).encode()

    await main._procesar_evento_mqtt(_MensajeCrudo("eventos", crudo), _Broadcaster(), espia)

    assert "EVENTO_CREDENCIAL_REVOCADA" not in await _acciones(db_session_factory)
    assert espia.expulsados == []
