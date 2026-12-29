"""What an app shows when it is opened: the alerts written on /admin/announcements and the
automatic one about books added since the app last told its user (docs/announcements_api.md).

The server keeps nothing about who saw what: the app remembers the ids it has shown and the
time (`cursor`) up to which its user knows the new books.
"""

from __future__ import annotations

import datetime as dt
import re

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.models.announcement import Announcement
from app.services import auth_service

VERSION = re.compile(r"\d{1,5}(\.\d{1,5}){0,3}")
NEW_BOOKS_EVERY = dt.timedelta(hours=20)  # at most one new-books alert a day
NEW_BOOKS_BACK = dt.timedelta(days=30)  # someone away for longer hears of the last 30 days
SETTLE = dt.timedelta(minutes=1)  # books recorded by a transaction still open are not skipped
WORKS_LISTED = 20


def version_key(version: str | None) -> tuple[int, ...] | None:
    """(1, 4, 0, 0) for "1.4"; None when it is not a version."""
    if not version or not VERSION.fullmatch(version.strip()):
        return None
    parts = [int(p) for p in version.strip().split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def is_below(version: str | None, limit: str | None) -> bool:
    """An unknown version is never asked to update."""
    have, need = version_key(version), version_key(limit)
    return have is not None and need is not None and have < need


async def current(
    session: AsyncSession, platform: str, version: str | None, authorization: str | None
) -> list[Announcement]:
    """The alerts for this app now: required updates first, then the newest."""
    now = func.now()
    rows = (
        await session.scalars(
            select(Announcement)
            .where(
                Announcement.kind != "new_books",
                Announcement.active,
                Announcement.platforms.contains([platform]),
                Announcement.starts_at <= now,
                or_(Announcement.ends_at.is_(None), Announcement.ends_at > now),
            )
            .order_by(Announcement.required.desc(), Announcement.id.desc())
        )
    ).all()
    rows = [a for a in rows if a.kind != "update" or is_below(version, a.below_version)]
    if any(a.test_email for a in rows):
        email = await _email(session, authorization)
        rows = [a for a in rows if a.test_email in (None, email)]
    return rows


async def _email(session: AsyncSession, authorization: str | None) -> str:
    """The signed-in account, or "": an ended login must not cost the user the other alerts."""
    try:
        return (await auth_service.caller(session, authorization)).user.email
    except ApiError:
        return ""


def new_books_title(n: int, language: str) -> str:
    if language == "en":
        return "A new book in the library" if n == 1 else f"{n} new books in the library"
    if language == "fa":
        return "کتاب جدید در کتابخانه" if n == 1 else f"{n} کتاب جدید در کتابخانه"
    if n == 1:
        return "أُضيف كتاب جديد إلى المكتبة"
    if n == 2:
        return "أُضيف كتابان جديدان إلى المكتبة"
    if 3 <= n % 100 <= 10:
        return f"أُضيفت {n} كتب جديدة إلى المكتبة"
    return f"أُضيف {n} {'كتاباً جديداً' if n % 100 > 10 else 'كتاب جديد'} إلى المكتبة"


async def works_added(session: AsyncSession, since: dt.datetime, until: dt.datetime) -> list:
    """Works with a book published in (since, until], newest first. push_service.scan_books
    records when each book was first seen; the whole library at the start counts as old."""
    return (
        await session.execute(
            text("""
                SELECT w.id, w.title, a.name AS author, count(*) OVER () AS total
                FROM (SELECT b.work_id, max(v.first_seen_at) AS added
                      FROM push_book_versions v JOIN books b ON b.id = v.book_id
                      WHERE v.first_seen_at > :since AND v.first_seen_at <= :until
                        AND b.is_published
                      GROUP BY b.work_id) n
                JOIN works w ON w.id = n.work_id LEFT JOIN authors a ON a.id = w.author_id
                ORDER BY n.added DESC, w.id DESC LIMIT :n"""),
            {"since": since, "until": until, "n": WORKS_LISTED},
        )
    ).all()


async def new_books(
    session: AsyncSession, platform: str, since: dt.datetime | None, language: str
) -> tuple[dt.datetime, dict | None]:
    """(cursor, the new-books alert or None). Without `since` (a first opening) there is only
    the cursor: whoever has just installed the app is not told about earlier books."""
    now = await session.scalar(select(func.now()))
    cursor = now - SETTLE
    if since is None or now - since < NEW_BOOKS_EVERY:
        return cursor, None
    on = await session.scalar(
        select(Announcement.id).where(
            Announcement.kind == "new_books",
            Announcement.active,
            Announcement.platforms.contains([platform]),
        )
    )
    works = await works_added(session, max(since, now - NEW_BOOKS_BACK), cursor) if on else []
    if not works:
        return cursor, None
    return cursor, {
        "title": new_books_title(works[0].total, language),
        "count": works[0].total,
        "works": [
            {"workId": str(w.id), "title": w.title, "author": w.author or ""} for w in works
        ],
    }
