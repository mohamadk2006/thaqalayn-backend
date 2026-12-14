"""Schema tests: the structure behaves as the design intends, on real Arabic text.

These are deliberately behavioural rather than structural — asserting that a column
exists proves very little, whereas asserting that an undiacriticized query finds a
diacriticized page proves the generated column, the normalizer, the GIN index, and the
text search configuration are all wired together correctly.
"""

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.models import Author, Book, Language, Page, Section, Subject, Work
from app.services.arabic import SEARCH_TS_CONFIG

# A real passage from the corpus, with full tashkeel — the form actually stored.
DIACRITIZED = "قالَ الإمامُ الصادقُ عليه السلام: العلمُ نورٌ يقذفه اللهُ في قلبِ من يشاء"
OTHER_PAGE = "وقال أبو عبد الله عليه السلام: مَن كان عاقلًا كان له دِين"


def _tsv(page_text: str):
    """`pages` has no stored text column (see Page's docstring) -- search_tsv is
    computed the same way the real importer computes it, from a value that is itself
    never persisted, so any test exercising search behavior has to build it explicitly
    rather than rely on a GENERATED column to do it automatically."""
    return func.to_tsvector(SEARCH_TS_CONFIG, func.arabic_normalize(page_text))


async def _make_book(session, *, book_id: int = 900001, volume: int | None = 1) -> Book:
    """Get-or-create the author and work, then add a book.

    Authors are unique on (name_norm, death_label) and works on (title_norm, author_id),
    which is correct — the importer relies on exactly that to collapse 18,798 files into
    9,045 works. So a helper that builds several books has to reuse them, the same way the
    importer will.
    """
    author = await session.scalar(
        select(Author).where(Author.name_norm == "ثقه الاسلام الكليني")
    )
    if author is None:
        author = Author(
            name="ثقة الإسلام الكليني",
            name_norm="ثقه الاسلام الكليني",
            death_label="329",
        )
        session.add(author)
        await session.flush()

    work = await session.scalar(
        select(Work).where(Work.title_norm == "الكافي", Work.author_id == author.id)
    )
    if work is None:
        work = Work(title="الكافي", title_norm="الكافي", author_id=author.id, volume_count=1)
        session.add(work)
        await session.flush()

    book = Book(
        id=book_id,
        work_id=work.id,
        volume=volume,
        title="الكافي",
        title_norm="الكافي",
        author_id=author.id,
        language_code="ar",
        is_published=True,
    )
    session.add(book)
    await session.flush()
    return book


