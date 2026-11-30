"""HU-44 esc. 3: cada rotación o revocación deja UN evento append-only
(OPERACION_CREDENCIAL_DISPOSITIVO, en la cadena del dispositivo) con user_id,
device_id, motivo, timestamp y el resultado de la operación en EMQX. Las filas
enlazadas anteriores (ROTAR/REVOCAR y BROKER_OPERACION_*) se conservan. Si el
broker no confirma (falla la actualización o la expulsión), la respuesta no
informa éxito: dice `resultado_broker` = error o broker_pendiente y deja el
pendiente visible (`broker_pendiente`)."""

import pytest
from sqlalchemy import select

from src.infrastructure.config import get_settings
from src.infrastructure.database.models import TraceabilityRecordModel, UserModel
from src.interface.api.dispositivos_router import get_broker_admin
from tests.conftest import auth_header

DEVICE_ID = "FARM-HU44EVT"
EVENTO = "OPERACION_CREDENCIAL_DISPOSITIVO"


class _Broker:
    configurado = True
    gestiona_usuarios = False

    def __init__(self) -> None:
        self.credencial: bool | None = True
        self.expulsion: bool | None = True

    async def aprovisionar_credencial(self, device_id: str, token: str):
        return self.credencial

    async def eliminar_credencial(self, device_id: str):
        return self.credencial

    async def desconectar_cliente(self, client_id: str):
        return self.expulsion


@pytest.fixture
def broker(app):
    get_settings.cache_clear()
    doble = _Broker()
    app.dependency_overrides[get_broker_admin] = lambda: doble
    yield doble
    get_settings.cache_clear()


def _alta(client, token_admin) -> None:
    assert client.post(
        "/api/dispositivos", json={"device_id": DEVICE_ID}, headers=auth_header(token_admin)
    ).status_code == 201


def _rotar(client, token_admin, motivo="rotación de rutina") -> dict:
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": motivo}, headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()


def _revocar(client, token_admin, motivo="token expuesto") -> dict:
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": motivo}, headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()


async def _eventos(db_session_factory) -> list[TraceabilityRecordModel]:
    async with db_session_factory() as session:
        return (
            await session.execute(
                select(TraceabilityRecordModel)
                .where(TraceabilityRecordModel.chain_id == DEVICE_ID, TraceabilityRecordModel.tipo_evento == EVENTO)
                .order_by(TraceabilityRecordModel.chain_seq)
            )
        ).scalars().all()


async def _admin_id(db_session_factory) -> str:
    async with db_session_factory() as session:
        return str(
            (await session.execute(select(UserModel.id).where(UserModel.email == "admin@farmacia.example.org"))).scalar_one()
        )


async def test_rotacion_sincronizada_deja_un_evento_con_todos_los_campos(
    client, token_admin, broker, db_session_factory
):
    _alta(client, token_admin)
    cuerpo = _rotar(client, token_admin)

    assert cuerpo["resultado_broker"] == "sincronizado"
    assert cuerpo["broker_pendiente"] is None
    eventos = await _eventos(db_session_factory)
    assert len(eventos) == 1
    payload = eventos[0].payload
    assert payload["user_id"] == await _admin_id(db_session_factory)
    assert payload["device_id"] == DEVICE_ID
    assert payload["operacion"] == "rotacion"
    assert payload["motivo"] == "rotación de rutina"
    assert payload["timestamp"]
    assert payload["resultado"] == "sincronizado"
    assert payload["broker"] == {
        "credencial": True, "sesion_cerrada": True, "broker_pendiente": None, "broker_pendiente_motivo": None,
    }
    assert cuerpo["evento_id"] == str(eventos[0].id)


async def test_revocacion_en_modo_manual_queda_pendiente_y_lo_dice(client, token_admin, broker, db_session_factory):
    _alta(client, token_admin)
    _rotar(client, token_admin)
    broker.credencial = None  # modo manual: el usuario se retira en la consola

    cuerpo = _revocar(client, token_admin)

    assert cuerpo["resultado_broker"] == "broker_pendiente"
    assert cuerpo["broker_pendiente"] == "retirar"
    eventos = await _eventos(db_session_factory)
    assert [e.payload["operacion"] for e in eventos] == ["rotacion", "revocacion"]
    revocacion = eventos[-1].payload
    assert revocacion["motivo"] == "token expuesto"
    assert revocacion["resultado"] == "broker_pendiente"
    assert revocacion["broker"]["credencial"] is None
    assert revocacion["broker"]["broker_pendiente"] == "retirar"


async def test_revocacion_con_expulsion_fallida_no_informa_exito(client, token_admin, broker, db_session_factory):
    _alta(client, token_admin)
    _rotar(client, token_admin)
    broker.expulsion = False

    cuerpo = _revocar(client, token_admin)

    assert cuerpo["resultado_broker"] == "error"
    assert cuerpo["sesion_broker_cerrada"] is False
    assert cuerpo["broker_pendiente"] == "expulsar_sesion"
    evento = (await _eventos(db_session_factory))[-1].payload
    assert evento["resultado"] == "error"
    assert evento["broker"]["sesion_cerrada"] is False
    assert evento["broker"]["broker_pendiente"] == "expulsar_sesion"


