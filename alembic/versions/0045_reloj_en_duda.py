"""IOT-007 / D8 (HU-15, HU-22): marca de hora en duda en cada lectura.

La detección de saltos de reloj contrasta la base época↔uptime de cada lectura
con las sincronizadas anteriores del mismo arranque. Si una lectura ya
señalada (SALTO_RELOJ_NODO o RELOJ_NODO_ADELANTADO) sirviera de referencia, una
manipulación SNTP intermitente (bases A, B, A, B…) dejaba sin señalar las
lecturas movidas que «cuadraban» con otra movida. `reloj_en_duda` guarda en la
propia lectura que su hora quedó en duda, y la referencia la excluye.

Se fija al INSERTAR (el backend evalúa el reloj antes de persistir), nunca
después: `thermal_readings` es evidencia de solo anexado (0018). En PostgreSQL
el trigger compara la fila completa salvo `timestamp_estimado`, así que la
columna nueva queda protegida sin tocarlo. En SQLite el trigger enumera las
columnas fijas: se recrea con esta incluida.

`ADD COLUMN` nula y sin DEFAULT no reescribe la tabla en PostgreSQL, pero
toma un instante el bloqueo exclusivo: `lock_timeout` (como en 0042) evita
quedar en cola detrás de una consulta larga con las nuevas esperando detrás.

Nula: las filas anteriores (y las de origen manual) no se evaluaron; para la
referencia cuentan como no señaladas, igual que antes de esta migración.

Revision ID: 0045_reloj_en_duda
Revises: 0044_hu18_evidencia_inferencia
Create Date: 2026-11-29

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0045_reloj_en_duda"
down_revision: str | None = "0044_hu18_evidencia_inferencia"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Copia literal de 0018/0042 (SQLite).
_COLUMNAS_FIJAS_LECTURAS = (
    "id, device_id, timestamp, temperatura_ambiental, humedad_ambiental, temperatura_interna, "
    "apertura_refrigerador, nivel_riesgo, estado_conectividad, payload, created_at, modelo_version, "
    "confianza_ia, origen_clasificacion, estado_inferencia, motivo_no_inferencia, reading_id, "
    "schema_version, excursion_confirmada, riesgo_efectivo, probabilidades_ia, vector_features_ia, "
    "boot_id, seq_no, time_quality, received_at, uptime_ms, origen, registrado_por"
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
    op.add_column("thermal_readings", sa.Column("reloj_en_duda", sa.Boolean(), nullable=True))
    if _dialecto() == "sqlite":
        _trigger_sqlite(f"{_COLUMNAS_FIJAS_LECTURAS}, reloj_en_duda")
    else:
        op.execute("SET LOCAL lock_timeout TO DEFAULT")


def downgrade() -> None:
    if _dialecto() == "sqlite":
        # SQLite no borra una columna que nombra un trigger.
        _trigger_sqlite(_COLUMNAS_FIJAS_LECTURAS)
    else:
        op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_column("thermal_readings", "reloj_en_duda")
    if _dialecto() == "postgresql":
        op.execute("SET LOCAL lock_timeout TO DEFAULT")
