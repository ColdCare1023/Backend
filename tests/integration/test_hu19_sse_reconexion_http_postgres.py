"""HU-19 esc. 1 extremo a extremo: servidor uvicorn real, la API completa
(ticket SSE de un solo uso, GET /api/sse/lecturas) y PostgreSQL real.

Dos pestañas del tablero abiertas; la segunda pierde la conexión después de
recibir un evento. Mientras está desconectada se emiten dos eventos más. Al
reconectar (ticket nuevo, como hace el frontend) con el id del último evento
recibido, recibe primero los dos que perdió y luego lo nuevo. Con un id de
otra instancia recibe `resincronizar`. /health/detalle cuenta los reenvíos."""

import asyncio
import contextlib

import httpx
import pytest
import uvicorn

from src.domain.value_objects.rol import Rol
from src.infrastructure.database.repositories.usuario_repository import SQLAlchemyUsuarioRepository
from src.interface.api import deps
from src.interface.main import create_app
from tests.api_postgres import CLAVE
from tests.postgres import a_asyncpg, base_migrada


@pytest.fixture(scope="module")
def dsn():
    with base_migrada() as url:
        yield url


def _campos(bloque: str) -> dict:
    campos = {}
    for linea in bloque.strip("\n").split("\n"):
        clave, _, valor = linea.partition(": ")
        campos[clave] = valor
    return campos


async def _bloques(respuesta):
    """Bloques SSE completos (separados por línea en blanco)."""
    resto = ""
    async for trozo in respuesta.aiter_text():
        resto += trozo
        while "\n\n" in resto:
            bloque, resto = resto.split("\n\n", 1)
            yield bloque


async def _siguiente_evento(iterador) -> dict:
    """Siguiente bloque que no es comentario (`: connected`, keep-alive)."""
    while True:
        bloque = await asyncio.wait_for(anext(iterador), timeout=5)
        if not bloque.startswith(":"):
            return _campos(bloque)


def test_la_pestana_que_reconecta_recibe_lo_perdido_y_luego_lo_nuevo(dsn):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.domain.entities.usuario import PRIVACY_POLICY_VERSION, Usuario
    from src.infrastructure.security.password_hasher import hash_password

    async def flujo():
        motor = create_async_engine(a_asyncpg(dsn))
        fabrica = async_sessionmaker(motor, expire_on_commit=False)
        app = create_app()

        async def get_db_postgres():
            async with fabrica() as session:
                yield session

        app.dependency_overrides[deps.get_db] = get_db_postgres
        app.state.session_factory = fabrica
        for email, rol in (("qf.hu19@farmacia.example.org", Rol.FARMACEUTICO),
                           ("admin.hu19@farmacia.example.org", Rol.ADMINISTRADOR)):
            async with fabrica() as session:
                await SQLAlchemyUsuarioRepository(session).agregar(Usuario(
                    nombre=email, email=email, password_hash=hash_password(CLAVE), rol=rol,
                    privacy_accepted=True, privacy_version_accepted=PRIVACY_POLICY_VERSION,
                ))
                await session.commit()

        servidor = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        tarea = asyncio.create_task(servidor.serve())
        try:
            async with asyncio.timeout(10):
                while not servidor.started:
                    await asyncio.sleep(0.02)
            puerto = servidor.servers[0].sockets[0].getsockname()[1]
            base = f"http://127.0.0.1:{puerto}"
            async with httpx.AsyncClient(base_url=base, timeout=10) as cliente:
                async def cabecera(email):
                    r = await cliente.post("/api/auth/login", data={"username": email, "password": CLAVE})
                    assert r.status_code == 200, r.text
                    return {"Authorization": f"Bearer {r.json()['access_token']}"}

                qf = await cabecera("qf.hu19@farmacia.example.org")
                admin = await cabecera("admin.hu19@farmacia.example.org")

                async def ticket():
                    r = await cliente.post("/api/auth/sse-ticket", headers=qf)
                    assert r.status_code == 200, r.text
                    return r.json()["ticket"]

                broadcaster = app.state.sse_broadcaster
                async with cliente.stream("GET", "/api/sse/lecturas", params={"ticket": await ticket()}) as pestana_a:
                    bloques_a = _bloques(pestana_a)
                    assert await anext(bloques_a) == ": connected"
                    async with cliente.stream("GET", "/api/sse/lecturas", params={"ticket": await ticket()}) as pestana_b:
                        bloques_b = _bloques(pestana_b)
                        assert await anext(bloques_b) == ": connected"
                        await broadcaster.publicar({"device_id": "FARM-HU19", "n": 1}, "lectura")
                        recibido_b = await _siguiente_evento(bloques_b)
                        await bloques_b.aclose()
                    # La pestaña B perdió la conexión; la A sigue abierta.
                    for n in (2, 3):
                        await broadcaster.publicar({"device_id": "FARM-HU19", "n": n}, "lectura")
                    for _ in range(3):
                        await _siguiente_evento(bloques_a)

                    params = {"ticket": await ticket(), "last_event_id": recibido_b["id"]}
                    async with cliente.stream("GET", "/api/sse/lecturas", params=params) as reconectada:
                        bloques_r = _bloques(reconectada)
                        reenviados = [await _siguiente_evento(bloques_r) for _ in range(2)]
                        await broadcaster.publicar({"device_id": "FARM-HU19", "n": 4}, "lectura")
                        nuevo = await _siguiente_evento(bloques_r)
                        await bloques_r.aclose()

                    # Cabecera estándar de EventSource, con un id de otra instancia.
                    async with cliente.stream(
                        "GET", "/api/sse/lecturas", params={"ticket": await ticket()},
                        headers={"Last-Event-ID": "deadbeef-7"},
                    ) as otra_instancia:
                        resincronizar = await _siguiente_evento(_bloques(otra_instancia))
                    await bloques_a.aclose()

                salud = await cliente.get("/health/detalle", headers=admin)
                assert salud.status_code == 200, salud.text
                return recibido_b, reenviados, nuevo, resincronizar, salud.json()["sse"]
        finally:
            servidor.should_exit = True
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(tarea, timeout=10)
            await motor.dispose()

    recibido_b, reenviados, nuevo, resincronizar, sse = asyncio.run(flujo())

    assert recibido_b["event"] == "lectura" and '"n": 1' in recibido_b["data"]
    assert [r["event"] for r in reenviados] == ["lectura", "lectura"]
    assert ['"n": 2' in reenviados[0]["data"], '"n": 3' in reenviados[1]["data"]] == [True, True]
    instancia, n = recibido_b["id"].rsplit("-", 1)
    assert [r["id"] for r in reenviados] == [f"{instancia}-{int(n) + 1}", f"{instancia}-{int(n) + 2}"]
    assert '"n": 4' in nuevo["data"] and nuevo["id"] == f"{instancia}-{int(n) + 3}"
    assert resincronizar["event"] == "resincronizar"
    assert sse["eventos_reenviados"] == 2
    assert sse["reconexiones_con_reenvio"] == 1
    assert sse["reconexiones_sin_reenvio"] == 1
    assert sse["ultimo_id"] == nuevo["id"]
    assert sse["eventos_descartados"] == 0
