"""Full-library search: the implementation the API contract deliberately hides.

Matching runs against the GIN-indexed `search_tsv` column (fast, proven correct against
real diacritized text). Words match exactly as typed, after normalization only
(tashkeel/hamza/etc., see app/services/arabic.py) -- no stemming, so "الاغتسال ليلا" does
not also find "الاغتسال بالليل". Snippets are
extracted separately, from each matched page's *original* text via `find_original_match`
-- ts_headline() would return normalized (tashkeel-stripped, stemmed) text instead, and a
search result has to show the user real text.

`pages` does not store that text (see Page's docstring in app/models/library.py) -- only
the search index computed from it, to avoid duplicating ~30 GB of already-downloadable
text inside the database. So a hit's original text is read back from the book's own JSON
file on BOOKS_ROOT, on demand, for each of the (at most `limit`) rows a query actually
returns -- never for the full set of candidates the GIN index narrows down, so the extra
I/O this adds is bounded by page size and result count, not corpus size.

This is the one module search-consuming code should ever import. If PostgreSQL FTS is
ever swapped for something else (Typesense, Meilisearch), this is the only place that
changes -- the router and schema stay as they are.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.catalog import LibraryOut, SubjectOut
from app.schemas.search import SearchHit
from app.services.arabic import SEARCH_TS_CONFIG, find_original_match, normalize
from app.services import reader_service
from app.services.paging import page_text_and_offsets

# Characters of context kept on each side of the match inside a snippet. Large enough to
# give real context, small enough to keep the response light across up to `limit` hits.
_SNIPPET_RADIUS = 90


def _extract_snippet(text_: str, normalized_query: str) -> tuple[str, int | None, int | None]:
    """Return (snippet, matchStart, matchEnd) with the match's position given in the
    *snippet's own* coordinates, snapped to whitespace so words aren't cut mid-way.

    Falls back to the page's own opening text, unhighlighted, if the regex-based locator
    doesn't find the query in this specific page -- a rare SQL/regex tokenization
    divergence, not something that should make the whole hit disappear.
    """
    match = find_original_match(text_, normalized_query)
    if match is None:
        snippet = text_[: 2 * _SNIPPET_RADIUS].strip()
        return snippet, None, None

    start = max(0, match.start() - _SNIPPET_RADIUS)
    end = min(len(text_), match.end() + _SNIPPET_RADIUS)
    # Snap outward to the nearest whitespace so the snippet doesn't open or close
    # mid-word -- but never past the match itself.
    while start > 0 and not text_[start].isspace():
        start -= 1
    while end < len(text_) and not text_[end].isspace():
        end += 1

    snippet = text_[start:end].strip()
    leading_trim = len(text_[start:end]) - len(text_[start:end].lstrip())
    snippet_start = match.start() - start - leading_trim
    snippet_end = match.end() - start - leading_trim
    return snippet, snippet_start, snippet_end


def _load_page_text(books_root: Path, book_id: int, sequence: int, cache: dict) -> str | None:
    """The one place a search hit re-reads its book's JSON file. `cache` is per-call
    (one search() invocation, keyed by book and page).

    Returns None if the file is missing or the page can't be found in it (the DB row
    should always have a matching JSON page, but a search result disappearing a snippet
    is a far better failure than a 500 over a data mismatch that shouldn't happen).
    """
    key = (book_id, sequence)
    if key not in cache:
        # Only that page's bytes are read, through the reader's page index (built once per
        # book): parsing whole books here made every search hit cost a full book parse.
        cache[key] = reader_service.page_text_page(books_root / f"{book_id}.json", sequence)
    page = cache[key]
    if page is None:
        return None
    text_, _offsets = page_text_and_offsets(page)
    return text_
    return None


# A phrase on up to this many pages is found, sorted and counted exactly; on more, it is a
# common word and the total shown is this number. Finding them costs about a millisecond
# each when the pages are not in memory (10,000 took 5-7 seconds for "الصلاة", 2,000 up to
# 4), while the
# page of the ordered results itself takes a fraction of a second.
_MATCH_LIMIT = 1000

# The select over the pages chosen, kept in the order c.rn, c.sequence.
_FINAL_SELECT = """    SELECT
        b.id AS book_id, b.work_id, w.title AS work_title, b.title, b.volume,
        a.name AS author,
        -- A work can belong to more than one of the 39 subjects (see WorkSubject) --
        -- a correlated subquery keeps this a JSON array per hit without joining
        -- work_subjects directly into the main query, which would multiply rows (and
        -- corrupt count(*) OVER () / ts_rank_cd-based ordering) for any work with 2+.
        (SELECT json_agg(json_build_object('id', s.id, 'title', s.title) ORDER BY s.sort_order)
         FROM work_subjects ws JOIN subjects s ON s.id = ws.subject_id
         WHERE ws.work_id = w.id) AS subjects_json,
        -- Same correlated-subquery reasoning as subjects_json, for the independent
        -- library system (see app.models.library.Library) -- a work can belong to any
        -- number of libraries regardless of its subjects.
        (SELECT json_agg(json_build_object('id', lib.id, 'title', lib.title,
                                            'parentId', lib.parent_id) ORDER BY lib.sort_order)
         FROM library_works lw JOIN libraries lib ON lib.id = lw.library_id
         WHERE lw.work_id = w.id) AS libraries_json,
        sec.title AS section_title, c.page_number, c.sequence,
        c.score,
        count(*) OVER () AS total_count
    FROM candidates c
    JOIN books b ON b.id = c.book_id
    JOIN works w ON w.id = b.work_id
    LEFT JOIN authors a ON a.id = b.author_id
    LEFT JOIN sections sec ON sec.id = c.section_id
