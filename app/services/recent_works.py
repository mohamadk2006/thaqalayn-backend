"""The works lately added to the library: for GET /api/works/recent and the new-books alert.

A book is "added" when push_service.scan_books first sees it published (every 10 minutes).
The library as it was when that record began is dated 1970, so it never counts as added.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Volumes of one new work may be published one after another: a work counts as new while its
# newest volume came within this time of its first.
SAME_ADDITION = dt.timedelta(days=1)

_ADDED = """
    WITH added AS (
        SELECT b.work_id, max(v.first_seen_at) AS added_at
        FROM push_book_versions v JOIN books b ON b.id = v.book_id
        WHERE v.first_seen_at > :since AND v.first_seen_at <= :until AND b.is_published
        GROUP BY b.work_id
    )"""


async def recent(
    session: AsyncSession, since: dt.datetime, until: dt.datetime, limit: int, offset: int = 0
) -> tuple[list, int]:
    """(works with a book published in (since, until], newest first; how many in all)."""
    span = {"since": since, "until": until}
    rows = (
        await session.execute(
            text(_ADDED + """
                SELECT w.id, w.title, a.name AS author, w.language_code AS language,
                       w.volume_count, added.added_at, count(*) OVER () AS total,
                       (SELECT min(v.first_seen_at) FROM books b
                        JOIN push_book_versions v ON v.book_id = b.id
                        WHERE b.work_id = w.id) >= added.added_at - CAST(:same AS interval)
                       AS is_new
                FROM added JOIN works w ON w.id = added.work_id
                LEFT JOIN authors a ON a.id = w.author_id
                ORDER BY added.added_at DESC, w.id DESC LIMIT :limit OFFSET :offset"""),
            {**span, "same": SAME_ADDITION, "limit": limit, "offset": offset},
        )
    ).all()
    if rows or not offset:
        return list(rows), rows[0].total if rows else 0
    # a page after the last one: still tell how many there are
    return [], await session.scalar(text(_ADDED + " SELECT count(*) FROM added"), span)
