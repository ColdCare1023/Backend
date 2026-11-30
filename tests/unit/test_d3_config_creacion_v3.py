"""D3 (BE-007): corte TRAZABILIDAD_V3_DESDE y creación de eslabones.

En producción (o con el corte configurado) nunca se escribe un eslabón sin
HMAC (v1/v2): sería indistinguible de una degradación hecha por quien escribe
en la base sin la clave. El corte vive fuera de la base, en el entorno."""

from datetime import datetime, timezone

import pytest

from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.infrastructure.config import Settings, get_settings
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository

CLAVE = "clave-hmac-d3-degradacion-para-pruebas-000"
DEVICE = "D-D3-CREACION"
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _clave(monkeypatch, valor: str | None) -> None:
    monkeypatch.setattr(get_settings(), "trazabilidad_hmac_key", valor)


def _corte(monkeypatch, valor: datetime | None) -> None:
    monkeypatch.setattr(get_settings(), "trazabilidad_v3_desde", valor)


async def _registrar(session, desde_minuto: int, n: int) -> None:
    repo = SQLAlchemyTrazabilidadRepository(session)
    for i in range(desde_minuto, desde_minuto + n):
        await RegistrarHashEncadenadoUseCase(repo).execute(
            "EVENTO", {"i": i}, device_id=DEVICE, timestamp=T0.replace(minute=i)
        )
    await session.commit()


# ── Creación de eslabones ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_en_produccion_nunca_se_escribe_un_eslabon_sin_hmac(db_session, monkeypatch):
    """config.py ya impide arrancar en producción sin clave; si aun así
    faltara (configuración alterada en caliente), no se escribe un v2."""
    monkeypatch.setattr(get_settings(), "environment", "production")
    _clave(monkeypatch, "")
    _corte(monkeypatch, None)

    with pytest.raises(RuntimeError, match="TRAZABILIDAD_HMAC_KEY"):
        await _registrar(db_session, 0, 1)
    assert await SQLAlchemyTrazabilidadRepository(db_session).listar_todos_ordenados(DEVICE) == []

    _clave(monkeypatch, CLAVE)
    await _registrar(db_session, 0, 1)
    registros = await SQLAlchemyTrazabilidadRepository(db_session).listar_todos_ordenados(DEVICE)
    assert [r.hash_version for r in registros] == [3]


@pytest.mark.asyncio
async def test_con_corte_configurado_no_se_escribe_un_eslabon_sin_hmac(db_session, monkeypatch):
    _clave(monkeypatch, "")
    _corte(monkeypatch, T0)

    with pytest.raises(RuntimeError, match="TRAZABILIDAD_HMAC_KEY"):
        await _registrar(db_session, 0, 1)


# ── Configuración ─────────────────────────────────────────────────────────


def test_corte_v3_desde_se_lee_con_zona_horaria():
    ajustes = Settings(trazabilidad_hmac_key=CLAVE, trazabilidad_v3_desde="2026-12-01T00:00:00-05:00")
    assert ajustes.trazabilidad_v3_desde == datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)
    assert Settings(trazabilidad_hmac_key=CLAVE, trazabilidad_v3_desde="").trazabilidad_v3_desde is None
    assert Settings().trazabilidad_v3_desde is None


def test_corte_v3_desde_sin_zona_horaria_se_rechaza():
    """Sin offset, la hora sería ambigua (UTC o Lima, 5 h de diferencia)."""
    with pytest.raises(ValueError, match="TRAZABILIDAD_V3_DESDE"):
        Settings(trazabilidad_hmac_key=CLAVE, trazabilidad_v3_desde="2026-12-01T00:00:00")


def test_corte_v3_desde_exige_la_clave_hmac():
    with pytest.raises(ValueError, match="TRAZABILIDAD_HMAC_KEY"):
        Settings(trazabilidad_hmac_key="", trazabilidad_v3_desde="2026-12-01T00:00:00Z")
