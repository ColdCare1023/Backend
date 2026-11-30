"""HU-51 esc. 2: el responsable de la instalación se registra como dato.

Antes `instalado_por` era siempre el usuario autenticado que hacía el PATCH:
no había forma de consignar al técnico que instaló físicamente el sensor (una
persona distinta, quizá sin cuenta). `responsable_instalacion` es texto libre
y opcional; `instalado_por` sigue siendo el actor que registra. Si se omite,
el comportamiento es el de antes (y, por ser PATCH, se conserva el valor
previo). Se persiste, queda en el historial de configuración, en la bitácora
y en el eslabón INSTALACION_DISPOSITIVO_ACTUALIZADA de la cadena del equipo."""

from sqlalchemy import select

from src.infrastructure.database.models import AuditLogModel, TraceabilityRecordModel
from tests.conftest import auth_header

DEVICE = "FARM-HU51-RESP"


def _alta(client, token_admin) -> None:
    respuesta = client.post(
        "/api/dispositivos",
        json={"device_id": DEVICE, "ubicacion": "Estante 1", "sensores_habilitados": ["ds18b20"]},
        headers=auth_header(token_admin),
    )
    assert respuesta.status_code == 201, respuesta.text


def _instalacion(client, token_admin, cuerpo: dict):
    return client.patch(f"/api/dispositivos/{DEVICE}/instalacion", json=cuerpo, headers=auth_header(token_admin))


def _ficha(client, token) -> dict:
    respuesta = client.get("/api/dispositivos", headers=auth_header(token))
    assert respuesta.status_code == 200, respuesta.text
    return next(d for d in respuesta.json() if d["id"] == DEVICE)


def test_el_responsable_se_persiste_y_el_actor_sigue_siendo_instalado_por(client, token_admin):
    _alta(client, token_admin)

    respuesta = _instalacion(
        client, token_admin, {"fecha_instalacion": "2026-08-01", "responsable_instalacion": "Téc. Luis Rojas"}
    )

    assert respuesta.status_code == 200, respuesta.text
    cuerpo = respuesta.json()
    assert cuerpo["responsable_instalacion"] == "Téc. Luis Rojas"
    assert cuerpo["instalado_por"] is not None
    assert _ficha(client, token_admin)["responsable_instalacion"] == "Téc. Luis Rojas"


def test_omitirlo_conserva_el_comportamiento_actual(client, token_admin):
    _alta(client, token_admin)
    sin_responsable = _instalacion(client, token_admin, {"observaciones": "Sonda en el estante medio"}).json()
    assert sin_responsable["responsable_instalacion"] is None
    assert sin_responsable["instalado_por"] is not None

    _instalacion(client, token_admin, {"responsable_instalacion": "Téc. Luis Rojas"})
    # PATCH: omitido conserva el valor; null explícito lo borra.
    assert _instalacion(client, token_admin, {"ubicacion": "Estante 2"}).json()["responsable_instalacion"] == (
        "Téc. Luis Rojas"
    )
    assert _instalacion(client, token_admin, {"responsable_instalacion": None}).json()["responsable_instalacion"] is None


def test_mas_de_120_caracteres_se_rechaza(client, token_admin):
    _alta(client, token_admin)

    assert _instalacion(client, token_admin, {"responsable_instalacion": "x" * 121}).status_code == 422
    assert _instalacion(client, token_admin, {"responsable_instalacion": "x" * 120}).status_code == 200


async def test_queda_en_historial_bitacora_y_cadena(client, token_admin, token_auditor, db_session_factory):
    _alta(client, token_admin)
    _instalacion(client, token_admin, {"responsable_instalacion": "Téc. Luis Rojas"})
    _instalacion(client, token_admin, {"responsable_instalacion": "Téc. Ana Paz"})

    historial = client.get(f"/api/dispositivos/{DEVICE}/historial-configuracion", headers=auth_header(token_auditor))
    cambios = [
        (h["valor_anterior"], h["valor_nuevo"]) for h in historial.json() if h["campo"] == "responsable_instalacion"
    ]
    assert sorted(cambios, key=str) == sorted([(None, "Téc. Luis Rojas"), ("Téc. Luis Rojas", "Téc. Ana Paz")], key=str)

    async with db_session_factory() as session:
        bitacora = (
            await session.execute(
                select(AuditLogModel.detalle).where(AuditLogModel.accion == "ACTUALIZAR_INSTALACION_DISPOSITIVO")
            )
        ).scalars().all()
        eslabones = (
            await session.execute(
                select(TraceabilityRecordModel.payload)
                .where(
                    TraceabilityRecordModel.chain_id == DEVICE,
                    TraceabilityRecordModel.tipo_evento == "INSTALACION_DISPOSITIVO_ACTUALIZADA",
                )
                .order_by(TraceabilityRecordModel.chain_seq)
            )
        ).scalars().all()
    assert sorted(d["responsable_instalacion"] for d in bitacora) == ["Téc. Ana Paz", "Téc. Luis Rojas"]
    assert [p["responsable_instalacion"] for p in eslabones] == ["Téc. Luis Rojas", "Téc. Ana Paz"]

    verificacion = client.get("/api/trazabilidad/verificar", headers=auth_header(token_auditor))
    assert verificacion.status_code == 200, verificacion.text
