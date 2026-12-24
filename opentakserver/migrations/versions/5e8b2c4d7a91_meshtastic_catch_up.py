"""Meshtastic catch-up: mark CoT that came from the mesh and when an EUD last sent PLI over it

Revision ID: 5e8b2c4d7a91
Revises: 434be4e1896a
Create Date: 2026-11-28 15:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "5e8b2c4d7a91"
down_revision = "434be4e1896a"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("cot", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("from_meshtastic", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.create_index("ix_cot_from_meshtastic_stale", ["from_meshtastic", "stale"])

    with op.batch_alter_table("euds", schema=None) as batch_op:
        batch_op.add_column(sa.Column("last_mesh_pli", sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table("euds", schema=None) as batch_op:
        batch_op.drop_column("last_mesh_pli")

    with op.batch_alter_table("cot", schema=None) as batch_op:
        batch_op.drop_index("ix_cot_from_meshtastic_stale")
        batch_op.drop_column("from_meshtastic")
