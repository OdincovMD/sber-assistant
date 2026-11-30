"""Classify terminal processing failures and retry safety.

Revision ID: 20261130_0006
Revises: 20261126_0005
Create Date: 2026-11-30
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_0006"
down_revision: Union[str, None] = "20261126_0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


FAILURE_CODE_SQL = """
CASE
    WHEN processing_error = 'LLM response could not be parsed'
        THEN 'llm_parse_error'
    WHEN processing_error LIKE 'Background processing failed:%'
        THEN 'worker_error'
    WHEN processing_error LIKE 'Background queue unavailable:%'
        THEN 'queue_unavailable'
    WHEN processing_error LIKE 'Background task was lost after %'
        THEN 'queue_recovery_exhausted'
    ELSE 'unknown_failure'
END
"""

FAILURE_RETRYABLE_SQL = """
CASE
    WHEN processing_error LIKE 'Background processing failed:%' THEN TRUE
    WHEN processing_error LIKE 'Background queue unavailable:%' THEN TRUE
    WHEN processing_error LIKE 'Background task was lost after %' THEN TRUE
    ELSE FALSE
END
"""


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_columns = {
        column["name"] for column in inspector.get_columns("transactions")
    }
    if "failure_code" not in existing_columns:
        op.add_column(
            "transactions",
            sa.Column(
                "failure_code",
                sa.String(50),
                nullable=True,
                comment="Стабильный машинный код ошибки обработки",
            ),
        )
    if "failure_retryable" not in existing_columns:
        op.add_column(
            "transactions",
            sa.Column(
                "failure_retryable",
                sa.Boolean(),
                nullable=True,
                comment="Безопасно ли повторять ошибку пакетным retry",
            ),
        )

    op.execute(
        f"""
        UPDATE transactions
        SET failure_code = COALESCE(failure_code, {FAILURE_CODE_SQL}),
            failure_retryable = COALESCE(
                failure_retryable,
                {FAILURE_RETRYABLE_SQL}
            )
        WHERE processing_status = 'failed'
          AND (failure_code IS NULL OR failure_retryable IS NULL)
        """
    )

    inspector = sa.inspect(op.get_bind())
    existing_indexes = {
        index["name"] for index in inspector.get_indexes("transactions")
    }
    if "ix_transactions_failed_retry" not in existing_indexes:
        op.create_index(
            "ix_transactions_failed_retry",
            "transactions",
            ["processing_status", "failure_retryable", "processed_at"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_indexes = {
        index["name"] for index in inspector.get_indexes("transactions")
    }
    if "ix_transactions_failed_retry" in existing_indexes:
        op.drop_index(
            "ix_transactions_failed_retry",
            table_name="transactions",
        )

    existing_columns = {
        column["name"] for column in inspector.get_columns("transactions")
    }
    if "failure_retryable" in existing_columns:
        op.drop_column("transactions", "failure_retryable")
    if "failure_code" in existing_columns:
        op.drop_column("transactions", "failure_code")
