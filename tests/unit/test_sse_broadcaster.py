"""RF-11: difusión SSE con clientes lentos y desconexiones.

Se prueba a nivel de unidad y no por HTTP a propósito: `TestClient` consume el
`StreamingResponse` de forma síncrona y se bloquea indefinidamente contra un
stream infinito, así que la cobertura de estos caminos tiene que venir de
ejercitar el broadcaster y el generador directamente.
"""

import asyncio
import json
import logging

import pytest

from src.interface.api.sse_broadcaster import (
    CERRADO_POR_COLA_LLENA,
    SEGUNDOS_ENTRE_AVISOS_DESCARTE,
    TAM_COLA_SUSCRIPTOR,
    SSEBroadcaster,
)
from src.interface.api.sse_router import _event_stream


@pytest.mark.asyncio
async def test_el_evento_llega_a_todos_los_suscriptores():
    broadcaster = SSEBroadcaster()
    cola_a, cola_b = broadcaster.subscribe(), broadcaster.subscribe()

    await broadcaster.publicar({"device_id": "ESP32-01", "temperatura_interna": 5.2}, "lectura")

    for cola in (cola_a, cola_b):
        mensaje = cola.get_nowait()
        assert mensaje.startswith("event: lectura\ndata: ")
        datos = mensaje.split("data: ", 1)[1].split("\n", 1)[0]
        assert json.loads(datos)["device_id"] == "ESP32-01"
        assert mensaje.split("\n")[-1].startswith("id: ")  # HU-19: Last-Event-ID


@pytest.mark.asyncio
async def test_el_tipo_de_evento_viaja_en_el_campo_event():
    """El cliente distingue alerta de lectura por el campo `event`, no
    interpretando el texto del payload."""
    broadcaster = SSEBroadcaster()
    cola = broadcaster.subscribe()

    await broadcaster.publicar({"id": 1}, "excursion_critica")

    assert cola.get_nowait().startswith("event: excursion_critica\n")


@pytest.mark.asyncio
async def test_un_cliente_lento_no_bloquea_al_resto():
    """Si una cola está llena, el evento no espera a ESE cliente. Sin esto,
    `queue.put` esperaría y un navegador que dejó de leer congelaría la
    difusión para todos los demás y para el propio pipeline de ingesta."""
    broadcaster = SSEBroadcaster()
    lento = broadcaster.subscribe()
    rapido = broadcaster.subscribe()

    for _ in range(lento.maxsize):  # se satura solo el lento
        lento.put_nowait("relleno")

    await asyncio.wait_for(broadcaster.publicar({"n": 1}, "lectura"), timeout=1.0)

    assert rapido.qsize() == 1


def test_el_tope_de_la_cola_por_suscriptor_es_el_documentado():
    broadcaster = SSEBroadcaster()
    assert broadcaster.subscribe().maxsize == TAM_COLA_SUSCRIPTOR == 100
    assert broadcaster.estado()["tam_cola"] == 100


@pytest.mark.asyncio
async def test_cola_llena_cierra_al_suscriptor_lento_y_cuenta_los_descartes():
    """HU-32 esc. 3: un suscriptor con la cola llena ya perdió eventos. En vez
    de seguir descartando en silencio (la pestaña mostraría «En vivo» con datos
    viejos), se le cierra el flujo para que el navegador reconecte; lo que no
    llegó a enviarse se cuenta como descartado."""
    broadcaster = SSEBroadcaster()
    lento = broadcaster.subscribe()
    rapido = broadcaster.subscribe()
    for _ in range(lento.maxsize):
        lento.put_nowait("relleno")

    await broadcaster.publicar({"n": 1}, "lectura")
    await broadcaster.publicar({"n": 2}, "lectura")

    # Al lento solo le queda el aviso de cierre: lo pendiente ya no vale.
    assert lento.qsize() == 1 and lento.get_nowait() is CERRADO_POR_COLA_LLENA
    assert rapido.qsize() == 2
    estado = broadcaster.estado()
    assert estado["suscriptores"] == 1
    assert estado["suscriptores_cerrados_por_cola_llena"] == 1
    # 100 pendientes + el evento que no cupo; el segundo ya no se le ofrece.
    assert estado["eventos_descartados"] == 101
    assert estado["max_eventos_descartados_por_flujo"] == 101
    assert estado["ultimo_descarte_en"] is not None


def test_sin_descartes_el_estado_lo_dice():
    estado = SSEBroadcaster().estado()
    assert estado == {
        "suscriptores": 0,
        "tam_cola": 100,
        "eventos_descartados": 0,
        "suscriptores_cerrados_por_cola_llena": 0,
        "max_eventos_descartados_por_flujo": 0,
        "ultimo_descarte_en": None,
        "ultimo_id": None,
        "tam_buffer_reenvio": 2000,
        "segundos_retencion_sin_clientes": 60.0,
        "eventos_reenviados": 0,
        "reconexiones_con_reenvio": 0,
        "reconexiones_sin_reenvio": 0,
    }


