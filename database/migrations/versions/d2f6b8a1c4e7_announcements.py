"""Alerts shown inside the apps (/admin/announcements)

Revision ID: d2f6b8a1c4e7
Revises: c8d4f1a6e3b2
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d2f6b8a1c4e7"
down_revision: str | Sequence[str] | None = "c8d4f1a6e3b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "announcements",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("button_text", sa.Text()),
        sa.Column("button_url", sa.Text()),
        sa.Column("platforms", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("below_version", sa.Text()),
        sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("test_email", sa.Text()),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.CheckConstraint("kind IN ('message','update','new_books')", name="ck_announcements_kind"),
        sa.CheckConstraint(
            "kind <> 'update' OR (below_version IS NOT NULL AND button_url IS NOT NULL)",
            name="ck_announcements_update",
        ),
    )
    op.create_index(
        "uq_announcements_new_books", "announcements", ["kind"], unique=True,
        postgresql_where=sa.text("kind = 'new_books'"),
    )
    # the automatic new-books alert starts switched on, everywhere
    op.execute(
        "INSERT INTO announcements (kind, platforms) VALUES ('new_books', '{ios,android,web}')"
    )


def downgrade() -> None:
    op.drop_table("announcements")
