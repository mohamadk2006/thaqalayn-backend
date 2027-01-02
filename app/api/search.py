"""GET /api/search — full-library Arabic search."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.schemas.catalog import PageEnvelope
from app.schemas.meaning import MeaningOut
from app.schemas.search import NearOut, SearchHit
from app.services import auth_service as auth
from app.services import meaning_search, near_search, search_service

router = APIRouter(tags=["search"])


@router.get("/search", response_model=PageEnvelope[SearchHit])
async def search(
    q: str = Query(..., min_length=1, description="Arabic search query"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    subject: list[str] | None = Query(None, description="One or more subject category IDs"),
    library: list[int] | None = Query(None, description="One or more library IDs"),
    language: list[str] | None = Query(None, description="One or more language codes"),
    author: list[int] | None = Query(None, description="One or more author IDs"),
    authorName: list[str] | None = Query(
        None, description="One or more author names (use when the ID isn't known)"
    ),
    work: list[int] | None = Query(
        None,
        description="Work IDs searched in addition to what the other filters select: "
                    "(all the other filters together) OR work. With no other filter, only "
                    "these works."),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> PageEnvelope[SearchHit]:
    items, total = await search_service.search(
        session, query=q, page=page, limit=limit, books_root=settings.books_root,
        subject_ids=subject, library_ids=library, languages=language,
        author_ids=author, author_names=authorName, work_ids=work,
    )
    return PageEnvelope(page=page, limit=limit, total=total, items=items)


@router.get("/search/meaning", response_model=MeaningOut)
async def search_by_meaning(
    request: Request,
    q: str = Query(
        ..., min_length=2, max_length=500, description="A question or a topic, in words"
    ),
    limit: int = Query(20, ge=1, le=100),
    bookId: list[int] | None = Query(None, max_length=50, description="Only these books"),
    subject: list[str] | None = Query(None, description="One or more subject category IDs"),
    library: list[int] | None = Query(None, description="One or more library IDs"),
    language: list[str] | None = Query(None, description="One or more language codes"),
    author: list[int] | None = Query(None, description="One or more author IDs"),
    authorName: list[str] | None = Query(None, description="One or more author names"),
    work: list[int] | None = Query(
        None, description="Work IDs searched in addition to what the other filters select"
    ),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Passages of the library closest in meaning to `q` (not the same words): each with its
    book, author, page and text. No AI-written answer; for that see POST /api/chat.

    Takes the same filters as GET /api/search (subject, library, language, author, authorName,
    work), combined the same way; `bookId` narrows the result further to those books."""
    try:
        meaning_search.allow(auth.client_ip(request) or "unknown")
    except meaning_search.TooManySearches:
        return JSONResponse(
            {"code": "too_fast", "detail": "عمليات بحث كثيرة، انتظر دقيقة."},
            status_code=429,
            headers={"Retry-After": "60"},
        )
    books = await search_service.filtered_book_ids(
        session, subject_ids=subject, library_ids=library, languages=language,
        author_ids=author, author_names=authorName, work_ids=work,
    )
    if bookId:
        books = sorted(set(bookId) & set(books)) if books is not None else sorted(set(bookId))
    if books is not None and not books:
        return MeaningOut(query=q.strip(), items=[])
    if not (settings.qdrant_api_key and settings.embedder_url):
        return JSONResponse({"detail": "البحث بالمعنى غير مفعّل على هذا الخادم."}, status_code=503)
    try:
        items = await meaning_search.search(
            session, settings, q.strip(), limit, [str(b) for b in books] if books else None
        )
    except RuntimeError:
        return JSONResponse({"detail": "تعذّر البحث الآن، حاول مرة أخرى."}, status_code=502)
    return MeaningOut(query=q.strip(), items=items)


# An answer that says nothing lasting about the query: no cache may keep it. The proxy's cache
# (api-cache) ignores Cache-Control but obeys X-Accel-Expires.
_NEVER_CACHED = {"Cache-Control": "no-store", "X-Accel-Expires": "0"}
_LASTING = ("ok", "none", "too_common")


async def _client_left(request: Request) -> None:
    # A cancellation that arrives while the middleware hands over a message is lost inside it
    # (anyio's task group), and the next receive() would wait for ever: hence cancelling().
    me = asyncio.current_task()
    while not me.cancelling() and (await request.receive())["type"] != "http.disconnect":
        pass


@router.get("/search/near", response_model=NearOut)
async def search_near(
    request: Request,
    q: str = Query(..., min_length=1, max_length=300, description="The same text as /search"),
    limit: int = Query(20, ge=1, le=50),
    distance: Literal["3", "10", "20"] = Query(
        "10", description="Words apart at the most; no meaning for one word"),
    subject: list[str] | None = Query(None, description="One or more subject category IDs"),
    library: list[int] | None = Query(None, description="One or more library IDs"),
    language: list[str] | None = Query(None, description="One or more language codes"),
    author: list[int] | None = Query(None, description="One or more author IDs"),
    authorName: list[str] | None = Query(None, description="One or more author names"),
    work: list[int] | None = Query(
        None, description="Work IDs searched in addition to what the other filters select"
    ),
    settings: Settings = Depends(get_settings),
):
    """«نتائج قريبة»: pages without the exact phrase, where its words come with attached
    letters (والصبر, للصبر) or near each other in any order. Asked for after GET /api/search,
    with the same filters. See docs/near_search_api.md for every `status`."""
    if not settings.near_search:
        return JSONResponse({"status": "off", "items": []}, headers=_NEVER_CACHED)
    try:
        near_search.allow(auth.client_ip(request) or "unknown")
    except near_search.TooManySearches:
        return JSONResponse(
            {"code": "too_fast", "detail": "عمليات بحث كثيرة، انتظر دقيقة."},
            status_code=429,
            headers={"Retry-After": "60", **_NEVER_CACHED},
        )
    # A plain endpoint runs on after its client has left; this one must not, or a user who
    # types on would leave a search of up to four seconds behind for every letter. Cancelling
    # the task cancels its database query too.
    work_task = asyncio.create_task(near_search.search(
        query=q, limit=limit, distance=int(distance), books_root=settings.books_root,
        filters={"subject_ids": subject, "library_ids": library, "languages": language,
                 "author_ids": author, "author_names": authorName, "work_ids": work}))
    left = asyncio.create_task(_client_left(request))
    try:
        await asyncio.wait({work_task, left}, return_when=asyncio.FIRST_COMPLETED)
        if not work_task.done():
            return Response(status_code=499)  # nobody reads it
        status, items = work_task.result()
    finally:
        for task in (work_task, left):
            task.cancel()
        # Waits for the search to have let go of its connection; not for `left`, which holds
        # nothing and ends with the request at the latest.
        await asyncio.gather(work_task, return_exceptions=True)
    return JSONResponse(
        NearOut(status=status, items=items).model_dump(),
        headers=None if status in _LASTING else _NEVER_CACHED,
    )
