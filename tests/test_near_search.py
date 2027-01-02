"""GET /api/search/near, «نتائج قريبة» (app/services/near_search.py)."""

import asyncio
import importlib.util
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.db import get_sessionmaker
from app.main import create_app
from app.services import near_search as N
from app.services import search_service
from app.services.arabic import normalize

IMPORTER = Path(__file__).resolve().parents[1] / "scripts" / "import" / "import_books.py"
spec = importlib.util.spec_from_file_location("import_books", IMPORTER)
import_books = importlib.util.module_from_spec(spec)
sys.modules["import_books"] = import_books
spec.loader.exec_module(import_books)

FAR = " ".join(f"حشو{chr(0x0628 + n)}" for n in range(14))  # fourteen other words
HADITH = ("قال الإمام إن الزنجبيل والقرنفل يستبقان إلى المؤمن فيأتيه القرنفل وهو زنجبيل صبور")

# (id, title, author, death year, pages). «الزنجبيل», «القرنفل»: words of these books only.
BOOKS = [
    (8886101, "كتاب القريب الأول", "مؤلف القريب الأول", 300, [
        "ذكر الزنجبيل القرنفل هنا بالترتيب نفسه.",                     # 1 the phrase itself
        "ثم ذكروا وَالزَّنْجَبِيلِ على شاطئ البحر بِالْقَرَنْفُلِ ليلا.",            # 2 both with letters
        "القرنفل خير من الزنجبيل عند قوم.",                          # 3 the other order
        f"الزنجبيل {FAR} القرنفل.",                                # 4 too far
        "شربوا للزنجبيل فقط.",                                      # 5 one word, للـ
    ]),
    (8886102, "كتاب القريب الثاني", "مؤلف القريب الثاني", 200, [
        HADITH,                                                    # 1
        "مدح زنجبيلا ولم يذكر غيره، وزنجبيل الهند أجود.",              # 2
        "خاتمة خالية.",                                            # 3
    ]),
    (8886103, "كتاب القريب الثالث", "مؤلف القريب الثالث", 400, [
        HADITH + " رواه غيره.",                                     # 1 the same hadith
        "\n".join(f"الزنجبيل والقرنفل .......... {n}" for n in range(10, 16)),  # 2 contents
        "اللَّوزَنْج طعام، وفي للوزنج قول، والحمد لله.",                    # 3 begins with ل
        "طرنوب عند شمروخ ثم طرنوب.",                                # 4 a word twice
        "طرنوب مع شمروخ وحده.",                                     # 5 once only
    ]),
]


def source(title, author, pages):
    body = "".join(f"< صفحة > {n} < / صفحة >\n{p}\n" for n, p in enumerate(pages, 1))
    return (f"checksum\n< اسم الكتاب > {title} < / اسم الكتاب >\n"
            f"< اسم المؤلف > {author} < / اسم المؤلف >\n< الكتاب >\n{body}< / الكتاب >\n")


def forget():
    search_service._order_cache = search_service._common_cache = None
    search_service._result_cache.clear()
    N._cache.clear()
    N._recent.clear()


