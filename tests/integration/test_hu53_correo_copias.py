"""HU-52/HU-53: copias fijas del correo de excursión crítica (EMAIL_DESTINOS_COPIA).

Cada correo de excursión crítica va al responsable del dispositivo (o al
respaldo) Y a cada dirección de copia; el aviso preventivo también. Cada destinatario es un envío propio:
su fila NOTIFICACION_ENVIADA / NOTIFICACION_FALLIDA (correo enmascarado), sus
intentos y sus reintentos. El fallo de uno no frena a los demás.

Mismo camino real que test_hu53_notificacion (consumidor MQTT → COMMIT → cola
→ despachador), con un transporte espía que puede fallar por destinatario."""

import dataclasses
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from src.application.use_cases.auditar_accion_critica import AuditarAccionCriticaUseCase
from src.application.use_cases.incidentes_lectura import abrir_incidente
from src.domain.repositories.i_incidente_repository import TIPO_SENSOR_FAULT
from src.domain.value_objects.nivel_riesgo import NivelRiesgo
from src.infrastructure.config import Settings
from src.infrastructure.database.models import AuditLogModel
from src.infrastructure.database.repositories.audit_log_repository import SQLAlchemyAuditLogRepository
from src.infrastructure.database.repositories.device_repository import SQLAlchemyDeviceRepository
from src.infrastructure.database.repositories.incidente_repository import SQLAlchemyIncidenteRepository
from src.infrastructure.database.repositories.trazabilidad_repository import SQLAlchemyTrazabilidadRepository
from src.infrastructure.notifications.despachador import DespachadorNotificaciones
from src.infrastructure.notifications.transporte_email import ErrorEnvioCorreo
from src.interface import main
from tests.integration.test_hu53_notificacion import (
    DEVICE_ID,
    _acciones,
    _alerta,
    _BroadcasterMudo,
    _lectura,
    _procesar_cola,
    _TransporteEspia,
)

RESPONSABLE = "ana@example.com"
RESPALDO = "respaldo@example.com"
COPIAS = "jefa@example.com,calidad@example.com"


class _TransporteSelectivo(_TransporteEspia):
    """Falla `n` veces para cada destinatario indicado (sin distinguir mayúsculas)."""

    def __init__(self, fallan: dict[str, int] | None = None, excepcion: Exception | None = None) -> None:
        super().__init__()
        self.intentados: list[str] = []
        self._fallan = {correo.lower(): n for correo, n in (fallan or {}).items()}
        self._excepcion = excepcion or ErrorEnvioCorreo("SMTPRecipientsRefused: buzón no disponible")

    async def enviar(self, mensaje) -> None:
        self.intentados.append(mensaje.destinatario)
        clave = mensaje.destinatario.lower()
        if self._fallan.get(clave, 0) > 0:
            self._fallan[clave] -= 1
            raise self._excepcion
        self.enviados.append(mensaje)

    @property
    def destinatarios(self) -> list[str]:
        return [m.destinatario for m in self.enviados]


class _TelegramEspia:
    def __init__(self) -> None:
        self.llamadas = 0

    async def notificar_excursion_critica(self, **_kwargs) -> None:
        self.llamadas += 1


def _settings(**extra) -> Settings:
    base = {
        "environment": "test",
        "email_enabled": True,
        "email_from": "avisos@example.com",
        "email_destino_respaldo": RESPALDO,
        "email_destinos_copia": COPIAS,
        "frontend_url": "https://coldcare.example.com",
    }
    base.update(extra)
    return Settings(**base)


def _despachador(factory, transporte, canales=None, **settings) -> DespachadorNotificaciones:
    return DespachadorNotificaciones(
        _settings(**settings), factory, transporte, canales_opcionales=canales, esperas_reintento=(3600,)
    )


@pytest_asyncio.fixture
async def entorno(db_session_factory, monkeypatch):
    monkeypatch.setattr(main, "_session_factory", db_session_factory)
    async with db_session_factory() as session:
        await SQLAlchemyDeviceRepository(session).obtener_o_crear(DEVICE_ID)
        await session.commit()
    return db_session_factory


async def _con_responsable(factory, email: str = RESPONSABLE) -> None:
    async with factory() as session:
        await SQLAlchemyDeviceRepository(session).actualizar_responsable(
            DEVICE_ID, nombre="Q.F. Ana", email=email, telefono=None
        )
        await session.commit()


async def _excursion(despachador: DespachadorNotificaciones):
    """Abre un episodio crítico y devuelve su aviso sin procesarlo."""
    await main._procesar_lectura_mqtt(_lectura(12.0), _BroadcasterMudo(), None, despachador)
    aviso = despachador._cola.get_nowait()
    despachador._cola.task_done()
    return aviso


