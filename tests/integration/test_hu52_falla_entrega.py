"""HU-52 esc. 2: falla de entrega del correo.

Inyección de fallo con un proveedor simulado (nunca uno real): se aplica la
política de reintentos configurada (NOTIFICACION_MAX_INTENTOS), cada fallo
queda auditado (NOTIFICACION_FALLIDA) y la ingesta y los ACK MQTT siguen. Los
reintentos pendientes son estado persistente (intentos en la fila de la
alerta) y, tras un reinicio, se recuperan aunque el episodio tenga más de una
hora, dentro de una ventana acotada (NOTIFICACION_RECUPERACION_REINTENTOS_HORAS).
Los avisos de rebote/falla del proveedor entran por un endpoint protegido por
secreto compartido (desactivado sin secreto) y quedan auditados."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from src.infrastructure.config import get_settings
from src.infrastructure.database.models import AuditLogModel, ThermalAlertModel
from src.infrastructure.notifications.despachador import DespachadorNotificaciones
from src.interface import main
from tests.integration.test_hu53_notificacion import (  # noqa: F401
    _acciones,
    _alerta,
    _BroadcasterMudo,
    _despachador,
    _lectura,
    _settings,
    _TransporteEspia,
    entorno,
)

SECRETO = "s" * 40


class _ClienteMqtt:
    def __init__(self) -> None:
        self.acuses: list[dict] = []

    async def publish(self, topic, payload=None, qos=0, **_kw):
        self.acuses.append(json.loads(payload))


async def _esperar(condicion, timeout: float = 3.0) -> None:
    limite = asyncio.get_running_loop().time() + timeout
    while not await condicion():
        assert asyncio.get_running_loop().time() < limite, "tiempo de espera agotado"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_inyeccion_de_fallo_reintenta_audita_y_no_interrumpe_la_ingesta(entorno):  # noqa: F811
    transporte = _TransporteEspia(fallos=99)  # proveedor simulado caído
    despachador = DespachadorNotificaciones(_settings(), entorno, transporte, esperas_reintento=(0, 0, 0))
    await despachador.iniciar()
    cliente = _ClienteMqtt()
    try:
        await main._procesar_lectura_mqtt(_lectura(12.0, 2), _BroadcasterMudo(), cliente, despachador)

        async def tres_fallos():
            return len(await _acciones(entorno, "NOTIFICACION_FALLIDA")) >= 3

        # Mientras el proveedor falla, la ingesta y los ACK siguen.
        await main._procesar_lectura_mqtt(_lectura(12.5, 1), _BroadcasterMudo(), cliente, despachador)
        await _esperar(tres_fallos)
        await main._procesar_lectura_mqtt(_lectura(4.0, 0), _BroadcasterMudo(), cliente, despachador)
        await asyncio.sleep(0.1)  # un cuarto intento no debe llegar
    finally:
        await despachador.detener(timeout=0.1)

    assert [a["estado"] for a in cliente.acuses] == ["commit_confirmado"] * 3
    fallidos = await _acciones(entorno, "NOTIFICACION_FALLIDA")
    assert [f["intento"] for f in fallidos] == [1, 2, 3]  # NOTIFICACION_MAX_INTENTOS = 3
    assert all("SMTPServerDisconnected" in f["error"] for f in fallidos)
    alerta = await _alerta(entorno)
    assert alerta.notificacion_intentos == 3 and alerta.notificada_en is None
    assert transporte.enviados == []


async def _envejecer_alerta(factory, horas: float) -> None:
    hace = datetime.now(tz=timezone.utc) - timedelta(hours=horas)
    async with factory() as session:
        await session.execute(update(ThermalAlertModel).values(created_at=hace, ultima_actualizacion=hace))
        await session.commit()


async def _alerta_con_un_fallo(factory) -> None:
    despachador = _despachador(factory, _TransporteEspia(fallos=1))
    await main._procesar_lectura_mqtt(_lectura(12.0), _BroadcasterMudo(), None, despachador)
    aviso = despachador._cola.get_nowait()
    assert (await despachador.procesar(aviso)).estado == "fallido"
    await despachador.detener(timeout=0.1)  # el reintento programado en memoria se pierde


@pytest.mark.asyncio
async def test_reintento_pendiente_sobrevive_al_reinicio_aunque_el_episodio_tenga_horas(entorno):  # noqa: F811
    await _alerta_con_un_fallo(entorno)
    await _envejecer_alerta(entorno, 3)

    transporte = _TransporteEspia()
    reiniciado = _despachador(entorno, transporte)
    assert await reiniciado.recuperar_pendientes() == 1
    aviso = reiniciado._cola.get_nowait()
    assert (await reiniciado.procesar(aviso)).estado == "enviado"
    assert (await _alerta(entorno)).notificacion_intentos == 1
    assert len(transporte.enviados) == 1


@pytest.mark.asyncio
async def test_la_recuperacion_de_reintentos_es_acotada(entorno):  # noqa: F811
    await _alerta_con_un_fallo(entorno)
    await _envejecer_alerta(entorno, 30)  # más que las 24 h por defecto
    assert await _despachador(entorno, _TransporteEspia()).recuperar_pendientes() == 0


@pytest.mark.asyncio
async def test_aviso_nunca_intentado_conserva_la_ventana_de_una_hora(entorno):  # noqa: F811
    despachador = _despachador(entorno, _TransporteEspia())
    await main._procesar_lectura_mqtt(_lectura(12.0), _BroadcasterMudo(), None, despachador)
    await _envejecer_alerta(entorno, 3)
    assert await _despachador(entorno, _TransporteEspia()).recuperar_pendientes() == 0


@pytest.mark.asyncio
async def test_la_recuperacion_de_reintentos_se_puede_desactivar(entorno):  # noqa: F811
    await _alerta_con_un_fallo(entorno)
    await _envejecer_alerta(entorno, 3)
    despachador = _despachador(entorno, _TransporteEspia(), notificacion_recuperacion_reintentos_horas=0)
    assert await despachador.recuperar_pendientes() == 0


# ── Avisos de estado del proveedor (rebote / falla) ──────────────────────────

RUTA = "/api/notificaciones/estado-entrega"


def test_sin_secreto_el_endpoint_esta_desactivado(client):
    respuesta = client.post(RUTA, json={"tipo": "bounce", "destinatario": "qf@farmacia.pe"})
    assert respuesta.status_code == 404


def test_secreto_incorrecto_se_rechaza(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "email_webhook_secreto", SECRETO)
    respuesta = client.post(
        RUTA, json={"tipo": "bounce", "destinatario": "qf@farmacia.pe"}, headers={"X-ColdCare-Webhook-Secreto": "otro"}
    )
    assert respuesta.status_code == 401


async def _bitacora(factory, accion: str) -> list[dict]:
    async with factory() as session:
        filas = (await session.execute(select(AuditLogModel).where(AuditLogModel.accion == accion))).scalars()
        return [f.detalle for f in filas]


@pytest.mark.asyncio
async def test_rebote_del_proveedor_queda_auditado(client, monkeypatch, db_session_factory):
    monkeypatch.setattr(get_settings(), "email_webhook_secreto", SECRETO)
    alerta_id = "6b1f3a3e-1c1e-4b55-9a0b-2b7a3c2d1e10"
    respuesta = client.post(
        RUTA,
        json={
            "tipo": "bounce", "destinatario": "qf@farmacia.pe", "mensaje_id": "m-1",
            "alerta_id": alerta_id, "detalle": "550 mailbox unavailable",
        },
        headers={"X-ColdCare-Webhook-Secreto": SECRETO},
    )
    assert respuesta.status_code == 202
    assert respuesta.json()["registrado"] is True
    assert respuesta.json()["accion"] == "NOTIFICACION_REBOTADA"
    assert respuesta.json()["vinculado"] is False  # la alerta no existe: se audita sin vincular
    filas = await _bitacora(db_session_factory, "NOTIFICACION_REBOTADA")
    assert len(filas) == 1
    assert filas[0]["destinatario"] == "q***@farmacia.pe"
    assert filas[0]["alerta_id"] == alerta_id and filas[0]["mensaje_id"] == "m-1"
    assert filas[0]["tipo"] == "bounce"


@pytest.mark.asyncio
async def test_formato_resend_falla_y_entregado(client, monkeypatch, db_session_factory):
    monkeypatch.setattr(get_settings(), "email_webhook_secreto", SECRETO)
    cabecera = {"X-ColdCare-Webhook-Secreto": SECRETO}
    fallido = client.post(
        RUTA,
        json={"type": "email.failed", "data": {"email_id": "re-9", "to": ["qf@farmacia.pe"]}},
        headers=cabecera,
    )
    entregado = client.post(
        RUTA,
        json={"type": "email.delivered", "data": {"email_id": "re-10", "to": ["qf@farmacia.pe"]}},
        headers=cabecera,
    )

    assert fallido.status_code == 202 and fallido.json()["accion"] == "NOTIFICACION_FALLIDA_PROVEEDOR"
    assert entregado.status_code == 202
    assert entregado.json()["registrado"] is False and entregado.json()["accion"] is None
    filas = await _bitacora(db_session_factory, "NOTIFICACION_FALLIDA_PROVEEDOR")
    assert len(filas) == 1 and filas[0]["mensaje_id"] == "re-9"
