"""D1 (banco de integración local, escenario b): el simulador oficial de la
demo (`simulacion_excursiones/simular_excursion.py`) armaba TODOS los mensajes
antes de publicar el primero, así que las 13 lecturas de una corrida salían
con el mismo `captured_at` (`datos/b_excursion_lecturas.csv`). El tablero no
actualizaba «Última temperatura» (compara `timestamp` con `>`), la alerta
quedaba con `iniciada_en`/`cerrada_en` anteriores a su `created_at` y el
correo informaba una hora de lectura falsa. Cada lectura debe llevar su propia
hora de captura: la del momento en que se publica."""

import importlib.util
import itertools
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

RUTA = Path(__file__).resolve().parents[2] / "simulacion_excursiones" / "simular_excursion.py"


@pytest.fixture
def simulador():
    spec = importlib.util.spec_from_file_location("simular_excursion_prueba", RUTA)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def _hora(m: dict) -> datetime:
    return datetime.fromisoformat(m["captured_at"].replace("Z", "+00:00"))


def _mensajes_de(salida: str) -> list[dict]:
    return [json.loads(linea) for linea in salida.splitlines() if linea.startswith("{")]


def test_dry_run_muestra_una_hora_de_captura_por_lectura(simulador, capsys):
    assert simulador.main(["--dry-run", "--perfil", "excursion", "--intervalo", "5"]) == 0
    mensajes = _mensajes_de(capsys.readouterr().out)

    assert len(mensajes) == len(simulador.PERFILES["excursion"])
    horas = [_hora(m) for m in mensajes]
    assert len(set(horas)) == len(horas)
    assert all(b - a == timedelta(seconds=5) for a, b in itertools.pairwise(horas))
    # La hora y el uptime avanzan juntos: la base época↔uptime del arranque no
    # cambia (IOT-007 no ve un salto de reloj donde no lo hay).
    bases = {h - timedelta(seconds=m["uptime_s"]) for h, m in zip(horas, mensajes, strict=True)}
    assert len(bases) == 1


class _Reloj:
    """Reloj falso: `sleep` avanza el tiempo sin esperar."""

    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t

    def sleep(self, segundos: float) -> None:
        self.t += segundos

    def ahora(self) -> datetime:
        return datetime.fromtimestamp(self.t, timezone.utc)


def _paho_falso(reloj: _Reloj, publicados: list[tuple[datetime, dict]]) -> types.ModuleType:
    class _Info:
        def wait_for_publish(self, timeout=None) -> None:
            return None

        def is_published(self) -> bool:
            return True

    class _Codigo:
        is_failure = False

    class _Cliente:
        def __init__(self, *_a, **_kw) -> None:
            self.on_connect = None
            self.on_message = None

        def username_pw_set(self, *_a) -> None:
            return None

        def tls_set(self, **_kw) -> None:
            return None

        def connect(self, *_a, **_kw) -> None:
            return None

        def loop_start(self) -> None:
            self.on_connect(self, None, None, _Codigo())

        def loop_stop(self) -> None:
            return None

        def disconnect(self) -> None:
            return None

        def subscribe(self, *_a, **_kw) -> None:
            return None

        def publish(self, topic, payload, qos=0):
            mensaje = json.loads(payload)
            publicados.append((reloj.ahora(), mensaje))
            acuse = types.SimpleNamespace(payload=json.dumps(
                {"boot_id": mensaje["boot_id"], "seq_no": mensaje["seq_no"], "status": "committed"}
            ).encode())
            self.on_message(self, None, acuse)
            return _Info()

    modulo = types.ModuleType("paho.mqtt.client")
    modulo.Client = _Cliente
    modulo.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    modulo.MQTTv311 = 4
    return modulo


def test_cada_lectura_publicada_lleva_la_hora_en_que_se_publica(simulador, monkeypatch, capsys):
    reloj = _Reloj()
    publicados: list[tuple[datetime, dict]] = []
    cliente = _paho_falso(reloj, publicados)
    paho = types.ModuleType("paho")
    paho.mqtt = types.ModuleType("paho.mqtt")
    paho.mqtt.client = cliente
    monkeypatch.setitem(sys.modules, "paho", paho)
    monkeypatch.setitem(sys.modules, "paho.mqtt", paho.mqtt)
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", cliente)
    monkeypatch.setattr(simulador, "time", reloj)
    monkeypatch.setattr(simulador, "_ahora", reloj.ahora)

    codigo = simulador.main(["--perfil", "excursion", "--intervalo", "5", "--host", "broker.ejemplo.test",
                             "--token", "x", "--ca", "ca.pem", "--esperar-ack", "0"])

    assert codigo == 0
    assert len(publicados) == len(simulador.PERFILES["excursion"])
    for instante, mensaje in publicados:
        assert _hora(mensaje) == instante.replace(microsecond=0)
    horas = [_hora(m) for _, m in publicados]
    assert len(set(horas)) == len(horas)
    assert "Acuses recibidos: 13/13" in capsys.readouterr().out
