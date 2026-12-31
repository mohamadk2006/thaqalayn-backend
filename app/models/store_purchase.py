"""Subscriptions bought in a store, and how the talk with each store is going.

`plan_grants` stays the only thing that decides who has plus; a purchase points to the grant it
pays for now (app/services/store/purchases.py keeps the two in step).
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class StorePurchase(Base):
    __tablename__ = "store_purchases"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    store: Mapped[str] = mapped_column(Text, nullable=False)  # apple | google (later: paddle)
    environment: Mapped[str] = mapped_column(Text, nullable=False)  # production | sandbox
    product_id: Mapped[str] = mapped_column(Text, nullable=False)
    # Apple's original transaction id, Google's purchase token: the same for every renewal
    purchase_id: Mapped[str] = mapped_column(Text, nullable=False)
    # Empty when the account was deleted, or when no account is known yet
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    # The unbroken period of plus it pays for now; a new one after a gap or a refund
    grant_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("plan_grants.id", ondelete="SET NULL")
    )
    # pending | active | grace | hold | paused | expired | revoked | replaced
    status: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))  # paid until
    auto_renew: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    acknowledged: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_order: Mapped[str | None] = mapped_column(Text)  # the refunded payment (Google)
    last_event: Mapped[str | None] = mapped_column(Text)  # the last notification's type
    last_event_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("store", "purchase_id", name="uq_store_purchases_purchase"),
        CheckConstraint(
            "environment IN ('production','sandbox')", name="ck_store_purchases_environment"
        ),
        Index("ix_store_purchases_user", "user_id"),
        Index("ix_store_purchases_status", "status", "checked_at"),
    )


class StoreHealth(Base):
    """Failures in a row of each part of the talk with the stores ("apple-checks",
    "google-notifications", ...); the server's watchdog reads it (tools/monitor/watchdog.sh)."""

    __tablename__ = "store_health"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)  # never a key, a token or a receipt
    last_error_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_ok_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
