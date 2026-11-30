"""HU-51 esc. 4: el reporte JSON /api/reportes/bpa incluye, por dispositivo,
la ubicación vigente DURANTE el periodo y la referencia a su historial, con
las mismas claves que ya usa el PDF. El campo es aditivo: un cliente que no lo
conoce sigue funcionando y un equipo sin ficha no lo trae."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from src.infrastructure.database.models import DeviceModel
from tests.conftest import auth_header

DEVICE = "FARM-HU51-JSON-01"
AHORA = datetime.now(tz=timezone.utc).replace(microsecond=0)
CLAVES_PDF = {
    "ubicacion_periodo",
    "ubicacion_inicio_periodo",
    "fecha_instalacion_periodo",
    "observaciones_instalacion_periodo",
    "instalado_por_periodo",
    "instalado_por_nombre",
    "cambios_ubicacion",
    "cambios_historial_total",
    "cambios_posteriores_al_periodo",
    "sin_registro_hasta",
    "sin_registro_desde",
}


def _alta_y_traslado(client, token_admin) -> None:
    alta = client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE, "ubicacion": "Estante 1", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    assert alta.status_code == 201, alta.text
    cambio = client.patch(
        f"/api/dispositivos/{DEVICE}/instalacion",
        json={"ubicacion": "Estante 2", "fecha_instalacion": "2026-11-01", "observaciones": "Sonda al centro"},
        headers=auth_header(token_admin),
    )
    assert cambio.status_code == 200, cambio.text


async def _fechar_alta(fabrica, alta: datetime) -> None:
    """El alta del equipo se fecha antes del periodo consultado (la API la
    sella con la hora actual)."""
    async with fabrica() as session:
        await session.execute(update(DeviceModel).where(DeviceModel.id == DEVICE).values(created_at=alta))
        await session.commit()


def _reporte(client, token, desde: datetime, hasta: datetime, device_id: str | None = DEVICE) -> dict:
    params = {"fecha_desde": desde.isoformat(), "fecha_hasta": hasta.isoformat()}
    if device_id:
        params["device_id"] = device_id
    respuesta = client.get("/api/reportes/bpa", params=params, headers=auth_header(token))
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()


def test_el_reporte_json_trae_la_ubicacion_vigente_en_el_periodo(client, token_admin, token_farmaceutico):
    _alta_y_traslado(client, token_admin)

    body = _reporte(client, token_farmaceutico, AHORA - timedelta(days=1), AHORA + timedelta(hours=1))

    [equipo] = body["dispositivos"]
    assert equipo["device_id"] == DEVICE
    ubicacion = equipo["ubicacion"]
    assert set(ubicacion) == CLAVES_PDF
    assert ubicacion["ubicacion_inicio_periodo"] == "Estante 1"
    assert ubicacion["ubicacion_periodo"] == "Estante 2"
    assert ubicacion["fecha_instalacion_periodo"] == "2026-11-01"
    assert ubicacion["observaciones_instalacion_periodo"] == "Sonda al centro"
    assert ubicacion["instalado_por_nombre"] == "Admin Test"
    assert ubicacion["instalado_por_periodo"]
    assert ubicacion["cambios_historial_total"] >= 2
    assert ubicacion["cambios_posteriores_al_periodo"] == 0
    [traslado] = ubicacion["cambios_ubicacion"]
    assert (traslado["valor_anterior"], traslado["valor_nuevo"]) == ("Estante 1", "Estante 2")
    assert traslado["created_at"]


async def test_un_cambio_posterior_no_altera_la_ubicacion_del_reporte_json(
    client, token_admin, token_auditor, db_session_factory
):
    _alta_y_traslado(client, token_admin)
    await _fechar_alta(db_session_factory, AHORA - timedelta(days=10))

    body = _reporte(client, token_auditor, AHORA - timedelta(days=3), AHORA - timedelta(days=1))

    ubicacion = body["dispositivos"][0]["ubicacion"]
    assert ubicacion["ubicacion_periodo"] == "Estante 1"  # regía la anterior
    assert ubicacion["fecha_instalacion_periodo"] is None
    assert ubicacion["cambios_ubicacion"] == []
    assert ubicacion["cambios_posteriores_al_periodo"] >= 1
    assert ubicacion["sin_registro_hasta"] is None  # el equipo ya existía en todo el periodo


async def test_un_periodo_anterior_al_alta_no_recibe_ubicacion(client, token_admin, token_auditor):
    """El equipo no existía: no se le atribuye ubicación ni instalación, y se
    declara el periodo sin registro hasta su alta."""
    _alta_y_traslado(client, token_admin)

    body = _reporte(client, token_auditor, AHORA - timedelta(days=3), AHORA - timedelta(days=1))

    ubicacion = body["dispositivos"][0]["ubicacion"]
    assert ubicacion["ubicacion_periodo"] is None
    assert ubicacion["ubicacion_inicio_periodo"] is None
    assert ubicacion["fecha_instalacion_periodo"] is None
    assert ubicacion["observaciones_instalacion_periodo"] is None
    assert ubicacion["instalado_por_periodo"] is None and ubicacion["instalado_por_nombre"] is None
    assert ubicacion["cambios_ubicacion"] == []
    assert datetime.fromisoformat(ubicacion["sin_registro_hasta"]) > AHORA - timedelta(days=1)


async def test_un_periodo_que_empieza_antes_del_alta_declara_sin_registro_hasta_el_alta(
    client, token_admin, token_auditor, db_session_factory
):
    """Lo observable es `sin_registro_hasta`: antes del alta no hay historial,
    así que la ubicación inicial es la misma leída en `desde` o en el alta."""
    _alta_y_traslado(client, token_admin)
    alta = AHORA - timedelta(days=2)
    await _fechar_alta(db_session_factory, alta)

    body = _reporte(client, token_auditor, AHORA - timedelta(days=3), AHORA + timedelta(hours=1))

    ubicacion = body["dispositivos"][0]["ubicacion"]
    assert ubicacion["ubicacion_inicio_periodo"] == "Estante 1"
    assert ubicacion["ubicacion_periodo"] == "Estante 2"
    assert datetime.fromisoformat(ubicacion["sin_registro_hasta"]).replace(tzinfo=timezone.utc) == alta


async def _fechar_baja(fabrica, baja: datetime) -> None:
    async with fabrica() as session:
        await session.execute(
            update(DeviceModel).where(DeviceModel.id == DEVICE).values(activo=False, dado_de_baja_en=baja)
        )
        await session.commit()


async def test_un_periodo_posterior_a_la_baja_no_recibe_ubicacion(
    client, token_admin, token_auditor, db_session_factory
):
    """HU-51 esc. 4 + HU-43: tras la baja el equipo ya no está en servicio;
    no se le atribuye la ubicación de su ficha y se declara sin registro
    desde la baja."""
    _alta_y_traslado(client, token_admin)
    await _fechar_alta(db_session_factory, AHORA - timedelta(days=10))
    baja = AHORA - timedelta(days=5)
    await _fechar_baja(db_session_factory, baja)

    body = _reporte(client, token_auditor, AHORA - timedelta(days=3), AHORA - timedelta(days=1))

    ubicacion = body["dispositivos"][0]["ubicacion"]
    assert ubicacion["ubicacion_periodo"] is None
    assert ubicacion["ubicacion_inicio_periodo"] is None
    assert ubicacion["fecha_instalacion_periodo"] is None
    assert ubicacion["observaciones_instalacion_periodo"] is None
    assert ubicacion["instalado_por_periodo"] is None and ubicacion["instalado_por_nombre"] is None
    assert ubicacion["sin_registro_hasta"] is None
    assert datetime.fromisoformat(ubicacion["sin_registro_desde"]).replace(tzinfo=timezone.utc) == baja


async def test_una_baja_dentro_del_periodo_se_declara_sin_registro_desde_la_baja(
    client, token_admin, token_auditor, db_session_factory
):
    _alta_y_traslado(client, token_admin)
    await _fechar_alta(db_session_factory, AHORA - timedelta(days=10))
    baja = AHORA - timedelta(hours=1)
    await _fechar_baja(db_session_factory, baja)

    body = _reporte(client, token_auditor, AHORA - timedelta(days=1), AHORA + timedelta(hours=1))

    ubicacion = body["dispositivos"][0]["ubicacion"]
    # El traslado a "Estante 2" quedó registrado después de la baja: no se
    # atribuye; vale la vigente en la baja, no la del fin del periodo.
    assert ubicacion["ubicacion_periodo"] == "Estante 1"
    assert datetime.fromisoformat(ubicacion["sin_registro_desde"]).replace(tzinfo=timezone.utc) == baja


def test_sin_device_id_el_reporte_json_lista_cada_equipo(client, token_admin, token_farmaceutico):
    _alta_y_traslado(client, token_admin)

    body = _reporte(client, token_farmaceutico, AHORA - timedelta(days=1), AHORA + timedelta(hours=1), device_id=None)

    por_equipo = {d["device_id"]: d["ubicacion"] for d in body["dispositivos"]}
    assert por_equipo[DEVICE]["ubicacion_periodo"] == "Estante 2"


def test_un_equipo_sin_ficha_no_trae_ubicacion(client, token_farmaceutico):
    body = _reporte(client, token_farmaceutico, AHORA - timedelta(days=1), AHORA, device_id="FARM-SIN-FICHA-01")

    assert body["dispositivos"] == []
    assert body["lecturas"] == [] and body["alertas"] == []  # el resto del contrato intacto
