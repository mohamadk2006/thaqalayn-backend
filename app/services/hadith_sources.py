"""The sources of a hadith (تخريج الحديث): every book in the library that has a text,
the early hadith collections first. No language model: what is shown was found on the page.

    1. a few short phrases spread over the text are searched exactly (the pages' word
       index, the oldest authors' pages first), and the text is searched by meaning in Qdrant
       (other wordings, a page whose words the phrases miss),
    2. each page found is checked in code: the share of the text's 3-word sequences that
       are on it (with the head of the next page, where a hadith runs on). Over FULL it is
       the text in the same or nearly the same words, over PARTIAL part of it. The page's
       own text and its footnotes are checked apart: a hadith in the footnotes of a
       fourth-century book is mostly its modern editor's quotation, not its author's,
    3. the pages are grouped by title and author's name (the editions of a book are one
       source, «الكافي» and «الكافي ( دار الحديث )» together, even where the catalogue has
       its author twice) and labelled Shia or Sunni from the catalogue's subjects,
    4. the sources are listed by kind: early hadith collections, later ones, commentaries,
       other books that quote it, and books with it only in a footnote; in each, by the
       author's death, a death recorded only as a century («قرن 7») being its middle.

A chain of narrators (إسناد) in front of the text is taken off before searching, as books
that narrate the hadith by another chain would not match it; and each place found shows the
chain the book gives it (the words before the hadith on the page).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from types import SimpleNamespace

from sqlalchemy import select

from app.config import Settings
from app.services import chat_service, reader_service, search_service
from app.services.arabic import find_original_match, normalize

PROBE_WORDS = 4  # words in each phrase searched exactly
PROBES = 5  # phrases spread over the text
PHRASE_MAX = 500  # pages read per phrase at most (a famous hadith is on a few hundred)
VECTOR_HITS = 100
SEARCH_TIMEOUT = 40.0  # seconds for the phrase searches together; the ones done are kept
COMMON_SHARE = 0.02  # a phrase needs one word on fewer than 2% of the library's pages
FULL, PARTIAL = 0.6, 0.35
NEXT_PAGE_CHARS = 600
SNIPPET_RADIUS = 220
PLACES_PER_SOURCE = 10
MIN_WORDS, MAX_WORDS = 4, 150

COMMENTARY = re.compile(r"^\s*(ال)?(شرح|حاشية|حواشي|تعليقة|تعليقات|تعليق)|\sفي شرح\s")
CENTURY = re.compile(r"(?:^\s*ق|قرن)\s*([0-9٠-٩]+)")  # «قرن 7», «ق 7», «أوائل قرن 4»
BEFORE_CHRIST = re.compile(r"ق\s*\.?\s*م\b")  # «322 ق م»
LAST_YEAR = 1500  # hijri; a later "year" is a Christian one or a placeholder (99999)
EARLY = 500  # a hadith collection by an author who died by then is an early source

# The order of the sources' groups: see group_of.
GROUPS = ("early", "collection", "commentary", "quotation", "footnote")
EDITION = re.compile(r"\s*\([^)]*\)\s*")  # «( ط . ق )», «( دار الحديث )», «( فارسي )»


CHAIN_CHARS = 350  # the longest chain shown for a place

# words of a chain of narrators, normalized
CHAIN_WORDS = {
    "عن",
    "وعن",
    "عنه",
    "عنها",
    "عنهما",
    "عنهم",
    "حدثنا",
    "وحدثنا",
    "حدثني",
    "وحدثني",
    "حدثه",
    "اخبرنا",
    "واخبرنا",
    "اخبرني",
    "واخبرني",
    "اخبره",
    "انبانا",
    "انبا",
    "ثنا",
    "سمعت",
    "سمع",
    "روي",
    "وروي",
    "رواه",
    "باسناده",
    "وباسناده",
    "بالاسناد",
    "قال",
    "وقال",
    "قالت",
    "يقول",
    "فقال",
    "قالا",
}
CHAIN_START = {
    "حدثنا",
    "حدثني",
    "اخبرنا",
    "اخبرني",
    "انبانا",
    "ثنا",
    "عن",
    "وعن",
    "روي",
    "وروي",
    "باسناده",
    "وباسناده",
    "بالاسناد",
    "قال",
    "وقال",
    "سمعت",
}
SAYING = {"قال", "وقال", "فقال", "قالت", "قالا", "يقول", "يقولون"}
HONORIFICS = [
    normalize(h)
    for h in (
        "عليه السلام",
        "عليهم السلام",
        "عليها السلام",
        "صلى الله عليه وآله وسلم",
        "صلى الله عليه وسلم",
        "صلى الله عليه وآله",
        "رضي الله عنه",
        "رضي الله عنها",
        "رضي الله عنهما",
    )
]
BOUNDARY = re.compile(r"[.!؟?]\s")  # the end of the sentence before a hadith on a page
LEADING_NUMBER = re.compile(r"^[\s«»()\[\]0-9٠-٩\-–ـ.،:]+")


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


def _tokens(text: str) -> list[tuple[int, int, str]]:
    """(start, end, letters normalized) for each space-separated token of the text."""
    return [
        (m.start(), m.end(), "".join(WORD.findall(normalize(m.group()))))
        for m in re.finditer(r"\S+", text)
    ]


def _saying_end(text: str, toks: list[tuple[int, int, str]], last: bool = False) -> int | None:
    """Where the chain ends: after the first (or last) «قال / يقول» not followed by more of
    the chain («قال حدثنا», «يقول سمعت»), and after the speaker's name and honorific or a
    colon that follow it («قال رسول الله صلى الله عليه وآله :»)."""
    words = [w for _, _, w in toks]
    found = None
    for i, (_, end, w) in enumerate(toks):
        if w not in SAYING or (i + 1 < len(toks) and words[i + 1] in CHAIN_WORDS):
            continue
        cut = end
        ahead = toks[i + 1 : i + 9]
        colon = next((e for s_, e, _ in ahead if ":" in text[s_:e]), None)
        if colon is not None:
            cut = colon
        else:
            joined = ""
            for _, e, w2 in ahead:
                joined = (joined + " " + w2).strip()
                if any(joined.endswith(h) for h in HONORIFICS) or w2 in ("ع", "ص"):
                    cut = e
            cut += len(
                re.match(r"[ )\]:،]*", text[cut:]).group().rstrip()
            )  # «( ع )», «عليه السلام ) :»
        found = cut
        if not last:
            break
    return found


def split_chain(text: str) -> tuple[str | None, str]:
    """(chain, matn): the chain of narrators in front of a hadith, and the hadith. The
    hadith starts after the first «قال / يقول» not followed by more of the chain («قال
    حدثنا», «يقول سمعت»), and after the speaker's name and honorific or a colon that
    follow it («قال رسول الله صلى الله عليه وآله :»). A text that doesn't start like a
    chain, or would leave too few words, is all hadith."""
    toks = _tokens(text)
    words = [w for _, _, w in toks]
    if not words:
        return None, text
    chain_like = (
        words[0] in CHAIN_START
        or words[: len(words) // 2].count("عن") + words[: len(words) // 2].count("وعن") >= 2
    )
    if not chain_like:
        return None, text
    cut = _saying_end(text, toks)
    if cut is None:  # «عن النبي صلى الله عليه وآله : ...»: the first colon, if early enough
        colon = text.find(":")
        if 0 < colon < len(text) * 0.6:
            cut = colon + 1
    if cut is None:
        return None, text
    matn = text[cut:].strip(" \t\n:،,«»\"'-–()")
    if len(words_of(matn)) < MIN_WORDS:
        return None, text
    return text[:cut].strip(), matn


def chain_before(page: str, start: int) -> str | None:
    """The chain a book gives a hadith: the words before it on the page, back to the end of
    the sentence before (and its number: «2 -», «« 709 » -»), up to the last «قال / يقول»
    before it, if they name narrators («عن...», «حدثنا...», «قال...»)."""
    window = page[max(0, start - 3 * CHAIN_CHARS) : start]
    ends = list(BOUNDARY.finditer(window))
    if ends:
        window = window[ends[-1].end() :]
    window = LEADING_NUMBER.sub("", window)
    toks = _tokens(window)
    if (cut := _saying_end(window, toks, last=True)) is not None:
        window = window[:cut]  # not the hadith's own words, where they are before the phrase found
    elif not any(w in CHAIN_WORDS for _, _, w in toks[-6:]):
        return None  # words before the hadith, but no chain that leads to it
    window = window.rstrip(' \t\n«"')
    if not window or not any(w in CHAIN_WORDS for _, _, w in _tokens(window)):
        return None
    window = " ".join(window.split())
    if len(window) > CHAIN_CHARS:
        window = window[-CHAIN_CHARS:]
        window = "… " + window[window.find(" ") + 1 :]
    return window


def death_year(label: str | None, year: int | None) -> int | None:
    """The hijri year to sort by: a century («قرن 7», «ق 7») is its middle (650), as the
    catalogue stored those as the year 7. A year before Christ is negative; one past
    LAST_YEAR is no hijri year."""
    if label and (m := CENTURY.search(label)):
        n = int(m.group(1).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
        return (n - 1) * 100 + 50
    if year is None or year > LAST_YEAR:
        return None
    return -year if label and BEFORE_CHRIST.search(label) else year


def base_title(title: str) -> str:
    return EDITION.sub(" ", title).strip() or title.strip()


def role_of(title: str, subjects: list[str]) -> str:
    """ "commentary" (a شرح or حاشية on a book), "hadith" (a hadith collection), or "other"."""
    if COMMENTARY.search(title):
        return "commentary"
    if any("مصادر الحديث" in s for s in subjects):
        return "hadith"
    return "other"


def group_of(role: str, year: int | None, in_footnote: bool) -> str:
    """The source's group, in the order they are listed: "early" (a hadith collection whose
    author died by EARLY), "collection" (a later one, or one with no death year),
    "commentary", "quotation" (any other book), and last "footnote": the hadith is only in
    the book's footnotes, so it is most often its modern editor who quotes it."""
    if in_footnote:
        return "footnote"
    if role == "hadith":
        return "early" if year is not None and year <= EARLY else "collection"
    return "commentary" if role == "commentary" else "quotation"


