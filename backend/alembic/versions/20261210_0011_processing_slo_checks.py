"""Store successful periodic processing SLO evaluations.

Revision ID: 20261210_0011
Revises: 20261208_0010
"""

from alembic import op
import sqlalchemy as sa


revision = "20261210_0011"
down_revision = "20261208_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("processing_slo_checks"):
        op.create_table(
            "processing_slo_checks",
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.PrimaryKeyConstraint("checked_at"),
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("processing_slo_checks"):
        op.drop_table("processing_slo_checks")
