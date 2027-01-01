"""The authors and books a question names ("what did al-Mufid say about..."), found in the
library, so the chat searches only their books.

The rewrite step names them as the user wrote them; here they are matched with the library's
authors and works. A name that matches too many (or no) authors or works is left out: a wrong
filter would hide the right answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import scholars, search_service
from app.services.arabic import normalize

MAX_AUTHORS = 6  # a name matching more authors than this is too ambiguous
MAX_WORKS = 8
# Titles in front of a name that the library may or may not carry.
TITLES = {
    normalize(w)
    for w in (
        "الشيخ",
        "السيد",
        "الإمام",
        "العلامة",
        "المحقق",
        "الميرزا",
        "الحاج",
        "الشهيد",
        "المولى",
        "آية الله",
        "الفقيه",
        "المرحوم",
        "الأستاذ",
        "الدكتور",
    )
}


@dataclass
class Scope:
    book_ids: list[int] | None = None  # None: no limit
    author_ids: list[int] = field(default_factory=list)
    work_ids: list[int] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)  # the library's names that matched
    works: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)  # asked for, but no clear match
    # the well-known scholars meant by the names in the message (see scholars.py)
    meant: dict[str, list[scholars.Scholar]] = field(default_factory=dict)
    # a name several scholars share: each one's books, searched apart so that none is crowded out
    groups: list[list[int]] = field(default_factory=list)
    strict: bool = False  # asked inside one book: nothing outside it is ever searched
    fallback: bool = False  # the limited search found too little, so the whole library was used

    def info(self) -> dict:
        return {
            "authors": self.authors,
            "works": self.works,
            "ignored": self.ignored,
            "meant": {name: [s.name for s in found] for name, found in self.meant.items()},
            "books": len(self.book_ids) if self.book_ids is not None else None,
            "fallback": self.fallback,
        }


def core(name: str) -> str:
    """The name folded, without the titles in front of it."""
    words = normalize(name).split()
    while len(words) > 1 and words[0] in TITLES:
        words.pop(0)
    return " ".join(words)


def strip_names(text: str, names: list[str]) -> str:
    """`text` without the given author and book names (as whole words, titles in front of a
    name included). Once a search is limited to an author's or a book's pages the name only
    pulls their title and cover pages, which hold nothing but it."""
    tokens = text.split()
    folded = [re.sub(r"[^\w]", "", normalize(t)) for t in tokens]
    drop = [False] * len(tokens)
    for name in names:
        bare = [re.sub(r"[^\w]", "", w) for w in core(name).split()]
        bare = [w for w in bare if w]
        for i in range(len(tokens) - len(bare) + 1) if bare else []:
            if folded[i : i + len(bare)] == bare:
                drop[i : i + len(bare)] = [True] * len(bare)
                j = i - 1
                while j >= 0 and folded[j] in TITLES:
                    drop[j] = True
                    j -= 1
    return " ".join(t for t, d in zip(tokens, drop, strict=True) if not d).strip()


async def _match(session, table: str, column: str, label: str, name: str, most: int):
    """[(id, label)] of the rows named `name`: an exact match first, else the rows holding the
    name as whole words; [] when none or more than `most`."""
    folded, bare = normalize(name), core(name)
    if len(bare) < 3:
        return []
    for pattern, exact in ((folded, True), (f"% {bare} %", False)):
        sql = (
            f"SELECT id, {label} FROM {table} WHERE {column} = :p LIMIT {most + 1}"
            if exact
            else f"SELECT id, {label} FROM {table} WHERE ' ' || {column} || ' ' LIKE :p"
            f" LIMIT {most + 1}"
        )
        rows = (await session.execute(text(sql), {"p": pattern})).all()
        if rows:
            return [tuple(r) for r in rows] if len(rows) <= most else []
    return []


async def one_work(session: AsyncSession, work_id: int, title: str) -> Scope:
    """Only this work, all its volumes."""
    books = await search_service.filtered_book_ids(session, work_ids=[work_id])
    return Scope(book_ids=books, work_ids=[work_id], works=[title], strict=True)


async def resolve(session: AsyncSession, authors: list[str], books: list[str]) -> Scope:
    from app.services import book_finder  # it reads TITLES from this module

    scope = Scope()
    for name in authors:
        known = scholars.meant(name)
        if ids := await scholars.author_ids(session, known):
            scope.author_ids += ids
            scope.authors += [s.name for s in known]
            scope.meant[name] = known
            continue
        rows = await _match(session, "authors", "name_norm", "name", name, MAX_AUTHORS)
        rows = rows or await book_finder.named_authors(session, name, MAX_AUTHORS)
        if rows:
            scope.author_ids += [r[0] for r in rows]
            scope.authors += [r[1] for r in rows]
        elif known := await scholars.misspelled(session, name):
            scope.author_ids += await scholars.author_ids(session, known)
            scope.authors += [s.name for s in known]
            scope.meant[name] = known
        else:
            scope.ignored.append(name)
    for title in books:
        rows = await _match(session, "works", "title_norm", "title", title, MAX_WORKS)
        if rows:
            scope.work_ids += [r[0] for r in rows]
            scope.works += [r[1] for r in rows]
        else:
            scope.ignored.append(title)
    if scope.author_ids or scope.work_ids:
        scope.book_ids = await search_service.filtered_book_ids(
            session,
            author_ids=sorted(set(scope.author_ids)) or None,
            work_ids=sorted(set(scope.work_ids)) or None,
        )
    if not scope.work_ids and any(len(known) > 1 for known in scope.meant.values()):
        apart = [[s] for known in scope.meant.values() for s in known]
        ids = [await scholars.author_ids(session, one) for one in apart]
        ids.append([i for i in scope.author_ids if not any(i in group for group in ids)])
        for group in ids:
            if group:
                books_of = await search_service.filtered_book_ids(session, author_ids=group)
                if books_of:
                    scope.groups.append(books_of)
    return scope


def _family_names(scope: Scope, asked: list[str]) -> set[str]:
    names = [*asked, *scope.authors, *(s.name for known in scope.meant.values() for s in known)]
    names = [re.sub(r"\(.*?\)", "", n) for n in names]
    return {core(n).split()[-1].removeprefix("ال") for n in names if core(n).strip()}


def about_them(scope: Scope, asked: list[str], passages: list[dict]) -> list[dict]:
    """The passages that are in the named authors' books or mention one of them by family name:
    an exact word found in someone else's book says nothing of what the named author thinks."""
    books, families = {str(b) for b in scope.book_ids or []}, _family_names(scope, asked)
    return [
        p
        for p in passages
        if str(p["bookId"]) in books
        or any(f in normalize(p.get("text") or "") for f in families if len(f) > 2)
    ]


def others_note(scope: Scope, passages: list[dict]) -> str:
    """Tells the answer model which passages are from books of other authors than the named."""
    books = {str(b) for b in scope.book_ids or []}
    others = [f"[{i}]" for i, p in enumerate(passages, 1) if str(p["bookId"]) not in books]
    if not scope.author_ids or not others:
        return ""
    return (
        f"تنبيه: المقاطع {' '.join(others)} من كتب مؤلفين آخرين، لا من كتب من سأل عنه السائل: لا تنسب ما "
        "فيها إليه إلا إذا صرّح المقطع بأنه رأيه أو قوله، وعندئذ قل إن فلاناً نقله عنه."
    )
