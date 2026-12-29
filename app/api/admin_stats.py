"""The admin panel's live statistics page: /admin/stats, and the JSON it reloads.

Same login as the rest of the panel. The page is one self-contained HTML file next to this
one; it asks for the numbers every 30 seconds while it is visible.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin import _require_admin
from app.config import Settings, get_settings
from app.db import get_session
from app.services import admin_stats, email_delivery

router = APIRouter(
    prefix="/admin/stats", tags=["admin"], dependencies=[Depends(_require_admin)]
)
_PAGE = Path(__file__).with_name("admin_stats.html")
_PRIVATE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}


@router.get("", response_class=HTMLResponse)
async def page() -> HTMLResponse:
    return HTMLResponse(_PAGE.read_text(encoding="utf-8"), headers=_PRIVATE)


@router.get("/data")
async def data(
    response: Response,
    tz: str | None = None,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers.update(_PRIVATE)
    numbers = await admin_stats.overview(session, settings, admin_stats.valid_tz(tz))
    return {"at": dt.datetime.now(dt.UTC), **numbers}


@router.get("/traffic")
async def traffic(
    response: Response, tz: str | None = None, session: AsyncSession = Depends(get_session)
) -> dict:
    response.headers.update(_PRIVATE)
    return await admin_stats.traffic(session, admin_stats.valid_tz(tz))


@router.get("/delivery")
async def delivery(response: Response, settings: Settings = Depends(get_settings)) -> dict:
    response.headers.update(_PRIVATE)
    return await email_delivery.delivery(settings)


@router.get("/users")
async def users(
    response: Response,
    q: str = Query("", max_length=200),
    sort: str = "newest",
    page: int = Query(1, ge=1, le=100_000),
    session: AsyncSession = Depends(get_session),
) -> dict:
    response.headers.update(_PRIVATE)
    return await admin_stats.users(session, q, sort, page)


@router.get("/unfinished")
async def unfinished(
    response: Response,
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1, le=100_000),
    session: AsyncSession = Depends(get_session),
) -> dict:
    response.headers.update(_PRIVATE)
    return await admin_stats.unfinished(session, q, page)
