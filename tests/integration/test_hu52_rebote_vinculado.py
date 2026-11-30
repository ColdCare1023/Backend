"""HU-52 esc. 2: un rebote del proveedor («no entrega») se vincula a su alerta
y aplica la política de reintentos, de extremo a extremo con el transporte
actual (API de Resend), sin relé intermedio.

- El transporte HTTP envía `tags` (alerta_id / incidente_id y device_id) y
  devuelve el id del proveedor; el despachador lo guarda en NOTIFICACION_ENVIADA.
- El endpoint de estado acepta la firma Svix de Resend (EMAIL_WEBHOOK_SVIX_SECRETO)
  además del secreto compartido, y está desactivado (404 sin revelar nada,
  aunque el cuerpo sea inválido) si no hay ninguno configurado.
- Un rebote de un aviso enviado lo devuelve a pendiente (notificada_en = NULL,
  un intento más) y lo reprograma con la misma política; una entrega duplicada
  del aviso del proveedor no lo aplica dos veces.

Proveedor siempre simulado (httpx.MockTransport / transporte espía)."""

import base64
import hashlib
import hmac
import json
import time
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from src.infrastructure.config import get_settings
from src.infrastructure.database.models import AuditLogModel, ThermalAlertModel
from src.infrastructure.notifications.transporte_email import HttpApiTransporte, MensajeCorreo
from src.interface import main
from tests.integration.test_hu53_notificacion import (  # noqa: F401
    DEVICE_ID,
    _BroadcasterMudo,
    _despachador,
    _lectura,
    _settings,
    entorno,
)

RUTA = "/api/notificaciones/estado-entrega"
# Material de prueba efímero (no es un secreto real): «whsec_» + base64 de 32 bytes fijos.
SVIX_CLAVE = b"clave-de-prueba-coldcare-hu52-r5"
SVIX_SECRETO = "whsec_" + base64.b64encode(SVIX_CLAVE).decode()


