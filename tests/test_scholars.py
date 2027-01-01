"""Scholars by the short names people use for them (app/services/scholars.py)."""

import pytest

from app.models.library import Author, Book, Work
from app.services import book_finder, chat_scope, scholars
from app.services.arabic import normalize

AUTHORS = {
    1: "السيد الخوئي",
    2: "تقرير بحث السيد الخوئي للخلخالي",
    3: "حبيب الله الهاشمي الخوئي",
    4: "تقرير بحث النائيني للسيد الخوئي",
    5: "السيد الخوئي ( مترجم : نجمى )",
    6: "السيد محمد باقر الصدر",
    7: "السيد محمد الصدر",
    8: "السيد رضا الصدر",
    9: "المحقق البحراني",
    10: "تقرير بحث السيد محمد باقر الصدر للسيد محمد الصدر",
    11: "سعد الدين مسعود التفتازاني",
}
BASE = 7_800_000


@pytest.fixture
async def library(session):
    for n, name in AUTHORS.items():
        i, title = BASE + n, f"كتاب رقم {n}"
        session.add(Author(id=i, name=name, name_norm=normalize(name)))
        await session.flush()
        same = {"title": title, "title_norm": normalize(title), "author_id": i}
        session.add(Work(id=i, language_code="ar", **same))
        await session.flush()
        session.add(Book(id=i, work_id=i, language_code="ar", is_published=True, **same))
    await session.flush()
    return session


def ours(ids) -> set[int]:
    return {i - BASE for i in ids if i > BASE}


@pytest.mark.parametrize(
    "name, expected",
    [
        ("العراقي", ["iraqi"]),
        ("المحقق العراقي", ["iraqi"]),
        ("الشيخ يوسف البحراني", ["yusuf_bahrani"]),
        ("روح الله الخميني", ["khomeini"]),
        ("امام خمینی", ["khomeini"]),
        ("آیت الله خویی", ["khoei"]),
        ("علامه طباطبایی", ["tabatabai"]),
        ("المرجع المدرسي", ["modarresi"]),
        ("الشهيد الثاني", ["shahid2"]),
        ("السيد الصدر", ["baqir_sadr", "muhammad_sadr"]),
        # an Imam is never a scholar of the same name
        ("الإمام العسكري", []),
        ("الإمام المرتضى", []),
        ("الإمام الصادق", []),
        ("الشيخ حسن الجواهري", []),
        ("الشيخ", []),
        ("", []),
    ],
)
def test_who_is_meant(name, expected):
    assert scholars.meant(name) == [scholars.SCHOLARS[k] for k in expected]


async def test_a_short_name_searches_his_books_and_his_recorded_lessons(library):
    scope = await chat_scope.resolve(library, ["الخوئي"], [])
    # not another al-Khoei, not the lessons of his own teacher, not a translation
    assert ours(scope.author_ids) == {1, 2} and ours(scope.book_ids) == {1, 2}
    assert scope.info()["meant"] == {"الخوئي": ["السيد أبو القاسم الخوئي"]}
    assert "السيد أبو القاسم الخوئي" in scholars.note(scope.meant)
    assert "تقرير بحث" in scholars.note(scope.meant)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("السيد السستاني", ["السيد علي السيستاني"]),
        ("السيستاتي", ["السيد علي السيستاني"]),
        ("الشيد الخامنئي", ["السيد علي الخامنئي"]),
        ("الطبرصي", ["الشيخ الطبرسي"]),
        ("السيد الحيدري", []),
        ("الصدز", []),  # too short to tell
        ("الإمام الخويي الكبير", []),
    ],
)
async def test_a_name_with_one_letter_wrong(session, name, expected):
    assert [s.name for s in await scholars.misspelled(session, name)] == expected


async def test_a_name_an_author_has_is_not_a_misspelling(session):
    name = "محمد بن جرير الطبري"
    session.add(Author(id=BASE + 90, name=name, name_norm=normalize(name)))
    await session.flush()
    assert await scholars.misspelled(session, "الطبري") == []


async def test_a_misspelled_name_searches_his_books(library):
    scope = await chat_scope.resolve(library, ["السيد الخوئتي"], [])
    assert ours(scope.author_ids) == {1, 2} and scope.ignored == []
    assert "المقصود بـ«السيد الخوئتي»" in scholars.note(scope.meant)


async def test_a_shared_name_searches_all_who_are_meant(library):
    scope = await chat_scope.resolve(library, ["السيد الصدر"], [])
    assert ours(scope.author_ids) == {6, 7, 10}
    # each one's books are searched apart, or one of them could take every passage
    assert [ours(g) for g in scope.groups] == [{6, 10}, {7}]
    note = scholars.note(scope.meant)
    assert "السيد محمد باقر الصدر، أو السيد محمد الصدر" in note and "مشترك" in note


async def test_other_authors_are_matched_as_before_or_without_the_middle_name(library):
    scope = await chat_scope.resolve(library, ["سعد الدين التفتازاني", "رضا الصدر", "فلان"], [])
    assert ours(scope.author_ids) == {8, 11} and scope.ignored == ["فلان"] and scope.meant == {}


async def test_a_book_request_knows_the_scholar_too(library):
    books = await book_finder.find(library, book_finder.Wanted(authors=["الشيخ يوسف البحراني"]))
    assert ours(int(b["workId"]) for b in books) == {9}


def test_names_people_use_for_marjas_today():
    assert [s.name for s in scholars.meant("الشيخ وحيد")] == ["الشيخ وحيد الخراساني"]
    assert [s.name for s in scholars.meant("السيد القائد")] == ["السيد علي الخامنئي"]


def test_no_note_when_the_name_is_already_the_full_one():
    assert scholars.note({"الشيخ المفيد": scholars.meant("الشيخ المفيد")}) == ""
    assert scholars.note({}) == ""


def test_passages_of_other_authors_are_told_apart():
    known = scholars.meant("العراقي")
    scope = chat_scope.Scope(
        book_ids=[1], author_ids=[5], authors=[known[0].name], meant={"العراقي": known}
    )
    his = {"bookId": "1", "text": "نص"}
    of_him = {"bookId": "2", "text": "ذهب المحقق العراقيّ إلى الوجود الزعمي"}
    other = {"bookId": "3", "text": "الوجود الزعمي"}
    kept = chat_scope.about_them(scope, ["العراقي"], [his, of_him, other])
    assert kept == [his, of_him]
    assert "[2]" in chat_scope.others_note(scope, kept)
    assert chat_scope.others_note(scope, [his]) == ""
    assert chat_scope.others_note(chat_scope.Scope(), [other]) == ""


@pytest.mark.parametrize(
    "question, name, expected",
    [
        ("ما حكم التدخين عند السيد السيستاني؟", "السيستاني", True),
        ("هل يجوز حلق اللحية عند السيستاني", "السيستاني", True),
        ("حکم موسیقی از نظر مکارم شیرازی", "مکارم شیرازی", True),
        ("ما رأي السيد الزنجاني بجلسة الاستراحة؟", "السيد الزنجاني", True),
        ("متى ولد السيد السيستاني؟", "السيستاني", False),
        ("ما الحكمة من الصلاة عند السيستاني", "السيستاني", False),
        ("ما حكم صلاة الجمعة عند الشيخ المفيد؟", "الشيخ المفيد", False),
    ],
)
def test_when_to_say_check_the_current_ruling(question, name, expected):
    known = scholars.meant(name)
    assert known and scholars.asks_todays_ruling(question, {name: known}) is expected
