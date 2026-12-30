"""GET /api/works, /api/works/{id}."""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.conditional import json_or_304
from app.config import Settings, get_settings
from app.db import get_session
from app.schemas.catalog import PageEnvelope, WorkDetailOut, WorkOut
from app.services import catalog_service, recent_works
from app.services.response_cache import TTLCache, missing

router = APIRouter(tags=["works"])

_cache = TTLCache(maxsize=5000)


@router.get("/works", response_model=PageEnvelope[WorkOut])
async def list_works(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    subject: str | None = None,
    library: int | None = None,
    language: str | None = None,
    author: int | None = None,
    featured: bool | None = None,
    q: str | None = Query(None, max_length=200, description="Search titles and author names"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> PageEnvelope[WorkOut]:
    key = ("list", page, limit, subject, library, language, author, featured, q)
    cached = _cache.get(key)
    if not missing(cached):
        return cached
    items, total = await catalog_service.list_works(
        session, page=page, limit=limit,
        subject_id=subject, library_id=library,
        language=language, author_id=author, featured=featured, q=q,
    )
    result = PageEnvelope(page=page, limit=limit, total=total, items=items)
    _cache.set(key, result, settings.catalog_cache_seconds)
    return result


# Before /works/{work_id}, which would take "recent" for an id.
@router.get("/works/recent")
async def list_recent_works(
    request: Request,
    page: int = Query(1, ge=1, le=100_000),
    limit: int = Query(50, ge=1, le=200),
    days: int = Query(90, ge=1, le=365),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Works that gained a book in the last `days`, newest first (docs/recent_works_api.md)."""
    key = ("recent", page, limit, days)
    cached = _cache.get(key)
    if not missing(cached):
        return json_or_304(request, cached)
    now = dt.datetime.now(dt.UTC)
    rows, total = await recent_works.recent(
        session, now - dt.timedelta(days=days), now, limit, (page - 1) * limit
    )
    items = [
        {
            "workId": str(w.id),
            "title": w.title,
            "author": w.author or "",
            "language": w.language,
            "volumeCount": w.volume_count,
            "addedAt": w.added_at.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "isNewWork": w.is_new,
        }
        for w in rows
    ]
    body = {"page": page, "limit": limit, "total": total, "items": items}
    _cache.set(key, body, settings.catalog_cache_seconds)
    return json_or_304(request, body)


@router.get("/works/{work_id}", response_model=WorkDetailOut)
async def get_work(
    work_id: int,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> WorkDetailOut:
    key = ("work", work_id)
    work = _cache.get(key)
    if missing(work):
        work = await catalog_service.get_work(session, work_id)
        _cache.set(key, work, settings.catalog_cache_seconds)
    if work is None:
        raise HTTPException(404, detail="work not found")
    return work
