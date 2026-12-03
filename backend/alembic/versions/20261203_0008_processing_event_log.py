"""Add append-only transaction processing event log.

Revision ID: 20261203_0008
Revises: 20261202_0007
Create Date: 2026-12-03
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261203_0008"
down_revision: Union[str, None] = "20261202_0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "transaction_processing_events" not in inspector.get_table_names():
        op.create_table(
            "transaction_processing_events",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("transaction_id", sa.Integer(), nullable=False),
            sa.Column("event_type", sa.String(length=40), nullable=False),
            sa.Column("source", sa.String(length=30), nullable=False),
            sa.Column("from_status", sa.String(length=20), nullable=True),
            sa.Column("to_status", sa.String(length=20), nullable=True),
            sa.Column("failure_code", sa.String(length=50), nullable=True),
            sa.Column("detail", sa.Text(), nullable=True),
            sa.Column(
                "event_metadata",
                sa.JSON(),
                server_default=sa.text("'{}'::json"),
                nullable=False,
            ),
            sa.Column(
                "occurred_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.ForeignKeyConstraint(
                ["transaction_id"],
                ["transactions.id"],
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id"),
        )

    inspector = sa.inspect(op.get_bind())
    existing_indexes = {
        index["name"]
        for index in inspector.get_indexes("transaction_processing_events")
    }
    if "ix_transaction_processing_events_timeline" not in existing_indexes:
        op.create_index(
            "ix_transaction_processing_events_timeline",
            "transaction_processing_events",
            ["transaction_id", "occurred_at", "id"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "transaction_processing_events" in inspector.get_table_names():
        op.drop_table("transaction_processing_events")
