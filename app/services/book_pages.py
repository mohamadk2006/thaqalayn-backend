"""The exact page a chatbot user cites ("كفاية الأصول صفحة 490 اشرحها لي", "الكافي ج2 ص222"):
found by its printed number and read from the book itself, with the pages around it.

Editions number their pages differently and a title can have several, so when the message also
quotes the page the edition whose page holds those words is taken.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.library import Author, Book, Page, Work
from app.services import book_finder
from app.services.arabic import find_original_match, normalize

MAX_WORKS = 6  # editions and namesakes of the title looked at
MAX_READ = 24  # pages read to compare with the quoted words
PAGE_CHARS = 6000  # of the page itself
AROUND_CHARS = 1500  # of the end of the page before and the start of the page after

# widen(): the page around a passage found by the search
WIDE_CHARS = 3600
BEFORE_CHARS = 500
AFTER_CHARS = 1000

# «الصفحة الأولى»: page 1 of most books is the cover, and nobody asks to have a title explained
OPENING_PAGES = 40  # the first pages looked through for the one where the text begins
TEXT_WORDS = 90  # fewer is a title, a blank page, a dedication
# What a publication page says; two of them make it one, three when it is long.
PUBLICATION = [
    normalize(w)
    for w in (
        "الطبعة", "الناشر", "ناشر", "حقوق", "ردمك", "شابك", "isbn", "الإيداع", "المطبعة", "مطبعة", "چاپ", "چاپخانه",
        "نام كتاب", "اسم الكتاب", "سرشناسه", "تاليف", "المؤلف", "انتشارات", "كتابخانه", "ص ب", "تلفون", "تيراژ", "فهرسة",
        "تحقيق", "ترجمة", "copyright", "reserved", "للنشر", "والتوزيع", "ه ق", "ه ش", "bp", "فهرستنويسى", "كتابنامه",
    )
]  # fmt: skip
PUBLICATION_WORDS = 330
LONG_PUBLICATION_WORDS = 600


@dataclass
class Found:
    passages: list[dict] = field(default_factory=list)  # the page, then the ones around it
    title: str | None = None  # the best title match, also when it has no such page
    pages: tuple[int, int] | None = None  # its first and last page, when they are known
    volumes: int = 1  # how many volumes of the title have a page of this number
    quoted: bool = False  # the message's words are on the page
    opening: bool = False  # page 1 holds no text: this is the page where the text begins


def _runs(text: str) -> set[tuple[str, ...]]:
    words = re.findall(r"[ء-ي0-9]+", normalize(text))
    return {tuple(words[i : i + 4]) for i in range(len(words) - 3)}


def _text(settings: Settings, book_id: int, sequence: int) -> str | None:
    from app.services.hadith_sources import page_parts

    parts = page_parts(settings, book_id, sequence)
    if parts is None:
        return None
    body, notes = parts
    return f"{body}\n\nالهامش:\n{notes}" if notes.strip() else body


def _choose(settings: Settings, rows: list, question: str) -> tuple[object, bool]:
    """(the row whose page holds most of the message's words, else the first; whether any does)."""
    asked = _runs(question)
    if len(asked) < 3:
        return rows[0], False
    shared = [
        len(asked & _runs(_text(settings, r.id, r.sequence) or "")) for r in rows[:MAX_READ]
    ]
    best = max(shared)
    return (rows[shared.index(best)], True) if best >= 3 else (rows[0], False)


def _is_text(page: str | None) -> bool:
    """Whether the page is part of the book's text: no title, blank or publication page."""
    words = normalize(page or "").split()
    if len(words) < TEXT_WORDS:
        return False
    said = f" {' '.join(words)} "
    signs = sum(f" {w} " in said for w in PUBLICATION)
    return signs < 2 or len(words) > (PUBLICATION_WORDS if signs == 2 else LONG_PUBLICATION_WORDS)


def _opening(settings: Settings, book_id: int, sequence: int) -> int | None:
    """The first page with text from this one on; None when there is none near."""
    for n in range(sequence, sequence + OPENING_PAGES):
        if _is_text(_text(settings, book_id, n)):
            return n
    return None


def _around(
    settings: Settings, row, author: str | None, labels: dict[int, str | None] | None = None
) -> list[dict]:
    """The page, the one before it and the one after it, as the chat's passages. `labels`: the
    printed numbers by sequence, when they are known."""
    out = []
    for step in (0, -1, 1):
        sequence = row.sequence + step
        text = _text(settings, row.id, sequence) if sequence > 0 else None
        if not (text or "").strip():
            continue
        if step == 0:
            text = text[:PAGE_CHARS]
        else:
            text = text[-AROUND_CHARS:] if step < 0 else text[:AROUND_CHARS]
        if labels is not None:
            label = labels.get(sequence)
        else:
            number = int(row.page_number) + step
            label = str(number) if number > 0 else None
        out.append(
            {
                "id": f"p:{row.id}:{sequence}",
                "bookId": str(row.id),
                "title": row.title,
                "author": author,
                "volume": row.volume,
                "page": label,
                "sequence": sequence,
                "text": text,
                "score": 0.0,
                "foundBy": "page",
            }
        )
    return out if out and out[0]["sequence"] == row.sequence else []


def _place(page: str, passage: str) -> int | None:
    """Where the passage begins on the page (its words, whatever the diacritics), or None."""
    words = passage.split()
    for at in (0, len(words) // 2):
        if probe := normalize(" ".join(words[at : at + 6])):
            if found := find_original_match(page, probe):
                return found.start()
    return None


def widen(settings: Settings, passages: list[dict]) -> None:
    """_widen, which an unreadable book must not stop: the passages alone can answer."""
    try:
        _widen(settings, passages)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("could not read the passages' pages", exc_info=True)


def _widen(settings: Settings, passages: list[dict]) -> None:
    """Gives each passage its whole page ("full"), with the end of the page before and the start
    of the page after: a passage is ~220 words cut anywhere, and the condition or the exception
    that matters may be just outside it. "text", which the app shows, stays as it was. One
    that is not found on its page (the book changed since it was indexed) is left alone."""
    have = {(str(p["bookId"]), p.get("sequence")) for p in passages}
    done = set()
    for p in passages:
        book, sequence = str(p["bookId"]), p.get("sequence")
        if p.get("kind") == "book" or p.get("foundBy") == "page" or not sequence:
            continue
        if (book, sequence) in done:  # two passages of one page: it is sent once
            continue
        page = _text(settings, int(book), sequence) or ""
        start = _place(page, p.get("text") or "")
        if start is None:
            continue
        done.add((book, sequence))
        if len(page) > WIDE_CHARS:
            page = page[max(0, start - WIDE_CHARS // 4) :][:WIDE_CHARS]
        parts = [page]
        if (book, sequence - 1) not in have and sequence > 1:
            if before := (_text(settings, int(book), sequence - 1) or "").strip():
                parts.insert(0, f"(آخر الصفحة السابقة) …{before[-BEFORE_CHARS:]}")
        if (book, sequence + 1) not in have:
            if after := (_text(settings, int(book), sequence + 1) or "").strip():
                parts.append(f"(أول الصفحة التالية) {after[:AFTER_CHARS]}…")
        p["full"] = "\n".join(parts)


@dataclass
class About:
    """The book a question is asked in, with the page the reader has open if it is about one."""

    id: int
    work_id: int
    title: str
    author: str | None
    volume: int | None
    sequence: int | None = None
    labels: dict[int, str] = field(default_factory=dict)  # sequence -> printed page number


async def locate(session: AsyncSession, book_id: int, sequence: int | None) -> About | None:
    """None when the library has no such (published) book or page."""
    row = (
        await session.execute(
            select(Book.id, Book.work_id, Work.title, Author.name, Book.volume)
            .join(Work, Work.id == Book.work_id)
            .outerjoin(Author, Author.id == Work.author_id)
            .where(Book.id == book_id, Book.is_published.is_(True))
        )
    ).first()
    if row is None:
        return None
    about = About(*row, sequence=sequence)
    if sequence is not None:
        near = Page.sequence.between(sequence - 1, sequence + 1)
        pages = select(Page.sequence, Page.page_number).where(Page.book_id == book_id, near)
        about.labels = {s: number for s, number in await session.execute(pages)}
        if sequence not in about.labels:
            return None
    return about


async def open_page(settings: Settings, about: About) -> list[dict]:
    """The open page and those around it; [] when it holds no text."""
    return await asyncio.to_thread(_around, settings, about, about.author, about.labels)


async def find(
    session: AsyncSession,
    settings: Settings,
    title: str,
    authors: list[str],
    volume: int | None,
    page: int,
    question: str,
) -> Found:
    work_ids = (await book_finder.titled(session, title, authors))[:MAX_WORKS]
    if not work_ids:
        return Found()
    rank = {w: i for i, w in enumerate(work_ids)}
    books = (
        await session.execute(
            select(
                Book.id, Book.work_id, Book.volume, Book.page_first, Book.page_last, Work.title,
                Author.name,
            )
            .join(Work, Work.id == Book.work_id)
            .outerjoin(Author, Author.id == Work.author_id)
            .where(Book.work_id.in_(work_ids), Book.is_published.is_(True))
        )
    ).all()  # fmt: skip
    books = sorted(books, key=lambda b: (rank[b.work_id], b.volume or 0, b.id))
    if volume:
        # a title of one volume carries no number
        books = [b for b in books if b.volume == volume or (volume == 1 and b.volume is None)]
    if not books:
        return Found()
    first = books[0]
    ends = (first.page_first, first.page_last)
    found = Found(title=first.title, pages=ends if all(ends) else None)
    by_id = {b.id: b for b in books}
    rows = (
        await session.execute(
            select(Page.book_id, Page.sequence)
            .where(
                Page.book_id.in_(by_id), Page.page_number == str(page), Page.page_type == "main"
            )
            .order_by(Page.sequence)
        )
    ).all()
    at: dict[int, int] = {}
    for book_id, sequence in rows:
        at.setdefault(book_id, sequence)
    held = [_Row(b, at[b.id], str(page)) for b in books if b.id in at]
    if page == 1 and not any(r.work_id == first.work_id for r in held):
        held.insert(0, _Row(first, 1, "1"))  # numbered from elsewhere: its first page all the same
    if not held:
        return found
    row, found.quoted = await asyncio.to_thread(_choose, settings, held, question)
    if not found.quoted and row.work_id != first.work_id:
        return found  # only a less likely book has such a page: say so rather than guess
    found.title = row.title
    found.volumes = sum(r.work_id == row.work_id for r in held)
    labels = None
    if page == 1 and not found.quoted:
        begins = await asyncio.to_thread(_opening, settings, row.id, row.sequence)
        if begins and (begins != row.sequence or row.id not in at):
            row.sequence, found.opening = begins, True
            near = Page.sequence.between(begins - 1, begins + 1)
            numbers = select(Page.sequence, Page.page_number).where(Page.book_id == row.id, near)
            # "0.9" is our own count of the pages before page 1: nothing printed on them
            labels = {
                s: None if number.startswith("0.") else number
                for s, number in await session.execute(numbers)
            }
    found.passages = await asyncio.to_thread(_around, settings, row, by_id[row.id].name, labels)
    return found


class _Row:
    def __init__(self, book, sequence: int, page_number: str):
        self.id, self.work_id, self.title = book.id, book.work_id, book.title
        self.volume, self.sequence, self.page_number = book.volume, sequence, page_number
