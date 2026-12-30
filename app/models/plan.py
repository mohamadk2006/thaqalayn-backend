"""Paid plans: which user has "plus", until when, and where it came from.

A user without a grant in force is on the free plan. What each plan allows is in the
settings (CHAT_*), read by app/services/chat_limits.py.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class PlanGrant(Base):
    __tablename__ = "plan_grants"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    plan: Mapped[str] = mapped_column(Text, nullable=False, server_default="plus")
    # "manual": given in the admin panel. "apple" and "google": bought in a store.
    source: Mapped[str] = mapped_column(Text, nullable=False)
    starts_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ends_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("plan IN ('plus')", name="ck_plan_grants_plan"),
        CheckConstraint("source IN ('manual','apple','google')", name="ck_plan_grants_source"),
        Index("ix_plan_grants_user", "user_id", "ends_at"),
    )
