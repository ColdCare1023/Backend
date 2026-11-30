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

En SQLite (pruebas, desarrollo local) no hay candados advisory ni otra
instancia con la que compartir la base: la exclusión es un no-op.
"""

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


class ExclusionInstancia:
    """Candado de proceso sobre PostgreSQL. `adquirir()` no espera: devuelve
    False si otra instancia lo tiene. `vigente()` comprueba que la conexión
    dedicada sigue viva (si se cortó, PostgreSQL ya soltó el candado)."""

    def __init__(self, database_url: str | URL, clave: int = CLAVE_CONSUMIDOR_MQTT) -> None:
        self._url = make_url(database_url)
        self._clave = clave
        self.aplica = self._url.get_backend_name() == "postgresql"
        # NullPool: cerrar la conexión la cierra de verdad (y suelta el
        # candado); con un pool volvería abierta, y con el candado tomado.
        self._motor = create_async_engine(self._url, poolclass=NullPool) if self.aplica else None
        self._conexion: AsyncConnection | None = None
        self.adquirido = False
        self.desde: datetime | None = None

    def _marcar(self, adquirido: bool) -> None:
        if adquirido != self.adquirido or self.desde is None:
            self.adquirido = adquirido
            self.desde = datetime.now(tz=timezone.utc)

    async def adquirir(self) -> bool:
        if not self.aplica:
            self._marcar(True)
            return True
        if self._conexion is not None and await self.vigente():
            return True
        conexion = await self._motor.connect()
        try:
            obtenido = bool(
                (await conexion.execute(text("SELECT pg_try_advisory_lock(:clave)"), {"clave": self._clave})).scalar()
            )
            # El candado es de sesión y sobrevive al COMMIT; sin cerrar la
            # transacción implícita la conexión quedaría «idle in transaction»
            # toda la vida del proceso (y sujeta a idle_in_transaction_session_timeout).
            await conexion.commit()
        except BaseException:
            await conexion.close()
            raise
        if obtenido:
            self._conexion = conexion
        else:
            await conexion.close()
        self._marcar(obtenido)
        return obtenido

    async def vigente(self) -> bool:
        if not self.aplica:
            return True
        if self._conexion is None:
            self._marcar(False)
            return False
        try:
            await self._conexion.execute(text("SELECT 1"))
            await self._conexion.commit()
            return True
        except Exception as exc:
            logger.warning("Se perdió la conexión del candado de instancia (%s).", type(exc).__name__)
            await self._descartar_conexion()
            self._marcar(False)
            return False

    async def _descartar_conexion(self) -> None:
        conexion, self._conexion = self._conexion, None
        if conexion is None:
            return
        try:
            await conexion.close()
        except Exception:  # pragma: no cover - la conexión ya estaba rota
            logger.debug("No se pudo cerrar la conexión del candado.", exc_info=True)

    async def liberar(self) -> None:
        """Cierre ordenado (después de desconectar del broker): suelta el
        candado para que otra instancia pueda tomarlo."""
        if self._conexion is not None:
            try:
                await self._conexion.execute(text("SELECT pg_advisory_unlock(:clave)"), {"clave": self._clave})
                await self._conexion.commit()
            except Exception:
                # Cerrar la conexión basta: PostgreSQL suelta el candado igual.
                logger.debug("No se pudo soltar el candado explícitamente.", exc_info=True)
            await self._descartar_conexion()
            self._marcar(False)
        if self._motor is not None:
            await self._motor.dispose()

    def estado(self) -> dict:
        """Para /health/detalle (HU-55)."""
        return {
            "mecanismo": "pg_advisory_lock" if self.aplica else "no_aplica",
            "lock_adquirido": self.adquirido,
            "desde": self.desde.isoformat() if self.desde else None,
        }