async def _filas_copia(factory) -> int:
    async with factory() as session:
        return (await session.execute(text("SELECT count(*) FROM notificaciones_copia"))).scalar_one()


def _por_destinatario(filas: list[dict]) -> dict[str, list[dict]]:
    agrupadas: dict[str, list[dict]] = {}
    for fila in filas:
        agrupadas.setdefault(fila["destinatario"], []).append(fila)
    return agrupadas


# ── Sin copias: comportamiento idéntico ──────────────────────────────────


async def test_sin_copias_el_aviso_no_cambia(entorno):
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte, email_destinos_copia="")

    resultado = await despachador.procesar(await _excursion(despachador))

    assert (resultado.estado, resultado.intentos) == ("enviado", 1)
    assert (resultado.copias_enviadas, resultado.copias_fallidas) == (0, 0)
    assert transporte.destinatarios == [RESPONSABLE]
    enviados = await _acciones(entorno, "NOTIFICACION_ENVIADA")
    assert len(enviados) == 1
    assert "copia" not in enviados[0]
    assert await _filas_copia(entorno) == 0


# ── Envío ────────────────────────────────────────────────────────────────


async def test_el_responsable_y_cada_copia_reciben_su_propio_correo(entorno):
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte)

    resultado = await despachador.procesar(await _excursion(despachador))

    assert resultado.estado == "enviado"
    assert (resultado.copias_enviadas, resultado.copias_fallidas) == (2, 0)
    assert transporte.destinatarios == [RESPONSABLE, "jefa@example.com", "calidad@example.com"]
    asuntos = {m.asunto for m in transporte.enviados}
    assert len(asuntos) == 1 and "Excursión crítica" in asuntos.pop()

    enviados = _por_destinatario(await _acciones(entorno, "NOTIFICACION_ENVIADA"))
    assert set(enviados) == {"a***@example.com", "j***@example.com", "c***@example.com"}
    assert "copia" not in enviados["a***@example.com"][0]
    for copia in ("j***@example.com", "c***@example.com"):
        (fila,) = enviados[copia]
        assert fila["copia"] is True
        assert fila["intento"] == 1
        assert fila["device_id"] == DEVICE_ID
        assert fila["canal"] == "email" and fila["transporte"] == "espia"
        assert "latencia_s" in fila and "diferida" in fila
    alerta = await _alerta(entorno)
    assert alerta.notificada_en is not None and alerta.notificacion_intentos == 0


async def test_sin_responsable_las_copias_acompanan_al_respaldo(entorno):
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte)
    await despachador.procesar(await _excursion(despachador))
    assert transporte.destinatarios == [RESPALDO, "jefa@example.com", "calidad@example.com"]


@pytest.mark.parametrize(
    ("respaldo", "copias", "esperados"),
    [
        # La copia repite al destinatario principal o a otra copia, con otras mayúsculas.
        (RESPALDO, "RESPALDO@example.com,jefa@example.com,Jefa@Example.COM", [RESPALDO, "jefa@example.com"]),
        # Respaldo con varias direcciones (un solo correo, como siempre): la copia repetida se omite.
        (
            "r1@example.com,r2@example.com",
            "R2@Example.com,calidad@example.com",
            ["r1@example.com,r2@example.com", "calidad@example.com"],
        ),
    ],
)
async def test_las_direcciones_repetidas_reciben_un_solo_correo(entorno, respaldo, copias, esperados):
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte, email_destino_respaldo=respaldo, email_destinos_copia=copias)
    await despachador.procesar(await _excursion(despachador))
    assert transporte.destinatarios == esperados
    assert len(await _acciones(entorno, "NOTIFICACION_ENVIADA")) == len(esperados)


async def test_la_copia_igual_al_responsable_se_omite(entorno):
    await _con_responsable(entorno, "Ana@Example.com")
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte, email_destinos_copia="ana@example.com,jefa@example.com")
    await despachador.procesar(await _excursion(despachador))
    assert transporte.destinatarios == ["Ana@Example.com", "jefa@example.com"]


async def test_sin_destinatario_principal_las_copias_igual_salen(entorno):
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte, email_destino_respaldo="")

    resultado = await despachador.procesar(await _excursion(despachador))

    assert resultado.estado == "sin_destinatario"
    assert resultado.copias_enviadas == 2
    assert transporte.destinatarios == ["jefa@example.com", "calidad@example.com"]
    assert len(await _acciones(entorno, "NOTIFICACION_SIN_DESTINATARIO")) == 1


