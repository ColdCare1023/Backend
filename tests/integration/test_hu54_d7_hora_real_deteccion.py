"""HU-54 (D7 del banco de integración local, 29-nov-2026): la hora de
detección del SIN_DATOS.

`abierto_en` (expuesto como `detectado_en`) es por diseño «último reporte +
umbral», así que siempre marcaba 30 s y ocultaba el retardo real de detección
(+9 a +19 s en `f_sin_datos_resumen.json`). Medir el MTTD con ese campo lo
sesgaba. Se conserva (contrato de la API, del tablero y del reporte HU-38) y
se añaden dos campos: la hora real en que el backend lo detectó y el inicio
estimado de la ausencia (última lectura + intervalo)."""

from datetime import datetime, timedelta, timezone

import pytest_asyncio
from sqlalchemy import select

from src.infrastructure.database.models import (
    AuditLogModel,
    DeviceModel,
    IncidenteOperativoModel,
    ThermalReadingModel,
)
from src.interface.tareas import VigilanteSinDatos
from tests.conftest import auth_header

DEVICE_ID = "FARM-HU54-D7"
T0 = datetime(2026, 11, 30, 3, 0, 0, tzinfo=timezone.utc)


class _Broadcaster:
    def __init__(self) -> None:
        self.eventos: list[tuple[str, dict]] = []

    async def publicar(self, evento, tipo="lectura"):
        self.eventos.append((tipo, evento))


class _Despachador:
    def __init__(self) -> None:
        self.avisos = []

    def encolar_todos(self, avisos) -> None:
        self.avisos.extend(avisos)


@pytest_asyncio.fixture
async def nodo(db_session_factory):
    async with db_session_factory() as session:
        session.add(DeviceModel(id=DEVICE_ID, activo=True, intervalo_reporte_segundos=10))
        await session.flush()
        session.add(ThermalReadingModel(
            device_id=DEVICE_ID, timestamp=T0, received_at=T0,
            temperatura_interna=5.0, temperatura_ambiental=21.0, humedad_ambiental=50.0, origen="dispositivo",
        ))
        await session.commit()


def _utc(instante: datetime) -> datetime:
    return instante if instante.tzinfo else instante.replace(tzinfo=timezone.utc)


async def _detectar(db_session_factory, broadcaster=None, despachador=None, segundos: int = 41):
    vigilante = VigilanteSinDatos(
        db_session_factory, broadcaster or _Broadcaster(), despachador or _Despachador(),
        periodo_segundos=30, n_intervalos=3,
    )
    return await vigilante.ejecutar_una_vez(T0 + timedelta(seconds=segundos))


async def test_registra_la_hora_real_de_deteccion_y_el_inicio_estimado_de_la_ausencia(db_session_factory, nodo):
    await _detectar(db_session_factory)

    async with db_session_factory() as session:
        incidente = (await session.execute(select(IncidenteOperativoModel))).scalar_one()
    # Contrato previo intacto: último reporte + umbral.
    assert _utc(incidente.abierto_en) == T0 + timedelta(seconds=30)
    # La hora real es la del registro (`created_at`): no se duplica en otra columna.
    assert _utc(incidente.created_at) == T0 + timedelta(seconds=41)
    assert "detectado_real_en" not in IncidenteOperativoModel.__table__.columns
    assert _utc(incidente.ausencia_estimada_desde) == T0 + timedelta(seconds=10)


async def test_la_auditoria_deja_la_latencia_real(db_session_factory, nodo):
    await _detectar(db_session_factory)

    async with db_session_factory() as session:
        detalle = (await session.execute(
            select(AuditLogModel.detalle).where(AuditLogModel.accion == "SIN_DATOS_DETECTADO")
        )).scalar_one()
    assert detalle["detectado_real_en"] == (T0 + timedelta(seconds=41)).isoformat()
    assert detalle["ausencia_estimada_desde"] == (T0 + timedelta(seconds=10)).isoformat()
    assert detalle["silencio_al_detectar_s"] == 41.0
    assert detalle["umbral_s"] == 30


async def test_el_evento_sse_y_el_aviso_anaden_los_campos_sin_cambiar_detectado_en(db_session_factory, nodo):
    broadcaster, despachador = _Broadcaster(), _Despachador()
    await _detectar(db_session_factory, broadcaster, despachador)

    tipo, evento = broadcaster.eventos[0]
    assert tipo == "sin_datos"
    assert evento["detectado_en"] == (T0 + timedelta(seconds=30)).isoformat()
    assert evento["detectado_real_en"] == (T0 + timedelta(seconds=41)).isoformat()
    assert evento["ausencia_estimada_desde"] == (T0 + timedelta(seconds=10)).isoformat()
    [aviso] = despachador.avisos
    assert aviso.abierto_en == T0 + timedelta(seconds=30)
    assert aviso.detectado_real_en == T0 + timedelta(seconds=41)


async def test_la_api_de_incidentes_expone_los_campos_aditivos(client, token_tecnico, db_session_factory, nodo):
    await _detectar(db_session_factory)

    [incidente] = client.get(
        f"/api/dispositivos/incidentes?device_id={DEVICE_ID}", headers=auth_header(token_tecnico)
    ).json()

    assert datetime.fromisoformat(incidente["detectado_en"]) == T0 + timedelta(seconds=30)
    assert datetime.fromisoformat(incidente["detectado_real_en"]) == T0 + timedelta(seconds=41)
    assert datetime.fromisoformat(incidente["ausencia_estimada_desde"]) == T0 + timedelta(seconds=10)


async def test_los_incidentes_previos_exponen_su_registro_como_hora_real(client, token_tecnico, db_session_factory, nodo):
    """Revisión de D7: `created_at` ya era la hora real del registro (la usa la
    recuperación de avisos). Un incidente anterior a la migración 0045, o de
    HU-44, la expone igual; solo `ausencia_estimada_desde` queda en null."""
    registrado = T0 + timedelta(minutes=3)
    async with db_session_factory() as session:
        session.add(IncidenteOperativoModel(
            device_id=DEVICE_ID, tipo="sin_datos", abierto_en=T0 + timedelta(seconds=30),
            ultimo_reporte_en=T0, umbral_segundos=30, created_at=registrado,
        ))
        await session.commit()

    [incidente] = client.get(
        f"/api/dispositivos/incidentes?device_id={DEVICE_ID}", headers=auth_header(token_tecnico)
    ).json()

    assert datetime.fromisoformat(incidente["detectado_real_en"]) == registrado
    assert incidente["ausencia_estimada_desde"] is None
