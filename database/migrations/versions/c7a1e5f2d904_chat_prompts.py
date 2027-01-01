"""chat_prompts: what the chatbot's models were sent, kept a few days for /admin/chat

Revision ID: c7a1e5f2d904
Revises: b9d3e6f1a720
Create Date: 2027-01-01

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c7a1e5f2d904"
down_revision: str | Sequence[str] | None = "b9d3e6f1a720"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_prompts",
        sa.Column(
            "request_id",
            sa.BigInteger(),
            sa.ForeignKey("chat_requests.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("prompts", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_chat_prompts_created", "chat_prompts", ["created_at"])


def downgrade() -> None:
    op.drop_table("chat_prompts")