async def test_rotacion_con_aprovisionamiento_fallido_no_informa_exito(
    client, token_admin, broker, db_session_factory
):
    _alta(client, token_admin)
    broker.credencial = False

    cuerpo = _rotar(client, token_admin)

    assert cuerpo["resultado_broker"] == "error"
    assert cuerpo["credencial_aprovisionada"] is False
    assert cuerpo["broker_pendiente"] == "aprovisionar"
    assert (await _eventos(db_session_factory))[-1].payload["resultado"] == "error"


async def test_rotacion_con_expulsion_fallida_deja_pendiente_expulsar(
    client, token_admin, broker, db_session_factory
):
    """Antes la rotación solo dejaba BROKER_OPERACION_FALLIDA: respondía 200
    sin pendiente y la sesión anterior seguía abierta en silencio."""
    _alta(client, token_admin)
    broker.expulsion = False

    cuerpo = _rotar(client, token_admin)

    assert cuerpo["resultado_broker"] == "error"
    assert cuerpo["sesion_broker_cerrada"] is False
    assert cuerpo["broker_pendiente"] == "expulsar_sesion"
    dispositivo = next(
        d for d in client.get("/api/dispositivos", headers=auth_header(token_admin)).json() if d["id"] == DEVICE_ID
    )
    assert dispositivo["broker_pendiente"] == "expulsar_sesion"
    assert (await _eventos(db_session_factory))[-1].payload["resultado"] == "error"


async def test_el_evento_se_encadena_y_conserva_las_filas_enlazadas(client, token_admin, broker, db_session_factory):
    _alta(client, token_admin)
    _rotar(client, token_admin)
    _revocar(client, token_admin)

    async with db_session_factory() as session:
        tipos = (
            await session.execute(
                select(TraceabilityRecordModel.tipo_evento)
                .where(TraceabilityRecordModel.chain_id == DEVICE_ID)
                .order_by(TraceabilityRecordModel.chain_seq)
            )
        ).scalars().all()
    assert "ROTACION_CREDENCIAL_DISPOSITIVO" in tipos and "REVOCACION_CREDENCIAL_DISPOSITIVO" in tipos
    # El evento unificado es posterior al resultado del broker de cada operación.
    assert tipos.count(EVENTO) == 2
    assert tipos.index("REVOCACION_CREDENCIAL_DISPOSITIVO") < len(tipos) - 1 - tipos[::-1].index(EVENTO)


def _baja(client, token_admin, motivo="falla_hardware") -> dict:
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/baja", json={"motivo": motivo}, headers=auth_header(token_admin)
    )
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()


async def test_baja_sincronizada_deja_el_evento_unificado(client, token_admin, broker, db_session_factory):
    """HU-44 esc. 3: la baja también revoca la credencial; deja el mismo
    evento unificado que una revocación, con operación «baja»."""
    _alta(client, token_admin)
    _rotar(client, token_admin)

    cuerpo = _baja(client, token_admin)

    assert cuerpo["resultado_broker"] == "sincronizado"
    assert cuerpo["credencial_broker_retirada"] is True
    assert cuerpo["sesion_broker_cerrada"] is True
    evento = (await _eventos(db_session_factory))[-1]
    assert evento.payload["operacion"] == "baja"
    assert evento.payload["motivo"] == "falla_hardware"
    assert evento.payload["user_id"] == await _admin_id(db_session_factory)
    assert evento.payload["resultado"] == "sincronizado"
    assert cuerpo["evento_id"] == str(evento.id)


async def test_baja_con_expulsion_fallida_no_informa_exito(client, token_admin, broker, db_session_factory):
    """Antes: 200 con broker_pendiente=None y solo un logger.warning."""
    _alta(client, token_admin)
    _rotar(client, token_admin)
    broker.expulsion = False

    cuerpo = _baja(client, token_admin)

    assert cuerpo["resultado_broker"] == "error"
    assert cuerpo["sesion_broker_cerrada"] is False
    assert cuerpo["broker_pendiente"] == "expulsar_sesion"
    assert cuerpo["mensaje_broker"]
    evento = (await _eventos(db_session_factory))[-1].payload
    assert evento["operacion"] == "baja"
    assert evento["resultado"] == "error"
    assert evento["broker"]["broker_pendiente"] == "expulsar_sesion"


async def test_baja_con_retiro_fallido_queda_pendiente_y_lo_dice(client, token_admin, broker, db_session_factory):
    _alta(client, token_admin)
    _rotar(client, token_admin)
    broker.credencial = False

    cuerpo = _baja(client, token_admin)

    assert cuerpo["resultado_broker"] == "error"
    assert cuerpo["credencial_broker_retirada"] is False
    assert cuerpo["broker_pendiente"] == "retirar"
    assert (await _eventos(db_session_factory))[-1].payload["resultado"] == "error"
