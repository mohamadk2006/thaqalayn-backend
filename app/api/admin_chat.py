"""The admin panel's picture of the chatbot: /admin/chat, and the JSON it reloads.

Same login as the rest of the panel; one self-contained HTML file, like /admin/stats.
"""

from __future__ import annotations

import datetime as dt
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin import _require_admin
from app.config import Settings, get_settings
from app.db import get_session
from app.services import chat_flow

router = APIRouter(prefix="/admin/chat", tags=["admin"], dependencies=[Depends(_require_admin)])
_PAGE = Path(__file__).with_name("admin_chat.html")
_PRIVATE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}
HOURS = {"day": 24, "week": 168}


@router.get("", response_class=HTMLResponse)
async def page() -> HTMLResponse:
    return HTMLResponse(_PAGE.read_text(encoding="utf-8"), headers=_PRIVATE)


@router.get("/data")
async def data(
    response: Response,
    span: Literal["day", "week"] = "day",
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers.update(_PRIVATE)
    numbers = await chat_flow.overview(session, settings, HOURS[span])
    return {"at": dt.datetime.now(dt.UTC), **numbers}


@router.get("/runs/{request_id}")
async def run(
    request_id: int, response: Response, session: AsyncSession = Depends(get_session)
) -> dict:
    response.headers.update(_PRIVATE)
    found = await chat_flow.run(session, request_id)
    if found is None:
        raise HTTPException(404, "No such question")
    return found


@router.get("/chats")
async def chats(
    response: Response,
    span: Literal["day", "week"] = "day",
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    response.headers.update(_PRIVATE)
    return await chat_flow.chats(session, HOURS[span])


@router.get("/chats/{conversation_id}")
async def chat(
    conversation_id: uuid.UUID, response: Response, session: AsyncSession = Depends(get_session)
) -> list[dict]:
    response.headers.update(_PRIVATE)
    turns = await chat_flow.chat(session, conversation_id)
    if turns is None:
        raise HTTPException(404, "No such chat")
    return turns
