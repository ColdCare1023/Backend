"""D6 (HU-23 esc. 3 / HU-32): el reconocimiento, la atención y la
rectificación de una alerta se anuncian por SSE como `alerta_actualizada`.

Antes, PATCH /revisar y POST /acciones-correctivas solo hacían COMMIT: otro
tablero abierto seguía mostrando «Alertas pendientes (N)» hasta recargar o
hasta el siguiente sondeo. El evento se publica DESPUÉS del COMMIT (un cliente
que reacciona releyendo /api/alertas debe ver ya el estado nuevo) y nunca si
la transición falla o el COMMIT no llega a hacerse.

El evento solo lleva identificadores y el estado (id, device_id, estado,
cambio, actor_id, timestamp): ni la decisión, ni la descripción, ni la
justificación, ni el nombre o el correo del actor."""

from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import auth_header
from tests.integration.test_hu23_hu27_hu28_alertas import (
    _ACCION,
    DEVICE_ID,
    _accion,
    _alerta,
    _crear_alerta_critica,
)

# Contrato con el frontend (sseClient.ts): el nombre del evento es literal.
TIPO_SSE_ALERTA_ACTUALIZADA = "alerta_actualizada"
CAMPOS_EVENTO = {"id", "device_id", "estado", "cambio", "actor_id", "timestamp"}


@pytest.fixture
def registro(app, monkeypatch):
    """Orden de COMMIT y publicaciones SSE en un mismo registro."""
    pasos: list[tuple[str, object]] = []
    commit_original = AsyncSession.commit

    async def commit(self):
        await commit_original(self)
        pasos.append(("commit", None))

    monkeypatch.setattr(AsyncSession, "commit", commit)

    broadcaster = app.state.sse_broadcaster
    publicar_original = broadcaster.publicar

    async def publicar(evento, tipo="lectura"):
        pasos.append((tipo, evento))
        return await publicar_original(evento, tipo)

    monkeypatch.setattr(broadcaster, "publicar", publicar)
    return pasos


def _actualizadas(pasos) -> list[dict]:
    return [evento for tipo, evento in pasos if tipo == TIPO_SSE_ALERTA_ACTUALIZADA]


def _commit_previo_a_la_publicacion(pasos) -> bool:
    indice = next(i for i, (tipo, _) in enumerate(pasos) if tipo == TIPO_SSE_ALERTA_ACTUALIZADA)
    return any(tipo == "commit" for tipo, _ in pasos[:indice])


def _instante(texto: str) -> datetime:
    instante = datetime.fromisoformat(texto)
    return instante if instante.tzinfo else instante.replace(tzinfo=timezone.utc)


def test_reconocer_publica_alerta_actualizada_tras_el_commit(client, token_tecnico, token_farmaceutico, registro):
    alerta_id = _crear_alerta_critica(client, token_tecnico)
    registro.clear()

    respuesta = client.patch(f"/api/alertas/{alerta_id}/revisar", headers=auth_header(token_farmaceutico))
    assert respuesta.status_code == 200

    [evento] = _actualizadas(registro)
    assert set(evento) == CAMPOS_EVENTO
    assert evento["id"] == alerta_id
    assert evento["device_id"] == DEVICE_ID
    assert evento["estado"] == "reconocida"
    assert evento["cambio"] == "reconocimiento"
    assert evento["actor_id"] == respuesta.json()["revisada_por"]
    assert _instante(evento["timestamp"]) == _instante(respuesta.json()["reconocida_en"])
    assert _commit_previo_a_la_publicacion(registro)


def test_atender_publica_alerta_actualizada_tras_el_commit(client, token_tecnico, token_farmaceutico, registro):
    alerta_id = _crear_alerta_critica(client, token_tecnico)
    client.patch(f"/api/alertas/{alerta_id}/revisar", headers=auth_header(token_farmaceutico))
    registro.clear()

    respuesta = _accion(client, token_farmaceutico, alerta_id)
    assert respuesta.status_code == 201

    [evento] = _actualizadas(registro)
    assert set(evento) == CAMPOS_EVENTO
    assert (evento["id"], evento["device_id"], evento["estado"], evento["cambio"]) == (
        alerta_id, DEVICE_ID, "atendida", "atencion"
    )
    assert evento["actor_id"] == respuesta.json()["usuario_id"]
    assert _instante(evento["timestamp"]) == _instante(_alerta(client, token_farmaceutico)["atendida_en"])
    assert _commit_previo_a_la_publicacion(registro)
    # Sin datos de la acción: el texto libre solo se lee por la API con su RBAC.
    assert not set(_ACCION.values()) & {str(v) for v in evento.values()}


def test_accion_sobre_pendiente_publica_un_solo_evento_ya_atendida(
    client, token_tecnico, token_farmaceutico, registro
):
    """Reconocer y atender en la misma transacción: el tablero solo necesita
    el estado final, que es el único que llega a confirmarse."""
    alerta_id = _crear_alerta_critica(client, token_tecnico)
    registro.clear()

    assert _accion(client, token_farmaceutico, alerta_id).status_code == 201

    assert [(e["id"], e["estado"]) for e in _actualizadas(registro)] == [(alerta_id, "atendida")]


def test_rectificar_publica_alerta_actualizada(client, token_tecnico, token_farmaceutico, registro):
    alerta_id = _crear_alerta_critica(client, token_tecnico)
    original = _accion(client, token_farmaceutico, alerta_id).json()
    registro.clear()

    respuesta = client.post(
        f"/api/alertas/acciones-correctivas/{original['id']}/rectificar",
        json={"descripcion": "Traslado al refrigerador B.", "motivo_rectificacion": "Error de digitación"},
        headers=auth_header(token_farmaceutico),
    )
    assert respuesta.status_code == 201, respuesta.text

    [evento] = _actualizadas(registro)
    assert (evento["id"], evento["estado"], evento["cambio"]) == (alerta_id, "atendida", "rectificacion")
    assert _commit_previo_a_la_publicacion(registro)


def test_transicion_rechazada_no_publica(client, token_tecnico, token_farmaceutico, registro):
    alerta_id = _crear_alerta_critica(client, token_tecnico)
    client.patch(f"/api/alertas/{alerta_id}/revisar", headers=auth_header(token_farmaceutico))
    _accion(client, token_farmaceutico, alerta_id)
    registro.clear()

    assert client.patch(f"/api/alertas/{alerta_id}/revisar", headers=auth_header(token_farmaceutico)).status_code == 409
    assert _accion(client, token_farmaceutico, alerta_id).status_code == 409
    assert _actualizadas(registro) == []


def test_sin_commit_no_se_publica(client, token_tecnico, token_farmaceutico, registro, monkeypatch):
    """Si el COMMIT falla, el cambio no existe: anunciarlo haría que otro
    tablero quitara de «pendientes» una alerta que sigue PENDIENTE."""
    alerta_id = _crear_alerta_critica(client, token_tecnico)
    registro.clear()

    async def commit_fallido(self):
        raise RuntimeError("COMMIT abortado")

    monkeypatch.setattr(AsyncSession, "commit", commit_fallido)
    with pytest.raises(RuntimeError, match="COMMIT abortado"):
        client.patch(f"/api/alertas/{alerta_id}/revisar", headers=auth_header(token_farmaceutico))
    with pytest.raises(RuntimeError, match="COMMIT abortado"):
        _accion(client, token_farmaceutico, alerta_id)

    assert _actualizadas(registro) == []
