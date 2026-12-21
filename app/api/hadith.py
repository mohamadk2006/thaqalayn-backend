"""POST /api/hadith/sources -- the books that narrate a hadith (تخريج الحديث), oldest first.

Signing in is required (401 token_expired). A user may ask HADITH_PER_MINUTE times a minute
(429 rate_limited): each request reads a few hundred pages. Too short a text is 422
text_too_short. See app/services/hadith_sources.py for how the sources are found.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.config import Settings, get_settings
from app.db import get_session
from app.schemas.hadith import HadithSourcesIn, HadithSourcesOut
from app.services import auth_service as auth
from app.services import hadith_sources

router = APIRouter(tags=["hadith"])

HADITH_PER_MINUTE = 4
_recent: dict[str, deque] = defaultdict(deque)  # user -> times of their last requests (this process)


def _throttle(user: str) -> None:
    now = time.monotonic()
    times = _recent[user]
    while times and now - times[0] > 60:
        times.popleft()
    if len(times) >= HADITH_PER_MINUTE:
        raise ApiError(429, "rate_limited", retry_after=int(60 - (now - times[0])) + 1)
    times.append(now)


@router.post("/hadith/sources", response_model=HadithSourcesOut)
async def hadith_sources_endpoint(
    body: HadithSourcesIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    authorization: str | None = Header(default=None),
) -> dict:
    user = (await auth.caller(session, authorization)).user.id
    _throttle(str(user))
    try:
        return await hadith_sources.find_sources(settings, body.text, body.sect)
    except hadith_sources.TooShort:
        raise ApiError(422, "text_too_short") from None
