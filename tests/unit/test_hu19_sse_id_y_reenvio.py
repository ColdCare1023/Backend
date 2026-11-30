"""HU-19 esc. 1: cada evento SSE lleva `id` y, al reconectar, el cliente
recupera lo que se perdió.

Antes, un evento que no llegaba (cola llena, corte de red entre el cierre y la
reconexión) se perdía sin aviso: el tablero seguía «En vivo» sin esa lectura.
Ahora:

- cada evento sale con `id: <instancia>-<n>` (n creciente por proceso);
- el broadcaster retiene los últimos TAM_BUFFER_REENVIO eventos;
- al reconectar con `Last-Event-ID` (cabecera estándar o `last_event_id` en
  la URL, porque el frontend abre un EventSource nuevo con otro ticket), el
  stream reenvía, antes de lo nuevo, los eventos posteriores a ese id;
- si no puede (otra instancia del backend, id fuera del buffer o eventos
  emitidos sin clientes, que HU-19 esc. 2 no serializa), envía
  `event: resincronizar` para que el cliente recargue por la API REST: la
  pérdida nunca es silenciosa;
- los descartes, reenvíos y resincronizaciones se cuentan en /health/detalle."""

import asyncio
import json

import pytest

from src.interface.api.sse_broadcaster import TAM_BUFFER_REENVIO, TAM_COLA_SUSCRIPTOR, SSEBroadcaster
from src.interface.api.sse_router import _event_stream


def _campos(mensaje: str) -> dict:
    campos = {}
    for linea in mensaje.strip("\n").split("\n"):
        clave, _, valor = linea.partition(": ")
        campos[clave] = valor
    return campos


class _RequestFalsa:
    def __init__(self, broadcaster, desconectar_tras: int = 50):
        estado = type("S", (), {"sse_broadcaster": broadcaster})()
        self.app = type("App", (), {"state": estado})()
        self._restantes = desconectar_tras

    async def is_disconnected(self) -> bool:
        self._restantes -= 1
        return self._restantes < 0


async def _siguientes(generador, n: int) -> list[str]:
    return [await asyncio.wait_for(generador.__anext__(), timeout=1) for _ in range(n)]


async def test_cada_evento_lleva_un_id_creciente():
    broadcaster = SSEBroadcaster()
    cola = broadcaster.subscribe()

    await broadcaster.publicar({"n": 1}, "lectura")
    await broadcaster.publicar({"n": 2}, "alerta")

    primero, segundo = _campos(cola.get_nowait()), _campos(cola.get_nowait())
    assert primero["event"] == "lectura" and json.loads(primero["data"]) == {"n": 1}
    assert segundo["event"] == "alerta"
    instancia_1, n_1 = primero["id"].rsplit("-", 1)
    instancia_2, n_2 = segundo["id"].rsplit("-", 1)
    assert instancia_1 == instancia_2 and int(n_2) == int(n_1) + 1
    assert broadcaster.estado()["ultimo_id"] == segundo["id"]


async def test_al_reconectar_con_last_event_id_se_reenvia_lo_perdido_en_orden():
    broadcaster = SSEBroadcaster()
    vigia = broadcaster.subscribe()  # otro cliente: los eventos se retienen
    primera = _event_stream(_RequestFalsa(broadcaster))
    assert await primera.__anext__() == ": connected\n\n"
    await broadcaster.publicar({"n": 1}, "lectura")
    recibido = _campos(await primera.__anext__())
    await primera.aclose()  # se corta la red

    for n in (2, 3, 4):
        await broadcaster.publicar({"n": n}, "lectura")

    segunda = _event_stream(_RequestFalsa(broadcaster), ultimo_id=recibido["id"])
    trozos = await _siguientes(segunda, 4)
    assert trozos[0] == ": connected\n\n"
    assert [json.loads(_campos(t)["data"])["n"] for t in trozos[1:]] == [2, 3, 4]
    # Y luego lo nuevo, sin duplicar lo reenviado.
    await broadcaster.publicar({"n": 5}, "lectura")
    assert json.loads(_campos(await segunda.__anext__())["data"])["n"] == 5
    await segunda.aclose()
    estado = broadcaster.estado()
    assert estado["reconexiones_con_reenvio"] == 1 and estado["eventos_reenviados"] == 3
    broadcaster.unsubscribe(vigia)


