"""HU-52/HU-53: EMAIL_DESTINOS_COPIA, destinatarios fijos que reciben copia de
cada correo de excursión crítica además del responsable (o el respaldo)."""

import pytest
from pydantic import ValidationError

from src.infrastructure.config import Settings


def _settings(**extra) -> Settings:
    return Settings(environment="test", **extra)


def test_por_defecto_no_hay_copias():
    assert _settings().correo_destinos_copia == ()


def test_lista_separada_por_comas_sin_espacios_ni_vacios():
    settings = _settings(email_destinos_copia=" jefa@example.com, ,calidad@example.com ,")
    assert settings.correo_destinos_copia == ("jefa@example.com", "calidad@example.com")


def test_duplicados_sin_distinguir_mayusculas_se_envian_una_vez():
    settings = _settings(email_destinos_copia="Jefa@Example.com,calidad@example.com,jefa@example.COM")
    assert settings.correo_destinos_copia == ("Jefa@Example.com", "calidad@example.com")


@pytest.mark.parametrize(
    "valor",
    [
        "jefa",
        "jefa@",
        "@example.com",
        "jefa@example",
        "jefa @example.com",
        "Jefa <jefa@example.com>",
        "jefa@example.com;calidad@example.com",
    ],
)
def test_una_direccion_invalida_impide_arrancar(valor):
    with pytest.raises(ValidationError, match="EMAIL_DESTINOS_COPIA"):
        _settings(email_destinos_copia=valor)


def test_el_error_senala_la_direccion_invalida_enmascarada():
    with pytest.raises(ValidationError, match=r"m\*\*\*@example"):
        _settings(email_destinos_copia="calidad@example.com,mal-escrita@example")


def test_se_lee_del_entorno(monkeypatch):
    monkeypatch.setenv("EMAIL_DESTINOS_COPIA", "jefa@example.com,calidad@example.com")
    assert Settings().correo_destinos_copia == ("jefa@example.com", "calidad@example.com")
