"""Which books a question is answered from: rulings from Shia fiqh, hadith from the main books."""

import json

import pytest

from app.config import Settings
from app.models.library import Book, Subject, Work, WorkSubject
from app.services import book_pages, chat_service, chat_sources
from app.services.chat_sources import Preference, arrange, within

FATWA, FIQH = chat_sources.FATWAS[0], chat_sources.FIQH[1]
COMPARE = chat_sources.COMPARE_SCHOOLS[0]
KAFI = chat_sources.MAIN_WORKS["hadith"][0]
WORKS = [  # id, subjects, language
    (7_800_001, [FATWA, FIQH], "ar"),
    (7_800_002, [FIQH], "ar"),
    (7_800_003, ["فقه المذهب الحنفي"], "ar"),
    (7_800_004, [FATWA], "fa"),
    (COMPARE, [FIQH], "ar"),
    (chat_sources.FILED_ELSEWHERE[0], ["مصادر الحديث الشيعية - القسم العام"], "ar"),
    (KAFI, ["مصادر الحديث الشيعية - القسم العام"], "ar"),
]


def p(n, book, score):
    return {"id": f"{book}:{n}", "bookId": str(book), "sequence": n, "title": f"كتاب {book}",
            "page": str(n), "text": f"نص {book} {n}", "score": score}  # fmt: skip


@pytest.fixture(autouse=True)
def fresh():
    chat_sources._kept.clear()
    yield
    chat_sources._kept.clear()


@pytest.fixture
async def library(session, monkeypatch):
    for subject in {s for _, subjects, _ in WORKS for s in subjects}:
        if not await session.get(Subject, subject):
            session.add(Subject(id=subject, title=subject))
    for i, subjects, language in WORKS:
        session.add(Work(id=i, title="كتاب", title_norm=f"كتاب {i}", language_code=language))
        await session.flush()
        session.add_all(WorkSubject(work_id=i, subject_id=s) for s in subjects)
        session.add(Book(id=90_000_000 + i, work_id=i, title="كتاب", title_norm="كتاب",
                         language_code=language, is_published=True))  # fmt: skip
    await session.flush()

    class Same:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_):
            return None

    monkeypatch.setattr("app.db.get_sessionmaker", lambda: Same)
    ours = {90_000_000 + i for i, _, _ in WORKS}

    async def groups(*args):
        found = await chat_sources.preference(*args)
        return found and [sorted(b - 90_000_000 for b in g if b in ours) for g in found.groups]

    return groups


async def test_a_ruling_is_answered_from_shia_fiqh_with_the_fatwas_apart(library):
    misfiled = chat_sources.FILED_ELSEWHERE[0]
    assert await library("ruling", False, "ar") == [[misfiled, 7_800_001], [7_800_002]]
    assert (await library("ruling", False, "fa"))[0] == [misfiled, 7_800_001, 7_800_004]


async def test_the_main_books_of_hadith(library):
    assert await library("hadith", False, "ar") == [[KAFI]]


async def test_no_preference_for_another_school_or_another_kind_of_question(library):
    assert await library("ruling", True, "ar") is None
    assert await library(None, False, "ar") is None
    assert await library("history", False, "ar") is None


async def test_a_database_failure_only_leaves_the_preference_out(monkeypatch):
    def broken():
        raise RuntimeError("no database")

    monkeypatch.setattr("app.db.get_sessionmaker", broken)
    assert await chat_sources.preference("ruling", False, "ar") is None


def test_main_books_come_first_unless_far_from_the_question():
    main = [p(1, 1, 0.64), p(2, 1, 0.63), p(3, 1, 0.62), p(4, 1, 0.40)]
    found = [p(1, 2, 0.70), p(1, 1, 0.64), p(2, 2, 0.60)]
    assert [x["id"] for x in arrange(main, found)] == ["1:1", "1:2", "2:1", "1:3", "2:2"]
    main = [p(1, 1, 0.60), p(2, 1, 0.59), p(3, 1, 0.56)]
    found = [p(1, 2, 0.70), p(2, 2, 0.6)]
    assert [x["id"] for x in arrange(main, found)] == ["1:1", "2:1", "1:2", "2:2"]


def test_an_exact_word_in_another_schools_book_does_not_answer_a_ruling():
    mine, other = p(1, 5, 0), p(1, 6, 0)
    assert within(Preference("ruling", [[5]], only=True), [other, mine]) == [mine]
    assert within(Preference("hadith", [[5]]), [other, mine]) == [other, mine]
    assert within(None, [other]) == [other]


@pytest.fixture
def ask(monkeypatch):
    searched = []

    def search(settings, vectors, limit=None, book_ids=None):
        searched.append(book_ids)
        return [p(1, (book_ids or [99])[0], 0.6)]

    async def nothing(*_):
        return ""

    async def words(settings, keywords, scope=None):
        return [p(5, 99, 0), p(5, 11, 0)], {"ms": 1}

    async def prefer(kind, other, language):
        groups = {"ruling": [[11], [12]], "hadith": [[21]]}.get(kind)
        return Preference(kind, groups, kind == "ruling") if groups and not other else None

    monkeypatch.setattr(book_pages, "widen", lambda *_: None)
    monkeypatch.setattr(chat_service, "_search", search)
    monkeypatch.setattr(chat_service, "_word_search", words)
    monkeypatch.setattr(chat_service, "_embed", lambda s, texts: [[0.1]])
    monkeypatch.setattr(chat_service, "add_authors", nothing)
    monkeypatch.setattr(chat_service, "library_facts", nothing)
    monkeypatch.setattr(chat_sources, "preference", prefer)

    async def run(**rewrite):
        def post(url, body, headers, timeout):
            first = body["systemInstruction"]["parts"][0]["text"].startswith("You prepare")
            said = "جواب [1]"
            if first:
                said = json.dumps({"type": "content", "queries": ["نص"], **rewrite})
            return 200, {"candidates": [{"content": {"parts": [{"text": said}]}}]}

        monkeypatch.setattr(chat_service, "_post", post)
        result = await chat_service.answer(Settings(gemini_api_key="g", qdrant_api_key="q"), "سؤال")
        return searched, {s["bookId"] for s in result.sources}, result.rewrite

    return run


async def test_a_ruling_never_reaches_the_rest_of_the_library(ask):
    searched, books, rewrite = await ask(about="ruling", otherSchools=False)
    assert searched == [[11], [12]] and books == {"11", "12"}
    assert rewrite["about"] == "ruling" and rewrite["prefer"]["only"] is True


async def test_hadith_looks_in_the_main_books_and_the_library(ask):
    searched, books, _ = await ask(about="hadith")
    assert searched == [[21], None] and books == {"21", "99", "11"}


async def test_asking_for_another_school_searches_everything(ask):
    searched, books, _ = await ask(about="ruling", otherSchools=True)
    assert searched == [None] and "99" in books


async def test_an_unknown_kind_changes_nothing(ask):
    searched, _, rewrite = await ask(about="whatever")
    assert searched == [None] and "about" not in rewrite


def test_a_second_search_that_finds_nothing_is_not_told_in_the_same_words():
    asked = {"books": ["الصندوق"], "authors": ["فلان"]}
    first = chat_service.no_books("كتاب الصندوق", asked)
    assert "«الصندوق»، «فلان»" in first
    again = chat_service.no_books("لفلان", asked, [("user", "كتاب الصندوق"), ("assistant", first)])
    assert again.startswith("بحثت مرة أخرى") and "«فلان»" in again
