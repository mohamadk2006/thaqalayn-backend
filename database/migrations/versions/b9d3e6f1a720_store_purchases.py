"""Subscriptions bought in the stores (store_purchases) and the stores' health (store_health)

Revision ID: b9d3e6f1a720
Revises: a5e7c2d94b18
Create Date: 2026-12-31

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b9d3e6f1a720"
down_revision: str | Sequence[str] | None = "a5e7c2d94b18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    when = sa.DateTime(timezone=True)
    op.create_table(
        "store_purchases",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("store", sa.Text(), nullable=False),
        sa.Column("environment", sa.Text(), nullable=False),
        sa.Column("product_id", sa.Text(), nullable=False),
        sa.Column("purchase_id", sa.Text(), nullable=False),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "grant_id", sa.BigInteger(), sa.ForeignKey("plan_grants.id", ondelete="SET NULL")
        ),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("expires_at", when),
        sa.Column("auto_renew", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("acknowledged", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("revoked_at", when),
        sa.Column("revoked_order", sa.Text()),
        sa.Column("last_event", sa.Text()),
        sa.Column("last_event_at", when),
        sa.Column("checked_at", when),
        sa.Column("created_at", when, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("store", "purchase_id", name="uq_store_purchases_purchase"),
        sa.CheckConstraint(
            "environment IN ('production','sandbox')", name="ck_store_purchases_environment"
        ),
    )
    op.create_index("ix_store_purchases_user", "store_purchases", ["user_id"])
    op.create_index("ix_store_purchases_status", "store_purchases", ["status", "checked_at"])
    op.create_table(
        "store_health",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text()),
        sa.Column("last_error_at", when),
        sa.Column("last_ok_at", when),
    )


def downgrade() -> None:
    op.drop_table("store_health")
    op.drop_table("store_purchases")