"""


def filter_conditions(subject_ids, library_ids, languages, author_ids, author_names):
    """(SQL conditions on books b / works w / authors a, their parameters, the names of the
    list parameters) for the given filters. AND across filter kinds, OR within each: a book
    must match at least one selected value per kind, but all kinds that were given."""
    conditions: list[str] = []
    params: dict = {}
    expanding: list[str] = []
    if subject_ids:
        conditions.append(
            "EXISTS (SELECT 1 FROM work_subjects ws "
            "WHERE ws.work_id = w.id AND ws.subject_id IN :subject_ids)"
        )
        params["subject_ids"] = subject_ids
        expanding.append("subject_ids")
    if library_ids:
        conditions.append(
            "EXISTS (SELECT 1 FROM library_works lw "
            "WHERE lw.work_id = w.id AND lw.library_id IN :library_ids)"
        )
        params["library_ids"] = library_ids
        expanding.append("library_ids")
    if languages:
        conditions.append("b.language_code IN :languages")
        params["languages"] = languages
        expanding.append("languages")
    if author_ids:
        conditions.append("b.author_id IN :author_ids")
        params["author_ids"] = author_ids
        expanding.append("author_ids")
    if author_names:
        # The app tracks authors by name only (no ID concept), so match on the same
        # name_norm the authors table was written with -- normalize() here must be the
        # identical fold used to populate that column, or every row would miss.
        conditions.append("a.name_norm IN :author_names")
        params["author_names"] = [normalize(name) for name in author_names]
        expanding.append("author_names")
    return conditions, params, expanding


async def filtered_book_ids(
    session: AsyncSession,
    *,
    subject_ids=None,
    library_ids=None,
    languages=None,
    author_ids=None,
    author_names=None,
    work_ids=None,
) -> list[int] | None:
    """The published books the filters select -- the same selection as search(): the filters
    together, plus the books of the works named. None when no filter was given."""
    conditions, params, expanding = filter_conditions(
        subject_ids, library_ids, languages, author_ids, author_names)
    if not conditions and not work_ids:
        return None
    sides = [(conditions, expanding)] if conditions else []
    if work_ids:
        sides.append((["b.work_id IN :work_ids"], ["work_ids"]))
        params["work_ids"] = work_ids
    ids: set[int] = set()
    for side_conditions, side_expanding in sides:
        statement = text(
            "SELECT b.id FROM books b JOIN works w ON w.id = b.work_id"
            " LEFT JOIN authors a ON a.id = b.author_id"
            " WHERE b.is_published AND " + " AND ".join(side_conditions)
        ).bindparams(*(bindparam(n, expanding=True) for n in side_expanding))
        used = {k: v for k, v in params.items() if k in side_expanding}
        ids.update(r[0] for r in (await session.execute(statement, used)).all())
    return sorted(ids)


async def search(
    session: AsyncSession,
    *,
    query: str,
    page: int,
    limit: int,
    books_root: Path,
    subject_ids: list[str] | None = None,
    library_ids: list[int] | None = None,
    languages: list[str] | None = None,
    author_ids: list[int] | None = None,
    author_names: list[str] | None = None,
    work_ids: list[int] | None = None,
) -> tuple[list[SearchHit], int]:
    """Pages that contain the phrase, in one fixed order: the author's death year (oldest
    first; no year, last), then the work's title, the volume and the page -- so a phrase
    found in al-Kafi's volumes and in Bihar al-Anwar reads al-Kafi 1, 1, 2, then Bihar.

    The books are taken in that order, a batch at a time, until the page is full: a very
    common word fills it from the first batch, where sorting every match of it first
    timed out at 90 seconds on the real library. A rare phrase just goes through every
    batch, each one a GIN lookup."""
    normalized_query = normalize(query)
    if not normalized_query:
        return [], 0

    conditions, filter_params, expanding = filter_conditions(
        subject_ids, library_ids, languages, author_ids, author_names)
    params: dict = {"normalized_query": normalized_query, **filter_params}
    # Each "side" is searched by itself: the filters together, and the works named (the
    # works are added to what the filters select: "(author X AND subject Y) OR work Z").
    # Searched as one (a AND b) OR c condition the planner gave up the per-batch index
    # lookups, and common words took 3-45 seconds instead of half a second.
    sides = [(conditions, expanding)] if conditions or not work_ids else []
    if work_ids:
        sides.append((["b.work_id IN :work_ids"], ["work_ids"]))
        params["work_ids"] = work_ids

    # A query that is merely slow gets this long rather than failing.
    await session.execute(text("SET LOCAL statement_timeout = '30000'"))
    order = await _book_order(session)
    # The same search again within a few minutes (popular words at a busy hour) is answered
    # from memory; a book added or unpublished changes the order's signature, and the key.
    cache_key = (normalized_query, page, limit, _order_cache[1] if _order_cache else None,
                 *(tuple(sorted(map(str, v))) if v else () for v in (
                     subject_ids, library_ids, languages, author_ids, author_names, work_ids)))
    cached = _result_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _RESULT_TTL_SECONDS:
        return cached[1]
    common = await _common_words(session)
    rank = {book_id: n for n, book_id in enumerate(order)}
    wanted = page * limit

    keys: dict[int, tuple] = {}  # page id -> (rank of its book, sequence, book id), merged
    complete = True
    for side_conditions, side_expanding in sides:
        found, side_complete = await _find_pages(
            session, side_conditions, side_expanding, params, order, rank, wanted, common)
        complete = complete and side_complete
        for page_id, book_id, sequence in found:
            keys[page_id] = (rank.get(book_id, len(rank)), sequence, book_id)
    ranked = sorted(keys, key=lambda page_id: keys[page_id][:2])
    chosen = ranked[(page - 1) * limit:wanted]
    if not chosen:
        return _remember(cache_key, ([], 0))
    rows = (await session.execute(text(f"""
        WITH candidates AS (
            SELECT p.id, p.book_id, p.sequence, p.page_number, p.section_id, 0 AS rn,
                   ts_rank_cd(p.search_tsv, q) AS score
            FROM pages p, phraseto_tsquery('{SEARCH_TS_CONFIG}', :normalized_query) q
            WHERE p.id = ANY(:ids)
        )
        {_FINAL_SELECT}"""), {"normalized_query": normalized_query, "ids": chosen})).all()
    by_page = {(row.book_id, row.sequence): row for row in rows}  # the select loses the order
    ordered = [by_page[keys[i][2], keys[i][1]] for i in chosen if (keys[i][2], keys[i][1]) in by_page]
    total = len(keys) if complete else max(_MATCH_LIMIT, len(keys))
    return _remember(cache_key, (_build_hits(ordered, normalized_query, books_root), total))


_RESULT_TTL_SECONDS = 300
_RESULT_CACHE_SIZE = 2000
_result_cache: dict[tuple, tuple[float, tuple]] = {}


def _remember(key: tuple, result: tuple) -> tuple:
    if len(_result_cache) >= _RESULT_CACHE_SIZE:  # drop the oldest
        oldest = sorted(_result_cache, key=lambda k: _result_cache[k][0])
        for old in oldest[: _RESULT_CACHE_SIZE // 4]:
            del _result_cache[old]
    _result_cache[key] = (time.monotonic(), result)
    return result


# A word on more than this share of all pages ("الله" 57%, "من" 80%) is not looked up in
# the index for a small batch of books: its entry lists most of the library, and reading it
# cost ~1 s a batch ("بسم الله الرحمن الرحيم"). The phrase's other words find the pages, and
# the whole phrase is then checked on those.
_COMMON_SHARE = 0.10
_SMALL_BATCH = 16
_COMMON_TTL_SECONDS = 3600
_common_cache: tuple[float, dict[str, float]] | None = None


async def _common_words(session: AsyncSession) -> dict[str, float]:
    """Postgres's own statistics of the pages' words: {word: share of pages}, the commonest."""
    global _common_cache
    if _common_cache and time.monotonic() - _common_cache[0] < _COMMON_TTL_SECONDS:
        return _common_cache[1]
    rows = (await session.execute(text(
        "SELECT e, f FROM pg_stats,"
        " unnest(most_common_elems::text::text[], most_common_elem_freqs) x(e, f)"
        " WHERE tablename = 'pages' AND attname = 'search_tsv'"))).all()
    _common_cache = (time.monotonic(), {e: f for e, f in rows if f is not None})
    return _common_cache[1]


async def _find_pages(session, conditions, expanding, params, order, rank, wanted, common=None):
    """((page id, book id, sequence) of the pages that match under `conditions`, whether
    that is all of them). Either every match, when there are few enough to find through the
    index and sort here, or -- for a common word -- the first `wanted` in the books' order."""
    extra = (" AND " + " AND ".join(conditions)) if conditions else ""

    def statement(sql: str):
        stmt = text(sql)
        if expanding:
            stmt = stmt.bindparams(*(bindparam(name, expanding=True) for name in expanding))
        return stmt

    match_from = f"""
        FROM pages p
        JOIN books b ON b.id = p.book_id AND b.is_published,
        phraseto_tsquery('{SEARCH_TS_CONFIG}', :normalized_query) q
        WHERE p.search_tsv @@ q"""
    if conditions:
        # 0. A filtered search takes the filter's books first and searches only their pages:
        #    the planner then ANDs the book index with the word index. With the filter checked
        #    after the match instead, a phrase common in the library but rare in the subject
        #    ("نهج البلاغة" in medicine: 366 pages) rechecked all 85,000 pages holding it and
        #    timed out at 45 s; this way it takes 0.16 s. The books' order is narrowed the same
        #    way, so the batches of step 2 hold only the filter's books.
        book_ids = [r[0] for r in (await session.execute(statement(
            "SELECT b.id FROM books b JOIN works w ON w.id = b.work_id"
            f" LEFT JOIN authors a ON a.id = b.author_id WHERE b.is_published{extra}"),
            params)).all()]
        if not book_ids:
            return [], True
        params = {**params, "filter_book_ids": book_ids}
        match_from += " AND p.book_id = ANY(CAST(:filter_book_ids AS bigint[]))"
        allowed = set(book_ids)
        order = [book_id for book_id in order if book_id in allowed]

    # 1. Most phrases match few enough pages to find them all through the index and sort
    #    them here: exact order, exact total. Words that are each common but rarely
    #    adjacent ("العلم نور": 112,650 pages hold both, 534 hold the phrase) make the index
    #    scan recheck every page that holds both words: 8 seconds the first time, 0.2 after.
    #    A search that takes over 15 seconds is made again with gin_fuzzy_search_limit, which
    #    thins that scan at random and so finds only some of the pages (206 of the 534).
    #    Always through the GIN index: for a very common word ("النار", 294,000 pages) the
    #    planner otherwise reads the pages table from the start, detoasting every page's
    #    tsvector until it has 1,001 matches -- 1.6-4.6 s each, mostly disk, and searches
    #    running together then queue on it (15-30 s at five users). Through the index the
    #    same 1,001 take 0.1-0.2 s.
    match_sql = text(f"SELECT p.id, p.book_id, p.sequence {match_from} LIMIT {_MATCH_LIMIT + 1}")
    try:
        async with session.begin_nested():
            await session.execute(text("SET LOCAL statement_timeout = '15000'"))
            await session.execute(text("SET LOCAL gin_fuzzy_search_limit = 0"))
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            found = (await session.execute(match_sql, params)).all()
    except DBAPIError as exc:
        if "statement timeout" not in str(exc):
            raise
        await session.execute(text("SET LOCAL gin_fuzzy_search_limit = 100000"))
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        found = (await session.execute(match_sql, params)).all()
    await session.execute(text("SET LOCAL statement_timeout = '30000'"))  # the 15s was for this
    await session.execute(text("SET LOCAL enable_seqscan = on"))  # and this, for this query only
    if len(found) <= _MATCH_LIMIT:
        return [(r.id, r.book_id, r.sequence) for r in found], True

    # 2. A phrase on more pages than that is a common word: its first matches in the order
    #    are found by taking the books a batch at a time until enough are found, where
    #    sorting all of them timed out at 90 seconds.
    #    A batch ANDs the word index with the book index, as in step 0. Joined to the books
    #    instead, it read every page of the batch: a phrase on a little over 1,000 pages, few
    #    of them in the first books ("المدرسي", 1,480), failed after 48 seconds; now 0.1-0.9
    #    a batch. The query is in a subselect so that the planner does not guess from its
    #    words: thinking a phrase rare ("نهج البلاغة", 85,000 pages) it left the book index out.
    await session.execute(text("SET LOCAL gin_fuzzy_search_limit = 0"))
    batch_sql = text(f"""
        WITH m AS MATERIALIZED (  -- by itself: joined at once, it goes by the books again
            SELECT p.id, p.book_id, p.sequence FROM pages p
            WHERE p.book_id = ANY(CAST(:ids AS bigint[]))
              AND p.search_tsv @@ (SELECT phraseto_tsquery('{SEARCH_TS_CONFIG}',
                                                           :normalized_query)))
        SELECT m.id, m.book_id, m.sequence FROM m
        JOIN unnest(CAST(:ids AS bigint[])) WITH ORDINALITY AS u(book_id, rn)
          ON u.book_id = m.book_id
        JOIN books b ON b.id = m.book_id AND b.is_published
        ORDER BY u.rn, m.sequence
        LIMIT :take""")  # `order` already holds only the filter's books
    words = params["normalized_query"].split()
    index_words = [w for w in words if (common or {}).get(w, 0) < _COMMON_SHARE]
    small_sql = None
    if index_words and len(index_words) < len(words):
        small_sql = text(f"""
            SELECT m.id, m.book_id, m.sequence FROM (
                SELECT p.id, p.book_id, p.sequence FROM pages p
                WHERE p.book_id = ANY(CAST(:ids AS bigint[]))
                  AND p.search_tsv @@ plainto_tsquery('{SEARCH_TS_CONFIG}', :index_words)
                  AND (p.search_tsv || ''::tsvector)
                      @@ phraseto_tsquery('{SEARCH_TS_CONFIG}', :normalized_query)) m
            JOIN unnest(CAST(:ids AS bigint[])) WITH ORDINALITY AS u(book_id, rn)
              ON u.book_id = m.book_id
            ORDER BY u.rn, m.sequence
            LIMIT :take""")  # `order` already holds only published books (and the filter's)
    rows: list = []
    start, size = 0, _FIRST_BATCH
    while start < len(order) and len(rows) < wanted:
        sql = small_sql if small_sql is not None and size <= _SMALL_BATCH else batch_sql
        extra_params = {"index_words": " ".join(index_words)} if sql is small_sql else {}
        got = await session.execute(sql, {
            **params, **extra_params, "ids": order[start:start + size], "take": wanted - len(rows)})
        rows.extend(got.all())
        start += size
        size = min(size * 3, _MAX_BATCH)
    return [(r.id, r.book_id, r.sequence) for r in rows], False


