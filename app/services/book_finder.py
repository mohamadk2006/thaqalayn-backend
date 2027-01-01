"""The library's books for someone who asks the chatbot for a book ("أريد كتاباً عن الموت",
"كتاب التوحيد للشيخ الصدوق", "كتب مرتضى مطهري").

The rewrite step says what is wanted: titles, authors, words such a title would hold, a language,
a volume. Here the catalogue is searched for it. The answer model then recommends from what was
found and nothing else, so every book it names exists and opens. Each found book has the shape of
a passage (bookId, sequence 1 = its first page), so the apps open it like any other source.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.models.library import Author, Book, Work
from app.services import scholars
from app.services.arabic import normalize
from app.services.chat_scope import TITLES, core

MAX_BOOKS = 15  # shown to the answer model, and sent to the app as sources
PER_LIST = 15  # works taken from each search
# Words in a wanted title that say nothing about which book it is.
FILLER = {normalize(w) for w in ("كتاب", "كتب", "الكتاب", "في", "عن", "من", "و", "إلى")}
# Word boundaries, by the letters themselves: Postgres's own \m and \w know Arabic letters only
# under some locales.
START, END = "(?<![ء-ي0-9a-zA-Z])", "(?![ء-ي0-9a-zA-Z])"


@dataclass
class Wanted:
    titles: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)  # words or phrases a fitting title holds
    language: str | None = None  # "ar" or "fa"
    volume: int | None = None


def _words(name: str) -> list[str]:
    words = re.sub(r"[^\w\s]", " ", core(name)).split()
    return [w for w in words if w not in FILLER][:8]


def _name_words(name: str) -> list[str]:
    """The words of an author's name, also without a title that has no ال («سيد هادي المدرسي»).
    With one word left after it, it stays: «سيد قطب» is a name."""
    words = _words(name)
    while len(words) > 2 and f"ال{words[0]}" in TITLES:
        words.pop(0)
    return words


def _has_word(column, word: str):
    """`word` as a whole word of the column, with or without ال (and و، ب، ل before it)."""
    bare = word[2:] if word.startswith("ال") and len(word) > 4 else word
    # nothing to escape: the words hold only letters and digits (see _words)
    return column.op("~")(f"{START}[وبل]?(ال|لل)?{bare}{END}")


def _named(words: list[str]):
    """The author's name holds the words in order, with at most two others between them:
    "محمد المظفر" is «محمد رضا المظفر», but "أحمد سلمان" is not a long name with both in it."""
    parts = [f"(ال)?{w[2:] if w.startswith('ال') and len(w) > 4 else w}" for w in words]
    return Author.name_norm.op("~")(START + "( +[^ ]+){0,2} +".join(parts) + END)


def _family_only(family: str):
    """The authors the library names by their family name alone, titles aside: «السيد الخامنئي»
    for "علي الخامنئي", and the notes of his lessons («تقرير بحث السيد السيستاني ل...»)."""
    titles = f"(({'|'.join(sorted(TITLES))}) )*"
    return Author.name_norm.op("~")(rf"^{titles}{family}( \(|$)|بحث {titles}{family}( |$)")


def _title_rank(words: list[str]):
    phrase, title = " ".join(words), Work.title_norm
    return case(
        (title == phrase, 0),
        (title.startswith(phrase + " ", autoescape=True), 1),
        (title.contains(phrase, autoescape=True), 2),
        else_=3,
    )


async def _works(session: AsyncSession, conditions, order, limit=PER_LIST) -> list[int]:
    query = select(Work.id).where(Work.volume_count > 0, *conditions)
    return list((await session.scalars(query.order_by(*order, Work.id).limit(limit))).all())


async def _author_ids(session: AsyncSession, names: list[str]) -> list[int]:
    author_ids: list[int] = []
    for name in names:
        # a well-known scholar («العراقي», «يوسف البحراني») is found by the table of them
        if known := await scholars.author_ids(session, scholars.meant(name), translations=True):
            author_ids += known
        elif words := _name_words(name):
            found = list((await session.scalars(select(Author.id).where(_named(words)))).all())
            # «السيد السيستاني» alone is السيد علي: not another of the family, who has his own
            # books here («محمد رضا السيستاني»)
            other = found and scholars.meant(words[-1])
            if len(words) > 1 and words[-1].startswith("ال") and not other:
                found += (
                    await session.scalars(select(Author.id).where(_family_only(words[-1])))
                ).all()
            author_ids += found
    return author_ids


async def named_authors(session: AsyncSession, name: str, most: int) -> list[tuple[int, str]]:
    """The authors with this full name, middle names aside; [] for one word, or too many."""
    words = _name_words(name)
    if len(words) < 2:
        return []
    query = select(Author.id, Author.name).where(_named(words)).limit(most + 1)
    rows = [tuple(r) for r in (await session.execute(query)).all()]
    return rows if len(rows) <= most else []


async def titled(session: AsyncSession, title: str, authors: list[str]) -> list[int]:
    """The works of this title, best match first: the named author's when he has one."""
    if not (words := _words(title)):
        return []
    found = await _titled(session, words, authors)
    if not found and len(words) > 2:
        # a long title half remembered («منتهى الدراية في شرح الكفاية» for «... في توضيح الكفاية»):
        # its first two words name it
        found = await _titled(session, words[:2], authors)
    return found


