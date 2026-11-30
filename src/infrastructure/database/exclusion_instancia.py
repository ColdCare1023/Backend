"""D10 (HU-12 esc. 1 y 4): una sola instancia efectiva del consumidor MQTT.

El consumidor usa un `client_id` fijo (HU-12 esc. 1) con sesión persistente.
Si un segundo proceso del backend se conecta al broker con ese mismo
`client_id` (solape de un redeploy, un arranque manual equivocado), el broker
expulsa al que consumía, aunque el segundo ni siquiera llegue a abrir el
puerto HTTP. Antes de conectar, cada proceso toma un candado advisory de
SESIÓN de PostgreSQL con una clave fija, en una conexión dedicada que mantiene
abierta mientras vive. PostgreSQL lo suelta solo al cerrarse esa conexión
(cierre del proceso, caída de red o del servidor), y entonces otra instancia
puede tomarlo.

Sesión «zombi»: si la conexión se corta del lado del proceso (red, conexión
half-open) el servidor puede tardar en notarlo (keepalive TCP, 2 h por defecto
en Linux) y, mientras, su sesión sigue reteniendo el candado: nadie podría
consumir. Al tomarlo se guarda la identidad de la sesión (pid y
`backend_start`); si al recuperarlo lo retiene justo esa sesión, se termina
(`pg_terminate_backend`) y se vuelve a tomar. Nunca se termina otra sesión.

Todas las consultas del candado tienen un tiempo máximo (`timeout_s`): en una
conexión half-open un `SELECT 1` puede quedarse colgado minutos.

En SQLite (pruebas, desarrollo local) no hay candados advisory ni otra
instancia con la que compartir la base: la exclusión es un no-op.
"""

import asyncio
import contextlib
import logging
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

logger = logging.getLogger("infrastructure.database.exclusion_instancia")

# Clave fija del candado del consumidor MQTT («ColdMQTT» en ASCII). Cabe en un
# BIGINT con signo, que es lo que recibe pg_try_advisory_lock(bigint).
CLAVE_CONSUMIDOR_MQTT = 0x436F6C644D515454
# Tiempo máximo de cada operación sobre la conexión del candado.
TIMEOUT_CONSULTA_SEGUNDOS = 5.0

# Situaciones que publica /health/detalle.
PENDIENTE = "pendiente"  # aún no se intentó tomar (arranque)
ADQUIRIDO = "adquirido"
OCUPADO = "ocupado"  # lo tiene otra instancia
SIN_CONEXION = "sin_conexion"  # PostgreSQL no respondió: no se sabe quién lo tiene
LIBERADO = "liberado"  # cierre ordenado del proceso

# Sesión que retiene el candado (bigint → classid = 32 bits altos, objid = bajos).
_TITULAR = text(
    "SELECT l.pid, a.backend_start FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
    "WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1 "
    "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
    "AND l.classid = :alto AND l.objid = :bajo"
)