@pytest.mark.asyncio
async def test_el_descarte_se_registra_con_limite_de_frecuencia(caplog):
    """Un WARNING por intervalo como mucho; el siguiente resume lo acumulado."""
    instante = [1000.0]
    broadcaster = SSEBroadcaster(reloj=lambda: instante[0])

    async def desbordar():
        cola = broadcaster.subscribe()
        for _ in range(cola.maxsize):
            cola.put_nowait("relleno")
        await broadcaster.publicar({"n": 1}, "lectura")

    with caplog.at_level(logging.DEBUG, logger="interface.api.sse_broadcaster"):
        await desbordar()
        instante[0] += 10
        await desbordar()
        await desbordar()
        avisos = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(avisos) == 1
        instante[0] += SEGUNDOS_ENTRE_AVISOS_DESCARTE
        await desbordar()

    avisos = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(avisos) == 2
    # El segundo aviso suma los dos cierres que se callaron y sus eventos
    # (100 pendientes + el que no cupo, en cada uno).
    assert "2 cierres más (202 eventos) desde el aviso anterior" in avisos[1].getMessage()
    # Cada cierre suprimido deja su propia cifra en DEBUG.
    callados = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(callados) == 2 and all("101 eventos descartados" in m for m in callados)
    assert broadcaster.estado()["suscriptores_cerrados_por_cola_llena"] == 4
    assert broadcaster.estado()["eventos_descartados"] == 404


@pytest.mark.asyncio
async def test_el_stream_del_suscriptor_lento_termina_para_que_reconecte():
    broadcaster = SSEBroadcaster()
    request = _RequestFalsa(broadcaster, desconectar_tras=50)
    generador = _event_stream(request)
    assert await generador.__anext__() == ": connected\n\n"
    (cola,) = broadcaster._subscribers
    for _ in range(cola.maxsize):
        cola.put_nowait("relleno")

    await broadcaster.publicar({"n": 1}, "lectura")

    with pytest.raises(StopAsyncIteration):
        await generador.__anext__()
    assert broadcaster._subscribers == set()


@pytest.mark.asyncio
async def test_desuscribir_deja_de_recibir_eventos():
    broadcaster = SSEBroadcaster()
    cola = broadcaster.subscribe()
    broadcaster.unsubscribe(cola)

    await broadcaster.publicar({"n": 1}, "lectura")

    assert cola.empty()


@pytest.mark.asyncio
async def test_desuscribir_dos_veces_no_falla():
    """La limpieza del generador SSE puede ejecutarse más de una vez ante una
    desconexión abrupta; no debe lanzar KeyError."""
    broadcaster = SSEBroadcaster()
    cola = broadcaster.subscribe()

    broadcaster.unsubscribe(cola)
    broadcaster.unsubscribe(cola)


class _RequestFalsa:
    """Request mínima: broadcaster y control de desconexión."""

    def __init__(self, broadcaster, desconectar_tras: int):
        estado = type("S", (), {"sse_broadcaster": broadcaster})()
        self.app = type("App", (), {"state": estado})()
        self._restantes = desconectar_tras

    async def is_disconnected(self) -> bool:
        self._restantes -= 1
        return self._restantes < 0


@pytest.mark.asyncio
async def test_el_stream_emite_el_comentario_inicial_y_luego_los_eventos():
    broadcaster = SSEBroadcaster()
    request = _RequestFalsa(broadcaster, desconectar_tras=2)

    generador = _event_stream(request)
    assert await generador.__anext__() == ": connected\n\n"

    await broadcaster.publicar({"device_id": "ESP32-01"}, "lectura")
    trozo = await generador.__anext__()
    assert trozo.startswith("event: lectura\n")
    assert trozo.endswith("\n\n")

    await generador.aclose()


@pytest.mark.asyncio
async def test_al_desconectarse_el_cliente_se_libera_su_suscripcion():
    """Sin esta liberación, cada recarga del dashboard dejaría una cola de 100
    mensajes viva para siempre: fuga de memoria en una instancia de 512 MB."""
    broadcaster = SSEBroadcaster()
    request = _RequestFalsa(broadcaster, desconectar_tras=0)

    trozos = [trozo async for trozo in _event_stream(request)]

    assert trozos == [": connected\n\n"]
    assert broadcaster._subscribers == set()


@pytest.mark.asyncio
async def test_cerrar_sesion_corta_el_stream_abierto():
    """Un stream SSE vive horas; la revocación solo se comprobaba al abrirlo.
    Sin esto, cerrar sesión dejaba el caudal de datos térmicos fluyendo hasta
    que el navegador se cerrara, lo que contradice la revocación de JWT que el
    sistema presenta como control de seguridad (RF-17)."""
    broadcaster = SSEBroadcaster()
    sesion = {"vigente": True}

    async def sesion_vigente() -> bool:
        return sesion["vigente"]

    # Muchas vueltas disponibles: quien debe cortar es la revocación, no el
    # contador de desconexión del cliente.
    request = _RequestFalsa(broadcaster, desconectar_tras=50)

    generador = _event_stream(request, sesion_vigente)
    assert await generador.__anext__() == ": connected\n\n"

    await broadcaster.publicar({"n": 1}, "lectura")
    assert (await generador.__anext__()).startswith("event: lectura\n")

    # Logout: el access token que pidió el ticket queda revocado.
    sesion["vigente"] = False
    await broadcaster.publicar({"n": 2}, "lectura")

    # BE-010: el cliente recibe el motivo antes del cierre.
    assert (await generador.__anext__()).startswith("event: sesion_expirada\n")
    with pytest.raises(StopAsyncIteration):
        await generador.__anext__()

    assert broadcaster._subscribers == set(), "la suscripción debe liberarse al cortar"


@pytest.mark.asyncio
async def test_un_stream_sin_sesion_asociada_no_se_corta():
    """Compatibilidad: un ticket emitido antes de este cambio no lleva `ptk`.
    No debe cerrarse el stream por no poder comprobar la sesión."""
    broadcaster = SSEBroadcaster()
    request = _RequestFalsa(broadcaster, desconectar_tras=3)

    generador = _event_stream(request, None)
    assert await generador.__anext__() == ": connected\n\n"

    await broadcaster.publicar({"n": 1}, "lectura")
    assert (await generador.__anext__()).startswith("event: lectura\n")

    await generador.aclose()