@pytest.fixture
async def app(tmp_path, monkeypatch):
    forget()

    async def no_common_words(_):  # in so few pages every word is common, once autovacuum counts
        return {}

    monkeypatch.setattr(search_service, "_common_words", no_common_words)
    books_root = tmp_path / "books"
    async with get_sessionmaker()() as session:
        for book_id, title, author, year, pages in BOOKS:
            path = tmp_path / f"{book_id}.abx"
            path.write_text(source(title, author, pages), encoding="utf-8")
            assert await import_books.import_one(session, path, "test", books_root, False) == "ok"
            await session.execute(
                text("UPDATE authors SET death_year_hijri = :y, death_label = :l"
                     " WHERE name_norm = :n"),
                {"y": year, "l": f"{year} هـ", "n": normalize(author)})
        await session.commit()
    app = create_app()
    app.state.settings = get_settings().model_copy(
        update={"books_root": books_root, "near_search": True})
    app.dependency_overrides[get_settings] = lambda: app.state.settings
    yield app
    forget()
    async with get_sessionmaker()() as session:
        for book_id, title, author, *_ in BOOKS:
            await session.execute(text("DELETE FROM books WHERE id = :i"), {"i": book_id})
            await session.execute(text("DELETE FROM library_works WHERE work_id IN"
                                       " (SELECT id FROM works WHERE title_norm = :t)"),
                                  {"t": normalize(title)})
            await session.execute(text("DELETE FROM work_subjects WHERE work_id IN"
                                       " (SELECT id FROM works WHERE title_norm = :t)"),
                                  {"t": normalize(title)})
            await session.execute(text("DELETE FROM works WHERE title_norm = :t"),
                                  {"t": normalize(title)})
            await session.execute(text("DELETE FROM authors WHERE name_norm = :n"),
                                  {"n": normalize(author)})
        await session.execute(text("DELETE FROM subjects WHERE id = 'near-test'"))
        await session.execute(text("DELETE FROM languages WHERE code = 'xx'"))
        await session.execute(text("DELETE FROM libraries WHERE title = 'near-test'"))
        await session.commit()


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def ask(client, q, **params):
    r = await client.get("/api/search/near", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.json()


def places(body):
    return [(int(h["bookId"]) - 8886100, h["pageSequence"]) for h in body["items"]]


def marked(hit):
    return [hit["snippet"][m["start"]:m["end"]] for m in hit["matches"]]


# ── the forms ────────────────────────────────────────────────────────────────────


def test_a_word_typed_with_al_keeps_it():
    forms = N.word_forms("الصبر")
    assert forms[0] == "الصبر"
    assert {"والصبر", "بالصبر", "فالصبر", "كالصبر", "للصبر", "وللصبر"} <= set(forms)
    assert "صبر" not in forms and "وصبر" not in forms


def test_a_word_typed_bare_also_takes_al_but_not_k_or_s():
    forms = set(N.word_forms("صبر"))
    assert {"صبر", "الصبر", "والصبر", "للصبر", "وصبر", "فصبر", "بصبر", "لصبر"} <= forms
    assert not {"كصبر", "سصبر"} & forms


def test_a_word_that_begins_with_lam():
    assert "للغه" in N.word_forms("اللغه") and "للغه" in N.word_forms("لغه")
    assert "لللغه" not in N.word_forms("اللغه")
    assert "وللغه" in N.word_forms("اللغه")


@pytest.mark.parametrize("word", ["لا", "من", "الي", "عن", "الف", "abc", "123"])
def test_short_words_and_other_scripts_stay_as_typed(word):
    assert N.word_forms(word) == [word]


@pytest.mark.parametrize("word, other", [
    ("لام", "كلام"), ("عيد", "سعيد"), ("عيد", "بعيد"), ("مال", "كمال"), ("ريم", "كريم"),
    ("لغه", "بلغه"), ("ماء", "سماء"), ("احد", "واحد"), ("لان", "فلان"), ("ضوء", "وضوء")])
def test_other_words_are_not_forms(word, other):
    assert other not in N.word_forms(word)


def test_allah():
    assert {"الله", "لله", "بالله", "والله", "ولله"} <= set(N.word_forms("الله"))


def test_overlapping_words_are_one_group_needed_twice():
    assert N._Query(["خالد", "محمد", "خالد"]).need.count(2) == 1
    assert N._Query(["صبر", "الصبر"]).need == [2]


def test_very_common_words_are_taken_as_typed():
    q = N._Query(["علي", "الله", "صبر"], frozenset(["علي", "الله"]))
    assert "العلي" not in q.group_of and {"علي", "لله", "والصبر"} <= set(q.group_of)


def test_contents_and_indexes_are_recognised():
    assert N._is_contents("\n".join(f"باب الصبر ........ {n}" for n in range(5)))
    assert N._is_contents("\n".join(f"باب في ذكر الصبر {n}" for n in range(9)))
    assert N._is_contents("محمد بن خالد : 195 / 196 / 305 / 355 " * 8)
    assert not N._is_contents("قال الإمام ( 12 ) الصبر من الإيمان . . .\n" * 12)


def test_the_closest_stretch():
    q = N._Query(["صبر", "بلاء"])
    assert q.closest([(1, "صبر"), (9, "البلاء"), (11, "الصبر")]) == (9, 11)
    assert q.closest([(1, "صبر"), (11, "بلاء")]) == (1, 11)  # ten words apart: the limit
    assert q.closest([(1, "صبر"), (12, "بلاء")]) is None
    for distance in (3, 20):
        q = N._Query(["صبر", "بلاء"], distance=distance)
        assert q.closest([(1, "صبر"), (1 + distance, "بلاء")]) == (1, 1 + distance)
        assert q.closest([(1, "صبر"), (2 + distance, "بلاء")]) is None
    twice = N._Query(["صبر", "بلاء", "صبر"])
    assert twice.closest([(1, "صبر"), (2, "بلاء")]) is None
    assert twice.closest([(1, "صبر"), (2, "بلاء"), (4, "صبر")]) == (1, 4)


# ── the endpoint ─────────────────────────────────────────────────────────────────


async def test_any_order_attached_letters_and_distance_in_the_books_order(client):
    body = await ask(client, "الزنجبيل القرنفل")
    assert body["status"] == "ok"
    # Oldest author first. Not (1, 1), the phrase itself; not (1, 4), too far apart; not
    # (3, 1), the hadith of (2, 1) again; not (3, 2), a table of contents.
    assert places(body) == [(2, 1), (1, 2), (1, 3)]


async def test_the_distance_chosen(client):
    q = "الزنجبيل القرنفل"  # (1, 2) five words apart, (1, 3) three, (1, 4) fifteen
    got = {d: places(await ask(client, q, distance=d)) for d in (3, 10, 20)}
    assert got[3] == [(2, 1), (1, 3)]
    assert got[10] == [(2, 1), (1, 2), (1, 3)] == places(await ask(client, q))  # the default
    assert got[20] == [(2, 1), (1, 2), (1, 3), (1, 4)]
    # each was kept by itself: asked for again, in another order, they are the same
    assert len(N._cache) == 3
    assert {d: places(await ask(client, q, distance=d)) for d in (20, 3, 10)} == got


@pytest.mark.parametrize("distance", ["5", "0", "-3", "10.5", "", "near"])
async def test_no_other_distance(client, distance):
    r = await client.get("/api/search/near", params={"q": "الصبر", "distance": distance})
    assert r.status_code == 422


async def test_distance_means_nothing_for_one_word(client):
    answers = [await ask(client, "زنجبيل", distance=d) for d in (3, 10, 20)]
    assert answers[0]["items"] and answers[0] == answers[1] == answers[2]
    assert len(N._cache) == 1


async def test_exact_results_are_never_repeated(client):
    exact = (await client.get("/api/search", params={"q": "الزنجبيل القرنفل"})).json()
    assert places(exact) == [(1, 1)]
    assert (1, 1) not in places(await ask(client, "الزنجبيل القرنفل"))


async def test_a_single_word_finds_only_its_attached_forms(client):
    with_al = await ask(client, "الزنجبيل")
    assert places(with_al) == [(1, 2), (1, 5)]  # every other page holds «الزنجبيل» itself
    bare = await ask(client, "زنجبيل")
    # (2, 2) has «وزنجبيل»; (2, 1) holds «زنجبيل» itself
    assert places(bare) == [(2, 2), (1, 1), (1, 2), (1, 3)]  # three of the five of book 1


async def test_at_most_three_results_of_a_book(client, monkeypatch):
    assert N.MAX_PER_BOOK == 3
    for few_pages in (2000, 0):  # sorted and checked; then book after book
        N._cache.clear()
        monkeypatch.setattr(N, "_FEW_PAGES", few_pages)
        assert places(await ask(client, "زنجبيل")).count((1, 4)) == 0
        N._cache.clear()
        monkeypatch.setattr(N, "MAX_PER_BOOK", 1)
        assert places(await ask(client, "زنجبيل")) == [(2, 2), (1, 1)]
        assert places(await ask(client, "الزنجبيل القرنفل")) == [(2, 1), (1, 2)]
        # the full books do not use up the places of the others
        assert places(await ask(client, "زنجبيل", limit=2)) == [(2, 2), (1, 1)]
        monkeypatch.setattr(N, "MAX_PER_BOOK", 3)


async def test_words_with_lam_and_allah(client):
    assert places(await ask(client, "اللوزنج")) == []  # the page holds the word itself
    body = await ask(client, "لوزنج")
    assert places(body) == [(3, 3)] and marked(body["items"][0]) == ["اللَّوزَنْج"]
    both = await ask(client, "لوزنج الله")
    assert places(both) == [(3, 3)] and "لله" in marked(both["items"][0])


async def test_a_word_typed_twice_is_needed_twice(client):
    assert places(await ask(client, "طرنوب طرنوب شمروخ")) == [(3, 4)]


async def test_highlighting_counts_the_original_text_with_its_tashkeel(client):
    hit = next(h for h in (await ask(client, "الزنجبيل القرنفل"))["items"]
               if h["bookId"] == "8886101" and h["pageSequence"] == 2)
    assert marked(hit) == ["وَالزَّنْجَبِيلِ", "بِالْقَرَنْفُلِ"]
    assert set(hit) == {"bookId", "workId", "workTitle", "title", "author", "volume", "subjects",
                        "libraries", "sectionTitle", "page", "pageSequence", "snippet", "matches"}


@pytest.mark.parametrize("pages, books", [(800, 1), (800, 8), (3, 8)])
async def test_taken_in_batches_the_answer_is_the_same(client, monkeypatch, pages, books):
    """More pages than _FEW_PAGES: the books are taken in order. With three pages a batch it is
    cut off inside a book, and goes on from that book."""
    queries = ("الزنجبيل القرنفل", "الزنجبيل", "زنجبيل")
    whole = [await ask(client, q) for q in queries]
    N._cache.clear()
    monkeypatch.setattr(N, "_FEW_PAGES", 0)
    monkeypatch.setattr(N, "_BATCH_PAGES", pages)
    monkeypatch.setattr(N, "_FIRST_BOOKS", books)
    assert [await ask(client, q) for q in queries] == whole


async def test_every_filter(client):
    async with get_sessionmaker()() as s:
        work = {n: (await s.execute(text("SELECT work_id FROM books WHERE id = :i"),
                                    {"i": 8886100 + n})).scalar() for n in (1, 2, 3)}
        author = (await s.execute(text("SELECT author_id FROM books WHERE id = 8886101"))).scalar()
        await s.execute(text("INSERT INTO subjects (id, title, sort_order)"
                             " VALUES ('near-test', 'near-test', 999)"))
        await s.execute(text("INSERT INTO work_subjects (work_id, subject_id)"
                             " VALUES (:w, 'near-test')"), {"w": work[2]})
        library = (await s.execute(text("INSERT INTO libraries (title, sort_order)"
                                        " VALUES ('near-test', 999) RETURNING id"))).scalar()
        await s.execute(text("INSERT INTO library_works (library_id, work_id) VALUES (:l, :w)"),
                        {"l": library, "w": work[1]})
        await s.execute(text("INSERT INTO languages (code, name) VALUES ('xx', 'near-test')"))
        await s.execute(text("UPDATE books SET language_code = 'xx' WHERE id = 8886103"))
        await s.commit()
    q = "الزنجبيل القرنفل"
    first, second, third = [(1, 2), (1, 3)], [(2, 1)], [(3, 1)]
    assert places(await ask(client, q, subject="near-test")) == second
    assert places(await ask(client, q, library=library)) == first
    assert places(await ask(client, q, language="xx")) == third
    assert places(await ask(client, q, author=author)) == first
    assert places(await ask(client, q, authorName="مؤلف القريب الأول")) == first
    assert places(await ask(client, q, work=work[3])) == third
    # the filters together, OR the works named -- as in /api/search
    assert places(await ask(client, q, subject="near-test", author=author)) == []
    assert places(await ask(client, q, subject="near-test", work=work[1])) == second + first
    assert (await ask(client, q, author=999999999)) == {"status": "none", "items": []}


async def test_limit(client):
    assert len((await ask(client, "الزنجبيل القرنفل", limit=1))["items"]) == 1
    for bad in (0, 51):
        r = await client.get("/api/search/near", params={"q": "الصبر", "limit": bad})
        assert r.status_code == 422


@pytest.mark.parametrize("q", [
    "كلمةغيرموجودة هناأبدا", "...", "لا", "' | ')( & !", " ".join(["علم"] * 11)])
async def test_nothing_found_is_an_ordinary_answer(client, q):
    assert await ask(client, q) == {"status": "none", "items": []}


# ── the limits ───────────────────────────────────────────────────────────────────


async def test_off_by_default_and_silent(app, client, monkeypatch):
    assert type(get_settings()).model_fields["near_search"].default is False
    app.state.settings = app.state.settings.model_copy(update={"near_search": False})

    async def never(**_):
        raise AssertionError("searched while off")

    monkeypatch.setattr(N, "search", never)
    r = await client.get("/api/search/near", params={"q": "الصبر"})
    assert r.status_code == 200 and r.json() == {"status": "off", "items": []}
    assert r.headers["cache-control"] == "no-store"


async def test_every_word_very_common(client, monkeypatch):
    async def common(_):
        return {"الزنجبيل": 0.5, "القرنفل": 0.11, "قوم": 0.1}

    monkeypatch.setattr(search_service, "_common_words", common)
    assert await ask(client, "الزنجبيل القرنفل") == {"status": "too_common", "items": []}
    assert (await ask(client, "القرنفل قوم"))["status"] != "too_common"  # one is not


async def test_busy_over_all_processes_then_free_again(client):
    """The places are counted by PostgreSQL: other connections stand for the other workers."""
    async with get_sessionmaker()() as one, get_sessionmaker()() as two:
        assert await N._take_slot(one) and await N._take_slot(two)
        r = await client.get("/api/search/near", params={"q": "الزنجبيل القرنفل"})
        assert r.json() == {"status": "busy", "items": []}
        assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-expires"] == "0"
        await one.rollback()
        assert (await ask(client, "الزنجبيل القرنفل"))["status"] == "ok"  # "busy" was not kept


def slow(monkeypatch, seconds):
    monkeypatch.setattr(N, "_FIND", "SELECT 1 AS id, 1 AS book_id, 1 AS sequence"
                        f" FROM pg_sleep({seconds}) WHERE :tsquery <> '' {{books}} LIMIT :take")


async def test_the_time_budget(client, monkeypatch):
    slow(monkeypatch, 20)
    monkeypatch.setattr(N, "_FIND_IN_BOOKS", "SELECT 1 AS id, 1 AS book_id, 1 AS sequence"
                        " FROM pg_sleep(20) WHERE :tsquery <> '' AND :books IS NOT NULL LIMIT :take"
                        .replace(":books", "CAST(:books AS bigint[])"))
    began = time.monotonic()
    r = await client.get("/api/search/near", params={"q": "الزنجبيل القرنفل"})
    assert time.monotonic() - began < N.BUDGET_SECONDS + 0.2
    assert r.json() == {"status": "timeout", "items": []}
    assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-expires"] == "0"
    assert not N._cache


async def test_out_of_time_in_the_books_shows_what_the_first_lookup_brought(client, monkeypatch):
    monkeypatch.setattr(N, "_FEW_PAGES", 5)
    monkeypatch.setattr(N, "BUDGET_SECONDS", 2.0)
    monkeypatch.setattr(N, "_FIND_IN_BOOKS", "SELECT 1 AS id, 1 AS book_id, 1 AS sequence"
                        " FROM pg_sleep(20) WHERE :tsquery <> ''"
                        " AND CAST(:books AS bigint[]) IS NOT NULL LIMIT :take")
    r = await client.get("/api/search/near", params={"q": "الزنجبيل القرنفل"})
    assert r.json()["status"] == "partial" and r.json()["items"]
    assert r.headers["cache-control"] == "no-store"


def hard(monkeypatch, few_pages, fruitless):
    """A search that goes through the books for `fruitless` seconds, with `few_pages` in hand."""
    monkeypatch.setattr(N, "_FEW_PAGES", few_pages)
    monkeypatch.setattr(N, "_FIRST_BOOKS", 1)
    monkeypatch.setattr(N, "_FRUITLESS_SECONDS", fruitless)
    real, batches = N._rows, []

    async def spy(session, clock, reserve, sql, params, at_most=None):
        if "WITH ORDINALITY" in sql:
            batches.append((list(params["books"]), at_most))
        return await real(session, clock, reserve, sql, params, at_most)

    monkeypatch.setattr(N, "_rows", spy)
    return batches


async def test_the_books_are_taken_up_again_after_the_pages_in_hand(client, monkeypatch):
    q = "الزنجبيل القرنفل"
    whole = await ask(client, q, distance=20)
    N._cache.clear()
    batches = hard(monkeypatch, few_pages=1, fruitless=0.0)  # two pages in hand, then the books
    checked = []
    real = N._near_pages

    async def spy(session, clock, reserve, query, rows):
        checked.extend(r.id for r in rows)
        return await real(session, clock, reserve, query, rows)

    monkeypatch.setattr(N, "_near_pages", spy)
    body = await ask(client, q, distance=20)
    # the same answer, in the same order, and finished: every book was seen
    assert body == whole and body["status"] == "ok"
    assert len(batches) > 1 and len(checked) == len(set(checked))  # no page twice


async def test_taken_up_again_a_book_still_gives_three_at_most(client, monkeypatch):
    monkeypatch.setattr(N, "MAX_PER_BOOK", 1)
    monkeypatch.setattr(N, "_SPARE_PER_BOOK", 0)
    hard(monkeypatch, few_pages=1, fruitless=0.0)
    got = places(await ask(client, "الزنجبيل القرنفل", distance=20))
    assert len(got) == len({book for book, _ in got}) == 2


async def test_a_hard_search_stops_when_the_list_is_full(client, monkeypatch):
    batches = hard(monkeypatch, few_pages=5, fruitless=0.0)
    body = await ask(client, "الزنجبيل القرنفل", distance=20, limit=1)
    assert body["status"] == "ok" and len(body["items"]) == 1
    assert len(batches) <= 1  # the pages in hand were enough: the books were not taken up again


async def test_taken_up_again_the_time_still_ends(client, monkeypatch):
    """The pages in hand, then books that take for ever: what was found, within the budget."""
    hard(monkeypatch, few_pages=5, fruitless=0.1)
    monkeypatch.setattr(N, "_FIND_IN_BOOKS", "SELECT 1 AS id, 1 AS book_id, 1 AS sequence"
                        " FROM pg_sleep(20) WHERE :tsquery <> '' /* WITH ORDINALITY */"
                        " AND CAST(:books AS bigint[]) IS NOT NULL LIMIT :take")
    began = time.monotonic()
    body = await ask(client, "الزنجبيل القرنفل")
    took = time.monotonic() - began
    assert body["status"] == "partial" and body["items"]
    assert N.BUDGET_SECONDS - N._TEXT_RESERVE - 0.1 < took < N.BUDGET_SECONDS


async def test_ok_is_kept_and_may_be_cached(client, monkeypatch):
    r = await client.get("/api/search/near", params={"q": "الزنجبيل القرنفل"})
    assert "cache-control" not in r.headers

    async def never(*_):
        raise AssertionError("searched again")

    monkeypatch.setattr(N, "_search", never)
    assert await ask(client, "الزنجبيل القرنفل") == r.json()


async def test_too_many_requests_from_one_address(client, monkeypatch):
    monkeypatch.setattr(N, "RATE_PER_MINUTE", 2)
    await ask(client, "لا")
    await ask(client, "لا")
    r = await client.get("/api/search/near", params={"q": "لا"})
    assert r.status_code == 429 and r.json()["code"] == "too_fast"
    assert r.headers["retry-after"] == "60" and r.headers["cache-control"] == "no-store"
    N.allow("somebody else")


async def _running(what: str) -> int:
    async with get_sessionmaker()() as s:
        return (await s.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE state = 'active'"
            " AND query LIKE :w AND pid <> pg_backend_pid()"), {"w": what})).scalar()


