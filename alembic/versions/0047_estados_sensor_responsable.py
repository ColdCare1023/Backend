"""HU-22 esc. 1: estados de calidad por sensor en cada lectura; HU-51 esc. 2:
responsable de la instalación del equipo.

Los estados que declara el nodo (contrato v1: ds18b20_status, sht31_status,
mc38_status; contrato interno: estado_temperatura_interna,
estado_temperatura_ambiental, estado_humedad_ambiental) se validaban y se
descartaban: solo quedaban *_fault y sensor_fault en `payload`. Se guardan con
los valores del contrato interno (ver `contrato_v1.a_lectura_interna`).

Se fijan al INSERTAR: `thermal_readings` es evidencia de solo anexado (0018).
En PostgreSQL el trigger compara la fila completa salvo `timestamp_estimado`,
así que las columnas nuevas quedan protegidas sin tocarlo. En SQLite el
trigger enumera las columnas fijas: se recrea con estas incluidas (como 0046).

`devices.responsable_instalacion` (texto libre, hasta 120): quien instaló
físicamente el sensor, que puede no tener cuenta. `instalado_por` sigue siendo
el usuario que registró la instalación. NULL en los equipos existentes.

Nulas y sin DEFAULT: las filas anteriores no declararon estados (NULL = no
consta), y `ADD COLUMN` no reescribe la tabla en PostgreSQL. `lock_timeout`
como en 0042/0046.

Revision ID: 0047_estados_sensor_responsable
Revises: 0046_reloj_en_duda
Create Date: 2026-11-30

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0047_estados_sensor_responsable"
down_revision: str | None = "0046_reloj_en_duda"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Copia literal de 0046 (SQLite), más su columna.
_COLUMNAS_FIJAS_LECTURAS = (
    "id, device_id, timestamp, temperatura_ambiental, humedad_ambiental, temperatura_interna, "
    "apertura_refrigerador, nivel_riesgo, estado_conectividad, payload, created_at, modelo_version, "
    "confianza_ia, origen_clasificacion, estado_inferencia, motivo_no_inferencia, reading_id, "
    "schema_version, excursion_confirmada, riesgo_efectivo, probabilidades_ia, vector_features_ia, "
    "boot_id, seq_no, time_quality, received_at, uptime_ms, origen, registrado_por, reloj_en_duda"
)
_ESTADOS_SENSOR = (
    "estado_temperatura_interna", "estado_temperatura_ambiental", "estado_humedad_ambiental", "mc38_status",
)
_RECHAZO_SQLITE = "SELECT RAISE(ABORT, 'tabla de evidencia de solo anexado')"
_TRIGGER = "thermal_readings_solo_reanclaje"
LOCK_TIMEOUT = "5s"


def _dialecto() -> str:
    return op.get_bind().dialect.name


def _trigger_sqlite(columnas: str) -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER}")
    op.execute(
        f"CREATE TRIGGER {_TRIGGER} BEFORE UPDATE OF {columnas} ON thermal_readings "
        f"BEGIN {_RECHAZO_SQLITE}; END"
    )


# Sin `batch_alter_table`: en SQLite recrearía la tabla y perdería los triggers
# de solo anexado. ADD/DROP COLUMN nativos los conservan.
def upgrade() -> None:
    if _dialecto() == "postgresql":
        # SET LOCAL: vale hasta el COMMIT de la transacción de Alembic (env.py).
        op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for columna in _ESTADOS_SENSOR:
        op.add_column("thermal_readings", sa.Column(columna, sa.String(length=20), nullable=True))
    op.add_column("devices", sa.Column("responsable_instalacion", sa.String(length=120), nullable=True))
    if _dialecto() == "sqlite":
        _trigger_sqlite(f"{_COLUMNAS_FIJAS_LECTURAS}, {', '.join(_ESTADOS_SENSOR)}")
    else:
        op.execute("SET LOCAL lock_timeout TO DEFAULT")


def downgrade() -> None:
    if _dialecto() == "sqlite":
        # SQLite no borra una columna que nombra un trigger.
        _trigger_sqlite(_COLUMNAS_FIJAS_LECTURAS)
    else:
        op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_column("devices", "responsable_instalacion")
    for columna in reversed(_ESTADOS_SENSOR):
        op.drop_column("thermal_readings", columna)
    if _dialecto() == "postgresql":
        op.execute("SET LOCAL lock_timeout TO DEFAULT")
