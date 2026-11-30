"""Outcome 7: herramientas de prueba (cadenas, huecos de seq_no, latencia, SMTP de falla)."""

import asyncio
import smtplib
import socket
from email.message import EmailMessage

import pytest

from scripts.cadenas_prueba import forjar_insercion, generar_eslabones, recomputar_desde, verificar_eslabones
from scripts.huecos_seq import analizar
from scripts.informe_latencia import percentil, resumir
from scripts.smtp_falla import servir
from src.infrastructure.config import Settings
from src.interface import main


@pytest.mark.parametrize("version,clave", [(1, None), (2, None), (3, b"clave-de-prueba")])
def test_cadenas_integras_en_cada_formula(version, clave):
    filas = generar_eslabones("PRUEBA", 200, version, clave)
    assert len(filas) == 200 and filas[-1]["chain_seq"] == 200
    assert verificar_eslabones(filas, clave) is None


@pytest.mark.parametrize("version,clave", [(1, None), (2, None), (3, b"clave-de-prueba")])
def test_una_alteracion_se_detecta_en_su_posicion(version, clave):
    filas = generar_eslabones("PRUEBA", 100, version, clave)
    filas[49]["payload"] = {"alterado": True}
    assert verificar_eslabones(filas, clave) == 50


def test_un_eslabon_borrado_rompe_el_enlace():
    filas = generar_eslabones("PRUEBA", 100, 2, None)
    del filas[29]
    assert verificar_eslabones(filas, None) == 31


@pytest.mark.parametrize("version,clave", [(1, None), (2, None), (3, b"clave-de-prueba")])
def test_una_insercion_forjada_se_detecta_en_el_eslabon_siguiente(version, clave):
    filas = generar_eslabones("PRUEBA", 100, version, clave)
    forjada = forjar_insercion(filas, 40, clave)
    assert len(forjada) == 101 and forjada[39]["payload"].get("forjado")
    assert verificar_eslabones(forjada, clave) == 41  # el forjado enlaza bien; el que sigue no


@pytest.mark.parametrize("version", [1, 2])
def test_recomputar_sin_clave_deja_la_cadena_coherente_aunque_alterada(version):
    filas = generar_eslabones("PRUEBA", 100, version, None)
    filas[49]["payload"] = {"alterado": True}
    assert verificar_eslabones(filas, None) == 50
    assert verificar_eslabones(recomputar_desde(filas, 50, None), None) is None  # solo un ancla externa lo delata


def test_recomputar_v3_necesita_la_clave_y_con_la_equivocada_se_detecta():
    clave = b"clave-de-prueba"
    filas = generar_eslabones("PRUEBA", 100, 3, clave)
    filas[49]["payload"] = {"alterado": True}
    with pytest.raises(ValueError):
        recomputar_desde(filas, 50, None)
    reescrita = recomputar_desde(filas, 50, b"otra-clave")
    assert verificar_eslabones(reescrita, clave) == 50


def _degradar_a_v2(filas: list[dict], desde: int) -> list[dict]:
    """D3: quien escribe en la base SIN la clave reescribe como v2 (fórmula
    pública) desde `desde` hasta el final, rehaciendo los enlaces."""
    from src.domain.value_objects.hash_encadenado import GENESIS_HASH, hash_esperado

    salida = [dict(f) for f in filas]
    previo = salida[desde - 2]["hash_actual"] if desde > 1 else GENESIS_HASH
    for fila in salida[desde - 1 :]:
        fila["hash_version"] = 2
        fila["previous_hash"] = previo
        fila["hash_actual"] = hash_esperado(2, fila["chain_id"], previo, fila["timestamp"], fila["payload"], None)
        previo = fila["hash_actual"]
    return salida


def test_verificar_aplica_la_monotonia_de_version_como_la_api():
    """D3 regla 1: tras el primer v3 de la cadena, un v1/v2 es ruptura."""
    clave = b"clave-de-prueba"
    degradada = _degradar_a_v2(generar_eslabones("PRUEBA", 100, 3, clave), 50)
    assert verificar_eslabones(degradada, clave) == 50