async def test_el_aviso_preventivo_tambien_lleva_copias(entorno):
    """El dueño del producto quiere a ambos avisados en todos los casos: el
    aviso preventivo («a punto de salir del rango») va también a las copias."""
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte)
    aviso = dataclasses.replace(await _excursion(despachador), nivel=NivelRiesgo.RIESGO_PREVENTIVO)

    resultado = await despachador.procesar(aviso)

    assert resultado.copias_enviadas == 2
    assert transporte.destinatarios == [RESPONSABLE, "jefa@example.com", "calidad@example.com"]
    assert {m.asunto for m in transporte.enviados} == {transporte.enviados[0].asunto}
    assert transporte.enviados[0].asunto.startswith("Riesgo preventivo")
    enviados = _por_destinatario(await _acciones(entorno, "NOTIFICACION_ENVIADA"))
    assert enviados["j***@example.com"][0]["copia"] is True


async def test_el_aviso_de_incidente_sin_datos_no_lleva_copias(entorno):
    """SIN_DATOS / HU-44 se quedan como estaban: solo el principal."""
    await _con_responsable(entorno)
    async with entorno() as session:
        cambio = await abrir_incidente(
            SQLAlchemyIncidenteRepository(session),
            AuditarAccionCriticaUseCase(
                SQLAlchemyAuditLogRepository(session), SQLAlchemyTrazabilidadRepository(session)
            ),
            DEVICE_ID, TIPO_SENSOR_FAULT, datetime.now(tz=timezone.utc), {"lecturas_seguidas": 2},
        )
        await session.commit()
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte)

    resultado = await despachador.procesar(cambio[1])

    assert resultado.estado == "enviado"
    assert transporte.destinatarios == [RESPONSABLE]


# ── Fallos aislados por destinatario ─────────────────────────────────────


async def test_el_fallo_de_una_copia_no_frena_al_responsable_ni_a_las_demas(entorno):
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo(fallan={"jefa@example.com": 1})
    despachador = _despachador(entorno, transporte)
    aviso = await _excursion(despachador)

    primero = await despachador.procesar(aviso)

    assert primero.estado == "enviado"
    assert (primero.copias_enviadas, primero.copias_fallidas) == (1, 1)
    assert transporte.destinatarios == [RESPONSABLE, "calidad@example.com"]
    (fallida,) = await _acciones(entorno, "NOTIFICACION_FALLIDA")
    assert fallida["destinatario"] == "j***@example.com"
    assert fallida["copia"] is True and fallida["intento"] == 1
    assert "SMTPRecipientsRefused" in fallida["error"]
    assert len(despachador._reintentos) == 1  # el reintento de la copia quedó programado

    # El reintento solo le toca a la copia que falló.
    segundo = await despachador.procesar(aviso)
    await despachador.detener(timeout=0.1)

    assert segundo.estado == "ya_notificado"
    assert (segundo.copias_enviadas, segundo.copias_fallidas) == (1, 0)
    assert transporte.destinatarios == [RESPONSABLE, "calidad@example.com", "jefa@example.com"]
    enviados = _por_destinatario(await _acciones(entorno, "NOTIFICACION_ENVIADA"))
    assert [f["intento"] for f in enviados["j***@example.com"]] == [2]
    assert len(enviados["a***@example.com"]) == 1 and len(enviados["c***@example.com"]) == 1
    assert (await _alerta(entorno)).notificacion_intentos == 0


async def test_el_fallo_del_responsable_no_frena_las_copias(entorno):
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo(fallan={RESPONSABLE: 1})
    despachador = _despachador(entorno, transporte)
    aviso = await _excursion(despachador)

    primero = await despachador.procesar(aviso)

    assert (primero.estado, primero.intentos) == ("fallido", 1)
    assert primero.copias_enviadas == 2
    assert transporte.destinatarios == ["jefa@example.com", "calidad@example.com"]
    (fallida,) = await _acciones(entorno, "NOTIFICACION_FALLIDA")
    assert fallida["destinatario"] == "a***@example.com" and "copia" not in fallida

    segundo = await despachador.procesar(aviso)
    await despachador.detener(timeout=0.1)

    assert (segundo.estado, segundo.intentos) == ("enviado", 2)
    assert segundo.copias_enviadas == 0
    assert transporte.destinatarios == ["jefa@example.com", "calidad@example.com", RESPONSABLE]
    assert (await _alerta(entorno)).notificacion_intentos == 1


async def test_cada_copia_agota_sus_propios_intentos(entorno):
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo(fallan={"jefa@example.com": 99})
    despachador = _despachador(entorno, transporte, notificacion_max_intentos=2)
    aviso = await _excursion(despachador)

    resultados = [await despachador.procesar(aviso) for _ in range(3)]
    await despachador.detener(timeout=0.1)

    assert [r.copias_fallidas for r in resultados] == [1, 1, 0]
    fallidas = await _acciones(entorno, "NOTIFICACION_FALLIDA")
    assert [(f["destinatario"], f["intento"]) for f in fallidas] == [
        ("j***@example.com", 1),
        ("j***@example.com", 2),
    ]
    assert transporte.intentados.count("jefa@example.com") == 2
    assert transporte.destinatarios == [RESPONSABLE, "calidad@example.com"]


