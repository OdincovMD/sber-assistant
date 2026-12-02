"""Schedule bounded automatic retries for transient processing failures.

Revision ID: 20261202_0007
Revises: 20261130_0006
Create Date: 2026-12-02
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261202_0007"
down_revision: Union[str, None] = "20261130_0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_columns = {
        column["name"] for column in inspector.get_columns("transactions")
    }
    if "automatic_retry_attempts" not in existing_columns:
        op.add_column(
            "transactions",
            sa.Column(
                "automatic_retry_attempts",
                sa.Integer(),
                server_default="0",
                nullable=False,
                comment="Число выполненных автоматических повторных запусков",
            ),
        )
    if "next_retry_at" not in existing_columns:
        op.add_column(
            "transactions",
            sa.Column(
                "next_retry_at",
                sa.DateTime(timezone=True),
                nullable=True,
                comment=(
                    "Время следующего автоматического повтора временной ошибки"
                ),
            ),
        )

    inspector = sa.inspect(op.get_bind())
    existing_indexes = {
        index["name"] for index in inspector.get_indexes("transactions")
    }
    if "ix_transactions_automatic_retry" not in existing_indexes:
        op.create_index(
            "ix_transactions_automatic_retry",
            "transactions",
            ["processing_status", "next_retry_at"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_indexes = {
        index["name"] for index in inspector.get_indexes("transactions")
    }
    if "ix_transactions_automatic_retry" in existing_indexes:
        op.drop_index(
            "ix_transactions_automatic_retry",
            table_name="transactions",
        )

    existing_columns = {
        column["name"] for column in inspector.get_columns("transactions")
    }
    if "next_retry_at" in existing_columns:
        op.drop_column("transactions", "next_retry_at")
    if "automatic_retry_attempts" in existing_columns:
        op.drop_column("transactions", "automatic_retry_attempts")
