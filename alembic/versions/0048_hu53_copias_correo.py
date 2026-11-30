"""HU-52/HU-53: copias fijas del correo de excursión crítica (EMAIL_DESTINOS_COPIA).

Cada copia es un envío propio, con sus intentos y su reintento, independiente
del destinatario principal (que sigue en `thermal_alerts.notificada_en` /
`notificacion_intentos`). `notificaciones_copia` guarda una fila por alerta y
copia: `destinatario_huella` (SHA-256 del correo en minúsculas, no el correo),
`intentos` fallidos y `enviada_en`. Sobrevive al reinicio: el barrido del
arranque recupera las copias que se deben.

Tabla nueva y vacía: no bloquea `thermal_alerts` más que para validar la FK.

Revision ID: 0048_hu53_copias_correo
Revises: 0047_estados_sensor_responsable
Create Date: 2026-11-30

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0048_hu53_copias_correo"
down_revision: str | None = "0047_estados_sensor_responsable"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notificaciones_copia",
        sa.Column(
            "alerta_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("thermal_alerts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("destinatario_huella", sa.String(length=64), primary_key=True),
        sa.Column("intentos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("enviada_en", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("notificaciones_copia")
