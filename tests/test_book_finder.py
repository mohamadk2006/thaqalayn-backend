"""The chatbot's book requests: what the catalogue search finds for them (real Postgres)."""

import pytest

from app.models.library import Author, Book, Subject, Work, WorkSubject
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


async def test_a_topic_is_looked_for_in_titles_and_in_the_books_pages(library):
    assert set(await found(library, topics=["الزقزقة"])) == {1, 2, 3, 4}
    assert await found(library, 77000051, 77000041, 77000051, topics=["لا عنوان كهذا"]) == [5, 4]
    assert await found(library, titles=["كتاب غير موجود"]) == []
    assert await found(library, titles=["كتاب"]) == [] and await found(library) == []
