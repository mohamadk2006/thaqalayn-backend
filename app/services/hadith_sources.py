"""The sources of a hadith (تخريج الحديث): every book in the library that narrates a text,
oldest author first. No language model: what is shown was found on the page.

    1. a few short phrases spread over the text are searched exactly (the library's word
       search, every page that has them), and the text is searched by meaning in Qdrant
       (other wordings, a page whose words the phrases miss),
    2. each page found is checked in code: the share of the text's 3-word sequences that
       are on it (with the head of the next page, where a hadith runs on). Over FULL it is
       the text in the same or nearly the same words, over PARTIAL part of it,
    3. the pages are grouped by title and author's name (the editions of a book are one
       source, «الكافي» and «الكافي ( دار الحديث )» together, even where the catalogue has
       its author twice) and sorted by the author's death, a death recorded only as a
       century («قرن 7») counting as its middle,
    4. each source is labelled: a hadith collection, a commentary on a book, or another
       book that quotes it; and Shia or Sunni, from its subjects in the catalogue.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select

from app.config import Settings
from app.services import chat_service, search_service
from app.services.arabic import find_original_match, normalize

PROBE_WORDS = 4  # words in each phrase searched exactly
PROBES = 5  # phrases spread over the text
PHRASE_PAGE = 100  # pages asked for at a time
PHRASE_MAX = 500  # pages read per phrase at most (a famous hadith is on a few hundred)
VECTOR_HITS = 100
SEARCH_TIMEOUT = 40.0  # seconds for the phrase searches together; the ones done are kept
COMMON_SHARE = 0.02  # a phrase needs one word on fewer than 2% of the library's pages
FULL, PARTIAL = 0.6, 0.35
NEXT_PAGE_CHARS = 600
SNIPPET_RADIUS = 220
PLACES_PER_SOURCE = 10
MIN_WORDS, MAX_WORDS = 4, 150

COMMENTARY = re.compile(r"^\s*(ال)?(شرح|حاشية|حواشي|تعليقة|تعليقات|التعليق)")
CENTURY = re.compile(r"قرن\s*([0-9٠-٩]+)")
EDITION = re.compile(r"\s*\([^)]*\)\s*")  # «( ط . ق )», «( دار الحديث )», «( فارسي )»


class TooShort(ValueError):
    pass


WORD = re.compile(r"[^\W\d_]+")  # letters only: «،», «؛» and footnote numbers «( 1 )» are not words


def words_of(text: str) -> list[str]:
    """The text's words, normalized, without punctuation or numbers: an edition with
    footnote marks («العمل « 1 » ؛ فمن») reads like one without."""
    return WORD.findall(normalize(text))


def trigrams(words: list[str]) -> set[tuple[str, ...]]:
    return {tuple(words[i : i + 3]) for i in range(len(words) - 2)}


def coverage(text_trigrams: set, page_text: str) -> float:
    """Share of the hadith's 3-word sequences found on the page."""
    if not text_trigrams:
        return 0.0
    return len(text_trigrams & trigrams(words_of(page_text))) / len(text_trigrams)


def probes_of(words: list[str], common: dict[str, float]) -> list[str]:
    """Up to PROBES phrases of PROBE_WORDS words, spread from the start to the end of the
    text; a phrase of only very common words (found on thousands of pages) is left out."""
    if len(words) < PROBE_WORDS:
        return []
    last = len(words) - PROBE_WORDS
    starts = sorted({round(i * last / max(1, PROBES - 1)) for i in range(PROBES)})
    phrases = [" ".join(words[s : s + PROBE_WORDS]) for s in starts]
    return [p for p in phrases if any(common.get(w, 0) < COMMON_SHARE for w in p.split())]


