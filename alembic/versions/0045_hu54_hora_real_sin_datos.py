"""HU-54 (D7 del banco local, 29-nov-2026): hora real de detección del SIN_DATOS.

`incidentes_operativos.abierto_en` es «último reporte + umbral» por contrato
(tablero, reporte HU-38, recuperación de avisos), así que siempre marcaba el
umbral y ocultaba el retardo real de detección. Se añaden, nulas:

- `detectado_real_en`: hora UTC en que el vigilante lo detectó.
- `ausencia_estimada_desde`: inicio estimado de la ausencia (último reporte +
  intervalo del nodo).

Las filas anteriores quedan en NULL: no se puede reconstruir cuándo se
detectaron.
"""

import sqlalchemy as sa

from alembic import op

revision = "0045_hu54_hora_real_sin_datos"
down_revision = "0044_hu18_evidencia_inferencia"
branch_labels = None
depends_on = None

_TABLA = "incidentes_operativos"


def upgrade() -> None:
    op.add_column(_TABLA, sa.Column("detectado_real_en", sa.DateTime(timezone=True), nullable=True))
    op.add_column(_TABLA, sa.Column("ausencia_estimada_desde", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column(_TABLA, "ausencia_estimada_desde")
    op.drop_column(_TABLA, "detectado_real_en")
