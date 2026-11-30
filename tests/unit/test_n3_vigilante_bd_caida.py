"""N3 (banco de integración 2026-11-29): con PostgreSQL caído, cada pasada del
vigilante SIN_DATOS dejaba `ERROR Falló la pasada de vigilancia SIN_DATOS` con
el traceback completo de asyncpg (`ConnectionRefusedError`). Una BD
inaccesible es un estado de operación, no un fallo del código: se avisa con un
WARNING sin traceback una vez por episodio (como el candado de instancia, D10)
y se dice cuándo vuelve. Un error de programación sigue siendo ERROR con
traceback en cada pasada."""

import asyncio
import logging

import pytest
from sqlalchemy.exc import TimeoutError as TimeoutDelPool

from src.interface import tareas
from src.interface.api.sse_broadcaster import SSEBroadcaster
from src.interface.tareas import VigilanteSinDatos


class _Pasadas:
    """Sustituye a `ejecutar_una_vez`: cada pasada lanza `fallo` (None = la
    pasada termina bien). Lo que se prueba es el bucle, no la consulta."""

    def __init__(self) -> None:
        self.fallo: BaseException | None = None
        self.pasadas = 0

    async def __call__(self, ahora=None) -> list:
        self.pasadas += 1
        if self.fallo is not None:
            raise self.fallo
        return []


@pytest.fixture
def registros(caplog, monkeypatch):
    # alembic.fileConfig (pruebas de migraciones) deshabilita los loggers que
    # ya existían: sin esto, en la suite completa no se verían los avisos.
    monkeypatch.setattr(tareas.logger, "disabled", False)
    caplog.set_level(logging.DEBUG, logger=tareas.logger.name)

    def de_tareas():
        return [r for r in caplog.records if r.name == tareas.logger.name]

    return de_tareas


@pytest.fixture
def vigilante():
    vigilante = VigilanteSinDatos(None, SSEBroadcaster(), None, periodo_segundos=0.01, n_intervalos=3)
    vigilante.pasadas_falsas = vigilante.ejecutar_una_vez = _Pasadas()
    return vigilante


async def _correr_pasadas(vigilante, cuantas: int) -> None:
    objetivo = vigilante.pasadas_falsas.pasadas + cuantas
    vigilante.iniciar()
    try:
        async with asyncio.timeout(3):
            while vigilante.pasadas_falsas.pasadas < objetivo:
                await asyncio.sleep(0.005)
    finally:
        await vigilante.detener()


@pytest.mark.parametrize(
    "fallo",
    [
        ConnectionRefusedError(61, "Connection refused"),  # PostgreSQL detenido (lo visto en el banco)
        TimeoutDelPool("QueuePool limit of size 5 overflow 10 reached"),  # PostgreSQL colgado
    ],
    ids=["bd_detenida", "bd_colgada"],
)
async def test_con_la_bd_inaccesible_un_solo_warning_sin_traceback_por_episodio(vigilante, registros, fallo):
    vigilante.pasadas_falsas.fallo = fallo

    await _correr_pasadas(vigilante, 4)

    assert [r for r in registros() if r.levelno >= logging.ERROR] == [], "una BD caída no es un ERROR"
    avisos = [r for r in registros() if r.levelno == logging.WARNING]
    assert len(avisos) == 1, [r.getMessage() for r in avisos]
    assert avisos[0].exc_info is None, "sin traceback"
    assert "base de datos" in avisos[0].getMessage().lower()
    assert type(fallo).__name__ in avisos[0].getMessage()


async def test_al_volver_la_bd_se_dice_y_una_nueva_caida_vuelve_a_avisar(vigilante, registros):
    vigilante.pasadas_falsas.fallo = ConnectionRefusedError(61, "Connection refused")
    await _correr_pasadas(vigilante, 3)

    vigilante.pasadas_falsas.fallo = None
    await _correr_pasadas(vigilante, 2)
    reanudada = [r for r in registros() if r.levelno == logging.INFO and "base de datos" in r.getMessage().lower()]
    assert len(reanudada) == 1, "la vuelta de la BD se registra una vez"

    vigilante.pasadas_falsas.fallo = ConnectionRefusedError(61, "Connection refused")
    await _correr_pasadas(vigilante, 3)

    avisos = [r for r in registros() if r.levelno == logging.WARNING]
    assert len(avisos) == 2, "un aviso por cada episodio de caída"
    assert [r for r in registros() if r.levelno >= logging.ERROR] == []


async def test_un_error_de_programacion_sigue_siendo_error_con_traceback_en_cada_pasada(vigilante, registros):
    vigilante.pasadas_falsas.fallo = TypeError("unsupported operand type(s) for -: 'datetime' and 'NoneType'")

    await _correr_pasadas(vigilante, 3)

    errores = [r for r in registros() if r.levelno == logging.ERROR]
    assert len(errores) >= 3
    assert all(r.exc_info is not None and r.exc_info[0] is TypeError for r in errores)
    assert [r for r in registros() if r.levelno == logging.WARNING] == []
