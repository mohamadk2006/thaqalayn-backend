"""Traffic and server totals for the admin statistics page

Filled every minute by tools/monitor/traffic_stats.py from the proxy's log.

Revision ID: c8d4f1a6e3b2
Revises: b7c3e9a2d5f1
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c8d4f1a6e3b2"
down_revision: str | Sequence[str] | None = "b7c3e9a2d5f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "traffic_hours",
        sa.Column("hour", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("source", sa.Text(), primary_key=True),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("errors", sa.Integer(), nullable=False),
        sa.Column("downloads", sa.Integer(), nullable=False),
        sa.Column("bytes", sa.BigInteger(), nullable=False),
        sa.Column("times", postgresql.ARRAY(sa.Integer()), nullable=False),
    )
    op.create_table(
        "traffic_people",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("source", sa.Text(), primary_key=True),
        sa.Column("people", sa.Integer(), nullable=False),
    )
    op.create_table(
        "traffic_errors",
        sa.Column("hour", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("route", sa.Text(), primary_key=True),
        sa.Column("status", sa.Integer(), primary_key=True),
        sa.Column("n", sa.Integer(), nullable=False),
    )
    op.create_table(
        "book_downloads",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("book_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("downloads", sa.Integer(), nullable=False),
        sa.Column("people", sa.Integer(), nullable=False),
    )
    op.create_table(
        "server_samples",
        sa.Column("at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("cpu", sa.Float(), nullable=False),
        sa.Column("steal", sa.Float(), nullable=False),
        sa.Column("memory", sa.Float(), nullable=False),
        sa.Column("disk", sa.Float(), nullable=False),
        sa.Column("disk_free", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    for table in (
        "server_samples", "book_downloads", "traffic_errors", "traffic_people", "traffic_hours",
    ):
        op.drop_table(table)