def sect_of(subjects: list[tuple[str, str]]) -> str | None:
    """ "shia", "sunni" or None, from the work's subjects: (title, section) pairs. The
    catalogue's Shia subjects are in the "shia" section; the Sunni ones say so in their
    titles (عند السنة, السنية, المذهب الحنفي...)."""
    if any(section == "shia" for _, section in subjects):
        return "shia"
    if any(
        re.search(r"السن[ةي]|المذاهب السنية|المذهب ال(حنفي|حنبلي|شافعي|مالكي)", t)
        for t, _ in subjects
    ):
        return "sunni"
    return None


def snippet(page_text: str, probes: list[str]) -> tuple[str, int | None, int | None, str | None]:
    """A window of the page around the first phrase found on it, with the phrase's place
    in the window (for highlighting), and the chain before the hadith (where the earliest
    phrase is); the start of the page and no chain if none is found."""
    found = [m for p in probes if (m := find_original_match(page_text, p))]
    if not found:
        return page_text[: 2 * SNIPPET_RADIUS].strip(), None, None, None
    m = found[0]
    start = max(0, m.start() - SNIPPET_RADIUS)
    end = min(len(page_text), m.end() + SNIPPET_RADIUS)
    while start > 0 and not page_text[start - 1].isspace():
        start -= 1
    while end < len(page_text) and not page_text[end].isspace():
        end += 1
    chain = chain_before(page_text, min(x.start() for x in found))
    return page_text[start:end].strip(), m.start() - start, m.end() - start, chain