@pytest.mark.parametrize("where", ["_FIND", "_FIND_IN_BOOKS"])
async def test_a_client_that_leaves_stops_its_database_query(app, monkeypatch, where):
    """Over a real connection, closed in the middle."""
    monkeypatch.setattr(N, "BUDGET_SECONDS", 30.0)
    monkeypatch.setattr(N, "_FIND_SECONDS", 25.0)
    if where == "_FIND":
        slow(monkeypatch, 20.123)
    else:  # while the books are taken up again, after the pages in hand
        hard(monkeypatch, few_pages=0, fruitless=0.0)
        monkeypatch.setattr(N, "_FIND_IN_BOOKS", "SELECT 1 AS id, 1 AS book_id, 1 AS sequence"
                            " FROM pg_sleep(20.123) WHERE :tsquery <> ''"
                            " AND CAST(:books AS bigint[]) IS NOT NULL LIMIT :take")
    server = uvicorn.Server(uvicorn.Config(app, port=0, lifespan="off", log_level="warning"))
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        q = quote("الزنجبيل القرنفل")
        writer.write(f"GET /api/search/near?q={q} HTTP/1.1\r\nHost: t\r\n\r\n".encode())
        await writer.drain()
        for _ in range(100):
            if await _running("%pg_sleep(20.123)%"):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the search never reached the database")
        writer.close()
        began = time.monotonic()
        while await _running("%pg_sleep(20.123)%"):
            assert time.monotonic() - began < 3, "the query went on without its client"
            await asyncio.sleep(0.05)
        async with get_sessionmaker()() as s:  # and its place is free
            assert await N._take_slot(s)
    finally:
        server.should_exit = True
        await serving


async def test_the_exact_search_is_untouched_by_it(client):
    before = (await client.get("/api/search", params={"q": "الزنجبيل القرنفل"})).json()
    await ask(client, "الزنجبيل القرنفل")
    search_service._result_cache.clear()
    assert (await client.get("/api/search", params={"q": "الزنجبيل القرنفل"})).json() == before
    assert before["total"] == 1 and before["items"][0]["matchStart"] is not None
