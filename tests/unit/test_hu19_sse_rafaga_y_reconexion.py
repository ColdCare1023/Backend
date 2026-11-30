"""HU-19 esc. 1 bajo carga y con una sola pestaña.

Hallazgos del banco local de HU-12 (ráfaga de 20 nodos, 1000 lecturas): el
cliente SSE recibió 9 de 1000 eventos y su flujo se cerró por cola llena
(101 descartados). Causas y correcciones:

1. El stream comprobaba la sesión (consultas a la base) antes de CADA evento.
   Con la base ocupada por la ingesta, cada comprobación tardaba más que la
   llegada de eventos y la cola de 100 se llenaba. Ahora, tras cada
   comprobación, el stream envía de una vez todo lo que ya está en la cola
   (lote): la sesión se sigue comprobando en cada vuelta, pero el caudal no
   depende de cuánto tarde.
2. El buffer de reenvío (500) no cubría una ráfaga de 1000 eventos: ahora es
   SSE_TAM_BUFFER_REENVIO (2000 por defecto, configurable).
3. Con UNA pestaña, el evento emitido mientras reconectaba (no había ningún
   cliente) vaciaba el buffer y la reconexión siempre pedía resincronizar.
   Ahora, durante SSE_RETENCION_SIN_CLIENTES_S (60 s por defecto) desde que
   se fue el último cliente, los eventos se retienen (no se despachan) para
   poder reenviarlos. Sin clientes durante más tiempo, o sin ninguno desde el
   arranque, HU-19 esc. 2 sigue igual: ni se serializa."""

import asyncio
import json

from src.interface.api import sse_broadcaster as modulo
from src.interface.api.sse_broadcaster import TAM_COLA_SUSCRIPTOR, SSEBroadcaster
from src.interface.api.sse_router import _event_stream


def _campos(mensaje: str) -> dict:
    campos = {}
    for linea in mensaje.strip("\n").split("\n"):
        clave, _, valor = linea.partition(": ")
        campos[clave] = valor
    return campos


class _RequestFalsa:
    def __init__(self, broadcaster):
        estado = type("S", (), {"sse_broadcaster": broadcaster})()
        self.app = type("App", (), {"state": estado})()

    async def is_disconnected(self) -> bool:
        return False


class _Reloj:
    def __init__(self) -> None:
        self.ahora = 1000.0

    def __call__(self) -> float:
        return self.ahora


async def test_una_rafaga_mayor_que_la_cola_no_cierra_un_flujo_cuya_sesion_tarda_en_comprobarse():
    broadcaster = SSEBroadcaster()
    comprobaciones = {"n": 0}

    async def sesion_lenta() -> bool:
        comprobaciones["n"] += 1
        await asyncio.sleep(0.05)  # la base ocupada por la ingesta
        return True

    flujo = _event_stream(_RequestFalsa(broadcaster), sesion_lenta)
    assert await flujo.__anext__() == ": connected\n\n"
    # 300 eventos > cola de 100; durante una comprobación (50 ms) llegan como
    # mucho dos olas (60 eventos), que caben en la cola.
    olas, por_ola = 10, 30
    recibidos: list[int] = []

    async def leer():
        while len(recibidos) < olas * por_ola:
            trozo = await asyncio.wait_for(flujo.__anext__(), timeout=2)
            if trozo.startswith("event: lectura"):
                recibidos.append(json.loads(_campos(trozo)["data"])["n"])

    lector = asyncio.create_task(leer())
    n = 0
    for _ in range(olas):
        for _ in range(por_ola):
            await broadcaster.publicar({"n": n}, "lectura")
            n += 1
        await asyncio.sleep(0.03)  # llega otra ola mientras se comprueba la sesión
    await asyncio.wait_for(lector, timeout=10)
    await flujo.aclose()

    assert recibidos == list(range(olas * por_ola))
    estado = broadcaster.estado()
    assert estado["eventos_descartados"] == 0 and estado["suscriptores_cerrados_por_cola_llena"] == 0
    # La sesión se comprobó por lote, no por evento.
    assert comprobaciones["n"] <= olas * 2


