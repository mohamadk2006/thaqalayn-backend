"""The chatbot's book requests: what the catalogue search finds for them (real Postgres)."""

import json

import pytest
from sqlalchemy import func

from app.config import Settings
from app.models.library import Author, Book, Page, Subject, Work, WorkSubject
from app.services import book_finder, book_pages, scholars
from app.services.arabic import normalize
from app.services.book_finder import Wanted, find

BOOKS = [  # id, title, author, language, volumes
    (1, "زقزقة العصافير", "الشيخ التجربي", "ar", 2),
    (2, "زقزقة العصافير ( فارسى )", "الشيخ التجربي ( مترجم : فلان )", "fa", 1),
    (3, "شرح زقزقة العصافير", "محمد رضا المجرّب", "ar", 1),
    (4, "أحوال الزقزقة", "السيد المختبري", "ar", 1),
    (5, "رسالة أخرى", "احمد بن علي بن عمر بن زيد التجريبي ( تعريب : سلمان المترجم )", "ar", 1),
]


@pytest.fixture
async def library(session):
    session.add(Subject(id="قسم تجريبي", title="قسم تجريبي"))
    for n, title, author, language, volumes in BOOKS:
        i = 7_700_000 + n
        session.add(Author(id=i, name=author, name_norm=normalize(author), death_label="381"))
        await session.flush()
        session.add(
            Work(id=i, title=title, title_norm=normalize(title), author_id=i, language_code=language)
        )
        await session.flush()
        session.add(WorkSubject(work_id=i, subject_id="قسم تجريبي"))
        for v in range(1, volumes + 1):
            session.add(
                Book(
                    id=i * 10 + v, work_id=i, title=title, title_norm=normalize(title), author_id=i,
                    language_code=language, volume=v if volumes > 1 else None, is_published=True,
                )
            )  # fmt: skip
    await session.flush()
    return session


async def found(session, *near, **wanted):
    return [int(b["workId"]) - 7_700_000 for b in await find(session, Wanted(**wanted), near)]


async def test_a_named_title_comes_first_as_a_source_that_opens(library):
    books = await find(library, Wanted(titles=["كتاب زقزقة العصافير"], authors=["الشيخ التجربي"]))
    first = books[0]
    assert (first["bookId"], first["sequence"], first["kind"]) == ("77000011", 1, "book")
    assert first["volume"] is None and first["author"] == "الشيخ التجربي"
    assert "قسم تجريبي" in first["text"] and "عدد الأجزاء: 2" in first["text"]
    assert [int(b["workId"]) - 7_700_000 for b in books] == [1, 2, 3]


async def test_the_volume_and_the_language_asked_for(library):
    books = await find(library, Wanted(titles=["زقزقة العصافير"], volume=2))
    assert books[0]["bookId"] == "77000012" and books[0]["volume"] == 2
    assert (await found(library, authors=["التجربي"], language="fa"))[0] == 2


async def test_an_author_is_matched_as_a_name_not_as_scattered_words(library):
    assert await found(library, authors=["محمد المجرب"]) == [3]  # «محمد رضا المجرّب»
    assert await found(library, authors=["السيد علي المختبري"]) == [4]  # no first name in ours
    assert await found(library, authors=["الشيخ أحمد سلمان"]) == []


async def test_a_title_without_its_article_and_a_scholars_relative(library):
    assert await found(library, authors=["سيد محمد المجرب"]) == [3]
    assert book_finder._name_words("سيد قطب") == ["سيد", "قطب"]  # a name, not a title
    for i, author in ((7_700_021, "السيد السيستاني"), (7_700_022, "السيد محمد رضا السيستاني")):
        library.add(Author(id=i, name=author, name_norm=normalize(author), death_label="تجربة"))
    await library.flush()
    ids = await book_finder._author_ids(library, ["السيد محمد رضا السيستاني"])
    assert 7_700_022 in ids and 7_700_021 not in ids
    ids = await book_finder._author_ids(library, ["السيد علي السيستاني"])
    assert 7_700_021 in ids and 7_700_022 not in ids


