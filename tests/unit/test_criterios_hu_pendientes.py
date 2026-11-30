"""Criterios del backlog que la verificación del 8/11/2026 encontró incumplidos."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from src.application.use_cases.clasificar_riesgo_termico import ClasificarRiesgoTermicoUseCase
from src.domain.entities.lectura_termica import LecturaTermica
from src.infrastructure.ai.random_forest_service import RandomForestRiesgoService
from src.infrastructure.mqtt import mqtt_client
from src.infrastructure.pdf.generador_pdf import GeneradorReporteBPAPDF
from src.interface.api.schemas import AccionCorrectivaCreateRequest

AHORA = datetime.now(tz=timezone.utc)


def _textos(flowables) -> str:
    salida = []
    for f in flowables:
        for fila in getattr(f, "_cellvalues", []):
            salida.extend(getattr(c, "text", str(c)) for c in fila)
        if hasattr(f, "text"):
            salida.append(f.text)
    return " ".join(salida)


def test_hu46_no_carga_si_el_artefacto_no_es_el_de_la_version_activa():
    servicio = RandomForestRiesgoService()
    servicio.fijar_hash_aprobado("b" * 64)
    assert "versión activa" in (servicio.motivo_rechazo() or "")


def test_hu46_carga_si_el_hash_coincide():
    servicio = RandomForestRiesgoService()
    servicio.fijar_hash_aprobado(servicio.hash_artefacto())
    assert servicio.motivo_rechazo() is None


def _lectura(minutos: int = 0, time_quality: str | None = "sntp_synced") -> LecturaTermica:
    return LecturaTermica(
        device_id="ESP32-HU18",
        temperatura_interna=5.0,
        temperatura_ambiental=20.0,
        humedad_ambiental=60.0,
        apertura_refrigerador=False,
        estado_conectividad="conectado",
        timestamp=AHORA - timedelta(minutes=minutos),
        time_quality=time_quality,
    )


def test_hu18_sin_hora_sincronizada_no_se_clasifica():
    caso = ClasificarRiesgoTermicoUseCase(RandomForestRiesgoService(), "experimental")
    historial = [_lectura(m) for m in range(1, 12)]

    resultado = caso.execute(_lectura(time_quality="unsynced"), historial)

    assert resultado.nivel is None
    assert resultado.motivo_no_inferencia == "time_quality_insuficiente"


class _Mensaje:
    def __init__(self, equipo: str, orden: int, tipo: str = "lecturas") -> None:
        self.topic = f"farmacias/{equipo}/{tipo}"
        self.orden = orden


class _Cliente:
    def __init__(self, mensajes) -> None:
        self._mensajes = mensajes

    @property
    def messages(self):
        async def generador():
            for mensaje in self._mensajes:
                yield mensaje

        return generador()


class _ClienteQueCede(_Cliente):
    """Como el broker real cuando no hay ráfaga acumulada: entre un mensaje y el
    siguiente el bucle de eventos atiende a los trabajadores."""

    @property
    def messages(self):
        async def generador():
            for mensaje in self._mensajes:
                yield mensaje
                await asyncio.sleep(0)

        return generador()


@pytest.fixture
def caplog_mqtt(monkeypatch, caplog):
    """`caplog` para los avisos del despachador. alembic.fileConfig
    (test_migraciones) deshabilita los loggers existentes; sin esto las pruebas
    de avisos dependen del orden de ejecución."""
    monkeypatch.setattr(mqtt_client.logger, "disabled", False)
    monkeypatch.setattr(mqtt_client.logger, "propagate", True)
    return caplog


class _ClienteConRafaga(_Cliente):
    """Como aiomqtt 2.5.1 al reconectar con sesión persistente: el broker
    entrega de golpe lo acumulado y `MessagesIterator.__anext__` lo reparte con
    `create_task(queue.get())` + `asyncio.wait`, casi un mensaje por vuelta del
    bucle, más rápido de lo que un manejador sano con viajes a la BD lo atiende."""

    @property
    def messages(self):
        pendientes: asyncio.Queue = asyncio.Queue()
        for mensaje in self._mensajes:
            pendientes.put_nowait(mensaje)
        desconectado = asyncio.get_running_loop().create_future()

        class _Iterador:
            def __aiter__(self):
                return self

            async def __anext__(self):
                if pendientes.empty():
                    raise StopAsyncIteration
                tarea = asyncio.get_running_loop().create_task(pendientes.get())
                await asyncio.wait((tarea, desconectado), return_when=asyncio.FIRST_COMPLETED)
                return tarea.result()

        return _Iterador()


@pytest.mark.asyncio
async def test_hu12_un_equipo_lento_no_retrasa_a_otro_y_cada_uno_conserva_su_orden():
    liberar = asyncio.Event()
    atendidos: list[tuple[str, int]] = []

    async def manejador(_cliente, mensaje):
        equipo = mensaje.topic.split("/")[1]
        if equipo == "LENTO" and mensaje.orden == 1:
            await liberar.wait()
        atendidos.append((equipo, mensaje.orden))
        if equipo == "RAPIDO":
            liberar.set()

    mensajes = [_Mensaje("LENTO", 1), _Mensaje("LENTO", 2), _Mensaje("RAPIDO", 1)]
    await asyncio.wait_for(mqtt_client.consumir_mensajes(_Cliente(mensajes), manejador), 5)

    assert atendidos.index(("RAPIDO", 1)) < atendidos.index(("LENTO", 1))
    assert atendidos.index(("LENTO", 1)) < atendidos.index(("LENTO", 2))


@pytest.mark.asyncio
async def test_hu12_esc2_cola_llena_de_un_equipo_no_detiene_a_otro_y_el_descarte_se_audita(caplog_mqtt):
    """HU-12 esc. 2: «un mensaje no bloquea el procesamiento de los demás». Con la
    cola del equipo LENTO llena, el despachador esperaba en `put()` y el mensaje
    de RAPIDO no se repartía hasta que LENTO liberara espacio (bloqueo de cabeza
    de línea). Ahora el excedente de LENTO se descarta sin acuse (el nodo lo
    reenvía: QoS 1 + ACK lógico), se registra, y LENTO conserva su orden FIFO."""
    capacidad = mqtt_client.CAPACIDAD_COLA_DISPOSITIVO
    liberar = asyncio.Event()
    atendidos: list[tuple[str, int]] = []
    descartes_antes = mqtt_client.ESTADO_CONEXION.descartados_cola_llena

    async def manejador(_cliente, mensaje):
        equipo = mensaje.topic.split("/")[1]
        if equipo == "LENTO" and mensaje.orden == 1:
            await liberar.wait()  # LENTO queda atascado hasta que RAPIDO se atienda
        atendidos.append((equipo, mensaje.orden))
        if equipo == "RAPIDO":
            liberar.set()

    # 1 en curso + `capacidad` en cola + 3 que ya no caben.
    mensajes = [_Mensaje("LENTO", n) for n in range(1, capacidad + 5)] + [_Mensaje("RAPIDO", 1)]
    with caplog_mqtt.at_level("WARNING", logger="infrastructure.mqtt.mqtt_client"):
        await asyncio.wait_for(mqtt_client.consumir_mensajes(_ClienteQueCede(mensajes), manejador), 5)

    assert atendidos.index(("RAPIDO", 1)) < atendidos.index(("LENTO", 1))
    lento = [orden for equipo, orden in atendidos if equipo == "LENTO"]
    # FIFO por equipo y sin huecos en lo aceptado; lo descartado nunca llega al
    # manejador, así que tampoco recibe acuse lógico.
    assert lento == list(range(1, capacidad + 2))
    assert mqtt_client.ESTADO_CONEXION.descartados_cola_llena - descartes_antes == 3
    # Un aviso por ventana (no uno por mensaje: en una ráfaga serían miles de
    # líneas síncronas en el bucle que también atiende HTTP) y, al cerrar la
    # sesión, cuántos se suprimieron; el contador sí los cuenta todos.
    avisos = [r.getMessage() for r in caplog_mqtt.records if "lectura descartada sin acuse" in r.getMessage()]
    assert len(avisos) == 1 and "LENTO" in avisos[0]
    resumen = [r.getMessage() for r in caplog_mqtt.records if "fin de la sesión" in r.getMessage()]
    assert len(resumen) == 1 and "LENTO" in resumen[0] and "2 avisos de lecturas descartadas" in resumen[0]


@pytest.mark.asyncio
async def test_hu12_esc2_equipos_por_encima_del_tope_comparten_cola_sin_bloquear_a_los_demas(monkeypatch):
    """HU-12 esc. 2: pasado MAX_COLAS_DISPOSITIVO, los equipos nuevos comparten una
    cola (memoria acotada). Entre ellos se atienden en serie, pero si esa cola se
    llena se descarta igual que una propia y no frena a los equipos con cola."""
    monkeypatch.setattr(mqtt_client, "MAX_COLAS_DISPOSITIVO", 1)
    monkeypatch.setattr(mqtt_client, "CAPACIDAD_COLA_DISPOSITIVO", 2)
    liberar = asyncio.Event()
    atendidos: list[tuple[str, int]] = []

    async def manejador(_cliente, mensaje):
        equipo = mensaje.topic.split("/")[1]
        if equipo == "EXTRA1" and mensaje.orden == 1:
            await liberar.wait()
        atendidos.append((equipo, mensaje.orden))
        if equipo == "PROPIO" and mensaje.orden == 2:
            liberar.set()

    mensajes = [
        _Mensaje("PROPIO", 1),  # ocupa la única cola propia
        _Mensaje("EXTRA1", 1),  # cola compartida: en curso, atascado
        _Mensaje("EXTRA2", 1),
        _Mensaje("EXTRA1", 2),  # cola compartida llena (capacidad 2)
        _Mensaje("EXTRA2", 2),  # descartado
        _Mensaje("PROPIO", 2),  # se atiende sin esperar a la cola compartida
    ]
    await asyncio.wait_for(mqtt_client.consumir_mensajes(_ClienteQueCede(mensajes), manejador), 5)

    assert atendidos.index(("PROPIO", 2)) < atendidos.index(("EXTRA1", 1))
    compartida = [m for m in atendidos if m[0] != "PROPIO"]
    assert compartida == [("EXTRA1", 1), ("EXTRA2", 1), ("EXTRA1", 2)]


@pytest.mark.asyncio
async def test_hu12_esc2_rafaga_al_reconectar_solo_descarta_lecturas_y_ningun_evento_se_pierde(monkeypatch, caplog_mqtt):
    """HU-12 esc. 2: la ráfaga de la sesión persistente llena la cola de E1 con
    un manejador sano. Solo se descartan lecturas (sin acuse: el nodo las
    conserva en LittleFS y las reenvía). Los eventos (puerta, conmutación,
    LWT) no tienen acuse lógico: el nodo los retira con el PUBACK del broker y
    el broker publica el LWT una sola vez, así que descartarlos es perderlos y
    E1 seguiría «online». Lo aceptado de E1 mantiene su orden de llegada."""
    monkeypatch.setattr(mqtt_client, "CAPACIDAD_COLA_DISPOSITIVO", 5)
    atendidos: list[tuple[str, str, int]] = []
    descartes_antes = mqtt_client.ESTADO_CONEXION.descartados_cola_llena
    perdidos_antes = mqtt_client.ESTADO_CONEXION.eventos_perdidos_cola_llena

    async def manejador(_cliente, mensaje):
        for _ in range(10):  # viajes a PostgreSQL: el manejador cede, no se bloquea
            await asyncio.sleep(0)
        _, equipo, tipo = mensaje.topic.split("/")
        atendidos.append((equipo, tipo, mensaje.orden))

    mensajes = [_Mensaje("E1", n) for n in range(1, 61)]
    mensajes.insert(20, _Mensaje("E1", 1000, "eventos"))  # puerta
    mensajes.insert(40, _Mensaje("E1", 2000, "eventos"))  # conmutacion_respaldo
    mensajes += [_Mensaje("E1", 3000, "eventos"), _Mensaje("E2", 1)]  # lwt_offline al final
    with caplog_mqtt.at_level("WARNING", logger="infrastructure.mqtt.mqtt_client"):
        await asyncio.wait_for(mqtt_client.consumir_mensajes(_ClienteConRafaga(mensajes), manejador), 5)

    descartes = mqtt_client.ESTADO_CONEXION.descartados_cola_llena - descartes_antes
    assert descartes > 0, "la ráfaga debe llenar la cola para que la prueba ejercite el descarte"
    eventos = [orden for equipo, tipo, orden in atendidos if tipo == "eventos"]
    assert eventos == [1000, 2000, 3000]
    lecturas_e1 = [orden for equipo, tipo, orden in atendidos if equipo == "E1" and tipo == "lecturas"]
    assert len(lecturas_e1) + descartes == 60
    assert ("E2", "lecturas", 1) in atendidos
    # FIFO por equipo: eventos y lecturas aceptadas en el orden en que llegaron.
    llegada = [m.orden for m in mensajes if m.topic.startswith("farmacias/E1/")]
    e1 = [orden for equipo, _, orden in atendidos if equipo == "E1"]
    assert e1 == [orden for orden in llegada if orden in set(e1)]
    assert mqtt_client.ESTADO_CONEXION.eventos_perdidos_cola_llena == perdidos_antes
    avisos = [r.getMessage() for r in caplog_mqtt.records]
    assert not any("PERDIDO" in aviso for aviso in avisos)
    descartadas = [aviso for aviso in avisos if "lectura descartada sin acuse" in aviso]
    # Toda la ráfaga cae en una ventana: un solo aviso, que dice que se reenvía.
    assert len(descartadas) == 1 and "reenviará" in descartadas[0]


@pytest.mark.asyncio
async def test_hu12_esc2_evento_sin_sitio_en_su_reserva_se_registra_como_perdido(monkeypatch, caplog_mqtt):
    """HU-12 esc. 2: los eventos tienen una reserva propia por equipo. Solo si
    esa reserva se agota (un nodo que inunda su tópico de eventos) se descarta
    un evento, y el aviso y el contador dicen que se PERDIÓ: no hay reenvío."""
    monkeypatch.setattr(mqtt_client, "CAPACIDAD_EVENTOS_DISPOSITIVO", 2)
    liberar = asyncio.Event()
    atendidos: list[tuple[str, int]] = []
    perdidos_antes = mqtt_client.ESTADO_CONEXION.eventos_perdidos_cola_llena

    async def manejador(_cliente, mensaje):
        equipo = mensaje.topic.split("/")[1]
        if equipo == "LENTO" and mensaje.orden == 1:
            await liberar.wait()
        atendidos.append((equipo, mensaje.orden))
        if equipo == "RAPIDO":
            liberar.set()

    # 1 en curso + 2 en la reserva + 2 que ya no caben.
    mensajes = [_Mensaje("LENTO", n, "eventos") for n in range(1, 6)] + [_Mensaje("RAPIDO", 1)]
    with caplog_mqtt.at_level("WARNING", logger="infrastructure.mqtt.mqtt_client"):
        await asyncio.wait_for(mqtt_client.consumir_mensajes(_ClienteQueCede(mensajes), manejador), 5)

    assert atendidos.index(("RAPIDO", 1)) < atendidos.index(("LENTO", 1))
    assert [orden for equipo, orden in atendidos if equipo == "LENTO"] == [1, 2, 3]
    assert mqtt_client.ESTADO_CONEXION.eventos_perdidos_cola_llena - perdidos_antes == 2
    perdidos = [r.getMessage() for r in caplog_mqtt.records if "PERDIDO" in r.getMessage()]
    assert perdidos and all("LENTO" in aviso and "reenviará" not in aviso for aviso in perdidos)


@pytest.mark.asyncio
async def test_hu12_esc2_avisos_de_descarte_limitados_por_ventana_y_por_tipo(monkeypatch, caplog_mqtt):
    """HU-12 esc. 2: el aviso de descarte se limita por cola y tipo con una
    ventana (como LimitadorAuditoria en HU-44) e informa los suprimidos desde el
    anterior. Una inundación de lecturas no tapa el aviso de un evento perdido."""
    monkeypatch.setattr(mqtt_client, "CAPACIDAD_COLA_DISPOSITIVO", 1)
    monkeypatch.setattr(mqtt_client, "CAPACIDAD_EVENTOS_DISPOSITIVO", 1)
    ventana = mqtt_client.SEGUNDOS_AVISO_DESCARTE
    # Un instante por descarte: lecturas en 0, 1, ventana+1; evento en 2.
    instantes = iter([0.0, 1.0, 2.0, ventana + 1])
    monkeypatch.setattr(mqtt_client, "_monotonic", lambda: next(instantes))
    liberar = asyncio.Event()

    async def manejador(_cliente, mensaje):
        if mensaje.orden == 0:
            await liberar.wait()
        if mensaje.topic.startswith("farmacias/OTRO/"):
            liberar.set()

    mensajes = [
        _Mensaje("E1", 0),  # en curso, atascado
        _Mensaje("E1", 1),  # ocupa la única plaza de lecturas
        _Mensaje("E1", 2),  # descartada: aviso (t=0)
        _Mensaje("E1", 3),  # descartada: suprimido (t=1)
        _Mensaje("E1", 10, "eventos"),  # ocupa la reserva de eventos
        _Mensaje("E1", 11, "eventos"),  # perdido: aviso propio aunque haya uno de lecturas en la ventana (t=2)
        _Mensaje("E1", 4),  # descartada tras la ventana: aviso con 1 suprimido
        _Mensaje("OTRO", 1),
    ]
    with caplog_mqtt.at_level("WARNING", logger="infrastructure.mqtt.mqtt_client"):
        await asyncio.wait_for(mqtt_client.consumir_mensajes(_ClienteQueCede(mensajes), manejador), 5)

    lecturas = [r.getMessage() for r in caplog_mqtt.records if "lectura descartada sin acuse" in r.getMessage()]
    assert len(lecturas) == 2
    assert "avisos suprimidos desde el anterior: 0" in lecturas[0]
    assert "avisos suprimidos desde el anterior: 1" in lecturas[1]
    perdidos = [r.getMessage() for r in caplog_mqtt.records if "PERDIDO" in r.getMessage()]
    assert len(perdidos) == 1 and "farmacias/E1/eventos" in perdidos[0]
    # Nada quedó suprimido sin informar al cerrar la sesión.
    assert not [r for r in caplog_mqtt.records if "fin de la sesión" in r.getMessage()]


@pytest.mark.asyncio
async def test_hu12_esc2_al_cerrar_la_sesion_el_aviso_distingue_lecturas_de_eventos_sin_procesar(monkeypatch, caplog_mqtt):
    """HU-12 esc. 2: si el vaciado de las colas vence al cerrar la sesión, el
    aviso no afirma que «el nodo los reenviará» también para los eventos, que
    no se reenvían: dice cuántos de cada tipo quedaron."""
    monkeypatch.setattr(mqtt_client, "SEGUNDOS_VACIADO_COLAS", 0.01)

    async def manejador(_cliente, _mensaje):
        await asyncio.Event().wait()  # nunca termina

    mensajes = [_Mensaje("E1", 0), _Mensaje("E1", 1), _Mensaje("E1", 2, "eventos")]
    with caplog_mqtt.at_level("WARNING", logger="infrastructure.mqtt.mqtt_client"):
        await asyncio.wait_for(mqtt_client.consumir_mensajes(_ClienteQueCede(mensajes), manejador), 5)

    avisos = [r.getMessage() for r in caplog_mqtt.records if "sin procesar" in r.getMessage()]
    assert len(avisos) == 1
    assert "1 lecturas en espera (el nodo las reenviará)" in avisos[0]
    assert "1 eventos en espera (se pierden)" in avisos[0]


def _alerta(nivel: str, n: int) -> dict:
    return {
        "created_at": AHORA - timedelta(minutes=n), "device_id": "E1", "nivel_riesgo": nivel,
        "mensaje": f"alerta-{nivel}-{n}", "revisada": False, "episodio_abierto": None,
    }


def test_hu38_ninguna_excursion_critica_se_omite():
    generador = GeneradorReporteBPAPDF()
    alertas = [_alerta("riesgo_preventivo", n) for n in range(90)] + [
        _alerta("excursion_critica", n) for n in range(100, 250)
    ]

    texto = _textos(generador._seccion_alertas(alertas))

    assert all(f"alerta-excursion_critica-{n}" in texto for n in range(100, 250))
    assert "todas las excursiones críticas (150)" in texto


def test_hu38_el_pdf_incluye_las_acciones_correctivas():
    texto = _textos(
        GeneradorReporteBPAPDF()._seccion_acciones(
            [{"created_at": AHORA, "device_id": "E1", "decision": "Inmovilizar", "descripcion": "Se movió el lote",
              "justificacion": "Superó 8 °C", "vigente": True}]
        )
    )
    assert "Inmovilizar" in texto and "Se movió el lote" in texto and "Superó 8 °C" in texto


def test_hu51_el_reporte_incluye_ubicacion_y_sus_cambios():
    texto = _textos(
        GeneradorReporteBPAPDF()._seccion_equipos(
            [{"id": "E1", "ubicacion": "Estante 2", "fecha_instalacion": "2026-08-01",
              "observaciones_instalacion": None,
              "cambios_ubicacion": [{"valor_anterior": "Estante 1", "valor_nuevo": "Estante 2", "created_at": AHORA}]}]
        )
    )
    assert "Estante 2" in texto and "cambió de «Estante 1»" in texto


def test_hu27_exige_decision_y_justificacion():
    with pytest.raises(ValidationError):
        AccionCorrectivaCreateRequest(descripcion="Se movió el lote")
    AccionCorrectivaCreateRequest(decision="Inmovilizar", descripcion="Se movió el lote", justificacion="Superó 8 °C")