@dataclass
class Candidate:
    book_id: str
    sequence: int
    volume: object
    page: str
    found_by: set = field(default_factory=set)
    passage: str = ""  # the passage found by meaning, if its page can't be read
    shown: str = ""  # what the snippet comes from: the page's own text, or its footnotes
    in_footnote: bool = False
    score: float = 0.0


# ── the searches (separate functions, so tests can replace them) ─────────────────────


async def common_words() -> dict[str, float]:
    from app.db import get_sessionmaker

    async with get_sessionmaker()() as session:
        return await search_service._common_words(session)


async def phrase_pages(settings: Settings, phrase: str) -> list:
    """The pages with the phrase, oldest author first, up to PHRASE_MAX: one query (the
    library search's pages of 100, each re-reading the books' order, took 40 s for a
    famous hadith; this takes 1-2 s)."""
    from sqlalchemy import text as sql

    from app.db import get_sessionmaker

    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                sql(
                    "SELECT p.book_id, p.sequence, p.page_number, b.volume "
                    "FROM pages p "
                    "JOIN books b ON b.id = p.book_id AND b.is_published "
                    "JOIN works w ON w.id = b.work_id "
                    "LEFT JOIN authors a ON a.id = b.author_id "
                    "WHERE p.search_tsv @@ phraseto_tsquery('simple', :q) "
                    f"ORDER BY {search_service._BOOK_ORDER_SQL}, p.sequence LIMIT :n"
                ),
                {"q": phrase, "n": PHRASE_MAX},
            )
        ).all()
    return [
        SimpleNamespace(
            bookId=str(r.book_id), pageSequence=r.sequence, page=r.page_number, volume=r.volume
        )
        for r in rows
    ]