def _firmar(cuerpo: bytes, *, msg_id: str = "msg_1", ts: int | None = None, clave: bytes = SVIX_CLAVE) -> dict:
    ts = int(time.time()) if ts is None else ts
    firma = base64.b64encode(hmac.new(clave, f"{msg_id}.{ts}.".encode() + cuerpo, hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": str(ts), "svix-signature": f"v1,{firma}"}


class _TransporteConId:
    nombre = "http_api"

    def __init__(self, mensaje_id: str = "re-77") -> None:
        self.enviados: list[MensajeCorreo] = []
        self._id = mensaje_id

    async def enviar(self, mensaje: MensajeCorreo) -> str:
        self.enviados.append(mensaje)
        return self._id


async def _filas(factory, accion: str) -> list[dict]:
    async with factory() as session:
        filas = (await session.execute(select(AuditLogModel).where(AuditLogModel.accion == accion))).scalars()
        return [f.detalle for f in filas]


async def _alerta(factory) -> ThermalAlertModel:
    async with factory() as session:
        return (await session.execute(select(ThermalAlertModel))).scalars().one()


async def _alerta_enviada(factory) -> tuple[ThermalAlertModel, _TransporteConId]:
    transporte = _TransporteConId()
    despachador = _despachador(factory, transporte)
    await main._procesar_lectura_mqtt(_lectura(12.0), _BroadcasterMudo(), None, despachador)
    assert (await despachador.procesar(despachador._cola.get_nowait())).estado == "enviado"
    return await _alerta(factory), transporte


# ── Transporte ───────────────────────────────────────────────────────────────


async def test_transporte_http_envia_etiquetas_y_devuelve_el_id_del_proveedor():
    vistos: list[dict] = []

    def responder(peticion: httpx.Request) -> httpx.Response:
        vistos.append(json.loads(peticion.content))
        return httpx.Response(200, json={"id": "re-123"})

    settings = _settings(email_transporte="http_api", email_api_url="https://proveedor.test/emails",
                         email_api_key="clave-de-prueba")
    transporte = HttpApiTransporte(settings, transport=httpx.MockTransport(responder))
    mensaje = MensajeCorreo(
        remitente="a@coldcare.pe", destinatario="qf@farmacia.pe", asunto="x", cuerpo="y",
        etiquetas=(("alerta_id", "6b1f3a3e-1c1e-4b55-9a0b-2b7a3c2d1e10"), ("device_id", "FARM-001")),
    )

    assert await transporte.enviar(mensaje) == "re-123"
    assert vistos[0]["tags"] == [
        {"name": "alerta_id", "value": "6b1f3a3e-1c1e-4b55-9a0b-2b7a3c2d1e10"},
        {"name": "device_id", "value": "FARM-001"},
    ]


async def test_el_envio_etiqueta_el_correo_y_guarda_el_id_del_proveedor(entorno):  # noqa: F811
    alerta, transporte = await _alerta_enviada(entorno)

    assert dict(transporte.enviados[0].etiquetas) == {"alerta_id": str(alerta.id), "device_id": DEVICE_ID}
    [enviada] = await _filas(entorno, "NOTIFICACION_ENVIADA")
    assert enviada["mensaje_id"] == "re-77"


# ── Endpoint desactivado ─────────────────────────────────────────────────────


@pytest.mark.parametrize("cuerpo", [{"alerta_id": "no-es-uuid"}, {"tipo": 5}, "[]"])
def test_desactivado_responde_404_aunque_el_cuerpo_sea_invalido(client, cuerpo):
    contenido = cuerpo if isinstance(cuerpo, str) else json.dumps(cuerpo)
    respuesta = client.post(RUTA, content=contenido, headers={"content-type": "application/json"})
    assert respuesta.status_code == 404


def test_con_secreto_un_cuerpo_invalido_es_422(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "email_webhook_secreto", "s" * 40)
    respuesta = client.post(RUTA, json={"alerta_id": "no-es-uuid"}, headers={"X-ColdCare-Webhook-Secreto": "s" * 40})
    assert respuesta.status_code == 422


# ── Firma Svix (Resend) ──────────────────────────────────────────────────────


def _rebote_resend(email_id: str, tags: dict | None = None) -> bytes:
    return json.dumps({
        "type": "email.bounced",
        "created_at": "2026-11-30T10:00:00Z",
        "data": {"email_id": email_id, "to": ["qf-respaldo@coldcare.pe"], "tags": tags or {},
                 "bounce": {"message": "550 mailbox unavailable", "type": "Permanent"}},
    }).encode()


@pytest.mark.parametrize(
    "cabeceras",
    [
        lambda c: _firmar(c, clave=b"otra-clave-de-prueba-0000000000"),
        lambda c: _firmar(c, ts=int(time.time()) - 3600),  # fuera de la tolerancia de 5 min
        lambda c: {},
    ],
    ids=["firma_incorrecta", "timestamp_viejo", "sin_firma"],
)
def test_firma_svix_invalida_se_rechaza(client, monkeypatch, cabeceras):
    monkeypatch.setattr(get_settings(), "email_webhook_svix_secreto", SVIX_SECRETO)
    cuerpo = _rebote_resend("re-1")
    respuesta = client.post(RUTA, content=cuerpo, headers={"content-type": "application/json", **cabeceras(cuerpo)})
    assert respuesta.status_code == 401


class _DespachadorEspia:
    def __init__(self, programa: bool = True) -> None:
        self.reprogramados: list[dict] = []
        self._programa = programa

    async def reprogramar_tras_rebote(self, **kwargs) -> bool:
        self.reprogramados.append(kwargs)
        return self._programa


def _espiar(app, monkeypatch, programa: bool = True) -> _DespachadorEspia:
    espia = _DespachadorEspia(programa)
    monkeypatch.setattr(app.state.notificaciones, "reprogramar_tras_rebote", espia.reprogramar_tras_rebote)
    return espia


async def test_rebote_firmado_se_vincula_por_id_y_reprograma_el_aviso(
    client, app, monkeypatch, entorno  # noqa: F811
):
    alerta, _ = await _alerta_enviada(entorno)
    assert alerta.notificada_en is not None
    monkeypatch.setattr(get_settings(), "email_webhook_svix_secreto", SVIX_SECRETO)
    espia = _espiar(app, monkeypatch)

    # Sin tags: se vincula por el id del proveedor guardado al enviar.
    cuerpo = _rebote_resend("re-77")
    respuesta = client.post(RUTA, content=cuerpo, headers={"content-type": "application/json", **_firmar(cuerpo)})

    assert respuesta.status_code == 202, respuesta.text
    assert respuesta.json()["accion"] == "NOTIFICACION_REBOTADA"
    assert respuesta.json()["reintento_programado"] is True
    [fila] = await _filas(entorno, "NOTIFICACION_REBOTADA")
    assert fila["alerta_id"] == str(alerta.id) and fila["device_id"] == DEVICE_ID
    assert fila["mensaje_id"] == "re-77"
    assert fila["intento"] == 1
    tras = await _alerta(entorno)
    assert tras.notificada_en is None  # el aviso no se entregó: vuelve a pendiente
    assert tras.notificacion_intentos == 1
    assert espia.reprogramados == [{"alerta_id": alerta.id, "incidente_id": None, "intentos": 1}]


async def test_rebote_por_tags_y_entrega_duplicada_no_se_aplica_dos_veces(
    client, app, monkeypatch, entorno  # noqa: F811
):
    alerta, _ = await _alerta_enviada(entorno)
    monkeypatch.setattr(get_settings(), "email_webhook_svix_secreto", SVIX_SECRETO)
    _espiar(app, monkeypatch)

    cuerpo = _rebote_resend("re-otro", {"alerta_id": str(alerta.id), "device_id": DEVICE_ID})
    for _ in range(2):  # el proveedor reintenta la entrega del aviso
        respuesta = client.post(
            RUTA, content=cuerpo, headers={"content-type": "application/json", **_firmar(cuerpo, msg_id="msg_dup")}
        )
        assert respuesta.status_code == 202

    assert len(await _filas(entorno, "NOTIFICACION_REBOTADA")) == 1
    assert (await _alerta(entorno)).notificacion_intentos == 1


async def test_tras_el_rebote_el_reintento_sobrevive_al_reinicio(client, app, monkeypatch, entorno):  # noqa: F811
    """Si el proceso se reinicia antes del reintento en memoria, el aviso
    rebotado queda como reintento pendiente persistente y el barrido de
    arranque lo reenvía."""
    await _alerta_enviada(entorno)
    monkeypatch.setattr(get_settings(), "email_webhook_svix_secreto", SVIX_SECRETO)
    _espiar(app, monkeypatch, programa=False)
    cuerpo = _rebote_resend("re-77")
    respuesta = client.post(RUTA, content=cuerpo, headers={"content-type": "application/json", **_firmar(cuerpo)})
    assert respuesta.json()["reintento_programado"] is False

    transporte = _TransporteConId("re-78")
    reiniciado = _despachador(entorno, transporte)
    assert await reiniciado.recuperar_pendientes() == 1
    assert (await reiniciado.procesar(reiniciado._cola.get_nowait())).estado == "enviado"
    assert (await _alerta(entorno)).notificada_en is not None
    assert [f["intento"] for f in await _filas(entorno, "NOTIFICACION_ENVIADA")] == [1, 2]


async def test_reprogramar_tras_rebote_aplica_la_politica_de_reintentos(entorno):  # noqa: F811
    alerta, _ = await _alerta_enviada(entorno)
    despachador = _despachador(entorno, _TransporteConId())
    assert await despachador.reprogramar_tras_rebote(alerta_id=alerta.id, incidente_id=None, intentos=1) is True
    assert len(despachador._reintentos) == 1  # con la espera configurada
    assert await despachador.reprogramar_tras_rebote(alerta_id=alerta.id, incidente_id=None, intentos=3) is False
    await despachador.detener(timeout=0.1)
    assert isinstance(alerta.id, UUID)