def _build_hits(rows, normalized_query: str, books_root: Path) -> list[SearchHit]:
    hits = []
    page_text_cache: dict[int, dict | None] = {}
    for row in rows:
        original_text = _load_page_text(books_root, row.book_id, row.sequence, page_text_cache)
        if original_text is None:
            # Should not happen (a DB row with no matching JSON page), but a missing
            # snippet is a far better failure than a 500 over a data mismatch that
            # shouldn't exist -- the hit still carries a real book, page, and score.
            snippet, match_start, match_end = "", None, None
        else:
            snippet, match_start, match_end = _extract_snippet(original_text, normalized_query)
        subjects_raw = row.subjects_json
        if isinstance(subjects_raw, str):
            subjects_raw = json.loads(subjects_raw)
        libraries_raw = row.libraries_json
        if isinstance(libraries_raw, str):
            libraries_raw = json.loads(libraries_raw)
        hits.append(
            SearchHit(
                bookId=str(row.book_id),
                workId=str(row.work_id),
                workTitle=row.work_title,
                title=row.title,
                author=row.author or "",
                volume=row.volume,
                subjects=[SubjectOut(**s) for s in (subjects_raw or [])],
                libraries=[
                    LibraryOut(
                        id=str(lib["id"]), title=lib["title"],
                        parentId=str(lib["parentId"]) if lib["parentId"] is not None else None,
                    )
                    for lib in (libraries_raw or [])
                ],
                sectionTitle=row.section_title,
                page=row.page_number,
                pageSequence=row.sequence,
                snippet=snippet,
                matchStart=match_start,
                matchEnd=match_end,
                score=float(row.score),
            )
        )
    return hits


