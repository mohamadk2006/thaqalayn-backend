"""«نتائج قريبة»: the pages GET /api/search leaves out because the words are not exactly the
phrase typed. Two things are allowed here and nothing else:

* attached letters: «الصبر» also finds «والصبر», «بالصبر», «للصبر» (word_forms);
* the words near each other, in any order, not adjacent: «الصبر البلاء» finds «البلاء والصبر».

No stemming, and no new index: each word becomes a short list of real forms, the GIN index on
pages.search_tsv finds the pages that hold one form of every word, and the distance is checked
here from the word positions stored in the tsvector (`<N>` in a tsquery means exactly N apart).

search_service.py is only read from: GET /api/search must not change.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
from collections import Counter, OrderedDict, defaultdict, deque
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db import get_sessionmaker
from app.schemas.catalog import LibraryOut, SubjectOut
from app.schemas.search import MatchRange, NearHit
from app.services import search_service
from app.services.arabic import _MARKS, normalize

BUDGET_SECONDS = 4.0
# Kept back for reading the pages' text, and for the pages already found (see _candidates).
_TEXT_RESERVE = 0.8
_LAST_RESERVE = 0.2  # of it, for the books' titles at the very end
_HELD_RESERVE = 0.5
_FIND_SECONDS = 1.5  # the whole-library lookup; past it the books are taken in order
AT_ONCE = 2  # near searches running together, over all the worker processes
_SLOT_WAIT = 0.6
_LOCK_KEY = 0x6E656172  # advisory locks (_LOCK_KEY, 1..AT_ONCE), held by the transaction
RATE_PER_MINUTE = 40  # per address, in each worker process

DISTANCE = 10  # words apart at the most, for two words; each further word allows one more
MAX_WORDS = 10
MAX_PER_BOOK = 3  # shown, the first ones of the book; or one long book fills the list
_SPARE_PER_BOOK = 1  # looked at besides those, for the passages _passages() leaves out
_FEW_PAGES = 2000
_BATCH_PAGES = 800
_CHECK_AT_ONCE = 200  # what is checked is kept even if the time ends in the next lot
# Taking the books in order has found nothing for so long: first check the pages in hand.
_FRUITLESS_SECONDS = 0.8
_WORTH_GOING_ON = 0.4  # seconds; with less left, the books are not taken up again
_FIRST_BOOKS = 8
_MAX_BOOKS = 4000
TOO_COMMON = 0.10  # of all pages

_CACHE_SECONDS = 300
_CACHE_ENTRIES = 1000
_cache: OrderedDict[tuple, tuple[float, tuple[str, list[NearHit]]]] = OrderedDict()
_recent: dict[str, deque] = defaultdict(deque)


class TooManySearches(Exception):
    pass


def allow(who: str, now: float | None = None) -> None:
    """Counts a search by `who`; raises TooManySearches past RATE_PER_MINUTE a minute."""
    now = time.monotonic() if now is None else now
    times = _recent[who]
    while times and now - times[0] > 60:
        times.popleft()
    if len(times) >= RATE_PER_MINUTE:
        raise TooManySearches
    times.append(now)
    if len(_recent) > 5000:  # forget addresses idle for a minute
        for k in [k for k, v in _recent.items() if not v or now - v[-1] > 60]:
            del _recent[k]


# ── the forms of a word ──────────────────────────────────────────────────────────

_WITH_AL = ("ال", "وال", "فال", "بال", "كال", "لل", "ولل", "فلل", "وبال", "وكال", "فبال")
# Not ك and س: «كلام» (on 453,106 pages) would drown «لام» (56,805), «سعيد» «عيد».
_BARE = ("و", "ف", "ب", "ل")
_ALLAH = ("الله", "والله", "فالله", "بالله", "وبالله", "تالله", "لله", "ولله", "فلله")
# Words of their own that only look like a shorter word with a letter before it (normalized
# spelling). Seeded from the pairs among the library's 1,000 commonest words.
_NOT_ATTACHED = frozenset(
    "بلغه كلام سعيد كمال كريم سماء "
    "واحد واحده واحدا وجهه وجود وجوب وحيد وكيل وضوء وقوع ولاده ولايه وفاه وصيه وزير وراء "
    "فلان فساد فصول فلاح فراق فقيه "
    "بعده بعيد بيان بلاد بلاء بلال برهان بصير بحار بنات بناء بقاء بدايه "
    "لباس لسان لقاء".split())


def word_forms(word: str) -> list[str]:
    """`word` (normalized) and the forms it takes with attached letters; the word itself is
    always first. A word typed with ال keeps it: «الصبر» does not find «صبر»."""
    if word == "الله":
        return list(_ALLAH)
    with_al = word.startswith("ال")
    base = word[2:] if with_al else word
    if len(base) < 3 or not all("ء" <= ch <= "ي" for ch in word):
        return [word]
    forms = [word]
    for prefix in _WITH_AL:
        if prefix.endswith("لل") and base[0] == "ل":
            forms.append(prefix[:-2] + "لل" + base[1:])  # ل + اللغة is written للغة
        else:
            forms.append(prefix + base)
    if not with_al:
        forms += [prefix + base for prefix in _BARE]
    return [f for f in dict.fromkeys(forms) if f == word or f not in _NOT_ATTACHED]


class _Query:
    """The words typed, as groups of forms. Words that share a form («صبر الصبر», a word
    typed twice) are one group needed that many times, so that one word on the page never
    stands for two of the query."""

    def __init__(self, tokens: list[str], common: frozenset[str] = frozenset(),
                 distance: int = DISTANCE):
        """`common`: words on most pages («على»), taken only as typed. Their forms are other
        words («العلى») and make the lookup slow. «الله» keeps its own."""
        self.tokens = tokens
        groups: list[tuple[set[str], int]] = []
        for token in tokens:
            as_typed = token in common and token != "الله"
            forms, count = {token} if as_typed else set(word_forms(token)), 1
            apart = []
            for other, n in groups:
                if other & forms:
                    forms, count = forms | other, count + n
                else:
                    apart.append((other, n))
            groups = [*apart, (forms, count)]
        self.single = len(tokens) == 1
        if self.single:
            groups = [(groups[0][0] - {tokens[0]}, 1)]
        self.groups = groups
        self.need = [n for _, n in groups]
        self.group_of = {form: g for g, (forms, _) in enumerate(groups) for form in forms}
        self.max_span = distance + len(tokens) - 2

    def tsquery(self) -> str:
        # Words are \w+ only, so quoting them is enough.
        sql = " & ".join("(" + " | ".join(f"'{f}'" for f in sorted(forms)) + ")"
                         for forms, _ in self.groups)
        return f"{sql} & !'{self.tokens[0]}'" if self.single else sql

    def closest(self, found: list[tuple[int, str]]) -> tuple[int, int] | None:
        """The (first, last) position of the shortest stretch holding every word, if it is
        short enough; `found` is (position, form), sorted."""
        have = [0] * len(self.need)
        missing = sum(self.need)
        best = None
        start = 0
        for position, form in found:
            g = self.group_of[form]
            have[g] += 1
            if have[g] <= self.need[g]:
                missing -= 1
            while missing == 0:
                first, first_form = found[start]
                if best is None or position - first < best[1] - best[0]:
                    best = (first, position)
                g = self.group_of[first_form]
                have[g] -= 1
                if have[g] < self.need[g]:
                    missing += 1
                start += 1
        return best if best and best[1] - best[0] <= self.max_span else None

    def has_phrase(self, at: dict[str, list[int]]) -> bool:
        """Whether the page holds the exact phrase: then it belongs to GET /api/search."""
        rest = [set(at.get(token, ())) for token in self.tokens]
        return any(all(p + k in rest[k] for k in range(len(rest))) for p in rest[0])

    def is_near(self, at: dict[str, list[int]]) -> bool:
        found = sorted((p, form) for form, positions in at.items()
                       if form in self.group_of for p in positions)
        return self.closest(found) is not None and not self.has_phrase(at)


# ── finding the pages ────────────────────────────────────────────────────────────


class _OutOfTime(Exception):
    pass


class _Clock:
    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def left(self, reserve: float = 0.0) -> float:
        return self.end - reserve - time.monotonic()


async def _rows(session, clock: _Clock, reserve: float, sql: str, params: dict,
                at_most: float | None = None) -> list:
    """Runs one query in what is left of the time; _OutOfTime when it is not enough."""
    seconds = clock.left(reserve)
    if at_most is not None:
        seconds = min(seconds, at_most)
    if seconds < 0.02:
        raise _OutOfTime
    try:
        async with session.begin_nested():
            await session.execute(text(f"SET LOCAL statement_timeout = '{int(seconds * 1000)}'"))
            return list((await session.execute(text(sql), params)).all())
    except DBAPIError as exc:
        if "statement timeout" not in str(exc):
            raise
        raise _OutOfTime from exc


async def _add_near(session, clock, reserve, query: _Query, rows: list, near: list,
                    wanted: int, checked: set[int]) -> None:
    """Adds to `near` those of `rows`, in their order, until there are `wanted`, and no more of
    one book than can be shown: the rest of its pages are not even checked. `checked` (page ids)
    are passed over, and grow."""
    most = MAX_PER_BOOK + _SPARE_PER_BOOK
    per_book = Counter(r.book_id for r in near)
    start = 0
    while start < len(rows) and len(near) < wanted:
        lot = []
        while start < len(rows) and len(lot) < _CHECK_AT_ONCE:
            if per_book[rows[start].book_id] < most and rows[start].id not in checked:
                lot.append(rows[start])
            start += 1
        found = await _near_pages(session, clock, reserve, query, lot)
        checked.update(r.id for r in lot)
        for row in found:
            if per_book[row.book_id] < most:
                per_book[row.book_id] += 1
                near.append(row)


async def _near_pages(session, clock, reserve, query: _Query, rows: list) -> list:
    """Those of `rows` (id, book_id, sequence) where the words really are near."""
    if query.single or not rows:
        return rows
    found: dict[int, dict[str, list[int]]] = defaultdict(dict)
    wanted = set(query.group_of) | set(query.tokens)
    for page_id, lexeme, positions in await _rows(
            session, clock, reserve,
            "SELECT p.id, t.lexeme, t.positions FROM pages p, unnest(p.search_tsv) t"
            " WHERE p.id = ANY(CAST(:ids AS bigint[])) AND t.lexeme = ANY(CAST(:forms AS text[]))",
            {"ids": [r.id for r in rows], "forms": sorted(wanted)}):
        found[page_id][lexeme] = list(positions or ())
    return [r for r in rows if query.is_near(found[r.id])]


# The words by themselves, before anything is joined to them: see _find_pages.
_FIND = """
    SELECT p.id, p.book_id, p.sequence FROM pages p
    WHERE p.search_tsv @@ (SELECT CAST(:tsquery AS tsquery)) {books} LIMIT :take"""
# {few}: for one word every page found is a result, so a book gives only its first ones.
_FIND_IN_BOOKS = """
    WITH m AS MATERIALIZED (
        SELECT p.id, p.book_id, p.sequence,
               row_number() OVER (PARTITION BY p.book_id ORDER BY p.sequence) AS nth
        FROM pages p
        WHERE p.book_id = ANY(CAST(:books AS bigint[]))
          AND p.search_tsv @@ (SELECT CAST(:tsquery AS tsquery)))
    SELECT m.id, m.book_id, m.sequence FROM m
    JOIN unnest(CAST(:books AS bigint[])) WITH ORDINALITY AS u(book_id, rn)
      ON u.book_id = m.book_id
    {few}
    ORDER BY u.rn, m.sequence LIMIT :take"""


async def _candidates(session, clock, query: _Query, order: list[int], filtered: bool,
                      wanted: int) -> tuple[list, bool]:
    """(pages in the books' order, whether the search was finished): up to about `wanted`.

    When the words are together on few pages of the library, those are sorted and checked.
    Otherwise the books are taken in their order, a batch at a time, until enough is found.
    Words on many pages but rarely near («شرح حال علماء») find nothing that way for long: then
    the pages the first lookup brought are checked, so that something is shown, and the books
    are taken up again where they were left, for the time that remains."""
    rank = {book_id: n for n, book_id in enumerate(order)}
    tsquery = query.tsquery()

    def key(row):
        return rank[row.book_id], row.sequence

    held: list = []
    try:
        held = await _rows(
            session, clock, _TEXT_RESERVE + _HELD_RESERVE,
            _FIND.format(books="AND p.book_id = ANY(CAST(:books AS bigint[]))" if filtered else ""),
            {"tsquery": tsquery, "take": _FEW_PAGES + 1, **({"books": order} if filtered else {})},
            at_most=_FIND_SECONDS)
        all_held = len(held) <= _FEW_PAGES
    except _OutOfTime:
        all_held = False
    held = sorted((r for r in held if r.book_id in rank), key=key)  # published (and filtered)

    near: list = []
    checked: set[int] = set()
    if all_held:
        try:
            await _add_near(session, clock, _TEXT_RESERVE, query, held, near, wanted, checked)
        except _OutOfTime:
            return near, False
        return near, True

    start, size = 0, _FIRST_BOOKS  # where the books were left, and how many to take next
    take = wanted if query.single else _BATCH_PAGES
    few = f"WHERE m.nth <= {MAX_PER_BOOK + _SPARE_PER_BOOK}" if query.single else ""

    async def take_books(wanted: int, reserve: float, fruitless: float | None) -> bool:
        """Goes on through the books; whether it ended by itself, with enough or at the last
        book. `fruitless`: when to stop if nothing was found."""
        nonlocal start, size
        try:
            while start < len(order) and len(near) < wanted:
                books = order[start:start + size]
                rows = await _rows(
                    session, clock, reserve, _FIND_IN_BOOKS.format(few=few),
                    {"tsquery": tsquery, "books": books, "take": take},
                    at_most=fruitless - time.monotonic() if fruitless and not near else None)
                if query.single and len(rows) >= take:
                    near[:] = rows
                    return True
                next_start = start + len(books)
                found = len(rows)
                if len(rows) >= take:  # cut off: go on from the book it stopped in
                    last = rows[-1].book_id
                    if last != rows[0].book_id:
                        rows = [r for r in rows if r.book_id != last]
                        next_start = rank[last]
                    else:
                        next_start = rank[last] + 1
                await _add_near(session, clock, reserve, query, rows, near, wanted, checked)
                # Books with more pages than one batch can bring would be read for nothing.
                useful = (next_start - start) * take * 3 // (found * 2) if found else _MAX_BOOKS
                start = next_start
                # Every batch reads the words' whole entries in the index again, so few large
                # batches are cheaper: as many books as should fill the list, by what was found.
                expected = (wanted - len(near)) * start // len(near) * 3 // 2 if near else size * 10
                size = max(1, min(max(size * 3, expected), useful, _MAX_BOOKS))
            return True
        except _OutOfTime:
            return False

    if not held:  # not even the first lookup was quick enough: nothing to fall back on
        return near, await take_books(wanted, _TEXT_RESERVE, None)
    if await take_books(wanted, _TEXT_RESERVE + _HELD_RESERVE,
                        time.monotonic() + _FRUITLESS_SECONDS):
        return near, True
    # A hard search: no more than fills the list with a few to spare, so that it gives its
    # place to another as soon as it can.
    enough = wanted * 5 // 8
    finished = False
    try:
        await _add_near(session, clock, _TEXT_RESERVE, query, held, near, enough, checked)
        if len(near) < enough and clock.left(_TEXT_RESERVE) > _WORTH_GOING_ON:
            finished = await take_books(enough, _TEXT_RESERVE, None)
    except _OutOfTime:
        pass
    return sorted(near, key=key), finished


# ── the pages' text ──────────────────────────────────────────────────────────────

_WORD = re.compile(rf"\w(?:\w|{_MARKS})*")
# A table of contents or an index: dotted lines, or most lines ending in a page number, or one
# word in four a number («محمد بن خالد : 195 / 196 / 305»).
_LEADERS = re.compile(r"(?:[.…·_]\s?){4,}")
_ENDS_IN_NUMBER = re.compile(r"\d[\s).\]]*$")
_SAME_TEXT = 0.6  # share of common words above which two passages are the same
_CONTEXT = 8


def _is_contents(page: str) -> bool:
    if len(_LEADERS.findall(page)) >= 4:
        return True
    words = _WORD.findall(page)
    if len(words) >= 40 and sum(w.isdigit() for w in words) >= 0.25 * len(words):
        return True
    lines = [line for line in page.splitlines() if line.strip()]
    return len(lines) >= 8 and sum(
        bool(_ENDS_IN_NUMBER.search(line)) for line in lines) >= 0.6 * len(lines)


def _cut(page: str, query: _Query) -> tuple[str, list[MatchRange], frozenset[str]] | None:
    """(snippet, highlighted words, the words around them) of the closest place in `page`, the
    original text with its tashkeel. None if the words are not found near each other in it."""
    words = [(m.start(), m.end(), normalize(m.group())) for m in _WORD.finditer(page)]
    found = [(n, w) for n, (_, _, w) in enumerate(words) if w in query.group_of]
    stretch = query.closest(found)
    if stretch is None:
        return None
    first, last = stretch
    marked = [words[n][:2] for n, _ in found if first <= n <= last]
    start = max(0, marked[0][0] - search_service._SNIPPET_RADIUS)
    end = min(len(page), marked[-1][1] + search_service._SNIPPET_RADIUS)
    while start > 0 and not page[start].isspace():
        start -= 1
    while end < len(page) and not page[end].isspace():
        end += 1
    snippet = page[start:end]
    start += len(snippet) - len(snippet.lstrip())
    around = frozenset(w for _, _, w in words[max(0, first - _CONTEXT):last + _CONTEXT + 1])
    return (snippet.strip(), [MatchRange(start=a - start, end=b - start) for a, b in marked],
            around)


def _read(books_root: Path, query: _Query, rows: list) -> list:
    """_cut() for pages of one book, in one thread: the first page read of a book builds its
    page index, which two threads would do twice."""
    cuts = []
    for row in rows:
        page = search_service._load_page_text(books_root, row.book_id, row.sequence, {})
        cuts.append(None if page is None or _is_contents(page) else _cut(page, query))
    return cuts


async def _passages(clock, query, rows, limit, books_root) -> tuple[list, bool]:
    """((row, snippet, matches) for the first `limit` rows worth showing, whether none was
    left out for lack of time). A passage already in the list, from another book or page, and
    tables of contents are skipped."""
    shown: list = []
    seen: list[frozenset] = []
    per_book: Counter = Counter()
    in_time = True
    for start in range(0, len(rows), 8):
        if len(shown) >= limit:
            break
        if clock.left(_LAST_RESERVE) <= 0:
            return shown, False
        books = [list(pages) for _, pages in
                 itertools.groupby(rows[start:start + 8], key=lambda r: r.book_id)]
        tasks = [asyncio.create_task(asyncio.to_thread(_read, books_root, query, pages))
                 for pages in books]
        try:
            await asyncio.wait(tasks, timeout=clock.left(_LAST_RESERVE))
        finally:
            for task in tasks:
                task.cancel()  # no effect on the finished ones
        for pages, task in zip(books, tasks, strict=True):
            if not task.done() or task.cancelled():
                in_time = False
                continue
            for row, cut in zip(pages, task.result(), strict=True):
                if (cut is None or len(shown) >= limit
                        or per_book[row.book_id] >= MAX_PER_BOOK):
                    continue
                snippet, matches, around = cut
                if any(len(around & s) >= _SAME_TEXT * len(around | s) for s in seen):
                    continue
                seen.append(around)
                per_book[row.book_id] += 1
                shown.append((row, snippet, matches))
    return shown, in_time


async def _hits(session, shown) -> list[NearHit]:
    rows = (await session.execute(text(f"""
        WITH candidates AS (
            SELECT p.id, p.book_id, p.sequence, p.page_number, p.section_id, 0 AS score
            FROM pages p WHERE p.id = ANY(CAST(:ids AS bigint[])))
        {search_service._FINAL_SELECT}"""), {"ids": [row.id for row, *_ in shown]})).all()
    by_page = {(r.book_id, r.sequence): r for r in rows}

    def decoded(value):
        return (json.loads(value) if isinstance(value, str) else value) or []

    hits = []
    for row, snippet, matches in shown:
        r = by_page.get((row.book_id, row.sequence))
        if r is None:
            continue
        hits.append(NearHit(
            bookId=str(r.book_id), workId=str(r.work_id), workTitle=r.work_title, title=r.title,
            author=r.author or "", volume=r.volume,
            subjects=[SubjectOut(**s) for s in decoded(r.subjects_json)],
            libraries=[LibraryOut(id=str(x["id"]), title=x["title"],
                                  parentId=None if x["parentId"] is None else str(x["parentId"]))
                       for x in decoded(r.libraries_json)],
            sectionTitle=r.section_title, page=r.page_number, pageSequence=r.sequence,
            snippet=snippet, matches=matches))
    return hits


# ── the search ───────────────────────────────────────────────────────────────────


async def _take_slot(session) -> bool:
    """One of AT_ONCE places, counted by PostgreSQL so that it holds over all the worker
    processes. The transaction holds it: it is given back however the search ends."""
    until = time.monotonic() + _SLOT_WAIT
    while True:
        for slot in range(1, AT_ONCE + 1):
            if (await session.execute(text("SELECT pg_try_advisory_xact_lock(:key, :slot)"),
                                      {"key": _LOCK_KEY, "slot": slot})).scalar():
                return True
        if time.monotonic() >= until:
            return False
        await asyncio.sleep(0.1)


async def search(*, query: str, limit: int, books_root: Path, filters: dict | None = None,
                 distance: int = DISTANCE) -> tuple[str, list[NearHit]]:
    """(status, hits), never later than BUDGET_SECONDS."""
    tokens = re.findall(r"\w+", normalize(query))
    if not tokens or len(tokens) > MAX_WORDS:
        return "none", []
    filters = {k: v for k, v in (filters or {}).items() if v}
    if len(tokens) == 1:
        distance = DISTANCE  # nothing to be near to: one answer, kept once
    key = (tuple(tokens), limit, distance,
           tuple(sorted((k, tuple(sorted(map(str, v)))) for k, v in filters.items())))
    kept = _cache.get(key)
    if kept and time.monotonic() - kept[0] < _CACHE_SECONDS:
        _cache.move_to_end(key)
        return kept[1]
    try:
        # The budget is kept inside; this is for what has no time limit of its own, such as
        # waiting for a database connection.
        async with asyncio.timeout(BUDGET_SECONDS):
            answer = await _search(
                _Clock(BUDGET_SECONDS), tokens, limit, books_root, filters, distance)
    except TimeoutError:
        return "timeout", []
    except DBAPIError as exc:
        if "statement timeout" not in str(exc):
            raise
        return "timeout", []
    if answer[0] in ("ok", "none"):
        _cache[key] = (time.monotonic(), answer)
        while len(_cache) > _CACHE_ENTRIES:
            _cache.popitem(last=False)
    return answer


async def _search(clock: _Clock, tokens: list[str], limit: int, books_root: Path,
                  filters: dict, distance: int):
    # Its own session, not the request's: cancelling the search closes it at once.
    async with get_sessionmaker()() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout = '4000'"))
        shares = await search_service._common_words(session)
        common = frozenset(t for t in tokens if (shares.get(t) or 0) > TOO_COMMON)
        if common.issuperset(tokens):
            return "too_common", []
        query = _Query(tokens, common, distance)
        if not all(forms for forms, _ in query.groups):  # one word that takes no letters
            return "none", []
        if not await _take_slot(session):
            return "busy", []
        order = await search_service._book_order(session)
        if filters:
            allowed = set(await search_service.filtered_book_ids(session, **filters) or ())
            order = [book_id for book_id in order if book_id in allowed]
        if not order:
            return "none", []
        # As in GET /api/search: never read the pages table from its start.
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        # Twice what is shown: the same passage in several books is listed once.
        rows, finished = await _candidates(
            session, clock, query, order, bool(filters), limit * 2)
        shown, in_time = await _passages(clock, query, rows[:limit * 2], limit, books_root)
        # _rows left its own, shorter limit behind.
        left = max(50, int(clock.left() * 1000))
        await session.execute(text(f"SET LOCAL statement_timeout = '{left}'"))
        hits = await _hits(session, shown) if shown else []
    if len(hits) >= limit or (finished and in_time):
        return ("ok" if hits else "none"), hits
    return ("partial" if hits else "timeout"), hits
