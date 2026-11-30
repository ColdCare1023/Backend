"""HU-55 («HU-56» en la numeración antigua): /health (liveness para Railway) y /health/detalle (operador)."""

import pytest

from tests.conftest import auth_header


def test_health_responde_sin_autenticacion(client):
    respuesta = client.get("/health")
    assert respuesta.status_code == 200
    assert respuesta.json()["status"] == "ok"


def test_health_detalle_exige_administrador(client, token_tecnico):
    assert client.get("/health/detalle").status_code == 401
    assert client.get("/health/detalle", headers=auth_header(token_tecnico)).status_code == 403


def test_health_detalle_informa_bd_y_mqtt(client, token_admin):
    respuesta = client.get("/health/detalle", headers=auth_header(token_admin))
    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert cuerpo["db"] == "ok"
    assert cuerpo["status"] == "ok"
    # En pruebas la ingesta MQTT no arranca (ENVIRONMENT=test).
    assert cuerpo["mqtt"]["habilitado"] is False
    assert cuerpo["mqtt"]["conectado"] is False
    # Sin BROKER_API_URL no se comprueba la API del broker al arrancar.
    assert cuerpo["broker_api"] == "sin_configurar"


def test_health_detalle_informa_la_cabeza_de_migraciones_del_codigo(client, token_admin):
    """HU-55 esc. 1: con `alembic_head` la evidencia de despliegue comprueba que
    la base está en la última migración del código, no solo en alguna."""
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    raiz = Path(__file__).resolve().parents[2]
    config = Config(str(raiz / "alembic.ini"))
    config.set_main_option("script_location", str(raiz / "alembic"))
    esperada = ScriptDirectory.from_config(config).get_current_head()

    cuerpo = client.get("/health/detalle", headers=auth_header(token_admin)).json()

    assert esperada and cuerpo["alembic_head"] == esperada


def test_health_detalle_degradado_si_la_api_del_broker_fallo(client, token_admin, app):
    app.state.broker_api = False
    try:
        cuerpo = client.get("/health/detalle", headers=auth_header(token_admin)).json()
    finally:
        app.state.broker_api = None

    assert cuerpo["broker_api"] == "error"
    assert cuerpo["status"] == "degradado"


def test_health_detalle_informa_el_comando_de_arranque(client, token_admin, monkeypatch):
    """HU-12 esc. 4 / HU-55 esc. 1: el operador comprueba en producción que el
    proceso arrancó con scripts.arrancar_api (1 worker, proxy de confianza) y
    no con un comando escrito a mano en el panel de la plataforma."""
    monkeypatch.delenv("COLDCARE_ARRANQUE", raising=False)
    monkeypatch.delenv("COLDCARE_WORKERS", raising=False)
    sin_lanzador = client.get("/health/detalle", headers=auth_header(token_admin)).json()
    assert sin_lanzador["arranque"] == {"lanzador": None, "workers": None}

    monkeypatch.setenv("COLDCARE_ARRANQUE", "scripts.arrancar_api")
    monkeypatch.setenv("COLDCARE_WORKERS", "1")
    cuerpo = client.get("/health/detalle", headers=auth_header(token_admin)).json()
    assert cuerpo["arranque"] == {"lanzador": "scripts.arrancar_api", "workers": 1}
    # El bloque del proxy sigue presente (B-11).
    assert {"esquema", "ip_cliente", "forwarded_allow_ips"} <= set(cuerpo["proxy"])


def test_hu12_esc2_health_detalle_informa_los_mensajes_descartados_por_cola_llena(client, token_admin, monkeypatch):
    """HU-12 esc. 2 / HU-55: el descarte por cola llena de un equipo no frena la
    ingesta, pero el operador debe verlo sin revisar logs, y distinguir las
    lecturas (el nodo las reenvía) de los eventos perdidos (no se reenvían)."""
    from src.infrastructure.mqtt import mqtt_client

    monkeypatch.setattr(mqtt_client.ESTADO_CONEXION, "descartados_cola_llena", 7)
    monkeypatch.setattr(mqtt_client.ESTADO_CONEXION, "eventos_perdidos_cola_llena", 2)

    cuerpo = client.get("/health/detalle", headers=auth_header(token_admin)).json()

    assert cuerpo["mqtt"]["descartados_cola_llena"] == 7
    assert cuerpo["mqtt"]["eventos_perdidos_cola_llena"] == 2


# --- D4 (banco de integración g3): /health/detalle con PostgreSQL caído ---------
#
# La autenticación consulta la BD (revocación del jti, usuario vigente) ANTES del
# handler. Con PostgreSQL detenido el endpoint respondía 500 sin JSON justo
# cuando el operador lo necesita (HU-12 esc. 4 / HU-55 esc. 4).

# Puerto 1 de loopback: la conexión se rechaza al instante, como con el
# contenedor de PostgreSQL detenido en el banco (ConnectionRefusedError).
URL_BD_INACCESIBLE = "postgresql+asyncpg://coldcare:coldcare@127.0.0.1:1/coldcare"