def test_verificar_aplica_el_corte_externo_como_la_api():
    """D3 regla 2: desde TRAZABILIDAD_V3_DESDE todo eslabón debe ser v3."""
    from datetime import datetime

    filas = generar_eslabones("PRUEBA", 100, 2, None)
    corte = datetime.fromisoformat(filas[59]["timestamp"])  # hora del #60
    assert verificar_eslabones(filas, None) is None
    assert verificar_eslabones(filas, None, corte=corte) == 60
    assert verificar_eslabones(filas, None, corte=datetime.fromisoformat(filas[-1]["timestamp"]).replace(year=2027)) is None


def test_la_cadena_v3_exige_clave():
    with pytest.raises(ValueError):
        generar_eslabones("PRUEBA", 3, 3, None)


def test_huecos_y_duplicados():
    r = analizar([1, 2, 3, 6, 7, 7, 10])
    assert r["huecos"] == [(4, 5), (8, 9)]
    assert r["faltantes"] == 4
    assert r["duplicados"] == {7: 2}
    assert analizar([5, 6, 7])["faltantes"] == 0
    assert analizar([])["total"] == 0


def test_percentiles_por_rango_mas_cercano():
    datos = [float(i) for i in range(1, 101)]
    r = resumir([*datos, None])
    assert (r["p50_s"], r["p95_s"], r["p99_s"], r["max_s"]) == (50.0, 95.0, 99.0, 100.0)
    assert r["sin_medir"] == 1
    assert percentil([3.0], 99) == 3.0
    with pytest.raises(ValueError):
        percentil([], 50)


def _puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _enviar(puerto: int, timeout: float = 2) -> None:
    correo = EmailMessage()
    correo["From"], correo["To"], correo["Subject"] = "a@x.pe", "b@x.pe", "prueba"
    correo.set_content("hola")
    with smtplib.SMTP("127.0.0.1", puerto, timeout=timeout) as servidor:
        servidor.send_message(correo)


async def _con_servidor(modo: str, accion):
    puerto = _puerto_libre()
    servidor = await servir(modo, "127.0.0.1", puerto)
    try:
        return await asyncio.to_thread(accion, puerto)
    finally:
        servidor.close()
        await servidor.wait_closed()


async def test_smtp_ok_acepta():
    await _con_servidor("ok", _enviar)


@pytest.mark.parametrize(
    "modo,excepcion",
    [
        ("rechazar", smtplib.SMTPConnectError),
        ("temporal", smtplib.SMTPRecipientsRefused),
        ("permanente", smtplib.SMTPRecipientsRefused),
    ],
)
async def test_smtp_de_falla(modo, excepcion):
    with pytest.raises(excepcion):
        await _con_servidor(modo, _enviar)


async def test_smtp_temporal_devuelve_4xx_y_permanente_5xx():
    def codigo(puerto: int) -> int:
        try:
            _enviar(puerto)
        except smtplib.SMTPRecipientsRefused as exc:
            return next(iter(exc.recipients.values()))[0]
        return 0

    assert await _con_servidor("temporal", codigo) // 100 == 4
    assert await _con_servidor("permanente", codigo) // 100 == 5


async def test_smtp_timeout_agota_al_cliente():
    with pytest.raises((TimeoutError, socket.timeout, smtplib.SMTPServerDisconnected)):
        await _con_servidor("timeout", lambda p: _enviar(p, timeout=0.5))


@pytest.mark.parametrize(
    "opcion",
    [{"mqtt_prueba_fallo_antes_commit": "excepcion"}, {"mqtt_prueba_fallo_antes_commit": "salir"},
     {"mqtt_prueba_fallo_antes_commit": "excepcion_una_vez"},
     {"smtp_seguridad": "ninguna"}],
)
def test_las_opciones_de_prueba_no_arrancan_en_produccion(opcion, monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "x" * 48)
    with pytest.raises(ValueError, match="ENVIRONMENT=production"):
        Settings(environment="production", _env_file=None, **opcion)


