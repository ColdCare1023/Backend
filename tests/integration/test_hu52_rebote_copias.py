"""HU-52 esc. 2 + EMAIL_DESTINOS_COPIA: los reintentos persistentes del aviso
principal y las copias por destinatario conviven sin dobles envíos.

- La copia sale sin la etiqueta `alerta_id`: su rebote no debe devolver a
  pendiente el aviso del principal (que sí llegó).
- El rebote de una copia, vinculado por su `mensaje_id`, queda auditado sin
  reprogramar al principal.
- El rebote del principal reenvía solo al principal: las copias ya entregadas
  no se repiten, tampoco tras un reinicio, y Telegram no se repite."""

from itertools import count

from sqlalchemy import select

from src.infrastructure.config import get_settings
from src.infrastructure.database.models import AuditLogModel, ThermalAlertModel
from src.infrastructure.notifications.transporte_email import MensajeCorreo
from src.interface import main
from tests.integration.test_hu52_rebote_vinculado import RUTA, SVIX_SECRETO, _espiar, _firmar, _rebote_resend
from tests.integration.test_hu53_notificacion import (  # noqa: F401
    _BroadcasterMudo,
    _despachador,
    _lectura,
    entorno,
)

RESPALDO = "respaldo@example.com"
COPIA = "jefa@example.com"


class _TransporteNumerado:
    """Devuelve un id de proveedor distinto por envío (re-1, re-2, …)."""

    nombre = "http_api"

    def __init__(self) -> None:
        self.enviados: list[MensajeCorreo] = []
        self._ids = count(1)

    async def enviar(self, mensaje: MensajeCorreo) -> str:
        self.enviados.append(mensaje)
        return f"re-{next(self._ids)}"


class _TelegramEspia:
    def __init__(self) -> None:
        self.llamadas = 0

    async def notificar_excursion_critica(self, **_kwargs) -> None:
        self.llamadas += 1


def _con_copias(factory, transporte, canales=None):
    despachador = _despachador(
        factory, transporte, email_destino_respaldo=RESPALDO, email_destinos_copia=COPIA
    )
    if canales is not None:
        despachador._canales_opcionales = canales
    return despachador


async def _enviado_con_copia(factory, canales=None):
    transporte = _TransporteNumerado()
    despachador = _con_copias(factory, transporte, canales)
    await main._procesar_lectura_mqtt(_lectura(12.0), _BroadcasterMudo(), None, despachador)
    resultado = await despachador.procesar(despachador._cola.get_nowait())
    assert (resultado.estado, resultado.copias_enviadas) == ("enviado", 1)
    return transporte


async def _alerta(factory) -> ThermalAlertModel:
    async with factory() as session:
        return (await session.execute(select(ThermalAlertModel))).scalars().one()


async def _filas(factory, accion: str) -> list[dict]:
    async with factory() as session:
        filas = (await session.execute(select(AuditLogModel).where(AuditLogModel.accion == accion))).scalars()
        return [f.detalle for f in filas]


async def test_la_copia_sale_sin_etiqueta_de_alerta_y_guarda_su_id(entorno):  # noqa: F811
    transporte = await _enviado_con_copia(entorno)

    principal, copia = transporte.enviados
    assert "alerta_id" in dict(principal.etiquetas)
    assert "alerta_id" not in dict(copia.etiquetas)
    enviados = {f["destinatario"]: f for f in await _filas(entorno, "NOTIFICACION_ENVIADA")}
    assert enviados["r***@example.com"]["mensaje_id"] == "re-1"
    assert enviados["j***@example.com"]["mensaje_id"] == "re-2"
    assert enviados["j***@example.com"]["copia"] is True


async def test_el_rebote_de_una_copia_no_devuelve_a_pendiente_al_principal(
    client, app, monkeypatch, entorno  # noqa: F811
):
    await _enviado_con_copia(entorno)
    monkeypatch.setattr(get_settings(), "email_webhook_svix_secreto", SVIX_SECRETO)
    espia = _espiar(app, monkeypatch)

    cuerpo = _rebote_resend("re-2", {"device_id": "x", "copia": "true"})  # el id de la copia
    respuesta = client.post(RUTA, content=cuerpo, headers={"content-type": "application/json", **_firmar(cuerpo)})

    assert respuesta.status_code == 202, respuesta.text
    assert respuesta.json()["accion"] == "NOTIFICACION_REBOTADA"
    assert respuesta.json()["reintento_programado"] is False
    assert espia.reprogramados == []
    (fila,) = await _filas(entorno, "NOTIFICACION_REBOTADA")
    assert fila["mensaje_id"] == "re-2"
    alerta = await _alerta(entorno)
    assert alerta.notificada_en is not None and alerta.notificacion_intentos == 0


async def test_el_rebote_del_principal_reenvia_solo_al_principal_tras_reiniciar(
    client, app, monkeypatch, entorno  # noqa: F811
):
    telegram = _TelegramEspia()
    await _enviado_con_copia(entorno, telegram)
    monkeypatch.setattr(get_settings(), "email_webhook_svix_secreto", SVIX_SECRETO)
    _espiar(app, monkeypatch, programa=False)
    cuerpo = _rebote_resend("re-1")
    respuesta = client.post(RUTA, content=cuerpo, headers={"content-type": "application/json", **_firmar(cuerpo)})
    assert respuesta.json()["vinculado"] is True

    transporte = _TransporteNumerado()
    reiniciado = _con_copias(entorno, transporte, telegram)
    assert await reiniciado.recuperar_pendientes() == 1
    resultado = await reiniciado.procesar(reiniciado._cola.get_nowait())

    assert (resultado.estado, resultado.intentos, resultado.copias_enviadas) == ("enviado", 2, 0)
    assert [m.destinatario for m in transporte.enviados] == [RESPALDO]
    assert telegram.llamadas == 1
