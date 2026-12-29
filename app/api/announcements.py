"""GET /api/announcements: what the app shows when it is opened (docs/announcements_api.md)."""

from __future__ import annotations

import datetime as dt
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.services import announcements

router = APIRouter(tags=["announcements"])


def _utc(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@router.get("/announcements")
async def get_announcements(
    response: Response,
    platform: Literal["ios", "android", "web"],
    version: str | None = Query(None, max_length=32),
    since: dt.datetime | None = Query(None, description="the saved newBooksCursor"),
    language: Literal["ar", "fa", "en"] = "ar",
    authorization: str | None = Header(None),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """No sign-in needed; a signed-in app also gets the alerts being tested on its account."""
    response.headers["Cache-Control"] = "no-store"
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=dt.UTC)
    shown = await announcements.current(session, platform, version, authorization)
    cursor, books = await announcements.new_books(session, platform, since, language)
    return {
        "announcements": [
            {
                "id": str(a.id),
                "type": a.kind,
                "title": a.title,
                "body": a.body,
                "button": {"text": a.button_text, "url": a.button_url} if a.button_url else None,
                "required": a.required,
            }
            for a in shown
        ],
        "newBooks": books,
        "newBooksCursor": _utc(cursor),
    }
