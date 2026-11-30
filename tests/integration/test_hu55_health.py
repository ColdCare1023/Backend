"""HU-55 («HU-56» en la numeración antigua): /health (liveness para Railway) y /health/detalle (operador)."""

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