CLAVES_SOLO_CON_SESION_VERIFICADA = {
    "alembic_revision",
    "alembic_head",
    "broker_api",
    "arranque",
    "proxy",
    "vigilancia_sin_datos",
    "respaldos",
    "modelo_ia",
}



@pytest.fixture
def bd_caida(app):
    """Sustituye la sesión de las rutas por una contra un PostgreSQL inaccesible
    (después de que los fixtures de token hayan hecho login con la BD de pruebas)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.interface.api import deps

    motores = []

    async def get_db_caida():
        motor = create_async_engine(URL_BD_INACCESIBLE, pool_pre_ping=True)
        motores.append(motor)
        async with async_sessionmaker(motor, expire_on_commit=False)() as sesion:
            yield sesion
        await motor.dispose()

    anterior = app.dependency_overrides.get(deps.get_db)
    app.dependency_overrides[deps.get_db] = get_db_caida
    yield
    app.dependency_overrides[deps.get_db] = anterior
    assert motores, "la ruta debía pedir una sesión de BD"


def _verificar_resumen_bd_inaccesible(respuesta):
    cuerpo = respuesta.json()
    assert cuerpo["status"] == "degradado"
    assert cuerpo["db"] == "error"
    # HU-12 esc. 4: como mínimo el estado de la conexión MQTT y de la BD.
    assert set(cuerpo["mqtt"]) >= {"habilitado", "tarea_activa", "conectado", "desde"}
    assert cuerpo["mqtt"]["conectado"] is False
    assert "worker_activo" in cuerpo["notificaciones"]
    # La sesión no pudo comprobarse (revocación, usuario activo, rol vigente):
    # se dice, y no se entrega nada más que el resumen.
    assert cuerpo["sesion_verificada"] is False
    assert not CLAVES_SOLO_CON_SESION_VERIFICADA & set(cuerpo)
    assert "Traceback" not in respuesta.text and "ConnectionRefused" not in respuesta.text


def test_d4_bd_caida_el_admin_recibe_el_resumen_de_componentes_con_200_por_defecto(client, token_admin, bd_caida):
    """Por defecto 200, como el resto de estados degradados de /health/detalle:
    el panel «Estado del servicio» desplegado descarta el cuerpo de cualquier
    respuesta que no sea 2xx y seguiría mostrando el último «BD: ok»."""
    respuesta = client.get("/health/detalle", headers=auth_header(token_admin))

    assert respuesta.status_code == 200
    assert "retry-after" not in respuesta.headers
    _verificar_resumen_bd_inaccesible(respuesta)


def test_d4_bd_caida_con_la_opcion_503_el_admin_recibe_503_con_el_resumen(client, app, token_admin, bd_caida):
    from src.infrastructure.config import get_settings
    from src.interface.api import deps

    con_503 = get_settings().model_copy(update={"health_detalle_bd_caida_503": True})
    app.dependency_overrides[deps.get_settings] = lambda: con_503
    try:
        respuesta = client.get("/health/detalle", headers=auth_header(token_admin))
    finally:
        app.dependency_overrides.pop(deps.get_settings, None)

    assert respuesta.status_code == 503
    assert respuesta.headers.get("retry-after")
    _verificar_resumen_bd_inaccesible(respuesta)


def test_d4_la_respuesta_503_es_opcional_y_esta_desactivada_por_defecto():
    from src.infrastructure.config import Settings

    assert Settings().health_detalle_bd_caida_503 is False


def test_d4_bd_caida_sin_token_o_con_token_invalido_sigue_siendo_401(client, bd_caida):
    assert client.get("/health/detalle").status_code == 401
    invalido = client.get("/health/detalle", headers=auth_header("no-es-un-jwt"))
    assert invalido.status_code == 401
    assert "db" not in invalido.json()


def test_d4_bd_caida_un_token_caducado_sigue_siendo_401(client, bd_caida):
    from uuid import uuid4

    from src.domain.value_objects.rol import Rol
    from src.infrastructure.config import get_settings
    from src.infrastructure.security.jwt_handler import JWTHandler

    caducado = JWTHandler(get_settings().model_copy(update={"jwt_access_token_expire_minutes": -5})).crear_token(
        uuid4(), "admin@farmacia.example.org", Rol.ADMINISTRADOR
    )
    respuesta = client.get("/health/detalle", headers=auth_header(caducado))
    assert respuesta.status_code == 401
    assert "db" not in respuesta.json()


@pytest.fixture
def detalle_403_con_bd(client, token_tecnico):
    """El 403 que recibe un técnico con la BD disponible (antes de tumbarla)."""
    respuesta = client.get("/health/detalle", headers=auth_header(token_tecnico))
    assert respuesta.status_code == 403
    return respuesta.json()


def test_d4_bd_caida_un_rol_que_no_es_administrador_recibe_el_mismo_403(
    client, token_tecnico, detalle_403_con_bd, bd_caida
):
    """Negar no necesita la BD: con el rol de un token bien firmado basta, aunque
    la sesión estuviera revocada. El contrato no cambia (403, no 503) y un rol
    sin acceso al estado del servicio no se entera de que la BD está caída."""
    respuesta = client.get("/health/detalle", headers=auth_header(token_tecnico))

    assert respuesta.status_code == 403
    assert respuesta.json() == detalle_403_con_bd
    assert "retry-after" not in respuesta.headers


def test_d4_un_error_que_no_es_de_conexion_a_la_bd_no_se_oculta(app, token_admin, monkeypatch):
    """Solo la BD inaccesible se convierte en el 503 degradado: un fallo de
    programación en la verificación de la sesión sigue siendo un 500."""
    from fastapi.testclient import TestClient

    from src.infrastructure.database.repositories import jti_repository

    async def fallo(self, jti):
        raise RuntimeError("fallo de programación")

    monkeypatch.setattr(jti_repository.SQLAlchemyJtiRepository, "esta_invalidado", fallo)
    with TestClient(app, raise_server_exceptions=False) as cliente:
        respuesta = cliente.get("/health/detalle", headers=auth_header(token_admin))
    assert respuesta.status_code == 500


def test_d4_con_la_bd_disponible_la_respuesta_completa_no_cambia(client, token_admin):
    respuesta = client.get("/health/detalle", headers=auth_header(token_admin))
    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert CLAVES_SOLO_CON_SESION_VERIFICADA <= set(cuerpo)
    assert "sesion_verificada" not in cuerpo


def test_d4_el_contrato_openapi_documenta_el_resumen_con_la_bd_caida(app):
    """El frontend genera su contrato de pruebas desde este OpenAPI: el 503
    opcional y el resumen degradado (200) tienen que estar declarados."""
    respuestas = app.openapi()["paths"]["/health/detalle"]["get"]["responses"]

    assert "503" in respuestas
    for codigo in ("200", "503"):
        descripcion = respuestas[codigo]["description"]
        assert "sesion_verificada" in descripcion
    assert "HEALTH_DETALLE_BD_CAIDA_503" in respuestas["503"]["description"]
    assert "Retry-After" in respuestas["503"].get("headers", {})


def test_d10_health_detalle_informa_la_exclusion_de_instancia(client, token_admin, app):
    """D10 / HU-12 esc. 4: una instancia sin el candado no consume MQTT; el
    operador lo ve en /health/detalle como estado degradado."""

    class _Exclusion:
        def estado(self) -> dict:
            return {"mecanismo": "pg_advisory_lock", "lock_adquirido": False, "desde": None}

    sin_exclusion = client.get("/health/detalle", headers=auth_header(token_admin)).json()
    assert sin_exclusion["mqtt"]["exclusion_instancia"] is None

    app.state.exclusion_mqtt = _Exclusion()
    try:
        cuerpo = client.get("/health/detalle", headers=auth_header(token_admin)).json()
    finally:
        app.state.exclusion_mqtt = None

    assert cuerpo["mqtt"]["exclusion_instancia"]["lock_adquirido"] is False
    assert cuerpo["mqtt"]["exclusion_instancia"]["mecanismo"] == "pg_advisory_lock"
    assert cuerpo["status"] == "degradado"


def test_d10_health_no_degrada_mientras_el_candado_esta_pendiente(client, token_admin, app):
    """Al arrancar, antes del primer intento, una instancia única y sana no
    sale degradada; ocupado o sin conexión con PostgreSQL, sí."""

    class _Exclusion:
        def __init__(self, situacion: str) -> None:
            self.situacion = situacion

        def estado(self) -> dict:
            return {"mecanismo": "pg_advisory_lock", "lock_adquirido": False,
                    "situacion": self.situacion, "desde": None}

    base = client.get("/health/detalle", headers=auth_header(token_admin)).json()["status"]
    estados = {}
    try:
        for situacion in ("pendiente", "ocupado", "sin_conexion"):
            app.state.exclusion_mqtt = _Exclusion(situacion)
            cuerpo = client.get("/health/detalle", headers=auth_header(token_admin)).json()
            estados[situacion] = cuerpo["status"]
            assert cuerpo["mqtt"]["exclusion_instancia"]["situacion"] == situacion
    finally:
        app.state.exclusion_mqtt = None

    assert estados == {"pendiente": base, "ocupado": "degradado", "sin_conexion": "degradado"}
    assert base == "ok"


def test_hu32_esc3_health_detalle_informa_los_descartes_sse(client, token_admin, app):
    """HU-32 esc. 3: los eventos SSE descartados por cola llena dejan de ser
    silenciosos; el operador los ve con el tope de la cola."""
    broadcaster = app.state.sse_broadcaster
    cola = broadcaster.subscribe()
    try:
        for _ in range(cola.maxsize):
            cola.put_nowait("relleno")
        client.portal.call(broadcaster.publicar, {"n": 1}, "lectura")
        sse = client.get("/health/detalle", headers=auth_header(token_admin)).json()["sse"]
    finally:
        broadcaster.unsubscribe(cola)

    assert sse["tam_cola"] == 100
    assert sse["eventos_descartados"] == 101
    assert sse["suscriptores_cerrados_por_cola_llena"] == 1
    assert sse["max_eventos_descartados_por_flujo"] == 101
