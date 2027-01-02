"""Response schema for GET /api/search.

Per the project brief: book, chapter/section, page, snippet, and relevance -- not just
"book X contains this phrase." Field names match the conventions already established in
catalog.py (bookId/workId as strings, workTitle alongside title) so the client's
existing decoding patterns extend to search results without a separate contract.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.schemas.catalog import LibraryOut, PageEnvelope, SubjectOut


class SearchHit(BaseModel):
    bookId: str
    workId: str
    workTitle: str
    title: str
    author: str
    volume: int | None
    subjects: list[SubjectOut]  # a work may belong to more than one of the 39 categories
    libraries: list[LibraryOut]  # independent of subjects -- see app.models.library.Library
    sectionTitle: str | None  # None when the source has no headings at all
    # A string, not an int: v2 page numbers include front matter's "0.1".."0.n" labels
    # and are not guaranteed unique within a book — see Page in app/models/library.py.
    page: str
    # Position of the page within the book -- what GET /api/books/{id}/pages/{sequence}
    # is keyed by (the label above isn't unique).
    pageSequence: int
    snippet: str
    # Character offsets into `snippet` (not into the full page), matching the
    # ReaderHighlight/matchRange convention the client's own local search already uses --
    # so the same highlighting code path can render either result type. Both null when
    # the regex-based original-text locator couldn't confirm a position (rare
    # tokenization divergence from the SQL side); the snippet itself is still shown,
    # just unhighlighted.
    matchStart: int | None
    matchEnd: int | None
    score: float


class TocHit(BaseModel):
    """One chapter heading matched by GET /api/toc/search. Field names follow SearchHit
    (bookId/workId as strings, page + pageSequence) so the client's decoding carries over;
    the sequence is what GET /api/books/{id}/pages/{sequence} and the downloaded JSON's
    pages are keyed by, the label is only what is printed."""

    bookId: str
    workId: str
    workTitle: str
    title: str
    author: str
    volume: int | None
    heading: str
    tocId: str  # the heading's id in the book JSON's toc[] ("toc-00004")
    order: int  # 1-based position in that book's toc[]
    page: str
    pageSequence: int | None


class TocSearchResponse(PageEnvelope[TocHit]):
    # A very common word ("باب") matches hundreds of thousands of headings. Only the first
    # _CANDIDATE_CAP matches are ranked, and `total` counts just those -- `capped` says
    # the real number is larger. Narrow the query (or add a filter) to see the rest.
    capped: bool


class MatchRange(BaseModel):
    start: int
    end: int


class NearHit(BaseModel):
    """One page of GET /api/search/near: a SearchHit with several highlighted words instead
    of one phrase. `matches` are character offsets into `snippet`, counted like
    SearchHit.matchStart/matchEnd, in reading order."""

    bookId: str
    workId: str
    workTitle: str
    title: str
    author: str
    volume: int | None
    subjects: list[SubjectOut]
    libraries: list[LibraryOut]
    sectionTitle: str | None
    page: str
    pageSequence: int
    snippet: str
    matches: list[MatchRange]


class NearOut(BaseModel):
    status: Literal["ok", "partial", "none", "too_common", "timeout", "busy", "off"]
    items: list[NearHit]