def test_el_modo_una_vez_falla_solo_la_primera(tmp_path, monkeypatch):
    class _Ajustes:
        mqtt_prueba_fallo_antes_commit = "excepcion_una_vez"
        mqtt_prueba_fallo_marca = str(tmp_path / "marca")

    with pytest.raises(RuntimeError, match="antes del commit"):
        main._inyectar_fallo_antes_del_commit(_Ajustes())
    main._inyectar_fallo_antes_del_commit(_Ajustes())  # la marca existe: ya no falla
    (tmp_path / "marca").unlink()  # volver a armar para la repetición siguiente
    with pytest.raises(RuntimeError):
        main._inyectar_fallo_antes_del_commit(_Ajustes())

    salidas = []
    monkeypatch.setattr(main.os, "_exit", lambda codigo: salidas.append(codigo))
    _Ajustes.mqtt_prueba_fallo_antes_commit = "salir_una_vez"
    (tmp_path / "marca").unlink()
    main._inyectar_fallo_antes_del_commit(_Ajustes())
    main._inyectar_fallo_antes_del_commit(_Ajustes())
    assert salidas == [70]


def test_el_interruptor_de_commit(monkeypatch):
    class _Ajustes:
        mqtt_prueba_fallo_antes_commit = ""
        mqtt_prueba_fallo_marca = "/nonexistent/marca"

    main._inyectar_fallo_antes_del_commit(_Ajustes())  # apagado: no hace nada
    _Ajustes.mqtt_prueba_fallo_antes_commit = "excepcion"
    with pytest.raises(RuntimeError, match="antes del commit"):
        main._inyectar_fallo_antes_del_commit(_Ajustes())
    salidas = []
    monkeypatch.setattr(main.os, "_exit", lambda codigo: salidas.append(codigo))
    _Ajustes.mqtt_prueba_fallo_antes_commit = "salir"
    main._inyectar_fallo_antes_del_commit(_Ajustes())
    assert salidas == [70]


def test_el_informe_filtra_por_dispositivo_y_solo_cuenta_correo():
    from datetime import datetime, timezone

    from scripts.informe_latencia import seleccionar

    t = datetime(2026, 11, 1, tzinfo=timezone.utc)
    filas = [
        (t, {"canal": "email", "device_id": "RUN1", "latencia_s": 1.5}),
        (t, {"canal": "sms", "device_id": "RUN1", "latencia_s": None}),
        (t, {"canal": "email", "device_id": "RUN2", "latencia_s": 2.0}),
        (t, '{"canal": "email", "device_id": "RUN1", "latencia_s": 0.9}'),
    ]
    assert [f["latencia_s"] for f in seleccionar(filas, "RUN1")] == [1.5, 0.9]
    assert len(seleccionar(filas, None)) == 3


def test_el_informe_de_latencia_cuenta_un_aviso_por_episodio_sin_las_copias():
    """HU-52/HU-53: las copias de EMAIL_DESTINOS_COPIA tienen su propia fila
    NOTIFICACION_ENVIADA; la latencia del aviso es la del destinatario principal."""
    from datetime import datetime, timezone

    from scripts.informe_latencia import seleccionar

    t = datetime(2026, 11, 30, tzinfo=timezone.utc)
    filas = [
        (t, {"canal": "email", "device_id": "RUN1", "latencia_s": 1.5}),
        (t, {"canal": "email", "device_id": "RUN1", "latencia_s": 1.7, "copia": True}),
        (t, '{"canal": "email", "device_id": "RUN1", "latencia_s": 1.9, "copia": true}'),
    ]
    assert [f["latencia_s"] for f in seleccionar(filas, "RUN1")] == [1.5]