def page_parts(settings: Settings, book_id: int, sequence: int) -> tuple[str, str] | None:
    """(the page's own text, its footnotes); None if there is no such page."""
    page = reader_service.page_text_page(settings.books_root / f"{book_id}.json", sequence)
    if page is None:
        return None
    body: list[str] = []
    notes: list[str] = []
    for block in sorted(page.get("blocks", []), key=lambda b: b.get("order", 0)):
        (notes if block.get("type") == "footnotes" else body).append(block.get("text", ""))
    return "\n".join(body), "\n".join(notes)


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
                    Book.id,
                    Work.id,
                    Work.title,
                    Author.id,
                    Author.name,
                    Author.death_label,
                    Author.death_year_hijri,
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
            "workId": work_id,
            "title": title,
            "authorId": author_id,
            "author": author,
            "deathLabel": label,
            "deathYear": year,
            "subjects": subjects.get(work_id, []),
        }
        for book_id, work_id, title, author_id, author, label, year in rows
    }


def check_pages(settings: Settings, candidates: list[Candidate], wanted: set) -> list[Candidate]:
    """The candidates that have the hadith, scored. The page's own text is looked at first
    (with the head of the next page's, where the hadith runs on), and its footnotes only if
    the hadith isn't there. Reads files: run it off the event loop."""
    cache: dict[tuple[str, int], tuple[str, str] | None] = {}

    def parts(book_id: str, sequence: int) -> tuple[str, str] | None:
        key = (book_id, sequence)
        if key not in cache:
            cache[key] = page_parts(settings, int(book_id), sequence)
        return cache[key]

    kept = []
    for c in candidates:
        body, notes = parts(c.book_id, c.sequence) or (c.passage, "")
        next_body, next_notes = parts(c.book_id, c.sequence + 1) or ("", "")
        for text, after, in_footnote in ((body, next_body, False), (notes, next_notes, True)):
            if not text:
                continue
            score = round(coverage(wanted, text + " " + after[:NEXT_PAGE_CHARS]), 2)
            if score >= PARTIAL:
                c.score, c.shown, c.in_footnote = score, text, in_footnote
                kept.append(c)
                break
    return kept


# ── the whole search ────────────────────────────────────────────────────────────────


