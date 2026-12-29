"""Alerts the apps show when they are opened, written on /admin/announcements."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, Index, Text, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

KINDS = ("message", "update", "new_books")
PLATFORMS = ("ios", "android", "web")


class Announcement(Base):
    """`message`: a title and a text; `update`: asks versions below `below_version` to update;
    `new_books`: one row, the switch of the automatic alert about books added to the library."""

    __tablename__ = "announcements"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    button_text: Mapped[str | None] = mapped_column(Text)
    button_url: Mapped[str | None] = mapped_column(Text)
    platforms: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    below_version: Mapped[str | None] = mapped_column(Text)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    test_email: Mapped[str | None] = mapped_column(Text)  # shown to this account only
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    starts_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ends_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("kind IN ('message','update','new_books')", name="ck_announcements_kind"),
        CheckConstraint(
            "kind <> 'update' OR (below_version IS NOT NULL AND button_url IS NOT NULL)",
            name="ck_announcements_update",
        ),
        Index(
            "uq_announcements_new_books", "kind", unique=True,
            postgresql_where=text("kind = 'new_books'"),
        ),
    )  # fmt: skip
