"""Request and response of POST /api/hadith/sources (تخريج الحديث)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class HadithSourcesIn(BaseModel):
    text: str = Field(
        ..., min_length=10, max_length=2000
    )  # the hadith, with or without its chain of narrators
    sect: Literal["shia", "sunni"] | None = None  # only Shia or only Sunni books


class HadithPlace(BaseModel):
    bookId: str
    edition: str  # the edition's full title («الكافي ( دار الحديث )»)
    volume: str | int | None = None
    page: str  # the printed page label
    sequence: int  # GET /api/books/{bookId}/pages/{sequence}
    score: float  # share of the hadith's wording found on the page (0..1)
    inFootnote: bool = False  # the hadith is in the page's footnotes, not the book's own text
    foundBy: list[str]  # "words" (exact phrases), "meaning" (vector search)
    snippet: str  # the page around the match
    matchStart: int | None = None  # where the first matched phrase is in `snippet`
    matchEnd: int | None = None
    chain: str | None = (
        None  # the chain of narrators the book gives it («عن أبي عبد الله عليه السلام قال :»)
    )


class HadithEdition(BaseModel):
    workId: int
    title: str


class HadithSource(BaseModel):
    title: str  # the book, without its edition («الكافي»)
    author: str | None = None
    deathYear: int | None = None  # hijri, for sorting; a century counts as its middle
    deathLabel: str | None = None  # as the catalogue gives it («329 هـ», «قرن 7»)
    role: Literal[
        "hadith", "commentary", "other"
    ]  # a hadith collection, a شرح/حاشية, or another book
    # early: a hadith collection, author died by 500 AH; collection: a later one (or no date);
    # quotation: any other book; footnote: only in the book's footnotes (mostly its editor's)
    group: Literal["early", "collection", "commentary", "quotation", "footnote"]
    sect: Literal["shia", "sunni"] | None = None
    match: Literal["full", "partial"]  # بلفظه أو نحوه / بعضه أو بمعناه
    score: float  # the best page's score (footnotes count only if it is nowhere else)
    editions: list[HadithEdition]
    placeCount: int  # pages found in this book (up to 10 are listed)
    places: list[HadithPlace]


class HadithSourcesOut(BaseModel):
    chain: str | None = None  # the chain of narrators taken off the text before searching
    searched: str  # the text searched (without its chain)
    phrases: list[str]  # the exact phrases searched
    pagesChecked: int
    complete: bool  # false when a phrase search ran out of time
    groups: dict[str, int]  # how many sources in each group
    # by group (early, collection, commentary, quotation, footnote), then oldest author
    # first; no death year, last in its group
    sources: list[HadithSource]
    timings: dict[str, int]