class TestSeedData:
    async def test_languages_seeded(self, session):
        result = await session.execute(select(Language.code).order_by(Language.code))
        codes = result.scalars().all()
        assert codes == ["ar", "fa"]

    async def test_subjects_seeded(self, session):
        """Asserts the exact 40 strings, not just the count. `id` is the category's own
        Arabic string verbatim (given directly by the project owner as ground truth,
        not derived from anything) — a renamed or dropped one is a breaking change,
        adding one is not. No 40th catch-all any more: a work with none of these is
        simply unclassified (see WorkSubject), not routed to an "other" bucket."""
        result = await session.execute(select(Subject.id))
        assert set(result.scalars()) == {
            "مصادر العقائد عند السنيين", "مصادر العقائد عند الشيعة",
            "مصادر رجال الحديث عند السنة", "مصادر رجال الحديث عند الشيعة",
            "مصادر سيرة النبي والأئمة (ع)", "مصادر فقهية مستقلة",
            "مصطلحات ومفردات فقهية", "مخطوطات", "مصادر التاريخ والجغرافيا",
            "مصادر التفسير عند السنة", "مصادر التفسير عند الشيعة",
            "مصادر الحديث السنية - القسم العام", "مصادر الحديث السنية - قسم الفقه",
            "مصادر الحديث الشيعية - القسم العام", "مصادر الحديث الشيعية - قسم الفقه",
            "فقه المذهب الحنبلي", "فقه المذهب الحنفي", "فقه المذهب الزيدي",
            "فقه المذهب الشافعي", "فقه المذهب الظاهري", "فقه المذهب المالكي",
            "قضايا إسلامية ومعاصرة", "مجلات ومنوعات", "المنطق والفلسفة",
            "دليل المؤلفات وفهارس المكاتب", "دواوين الشعر", "علوم أخرى",
            "علوم اللغة العربية", "فقه الشيعة - فتاوى المراجع",
            "فقه الشيعة إلى القرن الثامن", "فقه الشيعة من القرن الثامن",
            "أصول الفقه عند الشيعة", "أصول الفقه عند المذاهب السنية",
            "الأخلاق والعرفان", "الأدعية والزيارات", "الأنساب والتراجم",
            "الطب", "الفرق والمذاهب", "القرآن الكريم وعلومه",
            "القرآن الكريم وعلومه عند السنة",
        }

    async def test_category_order_and_sections_are_the_apps(self, session):
        """The app's own order, moved to the server: gap-free 1-40, the first 13 are the
        Shia section, and the Sunni Quran category opens the "other" section."""
        rows = (await session.execute(
            select(Subject.id, Subject.sort_order, Subject.section).order_by(Subject.sort_order)
        )).all()
        assert [r.sort_order for r in rows] == list(range(1, 41))
        assert [r.section for r in rows] == ["shia"] * 13 + ["other"] * 27
        assert rows[0].id == "القرآن الكريم وعلومه"
        assert rows[12].id == "مصطلحات ومفردات فقهية"
        assert rows[13].id == "القرآن الكريم وعلومه عند السنة"
        assert rows[-1].id == "مخطوطات"


class TestGeneratedSearchVector:
    async def test_search_tsv_stores_the_computed_value(self, session):
        book = await _make_book(session)
        page = Page(
            book_id=book.id, sequence=1, page_number="1", page_type="main",
            search_tsv=_tsv(DIACRITIZED),
        )
        session.add(page)
        await session.flush()

        tsv = await session.scalar(select(Page.search_tsv).where(Page.id == page.id))
        assert tsv, "search_tsv was empty"

    async def test_undiacriticized_query_finds_diacriticized_page(self, session):
        """The end-to-end proof: this is what a user actually types."""
        book = await _make_book(session)
        session.add_all(
            [
                Page(
                    book_id=book.id, sequence=1, page_number="1", page_type="main",
                    search_tsv=_tsv(DIACRITIZED),
                ),
                Page(
                    book_id=book.id, sequence=2, page_number="2", page_type="main",
                    search_tsv=_tsv(OTHER_PAGE),
                ),
            ]
        )
        await session.flush()

        found = (
            await session.execute(
                select(Page.page_number)
                .where(Page.book_id == book.id)
                .where(
                    Page.search_tsv.op("@@")(
                        func.phraseto_tsquery(SEARCH_TS_CONFIG, func.arabic_normalize("الامام الصادق"))
                    )
                )
            )
        ).scalars().all()
        assert found == ["1"]

    async def test_search_uses_the_gin_index(self, session):
        """Guards the property that makes full-library search viable at all. A sequential
        scan over ~6M pages would still return correct results, so only the plan reveals
        a regression here."""
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = (
            await session.execute(
                text(
                    "EXPLAIN SELECT id FROM pages WHERE search_tsv @@ "
                    f"phraseto_tsquery('{SEARCH_TS_CONFIG}', arabic_normalize('الامام الصادق'))"
                )
            )
        ).scalars().all()
        assert any("ix_pages_search_tsv" in line for line in plan), "\n".join(plan)