class ExclusionInstancia:
    """Candado de proceso sobre PostgreSQL. `adquirir()` no espera: devuelve
    False si otra instancia lo tiene y lanza si PostgreSQL no responde.
    `vigente()` comprueba que la conexión dedicada sigue viva (si se cortó,
    PostgreSQL ya soltó el candado o lo soltará)."""

    def __init__(
        self, database_url: str | URL, clave: int = CLAVE_CONSUMIDOR_MQTT,
        timeout_s: float = TIMEOUT_CONSULTA_SEGUNDOS,
    ) -> None:
        self._url = make_url(database_url)
        self._clave = clave
        self._timeout = timeout_s
        self.aplica = self._url.get_backend_name() == "postgresql"
        # NullPool: cerrar la conexión la cierra de verdad (y suelta el
        # candado); con un pool volvería abierta, y con el candado tomado.
        self._motor = create_async_engine(self._url, poolclass=NullPool) if self.aplica else None
        self._conexion: AsyncConnection | None = None
        # (pid, backend_start) de la sesión que tomó el candado por última vez.
        self._identidad: tuple | None = None
        self.adquirido = False
        self.situacion = PENDIENTE
        self.desde: datetime | None = None

    def _marcar(self, situacion: str) -> None:
        if situacion != self.situacion or self.desde is None:
            self.situacion = situacion
            self.adquirido = situacion == ADQUIRIDO
            self.desde = datetime.now(tz=timezone.utc)

    async def adquirir(self) -> bool:
        if not self.aplica:
            self._marcar(ADQUIRIDO)
            return True
        if self._conexion is not None and await self.vigente():
            return True
        try:
            async with asyncio.timeout(self._timeout):
                obtenido = await self._intentar()
        except Exception:
            self._marcar(SIN_CONEXION)
            raise
        self._marcar(ADQUIRIDO if obtenido else OCUPADO)
        return obtenido

    async def _intentar(self) -> bool:
        conexion = await self._motor.connect()
        try:
            obtenido = await self._tomar(conexion)
            if not obtenido and await self._terminar_sesion_zombi(conexion):
                # El servidor suelta el candado al terminar el proceso de la
                # sesión: unos milisegundos después de la señal.
                while not obtenido:
                    await asyncio.sleep(0.05)
                    obtenido = await self._tomar(conexion)
            if obtenido:
                fila = (
                    await conexion.execute(
                        text("SELECT pid, backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()")
                    )
                ).one()
                # El candado es de sesión y sobrevive al COMMIT; sin cerrar la
                # transacción implícita la conexión quedaría «idle in
                # transaction» (y sujeta a idle_in_transaction_session_timeout).
                await conexion.commit()
                self._identidad = (fila.pid, fila.backend_start)
                self._conexion = conexion
                return True
            await conexion.commit()
        except BaseException:
            await self._cerrar(conexion)
            raise
        await self._cerrar(conexion)
        return False

    async def _tomar(self, conexion: AsyncConnection) -> bool:
        resultado = await conexion.execute(text("SELECT pg_try_advisory_lock(:clave)"), {"clave": self._clave})
        return bool(resultado.scalar())

    async def _terminar_sesion_zombi(self, conexion: AsyncConnection) -> bool:
        """Si el candado lo retiene la sesión que ESTE proceso abrió antes (su
        conexión se cortó sin que el servidor lo notara), la termina."""
        if self._identidad is None:
            return False
        clave = self._clave & 0xFFFFFFFFFFFFFFFF
        titular = (
            await conexion.execute(_TITULAR, {"alto": clave >> 32, "bajo": clave & 0xFFFFFFFF})
        ).first()
        if titular is None or (titular.pid, titular.backend_start) != self._identidad:
            return False
        logger.warning(
            "El candado de instancia lo retiene una sesión anterior de este mismo proceso (pid %s) "
            "cuya conexión se perdió: se termina para recuperarlo.", titular.pid,
        )
        await conexion.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": titular.pid})
        return True

    async def vigente(self) -> bool:
        if not self.aplica:
            return True
        if self._conexion is None:
            return False
        try:
            async with asyncio.timeout(self._timeout):
                await self._conexion.execute(text("SELECT 1"))
                await self._conexion.commit()
            return True
        except Exception as exc:
            logger.warning("Se perdió la conexión del candado de instancia (%s).", type(exc).__name__)
            await self._descartar_conexion()
            self._marcar(SIN_CONEXION)
            return False

    async def _cerrar(self, conexion: AsyncConnection) -> None:
        # En una conexión half-open el cierre ordenado también puede colgarse:
        # se invalida (cierre sin diálogo con el servidor) con tiempo máximo.
        with contextlib.suppress(Exception):
            async with asyncio.timeout(self._timeout):
                await conexion.invalidate()
        with contextlib.suppress(Exception):
            async with asyncio.timeout(self._timeout):
                await conexion.close()

    async def _descartar_conexion(self) -> None:
        conexion, self._conexion = self._conexion, None
        if conexion is not None:
            await self._cerrar(conexion)

    async def liberar(self) -> None:
        """Cierre ordenado (después de desconectar del broker): suelta el
        candado para que otra instancia pueda tomarlo."""
        if self._conexion is not None:
            try:
                async with asyncio.timeout(self._timeout):
                    await self._conexion.execute(text("SELECT pg_advisory_unlock(:clave)"), {"clave": self._clave})
                    await self._conexion.commit()
                await self._conexion.close()
                self._conexion = None
            except Exception:
                # Cerrar la conexión basta: PostgreSQL suelta el candado igual.
                logger.debug("No se pudo soltar el candado explícitamente.", exc_info=True)
            await self._descartar_conexion()
            self._identidad = None
            self._marcar(LIBERADO)
        if self._motor is not None:
            await self._motor.dispose()

    def estado(self) -> dict:
        """Para /health/detalle (HU-55)."""
        return {
            "mecanismo": "pg_advisory_lock" if self.aplica else "no_aplica",
            "lock_adquirido": self.adquirido,
            "situacion": self.situacion,
            "desde": self.desde.isoformat() if self.desde else None,
        }
