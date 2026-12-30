"""GET /api/catalog/version and GET /api/books/changes — let an app cheaply learn what
changed in the catalog and fetch only that.

Registered before the books router: `/books/changes` would otherwise be captured by
`/books/{book_id}`.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.conditional import json_or_304
from app.config import Settings, get_settings
from app.db import get_session
from app.services import catalog_sync_service
from app.services.response_cache import TTLCache, missing

router = APIRouter(tags=["catalog-sync"])

_version_cache = TTLCache(maxsize=1)


@router.get("/catalog/version")
async def catalog_version(
    request: Request,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Called once per app launch, so it stays small. The body's ETag lets an unchanged
    catalog cost the app a 304 and no body at all. Reused for a short time: an older version
    only makes an app see a change a little later, never miss it."""
    body = _version_cache.get("version")
    if missing(body):
        body = await catalog_sync_service.get_versions(session)
        _version_cache.set("version", body, settings.catalog_cache_seconds)
    return json_or_304(request, body)


@router.get("/books/changes")
async def books_changes(
    since: str | None = Query(None, description="The cursor from the previous response"),
    limit: int = Query(500, ge=1, le=1000),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    body = await catalog_sync_service.get_changes(session, since, limit)
    return JSONResponse(body, headers={"Cache-Control": "no-store"})