async def test_el_acuse_admite_un_status_explicito_y_por_defecto_usa_el_mapa():
    import json as _json

    class _Cliente:
        def __init__(self) -> None:
            self.acuses = []

        async def publish(self, topic, payload=None, qos=0, **_kw):
            self.acuses.append(_json.loads(payload))

    from datetime import datetime, timezone

    cliente = _Cliente()
    ahora = datetime.now(timezone.utc)
    kw = {"boot_id": 1, "seq_no": 2, "contenido": b"x"}
    await main._publicar_ack_lectura(cliente, "N", "r", ahora, estado="dispositivo_no_autorizado", status="revoked", **kw)
    await main._publicar_ack_lectura(cliente, "N", "r", ahora, estado="dispositivo_no_autorizado", **kw)
    assert [(a["estado"], a["status"]) for a in cliente.acuses] == [
        ("dispositivo_no_autorizado", "revoked"),
        ("dispositivo_no_autorizado", "rejected"),
    ]


def test_las_fechas_de_los_scripts_son_datetime_con_zona():
    from datetime import datetime, timedelta, timezone

    from scripts._fechas import a_datetime, a_datetime_opcional

    assert a_datetime("2026-11-01T15:00:00Z") == datetime(2026, 11, 1, 15, tzinfo=timezone.utc)
    assert a_datetime("2026-11-01T15:00:00-05:00").utcoffset() == timedelta(hours=-5)
    assert a_datetime("2026-11-01T15:00:00").tzinfo is timezone.utc  # sin zona: UTC
    assert a_datetime_opcional(None) is None and a_datetime_opcional("") is None


def test_los_parametros_de_insercion_llevan_datetime_no_texto():
    from datetime import datetime

    from scripts.cadenas_prueba import _parametros_fila

    (fila,) = generar_eslabones("PRUEBA", 1, 2, None)
    p = _parametros_fila(fila)
    assert isinstance(p["timestamp"], datetime) and isinstance(p["payload"], str)


def test_exigir_filas_sale_con_error_si_no_toco_nada():
    from scripts.cadenas_prueba import exigir_filas

    exigir_filas(1, "algo")  # no pasa nada
    with pytest.raises(SystemExit, match="0 filas"):
        exigir_filas(0, "el eslabón #5 de X")


async def test_verificar_una_cadena_inexistente_no_pasa_por_integra(monkeypatch, capsys):
    import contextlib
    from types import SimpleNamespace

    from scripts import cadenas_prueba

    class _Motor:
        @contextlib.asynccontextmanager
        async def connect(self):
            yield object()

        async def dispose(self):
            return None

    async def _vacia(conexion, chain_id):
        return []

    monkeypatch.setattr(cadenas_prueba, "create_async_engine", lambda url: _Motor())
    monkeypatch.setattr(cadenas_prueba, "_leer_cadena", _vacia)
    codigo = await cadenas_prueba._verificar(SimpleNamespace(chain_id="NO-EXISTE", clave=""), "postgresql://x/prueba")
    assert codigo == 2
    salida = capsys.readouterr().out
    assert "NO EXISTE" in salida
    assert "ÍNTEGRA" not in salida


async def test_probar_notificaciones_usa_el_notificador_real(monkeypatch):
    from scripts import probar_notificaciones

    llamadas = []

    class _Notificador:
        def __init__(self, ajustes) -> None:
            pass

        async def notificar(self, nombre, email):
            from src.infrastructure.notifications.bienvenida import ResultadoBienvenida

            llamadas.append(email)
            return ResultadoBienvenida(correo="enviado")

    monkeypatch.setattr(probar_notificaciones, "NotificadorBienvenida", _Notificador)
    assert await probar_notificaciones.probar("yo@ejemplo.com") == "enviado"
    assert llamadas == ["yo@ejemplo.com"]