def death_year(label: str | None, year: int | None) -> int | None:
    """The year to sort by: a century («قرن 7») is its middle (650), as the catalogue
    stored some of those as the year 7."""
    if label and (m := CENTURY.search(label)):
        n = int(m.group(1).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
        return (n - 1) * 100 + 50
    return year


def base_title(title: str) -> str:
    return EDITION.sub(" ", title).strip() or title.strip()


def role_of(title: str, subjects: list[str]) -> str:
    """"commentary" (a شرح or حاشية on a book), "hadith" (a hadith collection), or "other"."""
    if COMMENTARY.match(title):
        return "commentary"
    if any("مصادر الحديث" in s for s in subjects):
        return "hadith"
    return "other"


def sect_of(subjects: list[tuple[str, str]]) -> str | None:
    """"shia", "sunni" or None, from the work's subjects: (title, section) pairs. The
    catalogue's Shia subjects are in the "shia" section; the Sunni ones say so in their
    titles (عند السنة, السنية, المذهب الحنفي...)."""
    if any(section == "shia" for _, section in subjects):
        return "shia"
    if any(re.search(r"السن[ةي]|المذاهب السنية|المذهب ال(حنفي|حنبلي|شافعي|مالكي)", t) for t, _ in subjects):
        return "sunni"
    return None


def snippet(page_text: str, probes: list[str]) -> tuple[str, int | None, int | None]:
    """A window of the page around the first phrase found on it, with the phrase's place
    in the window (for highlighting); the start of the page if none is found."""
    for p in probes:
        if m := find_original_match(page_text, p):
            start = max(0, m.start() - SNIPPET_RADIUS)
            end = min(len(page_text), m.end() + SNIPPET_RADIUS)
            while start > 0 and not page_text[start - 1].isspace():
                start -= 1
            while end < len(page_text) and not page_text[end].isspace():
                end += 1
            return page_text[start:end].strip(), m.start() - start, m.end() - start
    return page_text[: 2 * SNIPPET_RADIUS].strip(), None, None


@dataclass
class Candidate:
    book_id: str
    sequence: int
    volume: object
    page: str
    text: str  # what is scored
    shown: str  # what the snippet comes from
    found_by: set = field(default_factory=set)
    score: float = 0.0


# ── the searches (separate functions, so tests can replace them) ─────────────────────


async def common_words() -> dict[str, float]:
    from app.db import get_sessionmaker

    async with get_sessionmaker()() as session:
        return await search_service._common_words(session)


async def phrase_pages(settings: Settings, phrase: str) -> list:
    """Every page with the phrase (SearchHit), up to PHRASE_MAX."""
    from app.db import get_sessionmaker

    hits: list = []
    page = 1
    async with get_sessionmaker()() as session:
        while len(hits) < PHRASE_MAX:
            batch, total = await search_service.search(
                session, query=phrase, page=page, limit=PHRASE_PAGE, books_root=settings.books_root
            )
            hits += batch
            if len(batch) < PHRASE_PAGE or len(hits) >= total:
                break
            page += 1
    return hits


def page_text(settings: Settings, book_id: int, sequence: int, cache: dict) -> str | None:
    return search_service._load_page_text(settings.books_root, book_id, sequence, cache)


def meaning_passages(settings: Settings, text: str) -> list[dict]:
    vectors = chat_service._embed(settings, [text])
    return chat_service._search(settings, vectors, VECTOR_HITS)


async def book_info(book_ids: set[int]) -> dict[str, dict]:
    """bookId -> {workId, title, author, authorId, deathLabel, deathYear, subjects: [(title,
    section)]}."""
    from app.db import get_sessionmaker
    from app.models.library import Author, Book, Subject, Work, WorkSubject

    if not book_ids:
        return {}
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(
                    Book.id, Work.id, Work.title, Author.id, Author.name,
                    Author.death_label, Author.death_year_hijri,
                )
                .join(Work, Book.work_id == Work.id)
                .outerjoin(Author, Book.author_id == Author.id)
                .where(Book.id.in_(book_ids))
            )
        ).all()
        work_ids = {r[1] for r in rows}
        subjects: dict[int, list] = defaultdict(list)
        for work_id, title, section in (
            await session.execute(
                select(WorkSubject.work_id, Subject.title, Subject.section)
                .join(Subject, Subject.id == WorkSubject.subject_id)
                .where(WorkSubject.work_id.in_(work_ids))
            )
        ).all():
            subjects[work_id].append((title, section))
    return {
        str(book_id): {
            "workId": work_id, "title": title, "authorId": author_id, "author": author,
            "deathLabel": label, "deathYear": year, "subjects": subjects.get(work_id, []),
        }
        for book_id, work_id, title, author_id, author, label, year in rows
    }


# ── the whole search ────────────────────────────────────────────────────────────────


