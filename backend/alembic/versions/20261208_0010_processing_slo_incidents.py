"""Add persistent processing SLO incident history.

Revision ID: 20261208_0010
Revises: 20261204_0009
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261208_0010"
down_revision: Union[str, None] = "20261204_0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "processing_slo_incidents" not in inspector.get_table_names():
        op.create_table(
            "processing_slo_incidents",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("current_status", sa.String(length=20), nullable=False),
            sa.Column("peak_status", sa.String(length=20), nullable=False),
            sa.Column("signature", sa.String(length=16), nullable=False),
            sa.Column("window_hours", sa.Integer(), nullable=False),
            sa.Column(
                "sample_size",
                sa.Integer(),
                server_default="0",
                nullable=False,
            ),
            sa.Column(
                "sample_qualified",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "violations",
                sa.JSON(),
                server_default=sa.text("'[]'::json"),
                nullable=False,
            ),
            sa.Column(
                "metrics_snapshot",
                sa.JSON(),
                server_default=sa.text("'{}'::json"),
                nullable=False,
            ),
            sa.Column(
                "thresholds_snapshot",
                sa.JSON(),
                server_default=sa.text("'{}'::json"),
                nullable=False,
            ),
            sa.Column(
                "started_at",
                sa.DateTime(timezone=True),
                nullable=False,
            ),
            sa.Column(
                "last_observed_at",
                sa.DateTime(timezone=True),
                nullable=False,
            ),
            sa.Column(
                "resolved_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.Column(
                "last_notified_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.Column(
                "last_notified_status",
                sa.String(length=20),
                nullable=True,
            ),
            sa.Column(
                "last_notified_signature",
                sa.String(length=16),
                nullable=True,
            ),
            sa.Column(
                "recovery_notified_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.Column(
                "notification_count",
                sa.Integer(),
                server_default="0",
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id"),
        )

    inspector = sa.inspect(op.get_bind())
    existing_indexes = {
        index["name"]
        for index in inspector.get_indexes("processing_slo_incidents")
    }
    if "ix_processing_slo_incidents_timeline" not in existing_indexes:
        op.create_index(
            "ix_processing_slo_incidents_timeline",
            "processing_slo_incidents",
            ["started_at", "id"],
        )
    if "ix_processing_slo_incidents_open" not in existing_indexes:
        op.create_index(
            "ix_processing_slo_incidents_open",
            "processing_slo_incidents",
            ["resolved_at", "started_at"],
        )

    inspector = sa.inspect(op.get_bind())
    if "processing_slo_incident_events" not in inspector.get_table_names():
        op.create_table(
            "processing_slo_incident_events",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("incident_id", sa.Integer(), nullable=False),
            sa.Column("event_type", sa.String(length=30), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=True),
            sa.Column("signature", sa.String(length=16), nullable=True),
            sa.Column(
                "event_metadata",
                sa.JSON(),
                server_default=sa.text("'{}'::json"),
                nullable=False,
            ),
            sa.Column(
                "occurred_at",
                sa.DateTime(timezone=True),
                nullable=False,
            ),
            sa.ForeignKeyConstraint(
                ["incident_id"],
                ["processing_slo_incidents.id"],
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id"),
        )

    inspector = sa.inspect(op.get_bind())
    event_indexes = {
        index["name"]
        for index in inspector.get_indexes("processing_slo_incident_events")
    }
    timeline_index = "ix_processing_slo_incident_events_timeline"
    if timeline_index not in event_indexes:
        op.create_index(
            timeline_index,
            "processing_slo_incident_events",
            ["incident_id", "occurred_at", "id"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "processing_slo_incident_events" in inspector.get_table_names():
        op.drop_table("processing_slo_incident_events")
    inspector = sa.inspect(op.get_bind())
    if "processing_slo_incidents" in inspector.get_table_names():
        op.drop_table("processing_slo_incidents")