async def _titled(session: AsyncSession, words: list[str], authors: list[str]) -> list[int]:
    held = [_has_word(Work.title_norm, w) for w in words]
    arabic = case((Work.language_code == "ar", 0), else_=1)
    order = (_title_rank(words), arabic, func.length(Work.title_norm))
    if author_ids := await _author_ids(session, authors):
        if found := await _works(session, [*held, Work.author_id.in_(author_ids)], order):
            return found
    return await _works(session, held, order)


async def _find(session: AsyncSession, wanted: Wanted, passage_books: list[int]) -> list[int]:
    """Work ids, best first."""
    in_language = case((Work.language_code == (wanted.language or "ar"), 0), else_=1)
    short = func.length(Work.title_norm)
    author_ids = await _author_ids(session, wanted.authors)
    lists: list[list[int]] = []
    for title in wanted.titles:
        if not (words := _words(title)):
            continue
        held = [_has_word(Work.title_norm, w) for w in words]
        order = (_title_rank(words), in_language, short)
        found = await _works(session, [*held, Work.author_id.in_(author_ids)], order) if author_ids else []
        # also without the author: the user may have named the wrong one
        lists.append(list(dict.fromkeys([*found, *await _works(session, held, order)])))
        if author_ids and not found:
            # the author has no such title: his books nearest to it, before others' books
            near = case((or_(*held), 0), else_=1)
            theirs = await _works(
                session, [Work.author_id.in_(author_ids)], (near, in_language, short), 6
            )
            lists.insert(0, theirs)

    # a title that was found settles it; otherwise the author's books and the topic's
    if not any(lists):
        topics = [w for t in wanted.topics if (w := _words(t))]
        if author_ids:
            theirs = Work.author_id.in_(author_ids)
            on_topic = [and_(*[_has_word(Work.title_norm, w) for w in words]) for words in topics]
            first = [case((or_(*on_topic), 0), else_=1)] if on_topic else []
            lists.append(
                await _works(session, [theirs], (*first, in_language, Work.is_featured.desc(), short))
            )
        else:
            for words in topics:
                held = [_has_word(Work.title_norm, w) for w in words]
                lists.append(await _works(session, held, (in_language, _title_rank(words), short)))
        if passage_books:
            # books whose pages speak of the topic, those with the most pages found first
            rows = await session.execute(select(Book.id, Book.work_id).where(Book.id.in_(passage_books)))
            work_of = dict(rows.all())
            hits = [work_of[b] for b in passage_books if b in work_of]
            lists.append(sorted(dict.fromkeys(hits), key=lambda w: (-hits.count(w), hits.index(w))))

    # one from each list in turn, so every title and topic asked for is represented
    merged = [ids[i] for i in range(PER_LIST * 2) for ids in lists if i < len(ids)]
    return list(dict.fromkeys(merged))[:MAX_BOOKS]


async def find(session: AsyncSession, wanted: Wanted, passage_books: list[int] = ()) -> list[dict]:
    """The books to choose from, best first, each as a source ("kind": "book")."""
    ids = await _find(session, wanted, list(passage_books))
    if not ids:
        return []
    works = {
        w.id: w
        for w in await session.scalars(
            select(Work)
            .where(Work.id.in_(ids))
            .options(joinedload(Work.author), selectinload(Work.subjects))
        )
    }
    volumes: dict[int, list] = {}
    rows = await session.execute(
        select(Book.work_id, Book.id, Book.volume)
        .where(Book.work_id.in_(ids), Book.is_published.is_(True))
        .order_by(Book.volume.nulls_first(), Book.id)
    )
    for work_id, book_id, volume in rows:
        volumes.setdefault(work_id, []).append((book_id, volume))
    out = []
    for i in ids:
        work, held = works.get(i), volumes.get(i)
        if not work or not held:
            continue
        book_id, volume = next((b for b in held if wanted.volume and b[1] == wanted.volume), held[0])
        author = work.author
        about = [s.title for s in work.subjects]
        if len(held) > 1:
            about.append(f"عدد الأجزاء: {len(held)}")
        if author and author.death_label:
            about.append(f"وفاة المؤلف: {author.death_label}")
        if work.language_code == "fa":
            about.append("بالفارسية")
        out.append(
            {
                "kind": "book",
                "bookId": str(book_id),
                "workId": str(work.id),
                "title": work.title,
                "author": author.name if author else None,
                "volume": volume if wanted.volume and volume == wanted.volume else None,
                "sequence": 1,
                "text": "، ".join(about),
                "score": 0.0,
                "foundBy": "catalog",
            }
        )
    return out
