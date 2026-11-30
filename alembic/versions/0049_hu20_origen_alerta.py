"""HU-20/HU-53: origen del episodio de alerta (aviso temprano por proximidad).

`thermal_alerts.origen`: `proximidad_limite` cuando el episodio preventivo lo
abrió la regla determinista de ALERTA_PROXIMIDAD_MARGEN_C (temperatura dentro
de 2-8 °C pero cerca de un límite), no la clase del modelo. NULL en las filas
existentes y en las que abre la regla 2-8 °C o el modelo: el tablero y la
auditoría distinguen así el aviso temprano del preventivo de la IA.

Columna nula sin DEFAULT: `ADD COLUMN` no reescribe la tabla en PostgreSQL.
`lock_timeout` como en 0042/0046/0047.

Revision ID: 0049_hu20_origen_alerta
Revises: 0048_hu53_copias_correo
Create Date: 2026-11-30

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0049_hu20_origen_alerta"
down_revision: str | None = "0048_hu53_copias_correo"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"


def _postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if _postgres():
        op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.add_column("thermal_alerts", sa.Column("origen", sa.String(length=30), nullable=True))
    if _postgres():
        op.execute("SET LOCAL lock_timeout TO DEFAULT")


def downgrade() -> None:
    if _postgres():
        op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_column("thermal_alerts", "origen")
    if _postgres():
        op.execute("SET LOCAL lock_timeout TO DEFAULT")