async def test_a_topic_is_looked_for_in_titles_and_in_the_books_pages(library):
    assert set(await found(library, topics=["الزقزقة"])) == {1, 2, 3, 4}
    assert await found(library, 77000051, 77000041, 77000051, topics=["لا عنوان كهذا"]) == [5, 4]
    assert await found(library, titles=["كتاب غير موجود"]) == []
    assert await found(library, titles=["كتاب"]) == [] and await found(library) == []


@pytest.fixture(autouse=True)
def fresh_titles():
    book_finder._titles = (0.0, [])
    yield
    book_finder._titles = (0.0, [])


async def test_a_title_wrong_by_one_letter(library):
    wanted = Wanted(titles=["زقزفة العصافير"])
    assert [int(b["workId"]) - 7_700_000 for b in await find(library, wanted)][:2] == [1, 2]
    assert wanted.closest
    wanted = Wanted(titles=["زقزقة العصافير"])
    assert await find(library, wanted) and not wanted.closest
    assert await found(library, titles=["زقنقت الغصاقير"]) == []  # two letters: another title


async def test_a_longer_title_than_the_librarys(library):
    wanted = Wanted(titles=["زقزقة العصافير والمذهب الطيوري"])
    assert [int(b["workId"]) - 7_700_000 for b in await find(library, wanted)] == [1, 2]
    assert wanted.closest


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [("مفاتح", "مفاتيح", True), ("مفاتيح", "مفاتح", True), ("كامل", "جامل", True), ("كتاب", "كتبا", True),
     ("كامل", "جامع", False), ("عين", "عيب", False), ("الصبر", "البرص", False)],
)  # fmt: skip
def test_one_letter_off(a, b, same):
    assert scholars.one_letter_off(a, b) is same


async def test_honorifics_are_not_words_of_a_title(library):
    assert await found(library, titles=["زقزقة العصافير عليه السلام"]) == await found(
        library, titles=["زقزقة العصافير (ع)"]
    ) == [1, 2, 3]  # fmt: skip


async def test_a_marjas_risala_is_his_book_of_rulings(library):
    for n, title in enumerate(("منهاج الصالحين", "قاعدة لا تجربة")):
        i = 7_700_050 + n
        library.add(Work(id=i, title=title, title_norm=normalize(title), author_id=7_700_004,
                         language_code="ar"))  # fmt: skip
        await library.flush()
        library.add(Book(id=i * 10, work_id=i, title=title, title_norm=normalize(title),
                         author_id=7_700_004, language_code="ar", is_published=True))  # fmt: skip
    await library.flush()
    assert await found(library, titles=["الرسالة العملية"], authors=["السيد المختبري"]) == [50]


async def test_a_part_of_al_kafi_is_al_kulaynis_book(library):
    library.add(Author(id=7_700_060, name="الشيخ الكليني", name_norm=normalize("الشيخ الكليني")))
    await library.flush()
    rows = ((60, "الكافي", 7_700_060), (61, "شرح أصول الكافي", 7_700_004))
    for n, title, author in rows:
        i = 7_700_000 + n
        library.add(Work(id=i, title=title, title_norm=normalize(title), author_id=author,
                         language_code="ar"))  # fmt: skip
        await library.flush()
        library.add(Book(id=i * 10, work_id=i, title=title, title_norm=normalize(title),
                         author_id=author, language_code="ar", is_published=True))  # fmt: skip
    await library.flush()
    assert await found(library, titles=["أصول الكافي"]) == [60, 61]
    assert await found(library, titles=["أصول الكافي"], authors=["الكليني"]) == [60, 61]
    assert await found(library, titles=["فروع الكافي"]) == [60]
    assert await found(library, titles=["شرح أصول الكافي"]) == [61]


# ── a cited page (app/services/book_pages.py) ──────────────────────────────────────────


QUOTE = "وكان الطائر الأزرق يغرد فوق الشجرة العالية كل صباح جميل"


