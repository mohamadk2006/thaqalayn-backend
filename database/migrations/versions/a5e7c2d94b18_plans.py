"""Paid plans (plan_grants), and what each chat request was for (chat_requests.feature)

Revision ID: a5e7c2d94b18
Revises: d2f6b8a1c4e7
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a5e7c2d94b18"
down_revision: str | Sequence[str] | None = "d2f6b8a1c4e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "plan_grants",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("plan", sa.Text(), nullable=False, server_default="plus"),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("note", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.CheckConstraint("plan IN ('plus')", name="ck_plan_grants_plan"),
        sa.CheckConstraint("source IN ('manual','apple','google')", name="ck_plan_grants_source"),
    )
    op.create_index("ix_plan_grants_user", "plan_grants", ["user_id", "ends_at"])
    op.add_column(
        "chat_requests",
        sa.Column("feature", sa.Text(), nullable=False, server_default="question"),
    )


def downgrade() -> None:
    op.drop_column("chat_requests", "feature")
    op.drop_table("plan_grants")
