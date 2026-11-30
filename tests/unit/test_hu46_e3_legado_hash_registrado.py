"""HU-46 esc. 3: antes de deserializar, el SHA-256 del artefacto se compara con
el hash REGISTRADO para el artefacto que se carga.

Hasta ahora, sin versión activa (o con el preventivo gobernando el registro)
el Random Forest legado se verificaba solo con su metadata externa
(model_metadata.json), que viaja junto al propio archivo: nada del registro de
gobierno (`ai_model_versions`) lo respaldaba. Decisión provisional (README,
«Gobierno del modelo legado»), con IA_LEGADO_EXIGIR_VERSION_REGISTRADA=true:

- el legado solo se deserializa si su versión declarada está registrada y
  su SHA-256 coincide con el `model_hash` de esa fila (o con el de la versión
  activa, cuando es el modelo que gobierna);
- sin versión registrada no se deserializa: no es una alteración (aviso, no
  error crítico, y /health/detalle no se degrada), es un registro pendiente;
- con un hash registrado distinto, no se carga y es un rechazo crítico.

La regla 2-8 °C y la ingesta no dependen de nada de esto (HU-16 esc. 3)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.domain.entities.version_modelo_ia import VersionModeloIA
from src.infrastructure.ai import gobierno
from src.infrastructure.ai import random_forest_service as rf
from src.infrastructure.ai.features import FeaturesRiesgoTermico
from src.infrastructure.ai.random_forest_service import (
    CODIGO_HASH_REGISTRADO,
    CODIGO_SIN_VERSION_REGISTRADA,
    CODIGOS_RECHAZO,
    ESTADO_MODELO_NO_DISPONIBLE,
    RandomForestRiesgoService,
)

HASH_REAL = RandomForestRiesgoService().hash_artefacto()
VERSION_DECLARADA = "4.0.0-binario"


@pytest.fixture
def cargas(monkeypatch):
    llamadas = []
    original = rf.joblib.load

    def _load(ruta, *args, **kwargs):
        llamadas.append(ruta)
        return original(ruta, *args, **kwargs)

    monkeypatch.setattr(rf.joblib, "load", _load)
    return llamadas


@pytest.fixture
def legado(monkeypatch):
    servicio = RandomForestRiesgoService()
    monkeypatch.setattr(rf, "_instancia", servicio)
    return servicio


def _settings(**cambios):
    base = {
        "ia_preventivo_modo": "desactivado", "ia_preventivo_version": "", "ia_preventivo_sha256": "",
        "ia_legado_modo": "experimental", "ia_legado_exigir_version_registrada": True,
    }
    base.update(cambios)
    return SimpleNamespace(**base)


def _version(version: str, model_hash: str) -> VersionModeloIA:
    return VersionModeloIA(
        version=version, model_hash=model_hash, feature_schema_version="1", dataset_version="d",
        scikit_learn_version="1.9.0", python_version="3.12", trained_at=datetime(2026, 9, 19, tzinfo=timezone.utc),
        aprobado_por=uuid4(),
    )


def _features() -> FeaturesRiesgoTermico:
    return FeaturesRiesgoTermico(
        temperatura_ambiental=21.0, humedad_ambiental=50.0, temperatura_interna=5.0, diferencia_sensores=16.0,
        duracion_fuera_rango=0.0, frecuencia_desviaciones=0.0, tendencia_termica=0.0,
        apertura_refrigerador=False, hora_evento=12, estado_conectividad_online=True,
    )


def test_la_version_declarada_se_lee_sin_deserializar(legado, cargas):
    assert legado.version_declarada() == VERSION_DECLARADA
    assert cargas == []


def test_sin_version_registrada_no_se_deserializa_y_no_es_un_rechazo(legado, cargas):
    legado.exigir_version_registrada(None)

    assert legado.modelo_disponible is False
    assert cargas == [], "sin hash registrado el artefacto no llega a joblib.load"
    assert legado.motivo_codigo() == CODIGO_SIN_VERSION_REGISTRADA
    assert CODIGO_SIN_VERSION_REGISTRADA not in CODIGOS_RECHAZO
    assert legado.motivo_rechazo() is None
    estado = legado.estado()
    assert estado["version_registrada_exigida"] is True and estado["hash_registrado_fijado"] is False
    resultado = legado.inferir(_features())
    assert resultado.estado_inferencia == ESTADO_MODELO_NO_DISPONIBLE
    assert resultado.motivo_no_inferencia == "modelo_sin_version_registrada"
    assert resultado.nivel is not None, "la regla determinista sigue clasificando"


def test_con_el_hash_registrado_correcto_se_carga_una_vez(legado, cargas):
    legado.exigir_version_registrada(HASH_REAL)

    assert legado.modelo_disponible is True
    legado.inferir(_features())
    legado.inferir(_features())
    assert len(cargas) == 1
    assert legado.motivo_codigo() is None
    assert legado.estado()["hash_registrado_fijado"] is True


def test_con_otro_hash_registrado_no_se_carga_y_es_rechazo(legado, cargas):
    legado.exigir_version_registrada("e" * 64)

    assert legado.modelo_disponible is False
    assert cargas == []
    assert legado.motivo_codigo() == CODIGO_HASH_REGISTRADO
    assert CODIGO_HASH_REGISTRADO in CODIGOS_RECHAZO
    assert "registrado" in legado.motivo_rechazo()
    assert gobierno.rechazo_es_critico(_settings(), "legado", CODIGO_HASH_REGISTRADO) is True


def test_gobierno_sin_version_activa_exige_la_registrada_del_legado(legado, cargas):
    gobierno.aplicar_version_activa(_settings(), None, registrada_legado=None)
    assert legado.modelo_disponible is False and cargas == []

    gobierno.aplicar_version_activa(_settings(), None, registrada_legado=_version(VERSION_DECLARADA, HASH_REAL))
    assert legado.modelo_disponible is True
    assert legado.hash_aprobado is None, "registrada no es activa: el legado no pasa a decidir"
    assert gobierno.modo_legado_efectivo(_settings(ia_legado_modo="activo")) == "experimental"


def test_con_el_preventivo_gobernando_el_legado_usa_su_propio_hash_registrado(legado, cargas, monkeypatch):
    monkeypatch.setattr(gobierno, "servicio_preventivo", lambda _s: SimpleNamespace(fijar_version_activa=lambda _v: None))
    ajustes = _settings(ia_preventivo_modo="activo")
    activa_preventivo = _version("rf-preventivo-1", "a" * 64)

    gobierno.aplicar_version_activa(ajustes, activa_preventivo, registrada_legado=None)
    assert legado.modelo_disponible is False
    assert legado.motivo_codigo() == CODIGO_SIN_VERSION_REGISTRADA

    gobierno.aplicar_version_activa(ajustes, activa_preventivo, registrada_legado=_version(VERSION_DECLARADA, "b" * 64))
    assert legado.motivo_codigo() == CODIGO_HASH_REGISTRADO

    gobierno.aplicar_version_activa(ajustes, activa_preventivo, registrada_legado=_version(VERSION_DECLARADA, HASH_REAL))
    assert legado.modelo_disponible is True


def test_con_el_legado_gobernando_manda_el_hash_de_la_version_activa(legado, cargas):
    gobierno.aplicar_version_activa(_settings(), _version("4.0.0-binario", HASH_REAL), registrada_legado=None)

    assert legado.hash_aprobado == HASH_REAL
    assert legado.modelo_disponible is True and len(cargas) == 1


def test_la_exigencia_es_reversible_por_configuracion(legado, cargas):
    """IA_LEGADO_EXIGIR_VERSION_REGISTRADA=false: vuelve a la verificación con
    la metadata externa de antes (decisión provisional reversible)."""
    gobierno.aplicar_version_activa(_settings(), None, registrada_legado=None)
    assert legado.modelo_disponible is False

    gobierno.aplicar_version_activa(_settings(ia_legado_exigir_version_registrada=False), None, registrada_legado=None)
    assert legado.estado()["version_registrada_exigida"] is False
    assert legado.modelo_disponible is True


async def test_la_busqueda_en_el_registro_usa_la_version_declarada(legado):
    consultadas = []

    class _Repo:
        async def obtener_activa(self):
            return None

        async def obtener_por_version(self, version):
            consultadas.append(version)
            return _version(version, HASH_REAL)

    await gobierno.aplicar_desde_registro(_settings(), _Repo())

    assert consultadas == [VERSION_DECLARADA]
    assert legado.modelo_disponible is True
