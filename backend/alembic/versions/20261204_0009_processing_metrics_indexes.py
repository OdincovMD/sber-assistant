"""Add time-window indexes for processing metrics.

Revision ID: 20261204_0009
Revises: 20261203_0008
Create Date: 2026-12-04
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261204_0009"
down_revision: Union[str, None] = "20261203_0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _index_names(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {
        index["name"] for index in inspector.get_indexes(table_name)
    }


def upgrade() -> None:
    transaction_indexes = _index_names("transactions")
    if "ix_transactions_processing_metrics" not in transaction_indexes:
        op.create_index(
            "ix_transactions_processing_metrics",
            "transactions",
            ["processed_at", "processing_status", "next_retry_at"],
        )

    event_indexes = _index_names("transaction_processing_events")
    if "ix_transaction_processing_events_metrics" not in event_indexes:
        op.create_index(
            "ix_transaction_processing_events_metrics",
            "transaction_processing_events",
            ["occurred_at", "event_type", "source"],
        )


def downgrade() -> None:
    event_indexes = _index_names("transaction_processing_events")
    if "ix_transaction_processing_events_metrics" in event_indexes:
        op.drop_index(
            "ix_transaction_processing_events_metrics",
            table_name="transaction_processing_events",
        )

    transaction_indexes = _index_names("transactions")
    if "ix_transactions_processing_metrics" in transaction_indexes:
        op.drop_index(
            "ix_transactions_processing_metrics",
            table_name="transactions",
        )