@pytest.fixture
async def pages(library, tmp_path):
    """Pages 1-3 of the two volumes of «زقزقة العصافير» (77000011, 77000012) and of its
    commentary (77000031); the quote is on page 2 of the second volume."""
    for book_id in (77000011, 77000012, 77000031):
        out = []
        for n in (1, 2, 3):
            words = QUOTE if (book_id, n) == (77000012, 2) else f"نص الصفحة {n} من {book_id}"
            library.add(
                Page(
                    book_id=book_id, sequence=n + 1, page_number=str(n), page_type="main",
                    search_tsv=func.to_tsvector("simple", ""),
                )
            )  # fmt: skip
            block = {"id": f"b{n}", "type": "text", "order": 0, "text": words}
            out.append(
                {"id": f"p{n}", "sequence": n + 1, "pageNumber": str(n), "blocks": [block]}
            )
        (tmp_path / f"{book_id}.json").write_text(json.dumps({"pages": out, "toc": []}))
    await library.flush()
    return library, Settings(books_root=tmp_path)


async def test_the_cited_page_comes_with_the_pages_around_it(pages):
    found = await book_pages.find(*pages, "زقزقة العصافير", [], 1, 2, "اشرح الصفحة 2")
    assert [(p["bookId"], p["page"], p["sequence"]) for p in found.passages] == [
        ("77000011", "2", 3), ("77000011", "1", 2), ("77000011", "3", 4),
    ]  # fmt: skip
    assert "نص الصفحة 2" in found.passages[0]["text"] and not found.quoted


async def test_quoted_words_choose_the_volume(pages):
    found = await book_pages.find(*pages, "زقزقة العصافير", [], None, 2, f"ما معنى: {QUOTE} ص 2")
    assert found.quoted and found.passages[0]["bookId"] == "77000012" and found.volumes == 2
    plain = await book_pages.find(*pages, "زقزقة العصافير", [], None, 2, "اشرح الصفحة 2")
    assert plain.passages[0]["bookId"] == "77000011" and plain.volumes == 2


async def test_a_page_or_book_that_is_not_there(pages):
    found = await book_pages.find(*pages, "زقزقة العصافير", [], None, 99, "صفحة 99")
    assert found.title == "زقزقة العصافير" and found.passages == []
    found = await book_pages.find(*pages, "كتاب مجهول تماما", [], None, 1, "صفحة 1")
    assert found.title is None and found.passages == []


TEXT = "قال الإمام إن الصبر من الإيمان بمنزلة الرأس من الجسد " * 12
CREDITS = "الطبعة الأولى الناشر دار الكتب جميع حقوق الطبع محفوظة " * 12


@pytest.fixture
async def opening(library, tmp_path):
    """Writes the first pages of 77000011: [(printed number, text)]."""

    async def write(*pages):
        out = []
        for n, (number, words) in enumerate(pages, 1):
            kind = "frontMatter" if number.startswith("0.") else "main"
            library.add(
                Page(
                    book_id=77000011, sequence=n, page_number=number, page_type=kind,
                    search_tsv=func.to_tsvector("simple", ""),
                )
            )  # fmt: skip
            block = {"id": f"b{n}", "type": "text", "order": 0, "text": words}
            out.append({"id": f"p{n}", "sequence": n, "pageNumber": number, "blocks": [block]})
        (tmp_path / "77000011.json").write_text(json.dumps({"pages": out, "toc": []}))
        await library.flush()
        settings = Settings(books_root=tmp_path)
        return await book_pages.find(
            library, settings, "زقزقة العصافير", [], 1, 1, "الصفحة الاولى"
        )

    return write


async def test_the_first_page_is_the_first_with_text(opening):
    found = await opening(("1", "عنوان"), ("2", ""), ("3", CREDITS), ("4", TEXT), ("5", TEXT))
    assert found.opening and [p["page"] for p in found.passages] == ["4", "3", "5"]


async def test_a_first_page_with_text_stays(opening):
    found = await opening(("0.1", "غلاف"), ("1", TEXT), ("2", TEXT))
    assert not found.opening and found.passages[0]["page"] == "1"


async def test_a_book_with_no_page_one_opens_where_its_text_begins(opening):
    found = await opening(("0.1", "غلاف"), ("0.2", TEXT), ("501", TEXT))
    assert found.opening and [p["page"] for p in found.passages] == [None, None, "501"]
    assert found.passages[0]["sequence"] == 2


async def test_a_long_title_half_remembered(library):
    ids = await book_finder.titled(library, "زقزقة العصافير في الحدائق", [])
    assert ids[0] == 7_700_001