def test_guardar_credenciales_reemplaza_sin_romperse_con_caracteres_especiales():
    from scripts.guardar_credenciales import establecer, validar

    texto = "A=1\nSMS_AUTH_TOKEN=\nB=2\n"
    nuevo = establecer(texto, "SMS_AUTH_TOKEN", "a|b&c\\d$e")
    assert nuevo == "A=1\nSMS_AUTH_TOKEN=a|b&c\\d$e\nB=2\n"
    assert establecer("A=1\n", "SMS_FROM", "+15551234567") == "A=1\nSMS_FROM=+15551234567\n"  # la añade

    assert validar("SMS_ACCOUNT_SID", "AC" + "0" * 32) is None
    assert validar("SMS_ACCOUNT_SID", "ACbad") is not None
    assert validar("SMS_AUTH_TOKEN", "f" * 32) is None
    assert validar("SMS_FROM", "+15551234567") is None
    assert validar("SMS_FROM", "5551234567") is not None
    assert validar("SMTP_PASSWORD", "cualquiera") is None  # sin formato conocido


def test_guardar_credenciales_limpia_los_marcadores_de_pegado():
    from scripts.guardar_credenciales import limpiar, validar

    sid = "AC" + "0123456789abcdef" * 2
    assert limpiar(f"\x1b[200~{sid}\x1b[201~") == sid  # con el ESC
    assert limpiar(f"[200~{sid}[201~") == sid  # el ESC ya descartado
    assert limpiar(f"  {sid}\n") == sid
    assert limpiar("a b\tc") == "abc"
    assert validar("SMS_ACCOUNT_SID", limpiar(f"\x1b[200~{sid}\x1b[201~")) is None


def test_probar_notificaciones_acepta_varios_correos_sin_repetidos():
    from scripts.probar_notificaciones import separar_correos

    assert separar_correos("a@x.com, b@y.com,,a@x.com ") == ["a@x.com", "b@y.com"]
    assert separar_correos("") == [] and separar_correos(" , ") == []


async def test_el_correo_html_sale_como_multipart_alternative_y_la_api_lo_recibe():
    from src.infrastructure.notifications.transporte_email import (
        HttpApiTransporte,
        MensajeCorreo,
        SmtpTransporte,
    )

    capturado = {}

    class _Smtp(SmtpTransporte):
        def _enviar_bloqueante(self, correo):
            capturado["correo"] = correo

    ajustes = Settings(environment="test", _env_file=None, jwt_secret_key="x" * 48)
    mensaje = MensajeCorreo("a@x.pe", "b@y.pe", "Asunto", "texto plano", html="<p>hola</p>")
    await _Smtp(ajustes).enviar(mensaje)
    correo = capturado["correo"]
    assert correo.get_content_type() == "multipart/alternative"
    tipos = [parte.get_content_type() for parte in correo.iter_parts()]
    assert tipos == ["text/plain", "text/html"]
    assert correo.get_body(preferencelist=("html",)).get_content().strip() == "<p>hola</p>"

    await _Smtp(ajustes).enviar(MensajeCorreo("a@x.pe", "b@y.pe", "Asunto", "solo texto"))
    assert capturado["correo"].get_content_type() == "text/plain"  # sin html: igual que antes

    enviados = []

    class _Resp:
        def raise_for_status(self):
            return None

    class _Cliente:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def post(self, url, headers=None, json=None):
            enviados.append(json)
            return _Resp()

    import src.infrastructure.notifications.transporte_email as modulo

    original = modulo.httpx.AsyncClient
    modulo.httpx.AsyncClient = _Cliente
    try:
        await HttpApiTransporte(ajustes).enviar(mensaje)
        await HttpApiTransporte(ajustes).enviar(MensajeCorreo("a@x.pe", "b@y.pe", "S", "t"))
    finally:
        modulo.httpx.AsyncClient = original
    assert enviados[0]["html"] == "<p>hola</p>" and enviados[0]["text"] == "texto plano"
    assert "html" not in enviados[1]