async def test_un_error_inesperado_de_una_copia_no_rompe_el_envio(entorno):
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo(fallan={"jefa@example.com": 1}, excepcion=RuntimeError("socket roto"))
    despachador = _despachador(entorno, transporte)

    resultado = await despachador.procesar(await _excursion(despachador))
    await despachador.detener(timeout=0.1)

    assert resultado.estado == "enviado"
    assert transporte.destinatarios == [RESPONSABLE, "calidad@example.com"]
    (fallida,) = await _acciones(entorno, "NOTIFICACION_FALLIDA")
    assert fallida["error"] == "RuntimeError"


async def test_reintentar_una_copia_no_repite_telegram(entorno):
    await _con_responsable(entorno)
    telegram = _TelegramEspia()
    despachador = _despachador(entorno, _TransporteSelectivo(fallan={"jefa@example.com": 1}), canales=telegram)
    aviso = await _excursion(despachador)

    await despachador.procesar(aviso)
    await despachador.procesar(aviso)
    await despachador.detener(timeout=0.1)

    assert telegram.llamadas == 1


async def test_la_reapertura_no_reenvia_a_quien_ya_recibio(entorno):
    await _con_responsable(entorno)
    transporte = _TransporteSelectivo()
    despachador = _despachador(entorno, transporte)
    aviso = await _excursion(despachador)
    await despachador.procesar(aviso)

    despachador.encolar(aviso)  # mismo alerta_id: reapertura dentro de la ventana
    assert await _procesar_cola(despachador) == ["ya_notificado"]
    assert len(transporte.enviados) == 3


# ── Barrido al arrancar y envíos diferidos ───────────────────────────────


async def test_el_reinicio_recupera_solo_las_copias_pendientes(entorno):
    await _con_responsable(entorno)
    antes = _despachador(entorno, _TransporteSelectivo(fallan={"jefa@example.com": 1}))
    await antes.procesar(await _excursion(antes))
    await antes.detener(timeout=0.1)  # el proceso muere con el reintento pendiente

    transporte = _TransporteSelectivo()
    reiniciado = _despachador(entorno, transporte)
    assert await reiniciado.recuperar_pendientes() == 1
    assert await _procesar_cola(reiniciado) == ["ya_notificado"]
    assert transporte.destinatarios == ["jefa@example.com"]


async def test_el_reinicio_no_recupera_un_aviso_ya_entregado_a_todos(entorno):
    await _con_responsable(entorno)
    antes = _despachador(entorno, _TransporteSelectivo())
    await antes.procesar(await _excursion(antes))

    reiniciado = _despachador(entorno, _TransporteSelectivo())
    assert await reiniciado.recuperar_pendientes() == 0


async def test_el_aviso_perdido_en_un_reinicio_llega_a_todos(entorno):
    await _con_responsable(entorno)
    perdido = _despachador(entorno, _TransporteSelectivo())
    await main._procesar_lectura_mqtt(_lectura(12.0), _BroadcasterMudo(), None, perdido)
    # El proceso muere con el aviso en la cola en memoria.

    transporte = _TransporteSelectivo()
    reiniciado = _despachador(entorno, transporte)
    assert await reiniciado.recuperar_pendientes() == 1
    assert await _procesar_cola(reiniciado) == ["enviado"]
    assert transporte.destinatarios == [RESPONSABLE, "jefa@example.com", "calidad@example.com"]


async def test_sin_transporte_las_copias_salen_cuando_se_habilita_el_correo(entorno):
    await _con_responsable(entorno)
    sin_correo = _despachador(entorno, None, email_enabled=False)
    assert (await sin_correo.procesar(await _excursion(sin_correo))).estado == "deshabilitado"
    assert await _acciones(entorno, "NOTIFICACION_ENVIADA") == []

    transporte = _TransporteSelectivo()
    habilitado = _despachador(entorno, transporte)
    assert await habilitado.recuperar_pendientes() == 1
    assert await _procesar_cola(habilitado) == ["enviado"]
    assert transporte.destinatarios == [RESPONSABLE, "jefa@example.com", "calidad@example.com"]


async def test_cada_destinatario_tiene_su_fila_en_la_cadena_del_dispositivo(entorno):
    """La fila de cada envío entra en `audit_logs` con el dispositivo, como la del responsable."""
    await _con_responsable(entorno)
    despachador = _despachador(entorno, _TransporteSelectivo())
    await despachador.procesar(await _excursion(despachador))
    async with entorno() as session:
        filas = (
            await session.execute(select(AuditLogModel).where(AuditLogModel.accion == "NOTIFICACION_ENVIADA"))
        ).scalars().all()
    assert len(filas) == 3
    assert all(f.resultado == "exitoso" for f in filas)