async def test_el_cliente_cerrado_por_cola_llena_recupera_lo_descartado():
    broadcaster = SSEBroadcaster()
    lento = _event_stream(_RequestFalsa(broadcaster))
    assert await lento.__anext__() == ": connected\n\n"
    await broadcaster.publicar({"n": 0}, "lectura")
    ultimo_leido = _campos(await lento.__anext__())["id"]
    for n in range(1, TAM_COLA_SUSCRIPTOR + 2):  # llena la cola y desborda
        await broadcaster.publicar({"n": n}, "lectura")
    with pytest.raises(StopAsyncIteration):
        await lento.__anext__()
    assert broadcaster.estado()["eventos_descartados"] == TAM_COLA_SUSCRIPTOR + 1

    reconectado = _event_stream(_RequestFalsa(broadcaster, desconectar_tras=500), ultimo_id=ultimo_leido)
    trozos = await _siguientes(reconectado, TAM_COLA_SUSCRIPTOR + 2)
    assert [json.loads(_campos(t)["data"])["n"] for t in trozos[1:]] == list(range(1, TAM_COLA_SUSCRIPTOR + 2))
    await reconectado.aclose()


@pytest.mark.parametrize("ultimo_id", ["otra-instancia-3", "no-es-un-id", "x"])
async def test_un_id_de_otra_instancia_o_invalido_pide_resincronizar(ultimo_id):
    broadcaster = SSEBroadcaster()
    generador = _event_stream(_RequestFalsa(broadcaster), ultimo_id=ultimo_id)

    trozos = await _siguientes(generador, 2)

    assert trozos[0] == ": connected\n\n"
    assert _campos(trozos[1])["event"] == "resincronizar"
    assert broadcaster.estado()["reconexiones_sin_reenvio"] == 1
    await generador.aclose()


async def test_un_id_que_ya_salio_del_buffer_pide_resincronizar():
    broadcaster = SSEBroadcaster()
    vigia = broadcaster.subscribe()
    await broadcaster.publicar({"n": 0}, "lectura")
    viejo = _campos(vigia.get_nowait())["id"]
    for n in range(1, TAM_BUFFER_REENVIO + 2):
        await broadcaster.publicar({"n": n}, "lectura")
        vigia.get_nowait()

    generador = _event_stream(_RequestFalsa(broadcaster), ultimo_id=viejo)
    trozos = await _siguientes(generador, 2)

    assert _campos(trozos[1])["event"] == "resincronizar"
    await generador.aclose()
    broadcaster.unsubscribe(vigia)


async def test_eventos_emitidos_sin_clientes_no_se_retienen_y_piden_resincronizar():
    """HU-19 esc. 2: sin clientes (y sin la retención breve tras irse el
    último, aquí desactivada) el despacho se omite (no se serializa). Un
    cliente que vuelve después no recibe un reenvío incompleto: se le pide
    resincronizar por la API. La retención breve: test_hu19_sse_rafaga_y_reconexion."""
    broadcaster = SSEBroadcaster(segundos_retencion_sin_clientes=0)
    primera = _event_stream(_RequestFalsa(broadcaster))
    await primera.__anext__()
    await broadcaster.publicar({"n": 1}, "lectura")
    ultimo = _campos(await primera.__anext__())["id"]
    await primera.aclose()

    await broadcaster.publicar({"n": 2}, "lectura")  # nadie conectado

    segunda = _event_stream(_RequestFalsa(broadcaster), ultimo_id=ultimo)
    trozos = await _siguientes(segunda, 2)
    assert _campos(trozos[1])["event"] == "resincronizar"
    await segunda.aclose()


async def test_reconectar_con_el_ultimo_id_no_reenvia_nada():
    broadcaster = SSEBroadcaster()
    vigia = broadcaster.subscribe()
    await broadcaster.publicar({"n": 1}, "lectura")
    ultimo = _campos(vigia.get_nowait())["id"]

    generador = _event_stream(_RequestFalsa(broadcaster), ultimo_id=ultimo)
    assert await generador.__anext__() == ": connected\n\n"
    await broadcaster.publicar({"n": 2}, "lectura")
    assert json.loads(_campos(await generador.__anext__())["data"])["n"] == 2
    await generador.aclose()
    assert broadcaster.estado()["reconexiones_sin_reenvio"] == 0
    broadcaster.unsubscribe(vigia)


def test_el_estado_expone_el_buffer_y_los_contadores():
    estado = SSEBroadcaster().estado()
    assert estado["tam_buffer_reenvio"] == TAM_BUFFER_REENVIO > TAM_COLA_SUSCRIPTOR
    assert estado["ultimo_id"] is None
    assert estado["eventos_reenviados"] == 0
    assert estado["reconexiones_con_reenvio"] == 0
    assert estado["reconexiones_sin_reenvio"] == 0