async def test_el_buffer_de_reenvio_cubre_una_rafaga_de_1000_eventos_y_es_configurable():
    assert modulo.TAM_BUFFER_REENVIO >= 2000
    assert SSEBroadcaster(tam_buffer_reenvio=50).estado()["tam_buffer_reenvio"] == 50

    broadcaster = SSEBroadcaster()
    vigia = broadcaster.subscribe()
    lento = _event_stream(_RequestFalsa(broadcaster))
    await lento.__anext__()
    await broadcaster.publicar({"n": 0}, "lectura")
    vigia.get_nowait()
    ultimo = _campos(await lento.__anext__())["id"]
    for n in range(1, 1001):  # la ráfaga desborda su cola: flujo cerrado
        await broadcaster.publicar({"n": n}, "lectura")
        vigia.get_nowait()
    await lento.aclose()
    assert broadcaster.estado()["suscriptores_cerrados_por_cola_llena"] == 1

    reconectado = _event_stream(_RequestFalsa(broadcaster), ultimo_id=ultimo)
    trozos = [await reconectado.__anext__() for _ in range(1001)]
    await reconectado.aclose()
    broadcaster.unsubscribe(vigia)

    assert [json.loads(_campos(t)["data"])["n"] for t in trozos[1:]] == list(range(1, 1001))


async def test_con_una_sola_pestana_lo_emitido_mientras_reconecta_se_reenvia():
    reloj = _Reloj()
    broadcaster = SSEBroadcaster(reloj=reloj, segundos_retencion_sin_clientes=60)
    pestana = _event_stream(_RequestFalsa(broadcaster))
    await pestana.__anext__()
    await broadcaster.publicar({"n": 1}, "lectura")
    ultimo = _campos(await pestana.__anext__())["id"]
    await pestana.aclose()  # se cae la red; no queda ningún cliente

    reloj.ahora += 5  # el backoff del frontend (1 s, 2 s, 4 s…)
    await broadcaster.publicar({"n": 2}, "lectura")
    await broadcaster.publicar({"n": 3}, "lectura")

    reconectada = _event_stream(_RequestFalsa(broadcaster), ultimo_id=ultimo)
    trozos = [await reconectada.__anext__() for _ in range(3)]
    await reconectada.aclose()

    assert [json.loads(_campos(t)["data"])["n"] for t in trozos[1:]] == [2, 3]
    assert broadcaster.estado()["reconexiones_con_reenvio"] == 1


async def test_pasada_la_retencion_sin_clientes_no_se_serializa_y_se_pide_resincronizar(monkeypatch):
    reloj = _Reloj()
    broadcaster = SSEBroadcaster(reloj=reloj, segundos_retencion_sin_clientes=60)
    pestana = _event_stream(_RequestFalsa(broadcaster))
    await pestana.__anext__()
    await broadcaster.publicar({"n": 1}, "lectura")
    ultimo = _campos(await pestana.__anext__())["id"]
    await pestana.aclose()

    serializados = []
    real = modulo.json.dumps
    monkeypatch.setattr(modulo.json, "dumps", lambda *a, **k: serializados.append(a) or real(*a, **k))
    reloj.ahora += 61
    await broadcaster.publicar({"n": 2}, "lectura")
    monkeypatch.setattr(modulo.json, "dumps", real)

    assert serializados == []  # HU-19 esc. 2: sin clientes, ni se serializa
    reconectada = _event_stream(_RequestFalsa(broadcaster), ultimo_id=ultimo)
    trozos = [await reconectada.__anext__() for _ in range(2)]
    await reconectada.aclose()
    assert _campos(trozos[1])["event"] == "resincronizar"


async def test_sin_clientes_desde_el_arranque_no_se_serializa(monkeypatch):
    broadcaster = SSEBroadcaster()
    serializados = []
    real = modulo.json.dumps
    monkeypatch.setattr(modulo.json, "dumps", lambda *a, **k: serializados.append(a) or real(*a, **k))

    await broadcaster.publicar({"n": 1}, "lectura")

    monkeypatch.setattr(modulo.json, "dumps", real)
    assert serializados == []


def test_la_cola_por_flujo_sigue_siendo_100():
    assert TAM_COLA_SUSCRIPTOR == 100


def test_el_proceso_toma_los_tamanos_de_la_configuracion(monkeypatch):
    from fastapi.testclient import TestClient

    from src.infrastructure.config import get_settings
    from src.interface.main import create_app

    monkeypatch.setattr(get_settings(), "sse_tam_buffer_reenvio", 3000)
    monkeypatch.setattr(get_settings(), "sse_retencion_sin_clientes_s", 15.0)
    with TestClient(create_app()) as cliente:
        estado = cliente.app.state.sse_broadcaster.estado()

    assert estado["tam_buffer_reenvio"] == 3000
    assert estado["segundos_retencion_sin_clientes"] == 15.0
