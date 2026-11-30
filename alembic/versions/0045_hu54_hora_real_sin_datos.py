"""HU-54 (D7 del banco local, 29-nov-2026): hora real de detección del SIN_DATOS.

`incidentes_operativos.abierto_en` es «último reporte + umbral» por contrato
(tablero, reporte HU-38, recuperación de avisos), así que siempre marcaba el
umbral y ocultaba el retardo real de detección. La hora real de detección ya
estaba en `created_at` (la API la expone como `detectado_real_en`, también para
las filas anteriores). Se añade, nula:

- `ausencia_estimada_desde`: inicio estimado de la ausencia (último reporte +
  intervalo del nodo). Las filas anteriores quedan en NULL.
"""

import sqlalchemy as sa

from alembic import op

revision = "0045_hu54_hora_real_sin_datos"
down_revision = "0044_hu18_evidencia_inferencia"
branch_labels = None
depends_on = None

_TABLA = "incidentes_operativos"


def upgrade() -> None:
    op.add_column(_TABLA, sa.Column("ausencia_estimada_desde", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column(_TABLA, "ausencia_estimada_desde")