# ── the order of the books ──────────────────────────────────────────────────────

# Hijri years above this are placeholders (one author has 99999), not death years.
_LAST_PLAUSIBLE_DEATH_YEAR = 1500
# A death known only as a century ("قرن 3", "ق 12": 316 authors) is stored as the century's
# number, so its year is not that number: it is the middle of the century (250, 1150);
# "أوائل قرن 6" (early 6th century) is read the same.
# An author with no death year ('معاصر', contemporary, or none recorded) comes last.
# The label with Arabic-Indic digits ("قرن ١") as 0-9.
_LABEL = "translate(a.death_label, '٠١٢٣٤٥٦٧٨٩', '0123456789')"
_BOOK_ORDER_SQL = (
    "(CASE "
    f"WHEN {_LABEL} ~ '(^ق|قرن)[[:space:]]*[0-9]+' "
    f"THEN substring({_LABEL} from '[0-9]+')::int * 100 - 50 "
    f"WHEN a.death_year_hijri BETWEEN 1 AND {_LAST_PLAUSIBLE_DEATH_YEAR} THEN a.death_year_hijri "
    "ELSE 99999 END), w.title_norm, w.id, b.volume NULLS FIRST, b.id"
)
_ORDER_TTL_SECONDS = 60
# (when, the published books' (count, newest id) it was made for, book ids in order)
_order_cache: tuple[float, tuple, list[int]] | None = None
# Small and growing: a phrase this common fills the page from the first book or two, and
# one batch of 300 books took over 30 seconds on a cold cache for "بسم الله الرحمن الرحيم".
_FIRST_BATCH = 4
_MAX_BATCH = 4000


async def _book_order(session: AsyncSession) -> list[int]:
    """Published book ids in order. Kept for a minute (edits of a title or a death year
    show by then), and made again at once when a book is added or unpublished."""
    global _order_cache
    import time

    signature = tuple((await session.execute(text(
        "SELECT count(*), coalesce(max(id), 0) FROM books WHERE is_published"))).one())
    fresh = _order_cache and time.monotonic() - _order_cache[0] < _ORDER_TTL_SECONDS
    if fresh and _order_cache[1] == signature:
        return _order_cache[2]
    rows = await session.execute(text(
        "SELECT b.id FROM books b JOIN works w ON w.id = b.work_id "
        "LEFT JOIN authors a ON a.id = b.author_id WHERE b.is_published "
        f"ORDER BY {_BOOK_ORDER_SQL}"))
    ids = [r[0] for r in rows]
    _order_cache = (time.monotonic(), signature, ids)
    return ids