class TestConstraints:
    async def test_volume_may_be_null(self, session):
        """34.7% of source files carry no جزء tag — NULL must be legal."""
        book = await _make_book(session, volume=None)
        assert book.volume is None

    async def test_volume_zero_is_rejected(self, session):
        with pytest.raises((IntegrityError, DBAPIError)):
            await _make_book(session, book_id=900002, volume=0)
        # A failed statement aborts the PostgreSQL transaction; rolling back explicitly
        # lets the fixture tear down cleanly instead of warning.
        await session.rollback()

    async def test_duplicate_sequence_within_a_book_is_rejected(self, session):
        book = await _make_book(session)
        session.add(Page(book_id=book.id, sequence=5, page_number="5", page_type="main", search_tsv=_tsv("أول")))
        await session.flush()
        session.add(Page(book_id=book.id, sequence=5, page_number="5", page_type="main", search_tsv=_tsv("ثان")))
        with pytest.raises((IntegrityError, DBAPIError)):
            await session.flush()
        await session.rollback()

    async def test_same_sequence_in_different_books_is_fine(self, session):
        first = await _make_book(session, book_id=900003)
        second = await _make_book(session, book_id=900004)
        session.add_all(
            [
                Page(book_id=first.id, sequence=1, page_number="1", page_type="main", search_tsv=_tsv("أول")),
                Page(book_id=second.id, sequence=1, page_number="1", page_type="main", search_tsv=_tsv("ثان")),
            ]
        )
        await session.flush()  # must not raise


class TestCascades:
    async def test_deleting_a_book_removes_its_pages(self, session):
        book = await _make_book(session)
        session.add(Page(book_id=book.id, sequence=1, page_number="1", page_type="main", search_tsv=_tsv(DIACRITIZED)))
        await session.flush()

        await session.execute(delete(Book).where(Book.id == book.id))
        await session.flush()

        remaining = await session.scalar(
            select(func.count()).select_from(Page).where(Page.book_id == book.id)
        )
        assert remaining == 0

    async def test_deleting_a_section_keeps_its_pages(self, session):
        """Sections are optional context, not ownership: some sources have no headings at
        all, so a page must survive losing its section."""
        book = await _make_book(session)
        section = Section(
            book_id=book.id, ord=1, title="باب العلم", title_norm="باب العلم"
        )
        session.add(section)
        await session.flush()

        page = Page(book_id=book.id, sequence=1, page_number="1", page_type="main", search_tsv=_tsv(DIACRITIZED), section_id=section.id)
        session.add(page)
        await session.flush()

        await session.execute(delete(Section).where(Section.id == section.id))
        await session.flush()
        await session.refresh(page)
        assert page.section_id is None


async def _work_stats(session, work_id: int) -> tuple[int, int]:
    row = (await session.execute(
        text("SELECT volume_count, total_content_bytes FROM works WHERE id = :w"), {"w": work_id}
    )).one()
    return row.volume_count, row.total_content_bytes


@pytest.mark.asyncio
async def test_work_volume_stats_follow_its_published_books(session):
    """works.volume_count / total_content_bytes are kept by a trigger on books (the
    catalogue list reads them): published volumes only, and their summed size."""
    a = await _make_book(session, book_id=900001, volume=1)
    work_id = a.work_id
    b = await _make_book(session, book_id=900002, volume=2)
    await session.execute(text("UPDATE books SET content_bytes = 100 WHERE id = 900001"))
    await session.execute(text("UPDATE books SET content_bytes = 50 WHERE id = 900002"))
    assert await _work_stats(session, work_id) == (2, 150)

    await session.execute(text("UPDATE books SET is_published = false WHERE id = 900002"))
    assert await _work_stats(session, work_id) == (1, 100)

    other = Work(title="آخر", title_norm="اخر", author_id=a.author_id)
    session.add(other)
    await session.flush()
    assert await _work_stats(session, other.id) == (0, 0)  # no volumes yet
    await session.execute(
        text("UPDATE books SET work_id = :o WHERE id = 900001"), {"o": other.id}
    )
    assert await _work_stats(session, work_id) == (0, 0)
    assert await _work_stats(session, other.id) == (1, 100)

    await session.execute(text("DELETE FROM books WHERE id = :b"), {"b": b.id})
    await session.execute(text("DELETE FROM books WHERE id = 900001"))
    assert await _work_stats(session, other.id) == (0, 0)
