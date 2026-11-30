"""HU-20/HU-53: ALERTA_PROXIMIDAD_MARGEN_C, margen (°C) del aviso temprano
determinista cerca de los límites del rango 2-8 °C."""

import pytest
from pydantic import ValidationError

from src.infrastructure.config import Settings


def test_por_defecto_el_margen_es_medio_grado():
    assert Settings(environment="test").alerta_proximidad_margen_c == 0.5


def test_cero_desactiva_el_aviso():
    assert Settings(environment="test", alerta_proximidad_margen_c=0).alerta_proximidad_margen_c == 0


@pytest.mark.parametrize("valor", [-0.1, 3.0, 4.5])
def test_un_margen_negativo_o_que_cubre_todo_el_rango_se_rechaza(valor):
    """Con 3 °C o más, todo el rango 2-8 °C quedaría «cerca del límite»."""
    with pytest.raises(ValidationError):
        Settings(environment="test", alerta_proximidad_margen_c=valor)


def test_se_lee_del_entorno(monkeypatch):
    monkeypatch.setenv("ALERTA_PROXIMIDAD_MARGEN_C", "0.3")
    assert Settings().alerta_proximidad_margen_c == 0.3