async def find_sources(settings: Settings, text: str, sect: str | None = None) -> dict:
    t = time.monotonic()
    words = words_of(text)
    if len(words) < MIN_WORDS:
        raise TooShort
    words = words[:MAX_WORDS]
    wanted = trigrams(words)
    probes = probes_of(words, await common_words())
    timings: dict[str, int] = {}

    # 1. exact phrases and meaning, at once
    phrase_tasks = [asyncio.ensure_future(phrase_pages(settings, p)) for p in probes]
    meaning_task = asyncio.ensure_future(asyncio.to_thread(meaning_passages, settings, " ".join(words)))
    if phrase_tasks:
        done, pending = await asyncio.wait(phrase_tasks, timeout=SEARCH_TIMEOUT)
        for task in pending:
            task.cancel()
    else:
        done, pending = set(), set()
    timings["phraseMs"] = chat_service._ms(t)
    try:
        passages = await meaning_task
    except Exception:  # noqa: BLE001 -- the phrases alone still find most sources
        logging.getLogger(__name__).warning("hadith sources: meaning search failed", exc_info=True)
        passages = []
    timings["meaningMs"] = chat_service._ms(t)

    candidates: dict[tuple[str, int], Candidate] = {}
    cache: dict = {}
    for task in done:
        if task.exception():
            logging.getLogger(__name__).warning("hadith sources: a phrase failed: %s", task.exception())
            continue
        for h in task.result():
            key = (str(h.bookId), h.pageSequence)
            if key in candidates:
                continue
            here = page_text(settings, int(h.bookId), h.pageSequence, cache) or ""
            after = page_text(settings, int(h.bookId), h.pageSequence + 1, cache) or ""
            candidates[key] = Candidate(
                str(h.bookId), h.pageSequence, h.volume, str(h.page),
                here + " " + after[:NEXT_PAGE_CHARS], here, {"words"},
            )
    for p in passages:
        key = (str(p["bookId"]), int(p["sequence"]))
        if key in candidates:
            candidates[key].found_by.add("meaning")
            continue
        candidates[key] = Candidate(
            str(p["bookId"]), int(p["sequence"]), p.get("volume"), str(p.get("page") or ""),
            p.get("text") or "", p.get("text") or "", {"meaning"},
        )

    # 2. checked in code
    kept = []
    for c in candidates.values():
        c.score = round(coverage(wanted, c.text), 2)
        if c.score >= PARTIAL:
            kept.append(c)

    # 3. grouped by work and author, oldest first
    info = await book_info({int(c.book_id) for c in kept if c.book_id.isdigit()})
    sources: dict[tuple, dict] = {}
    for c in kept:
        b = info.get(c.book_id)
        if not b:
            continue
        # by title and author's name, not the author's id: the catalogue has the same author
        # more than once (al-Kafi's editions under two records, one without a death year)
        key = (normalize(base_title(b["title"])), normalize(base_title(b["author"] or "")) or b["authorId"])
        s = sources.get(key)
        if s is None:
            s = sources[key] = {
                "title": base_title(b["title"]),
                "author": b["author"],
                "deathYear": death_year(b["deathLabel"], b["deathYear"]),
                "deathLabel": b["deathLabel"],
                "role": role_of(b["title"], [title for title, _ in b["subjects"]]),
                "sect": sect_of(b["subjects"]),
                "score": 0.0,
                "editions": {},
                "places": [],
            }
        s["editions"][b["workId"]] = b["title"]
        if s["deathYear"] is None and (year := death_year(b["deathLabel"], b["deathYear"])) is not None:
            s["deathYear"], s["deathLabel"] = year, b["deathLabel"]
        s["score"] = max(s["score"], c.score)
        text_, start, end = snippet(c.shown, probes)
        s["places"].append(
            {
                "bookId": c.book_id,
                "edition": b["title"],
                "volume": c.volume,
                "page": c.page,
                "sequence": c.sequence,
                "score": c.score,
                "foundBy": sorted(c.found_by),
                "snippet": text_,
                "matchStart": start,
                "matchEnd": end,
            }
        )

    out = []
    for s in sources.values():
        if sect and s["sect"] != sect:
            continue
        s["match"] = "full" if s["score"] >= FULL else "partial"
        s["editions"] = [{"workId": w, "title": t} for w, t in s["editions"].items()]
        s["places"].sort(key=lambda p: (-p["score"], str(p["volume"]), p["sequence"]))
        s["placeCount"] = len(s["places"])
        s["places"] = s["places"][:PLACES_PER_SOURCE]
        out.append(s)
    out.sort(key=lambda s: (s["deathYear"] is None, s["deathYear"] or 0, s["title"]))
    timings["totalMs"] = chat_service._ms(t)
    return {
        "phrases": probes,
        "pagesChecked": len(candidates),
        "complete": not pending,
        "sources": out,
        "timings": timings,
    }