async def find_sources(settings: Settings, text: str, sect: str | None = None) -> dict:
    t = time.monotonic()
    chain, text = split_chain(text)
    words = words_of(text)
    if len(words) < MIN_WORDS:
        raise TooShort
    words = words[:MAX_WORDS]
    wanted = trigrams(words)
    probes = probes_of(words, await common_words())
    timings: dict[str, int] = {}

    # 1. exact phrases and meaning, at once
    phrase_tasks = [asyncio.ensure_future(phrase_pages(settings, p)) for p in probes]
    meaning_task = asyncio.ensure_future(
        asyncio.to_thread(meaning_passages, settings, " ".join(words))
    )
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
    for task in done:
        if task.exception():
            logging.getLogger(__name__).warning(
                "hadith sources: a phrase failed: %s", task.exception()
            )
            continue
        for h in task.result():
            key = (str(h.bookId), h.pageSequence)
            if key in candidates:
                continue
            candidates[key] = Candidate(*key, h.volume, str(h.page), {"words"})
    for p in passages:
        key = (str(p["bookId"]), int(p["sequence"]))
        if key in candidates:
            candidates[key].found_by.add("meaning")
            continue
        candidates[key] = Candidate(
            *key, p.get("volume"), str(p.get("page") or ""), {"meaning"}, p.get("text") or ""
        )

    # 2. checked in code
    kept = await asyncio.to_thread(check_pages, settings, list(candidates.values()), wanted)

    # 3. grouped by work and author
    info = await book_info({int(c.book_id) for c in kept if c.book_id.isdigit()})
    sources: dict[tuple, dict] = {}
    for c in kept:
        b = info.get(c.book_id)
        if not b:
            continue
        # by title and author's name, not the author's id: the catalogue has the same author
        # more than once (al-Kafi's editions under two records, one without a death year)
        key = (
            normalize(base_title(b["title"])),
            normalize(base_title(b["author"] or "")) or b["authorId"],
        )
        s = sources.get(key)
        if s is None:
            s = sources[key] = {
                "title": base_title(b["title"]),
                "author": b["author"],
                "deathYear": death_year(b["deathLabel"], b["deathYear"]),
                "deathLabel": b["deathLabel"],
                "role": role_of(b["title"], [title for title, _ in b["subjects"]]),
                "sect": sect_of(b["subjects"]),
                "editions": {},
                "places": [],
            }
        s["editions"][b["workId"]] = b["title"]
        if (
            s["deathYear"] is None
            and (year := death_year(b["deathLabel"], b["deathYear"])) is not None
        ):
            s["deathYear"], s["deathLabel"] = year, b["deathLabel"]
        text_, start, end, place_chain = snippet(c.shown, probes)
        s["places"].append(
            {
                "bookId": c.book_id,
                "edition": b["title"],
                "volume": c.volume,
                "page": c.page,
                "sequence": c.sequence,
                "score": c.score,
                "inFootnote": c.in_footnote,
                "foundBy": sorted(c.found_by),
                "snippet": text_,
                "matchStart": start,
                "matchEnd": end,
                "chain": place_chain,
            }
        )

    out = []
    for s in sources.values():
        if sect and s["sect"] != sect:
            continue
        # the pages with the hadith in the book's own text first, then the footnotes
        s["places"].sort(
            key=lambda p: (p["inFootnote"], -p["score"], str(p["volume"]), p["sequence"])
        )
        best = s["places"][0]
        s["score"] = best["score"]
        s["group"] = group_of(s["role"], s["deathYear"], best["inFootnote"])
        s["match"] = "full" if s["score"] >= FULL else "partial"
        s["editions"] = [{"workId": w, "title": t} for w, t in s["editions"].items()]
        s["placeCount"] = len(s["places"])
        s["places"] = s["places"][:PLACES_PER_SOURCE]
        out.append(s)
    # 4. the groups in order, the oldest author first in each
    out.sort(
        key=lambda s: (
            GROUPS.index(s["group"]),
            s["deathYear"] is None,
            s["deathYear"] or 0,
            s["title"],
        )
    )
    timings["totalMs"] = chat_service._ms(t)
    return {
        "chain": chain,
        "searched": text,
        "phrases": probes,
        "pagesChecked": len(candidates),
        "complete": not pending,
        "groups": {g: sum(s["group"] == g for s in out) for g in GROUPS},
        "sources": out,
        "timings": timings,
    }
