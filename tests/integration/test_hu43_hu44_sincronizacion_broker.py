"""HU-43 esc. 4 / HU-44 esc. 3 / HU-10: el resultado de la sincronización con el
broker queda en la bitácora también cuando el broker SÍ la confirmó.

Antes solo se auditaba lo que quedaba pendiente (BROKER_OPERACION_PENDIENTE).
Con la API del broker (EMQX 5 completo o Dedicated), el aprovisionamiento, el
retiro del usuario y la expulsión de la sesión no dejaban ningún evento: la
evidencia del «resultado de la operación en EMQX» que piden los criterios
no existía. Ahora cada llamada que el broker confirma deja
BROKER_OPERACION_SINCRONIZADA (append-only, encadenada en la cadena del
dispositivo, como los demás eventos del broker) y una expulsión que el broker
no hizo deja BROKER_OPERACION_FALLIDA."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from src.infrastructure.config import get_settings
from src.infrastructure.database.models import AuditLogModel, TraceabilityRecordModel, UserModel
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.interface.api.dispositivos_router import get_broker_admin
from tests.conftest import auth_header

DEVICE_ID = "FARM-SYNC-01"


class _BrokerApi:
    """EMQX 5 completo/Dedicated: el backend gestiona usuarios y sesiones por API."""

    configurado = True
    gestiona_usuarios = True

    def __init__(self) -> None:
        self.credencial: bool | None = True
        self.expulsion: bool | None = True
        # Tokens que el backend intentó cargar en el broker, en orden.
        self.aprovisionados: list[str] = []

    async def aprovisionar_credencial(self, device_id: str, token: str):
        self.aprovisionados.append(token)
        return self.credencial

    async def eliminar_credencial(self, device_id: str):
        return self.credencial

    async def desconectar_cliente(self, client_id: str):
        return self.expulsion


@pytest.fixture
def broker(app):
    get_settings.cache_clear()
    doble = _BrokerApi()
    app.dependency_overrides[get_broker_admin] = lambda: doble
    yield doble
    get_settings.cache_clear()


def _alta(client, token_admin):
    respuesta = client.post("/api/dispositivos", json={"device_id": DEVICE_ID}, headers=auth_header(token_admin))
    assert respuesta.status_code == 201
    return respuesta.json()


async def _eventos(db_session_factory, accion: str) -> list[AuditLogModel]:
    async with db_session_factory() as session:
        return list(
            (
                await session.execute(
                    select(AuditLogModel).where(AuditLogModel.accion == accion).order_by(AuditLogModel.created_at)
                )
            ).scalars().all()
        )


async def _operaciones(db_session_factory, accion: str) -> list[str]:
    return [e.detalle["operacion"] for e in await _eventos(db_session_factory, accion)]


async def _eslabones(db_session_factory, tipo: str) -> list[TraceabilityRecordModel]:
    async with db_session_factory() as session:
        return list(
            (
                await session.execute(
                    select(TraceabilityRecordModel)
                    .where(TraceabilityRecordModel.tipo_evento == tipo)
                    .order_by(TraceabilityRecordModel.chain_seq)
                )
            ).scalars().all()
        )


async def test_alta_aprovisionada_por_api_queda_auditada_y_encadenada(
    client, token_admin, broker, db_session_factory
):
    cuerpo = _alta(client, token_admin)

    assert cuerpo["credencial"]["credencial_aprovisionada"] is True
    assert cuerpo["broker_pendiente"] is None
    eventos = await _eventos(db_session_factory, "BROKER_OPERACION_SINCRONIZADA")
    assert [e.detalle for e in eventos] == [{"operacion": "aprovisionar", "origen": "alta"}]
    evento = eventos[0]
    assert evento.resultado == "exitoso"
    assert evento.recurso == f"dispositivos/{DEVICE_ID}/broker"
    async with db_session_factory() as session:
        admin = (await session.execute(select(UserModel).where(UserModel.email == "admin@farmacia.example.org"))).scalar_one()
    assert evento.usuario_id == admin.id
    assert await _operaciones(db_session_factory, "BROKER_OPERACION_PENDIENTE") == []

    # Eslabón propio en la cadena del dispositivo, como BROKER_OPERACION_PENDIENTE.
    eslabones = await _eslabones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA")
    assert [(e.chain_id, e.payload["operacion"]) for e in eslabones] == [(DEVICE_ID, "aprovisionar")]
    assert eslabones[0].payload["actor_id"] == str(admin.id)
    # Y la fila de la bitácora también va encadenada en la cadena del dispositivo.
    auditadas = [
        e for e in await _eslabones(db_session_factory, "AUDIT_LOG")
        if e.payload["accion"] == "BROKER_OPERACION_SINCRONIZADA"
    ]
    assert [e.chain_id for e in auditadas] == [DEVICE_ID]


async def test_baja_por_api_audita_el_retiro_y_la_expulsion(client, token_admin, broker, db_session_factory):
    _alta(client, token_admin)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/baja", json={"motivo": "falla_hardware", "descripcion": "sensor dañado"},
        headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200
    eventos = await _eventos(db_session_factory, "BROKER_OPERACION_SINCRONIZADA")
    assert [e.detalle for e in eventos[1:]] == [
        {"operacion": "retirar", "origen": "baja", "motivo": "falla_hardware"},
        {"operacion": "expulsar_sesion", "origen": "baja", "motivo": "falla_hardware"},
    ]
    assert {e.resultado for e in eventos} == {"exitoso"}


async def test_rotacion_por_api_espera_el_relevo_y_lo_carga_al_confirmar(
    client, token_admin, broker, db_session_factory
):
    """HU-44 esc. 2: el token nuevo va PRIMERO al nodo (`mqtt_relevo`) y después al
    broker. Con el broker por API la rotación no lo carga ni expulsa la sesión:
    queda «esperando_relevo» hasta que el administrador confirma con el token."""
    _alta(client, token_admin)
    cabecera = auth_header(token_admin)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": "programada"}, headers=cabecera,
    )

    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    token = cuerpo["token"]
    assert cuerpo["sesion_broker_cerrada"] is None and cuerpo["credencial_aprovisionada"] is None
    assert "mqtt_relevo" in cuerpo["mensaje_broker"]
    # Solo el aprovisionamiento del alta: la rotación todavía no tocó el broker.
    assert await _operaciones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA") == ["aprovisionar"]
    dispositivo = next(d for d in client.get("/api/dispositivos", headers=cabecera).json() if d["id"] == DEVICE_ID)
    assert dispositivo["broker_pendiente"] == "aprovisionar"
    assert dispositivo["broker_pendiente_motivo"] == "esperando_relevo"

    url = f"/api/dispositivos/{DEVICE_ID}/broker/confirmar"
    assert client.post(url, json={}, headers=cabecera).status_code == 422  # falta el token
    assert client.post(url, json={"token": "x" * 43}, headers=cabecera).status_code == 422  # no es el emitido
    confirmada = client.post(url, json={"token": token, "nota": "relevo cargado"}, headers=cabecera)

    assert confirmada.status_code == 200, confirmada.text
    assert confirmada.json()["broker_pendiente"] is None
    assert await _operaciones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA") == [
        "aprovisionar", "aprovisionar", "expulsar_sesion",
    ]
    relevo = (await _eventos(db_session_factory, "BROKER_OPERACION_SINCRONIZADA"))[1]
    assert relevo.detalle == {"operacion": "aprovisionar", "origen": "relevo_confirmado"}


async def test_relevo_rechazado_por_la_api_sigue_pendiente(client, token_admin, broker, db_session_factory):
    _alta(client, token_admin)
    cabecera = auth_header(token_admin)
    token = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": "programada"}, headers=cabecera,
    ).json()["token"]
    broker.credencial = False

    respuesta = client.post(f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"token": token}, headers=cabecera)

    assert respuesta.status_code == 502
    dispositivo = next(d for d in client.get("/api/dispositivos", headers=cabecera).json() if d["id"] == DEVICE_ID)
    assert dispositivo["broker_pendiente"] == "aprovisionar"


async def test_revocacion_por_api_audita_retiro_y_expulsion(client, token_admin, broker, db_session_factory):
    _alta(client, token_admin)

    assert client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    ).status_code == 200  # HU-44 esc. 3: ahora con el resultado en el cuerpo

    assert await _operaciones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA") == [
        "aprovisionar", "retirar", "expulsar_sesion",
    ]
    eslabones = await _eslabones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA")
    assert [e.payload["operacion"] for e in eslabones] == ["aprovisionar", "retirar", "expulsar_sesion"]
    assert {e.chain_id for e in eslabones} == {DEVICE_ID}


async def test_en_modo_manual_la_expulsion_por_api_tambien_se_audita(
    client, token_admin, broker, db_session_factory
):
    """EMQX Serverless: el usuario se retira a mano (pendiente), pero la API sí
    expulsó la sesión; las dos cosas quedan en la bitácora."""
    broker.credencial = None
    _alta(client, token_admin)

    client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )

    assert await _operaciones(db_session_factory, "BROKER_OPERACION_PENDIENTE") == ["aprovisionar", "retirar"]
    assert await _operaciones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA") == ["expulsar_sesion"]


async def test_expulsion_que_el_broker_no_hizo_queda_como_fallida(
    client, token_admin, broker, db_session_factory
):
    """HU-44 esc. 3: el sistema no informa éxito en silencio."""
    _alta(client, token_admin)
    broker.expulsion = False

    client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )

    fallidas = await _eventos(db_session_factory, "BROKER_OPERACION_FALLIDA")
    assert [(e.detalle, e.resultado) for e in fallidas] == [
        ({"operacion": "expulsar_sesion", "origen": "revocacion", "motivo": "expuesto"}, "fallido")
    ]
    assert [e.chain_id for e in await _eslabones(db_session_factory, "BROKER_OPERACION_FALLIDA")] == [DEVICE_ID]
    assert "expulsar_sesion" not in await _operaciones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA")


def _estado(client, token_admin) -> dict:
    return next(
        d for d in client.get("/api/dispositivos", headers=auth_header(token_admin)).json() if d["id"] == DEVICE_ID
    )


def test_revocacion_confirmada_por_el_broker_devuelve_su_resultado(client, token_admin, broker):
    """HU-44 esc. 3: la respuesta dice qué hizo el broker (credencial retirada y
    sesión expulsada) en lugar de un 204 sin cuerpo."""
    _alta(client, token_admin)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert cuerpo["device_id"] == DEVICE_ID
    assert cuerpo["credencial_broker_retirada"] is True
    assert cuerpo["sesion_broker_cerrada"] is True
    assert cuerpo["broker_pendiente"] is None
    assert cuerpo["mensaje_broker"] is None


async def test_expulsion_fallida_en_la_revocacion_se_informa_y_queda_pendiente(
    client, token_admin, broker, db_session_factory
):
    """HU-44 esc. 3: si el broker no expulsa la sesión, la revocación no informa
    éxito en silencio: la respuesta lo dice y el dispositivo queda con la
    expulsión pendiente (visible, auditada y encadenada) hasta corregirla."""
    _alta(client, token_admin)
    broker.expulsion = False

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert cuerpo["credencial_broker_retirada"] is True
    assert cuerpo["sesion_broker_cerrada"] is False
    assert cuerpo["broker_pendiente"] == "expulsar_sesion"
    assert "no expulsó la sesión" in cuerpo["mensaje_broker"]
    estado = _estado(client, token_admin)
    assert estado["broker_pendiente"] == "expulsar_sesion"
    assert estado["broker_pendiente_motivo"] == "api_broker_error"
    assert estado["broker_pendiente_desde"] is not None
    assert await _operaciones(db_session_factory, "BROKER_OPERACION_PENDIENTE") == ["expulsar_sesion"]
    eslabones = await _eslabones(db_session_factory, "BROKER_OPERACION_PENDIENTE")
    assert [(e.chain_id, e.payload["operacion"]) for e in eslabones] == [(DEVICE_ID, "expulsar_sesion")]


async def test_confirmar_reintenta_la_expulsion_pendiente(client, token_admin, broker, db_session_factory):
    """HU-44 esc. 3: la corrección del pendiente reutiliza la confirmación, que
    vuelve a expulsar la sesión; si el broker la cierra, el pendiente se limpia."""
    _alta(client, token_admin)
    broker.expulsion = False
    client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )
    broker.expulsion = True

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"nota": "sesión expulsada"},
        headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200
    assert respuesta.json()["broker_pendiente"] is None
    reintento = (await _eventos(db_session_factory, "BROKER_OPERACION_SINCRONIZADA"))[-1]
    assert reintento.detalle == {"operacion": "expulsar_sesion", "origen": "consola_confirmada"}


def test_reintento_de_expulsion_fallido_mantiene_el_pendiente(client, token_admin, broker):
    _alta(client, token_admin)
    broker.expulsion = False
    client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={}, headers=auth_header(token_admin)
    )

    assert respuesta.status_code == 200
    assert respuesta.json()["broker_pendiente"] == "expulsar_sesion"
    assert respuesta.json()["broker_pendiente_motivo"] == "api_broker_error"


def test_retiro_pendiente_tiene_prioridad_sobre_la_expulsion_fallida(client, token_admin, broker):
    """Modo manual: el usuario sigue en el broker. El pendiente es «retirar»
    (confirmarlo vuelve a expulsar la sesión) y la respuesta dice que la sesión
    tampoco se cerró."""
    broker.credencial = None
    _alta(client, token_admin)
    broker.expulsion = False

    cuerpo = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    ).json()

    assert cuerpo["credencial_broker_retirada"] is None
    assert cuerpo["sesion_broker_cerrada"] is False
    assert cuerpo["broker_pendiente"] == "retirar"
    assert "consola de EMQX" in cuerpo["mensaje_broker"]
    assert _estado(client, token_admin)["broker_pendiente"] == "retirar"


def _rotar_con_relevo(client, token_admin) -> str:
    """HU-44 esc. 2 con el broker por API: queda «aprovisionar» esperando el relevo."""
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/rotar", json={"motivo": "programada"},
        headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 200
    assert _estado(client, token_admin)["broker_pendiente_motivo"] == "esperando_relevo"
    return respuesta.json()["token"]


def _revocar(client, token_admin) -> dict:
    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 200
    return respuesta.json()


async def test_hu44_esc3_revocar_durante_el_relevo_no_vuelve_a_cargar_el_token_revocado(
    client, token_admin, broker, db_session_factory
):
    """HU-44 esc. 3: una rotación esperando el relevo deja «aprovisionar»
    pendiente. Si después se revoca y el broker no expulsa la sesión, el
    pendiente es la expulsión (no el aprovisionamiento anulado) y confirmarlo
    reintenta la expulsión sin volver a cargar en EMQX el token revocado."""
    _alta(client, token_admin)
    token = _rotar_con_relevo(client, token_admin)
    broker.expulsion = False

    cuerpo = _revocar(client, token_admin)

    assert cuerpo["credencial_broker_retirada"] is True
    assert cuerpo["sesion_broker_cerrada"] is False
    assert cuerpo["broker_pendiente"] == "expulsar_sesion"
    assert cuerpo["broker_pendiente_motivo"] == "api_broker_error"
    assert "reintentar la expulsión" in cuerpo["mensaje_broker"]
    revocacion = (await _eslabones(db_session_factory, "REVOCACION_CREDENCIAL_DISPOSITIVO"))[-1]
    assert revocacion.payload["pendiente_anulado"] == "aprovisionar"

    cargados_antes = list(broker.aprovisionados)
    broker.expulsion = True
    confirmada = client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"token": token}, headers=auth_header(token_admin),
    )

    assert confirmada.status_code == 200, confirmada.text
    assert confirmada.json()["broker_pendiente"] is None
    assert confirmada.json()["mqtt_token_activo"] is False
    assert broker.aprovisionados == cargados_antes  # el token revocado no volvió al broker


def test_hu44_esc3_revocar_anula_el_aprovisionamiento_pendiente(client, token_admin, broker):
    """Revocada la credencial, no queda nada que aprovisionar: el pendiente del
    relevo se anula y no hay operación que confirmar."""
    _alta(client, token_admin)
    token = _rotar_con_relevo(client, token_admin)

    cuerpo = _revocar(client, token_admin)

    assert cuerpo["broker_pendiente"] is None
    assert cuerpo["mensaje_broker"] is None
    assert client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"token": token}, headers=auth_header(token_admin),
    ).status_code == 409


def test_hu44_esc3_baja_anula_el_aprovisionamiento_pendiente(client, token_admin, broker):
    _alta(client, token_admin)
    _rotar_con_relevo(client, token_admin)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/baja", json={"motivo": "falla_hardware"}, headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200
    assert respuesta.json()["broker_pendiente"] is None


async def test_hu44_esc3_confirmar_el_relevo_de_una_credencial_revocada_se_rechaza(
    client, token_admin, broker, db_session_factory
):
    """Defensa para filas anteriores a la anulación: un «aprovisionar»
    esperando el relevo sobre una credencial ya revocada no se confirma, porque
    cargaría en el broker un token que el backend ya no acepta."""
    _alta(client, token_admin)
    token = _rotar_con_relevo(client, token_admin)
    _revocar(client, token_admin)
    async with db_session_factory() as session:
        await SQLAlchemyDeviceRepository(session).marcar_pendiente_broker(
            DEVICE_ID, "aprovisionar", "esperando_relevo", None, datetime.now(tz=timezone.utc)
        )
        await session.commit()
    cargados_antes = list(broker.aprovisionados)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"token": token}, headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 409
    assert "revocada" in respuesta.json()["detail"]
    assert broker.aprovisionados == cargados_antes
    assert _estado(client, token_admin)["broker_pendiente"] == "aprovisionar"


async def test_hu44_esc3_una_rotacion_no_borra_en_silencio_la_expulsion_pendiente(
    client, token_admin, broker, db_session_factory
):
    """HU-44 esc. 3: la revocación no cerró la sesión abierta («expulsar_sesion»
    pendiente). Una rotación posterior deja «aprovisionar» esperando el relevo:
    el reemplazo queda auditado y encadenado, y si al confirmar el relevo la
    expulsión vuelve a fallar, la expulsión sigue pendiente en vez de perderse."""
    _alta(client, token_admin)
    broker.expulsion = False
    assert _revocar(client, token_admin)["broker_pendiente"] == "expulsar_sesion"

    token = _rotar_con_relevo(client, token_admin)

    [reemplazo] = [
        e for e in await _eventos(db_session_factory, "BROKER_OPERACION_PENDIENTE")
        if e.detalle["operacion"] == "aprovisionar"
    ]
    assert reemplazo.detalle["reemplaza"] == "expulsar_sesion"
    assert (await _eslabones(db_session_factory, "BROKER_OPERACION_PENDIENTE"))[-1].payload["reemplaza"] == (
        "expulsar_sesion"
    )

    confirmada = client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"token": token}, headers=auth_header(token_admin),
    )

    assert confirmada.status_code == 200, confirmada.text
    assert confirmada.json()["broker_pendiente"] == "expulsar_sesion"

    broker.expulsion = True
    reintento = client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={}, headers=auth_header(token_admin),
    )
    assert reintento.status_code == 200
    assert reintento.json()["broker_pendiente"] is None


def test_hu44_esc3_una_expulsion_posterior_exitosa_limpia_el_pendiente(client, token_admin, broker):
    """HU-44 esc. 3: si una revocación posterior sí expulsa la sesión, el
    pendiente de expulsión se limpia: la respuesta no puede decir a la vez que
    la sesión se cerró y que su expulsión sigue pendiente."""
    _alta(client, token_admin)
    broker.expulsion = False
    assert _revocar(client, token_admin)["broker_pendiente"] == "expulsar_sesion"
    broker.expulsion = True

    cuerpo = _revocar(client, token_admin)

    assert cuerpo["sesion_broker_cerrada"] is True
    assert cuerpo["broker_pendiente"] is None
    assert cuerpo["mensaje_broker"] is None
    assert _estado(client, token_admin)["broker_pendiente"] is None


def test_hu44_esc3_baja_con_expulsion_exitosa_limpia_el_pendiente(client, token_admin, broker):
    _alta(client, token_admin)
    broker.expulsion = False
    _revocar(client, token_admin)
    broker.expulsion = True

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/baja", json={"motivo": "falla_hardware"}, headers=auth_header(token_admin),
    )

    assert respuesta.status_code == 200
    assert respuesta.json()["broker_pendiente"] is None


async def test_sin_api_del_broker_no_se_inventa_ningun_resultado(
    client, token_admin, broker, db_session_factory
):
    """Sin BROKER_API_URL no se intentó nada: queda el pendiente, sin éxito ni fallo."""
    broker.credencial = None
    broker.expulsion = None
    _alta(client, token_admin)

    client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "expuesto"},
        headers=auth_header(token_admin),
    )

    assert await _operaciones(db_session_factory, "BROKER_OPERACION_SINCRONIZADA") == []
    assert await _operaciones(db_session_factory, "BROKER_OPERACION_FALLIDA") == []
    assert await _operaciones(db_session_factory, "BROKER_OPERACION_PENDIENTE") == ["aprovisionar", "retirar"]


async def test_confirmar_la_consola_audita_la_expulsion_posterior(
    client, token_admin, broker, db_session_factory
):
    broker.credencial = None
    _alta(client, token_admin)

    assert client.post(
        f"/api/dispositivos/{DEVICE_ID}/broker/confirmar", json={"nota": "usuario creado"},
        headers=auth_header(token_admin),
    ).status_code == 200

    eventos = await _eventos(db_session_factory, "BROKER_OPERACION_SINCRONIZADA")
    assert [e.detalle for e in eventos] == [{"operacion": "expulsar_sesion", "origen": "consola_confirmada"}]


def test_el_tecnico_no_puede_disparar_operaciones_del_broker(client, token_admin, token_tecnico, broker):
    """RBAC: las operaciones que sincronizan con el broker son solo de ADMINISTRADOR."""
    _alta(client, token_admin)

    respuesta = client.post(
        f"/api/dispositivos/{DEVICE_ID}/credenciales/revocar", json={"motivo": "x"},
        headers=auth_header(token_tecnico),
    )

    assert respuesta.status_code == 403
