"""Integration tests for the read API: works, books, download, metadata.

Runs against real database rows created by the importer's own code path — not hand-built
fixtures — so these tests exercise the same eager-loading and aggregation queries a real
deployment hits, including the two bugs a hand-rolled fixture would have hidden:
missing eager-loads (async SQLAlchemy can't lazy-load outside its greenlet, so a missed
relationship is a 500) and GROUP BY plus joinedload not composing in the same query.
"""

import importlib.util
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import Settings, get_settings
from app.db import get_engine, get_sessionmaker
from app.main import create_app
from app.services import download_cache

IMPORTER = Path(__file__).resolve().parents[1] / "scripts" / "import" / "import_books.py"
spec = importlib.util.spec_from_file_location("import_books", IMPORTER)
import_books = importlib.util.module_from_spec(spec)
sys.modules["import_books"] = import_books
spec.loader.exec_module(import_books)

BOOK_A = "8881001"  # single-volume work
BOOK_B1, BOOK_B2 = "8882001", "8882002"  # two volumes of one work

SOURCE_A = """checksum
< اسم الكتاب > كتاب الاختبار الأول < / اسم الكتاب >
< اسم المؤلف > مؤلف الاختبار < / اسم المؤلف >
< مجموعة > مصادر التفسير عند الشيعة < / مجموعة >
< الكتاب >
< صفحة > 1 < / صفحة >
< فهرس الموضوعات >
الباب الأول
< / فهرس الموضوعات >
نص عن الإمام الصادق عليه السلام.
< / الكتاب >
"""

SOURCE_B1 = """checksum
< اسم الكتاب > كتاب الاختبار الثاني < / اسم الكتاب >
< اسم المؤلف > مؤلف آخر < / اسم المؤلف >
< جزء > 1 < / جزء >
< مجموعة > فقه المذهب الحنفي < / مجموعة >
< الكتاب >
< صفحة > 1 < / صفحة >
< فهرس الموضوعات >
الجزء الأول
< / فهرس الموضوعات >
نص الجزء الأول.
< / الكتاب >
"""

SOURCE_B2 = SOURCE_B1.replace("< جزء > 1 < / جزء >", "< جزء > 2 < / جزء >").replace(
    "نص الجزء الأول.", "نص الجزء الثاني."
)


@pytest.fixture
async def imported(tmp_path: Path):
    """Import three synthetic books through the real importer, yield an ASGI client
    against the live database, then remove everything this test created."""
    for name, source in [(BOOK_A, SOURCE_A), (BOOK_B1, SOURCE_B1), (BOOK_B2, SOURCE_B2)]:
        (tmp_path / f"{name}.abx").write_text(source, encoding="utf-8")

    books_root = tmp_path / "books"
    async with get_sessionmaker()() as session:
        for name in (BOOK_A, BOOK_B1, BOOK_B2):
            result = await import_books.import_one(
                session, tmp_path / f"{name}.abx", "test", books_root, False
            )
            assert result == "ok", name

        # Import never assigns a subject any more (see WorkSubject) -- a work starts
        # unclassified until something assigns it directly. Simulate that direct
        # assignment here so the filter/category tests below still have something real
        # to filter on.
        await session.execute(text("""
            INSERT INTO work_subjects (work_id, subject_id)
            SELECT DISTINCT b.work_id, 'مصادر التفسير عند الشيعة'
            FROM books b WHERE b.id = :a
        """), {"a": int(BOOK_A)})
        await session.execute(text("""
            INSERT INTO work_subjects (work_id, subject_id)
            SELECT DISTINCT b.work_id, 'فقه المذهب الحنفي'
            FROM books b WHERE b.id = :b1
        """), {"b1": int(BOOK_B1)})

        # A library is independent of subjects -- assign BOOK_A's work to one, to
        # confirm libraries surface correctly and don't interfere with subject filters.
        library_id = await session.scalar(
            text("INSERT INTO libraries (title) VALUES ('مكتبة الاختبار') RETURNING id")
        )
        await session.execute(text("""
            INSERT INTO library_works (library_id, work_id)
            SELECT :lid, b.work_id FROM books b WHERE b.id = :a
        """), {"lid": library_id, "a": int(BOOK_A)})
        await session.commit()

    app = create_app()

    base_settings = get_settings()

    async def test_settings() -> Settings:
        return base_settings.model_copy(update={"books_root": books_root})

    app.dependency_overrides[get_settings] = test_settings

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    async with get_sessionmaker()() as session:
        await session.execute(
            text("DELETE FROM books WHERE id = ANY(:ids)"),
            {"ids": [int(BOOK_A), int(BOOK_B1), int(BOOK_B2)]},
        )
        await session.execute(
            text(
                "DELETE FROM works WHERE title_norm IN "
                "('كتاب الاختبار الاول', 'كتاب الاختبار الثاني')"
            )
        )
        await session.execute(
            text("DELETE FROM authors WHERE name_norm IN ('مؤلف الاختبار', 'مؤلف اخر')")
        )
        await session.execute(text("DELETE FROM libraries WHERE title = 'مكتبة الاختبار'"))
        await session.commit()


class TestBooksList:
    async def test_returns_paginated_envelope(self, imported: AsyncClient):
        response = await imported.get("/api/books", params={"limit": 2})
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"page", "limit", "total", "items"}
        assert body["limit"] == 2
        assert len(body["items"]) <= 2

    async def test_filters_by_subject(self, imported: AsyncClient):
        """Narrowed with `work` on top of `subject` so this stays exact even once the
        real library has its own classified works alongside these two synthetic ones."""
        work_id = (await imported.get(f"/api/books/{BOOK_B1}")).json()["workId"]

        response = await imported.get(
            "/api/books", params={"subject": "فقه المذهب الحنفي", "work": work_id}
        )
        book_ids = {item["bookId"] for item in response.json()["items"]}
        assert book_ids == {BOOK_B1, BOOK_B2}

        response = await imported.get(
            "/api/books", params={"subject": "مصادر التفسير عند الشيعة", "work": work_id}
        )
        assert response.json()["items"] == []  # this work is فقه حنفي، لا تفسير شيعي

    async def test_limit_is_bounded(self, imported: AsyncClient):
        response = await imported.get("/api/books", params={"limit": 1000})
        assert response.status_code == 422

    async def test_filters_by_library_independently_of_subject(self, imported: AsyncClient):
        """A library is orthogonal to subject: BOOK_A is filed under a subject BOOK_B1
        isn't, and joins a library BOOK_B1 doesn't -- each filter must narrow on its own
        axis, not accidentally couple the two."""
        libraries = (await imported.get("/api/libraries")).json()
        library_id = next(lib["id"] for lib in libraries if lib["title"] == "مكتبة الاختبار")

        response = await imported.get("/api/books", params={"library": library_id})
        book_ids = {item["bookId"] for item in response.json()["items"]}
        assert BOOK_A in book_ids
        assert BOOK_B1 not in book_ids and BOOK_B2 not in book_ids


class TestBookDetail:
    async def test_returns_full_contract_shape(self, imported: AsyncClient):
        response = await imported.get(f"/api/books/{BOOK_A}")
        assert response.status_code == 200
        body = response.json()
        assert body["bookId"] == BOOK_A
        assert body["title"] == "كتاب الاختبار الأول"
        assert [s["id"] for s in body["subjects"]] == ["مصادر التفسير عند الشيعة"]
        assert [lib["title"] for lib in body["libraries"]] == ["مكتبة الاختبار"]
        assert body["volume"] is None  # no جزء tag on this source

    async def test_unknown_id_is_404(self, imported: AsyncClient):
        response = await imported.get("/api/books/999999999")
        assert response.status_code == 404


class TestWorks:
    async def test_multi_volume_work_groups_correctly(self, imported: AsyncClient):
        """The whole point of works vs. books: two files with the same (title, author)
        collapse into one work with two nested volumes."""
        detail = await imported.get(f"/api/books/{BOOK_B1}")
        work_id = detail.json()["workId"]

        response = await imported.get(f"/api/works/{work_id}")
        assert response.status_code == 200
        body = response.json()
        assert body["volumeCount"] == 2
        volumes = {v["bookId"]: v["volume"] for v in body["volumes"]}
        assert volumes == {BOOK_B1: 1, BOOK_B2: 2}
        # Every volume shares its work's subjects -- a volume has no separate
        # classification of its own.
        for volume in body["volumes"]:
            assert [s["id"] for s in volume["subjects"]] == ["فقه المذهب الحنفي"]

    async def test_work_filters_survive_pagination(self, imported: AsyncClient):
        """Combined with `author` (a name unique to this fixture) so the assertion stays
        exact regardless of how much other real, classified data exists -- and, unlike
        calling the detail endpoint directly, this still genuinely tests the LIST
        endpoint's filter mechanics rather than sidestepping them."""
        async with get_sessionmaker()() as session:
            author_id = await session.scalar(
                text("SELECT id FROM authors WHERE name_norm = 'مؤلف اخر'")
            )
        assert author_id is not None

        response = await imported.get(
            "/api/works", params={"subject": "فقه المذهب الحنفي", "author": author_id}
        )
        titles = {w["title"] for w in response.json()["items"]}
        assert titles == {"كتاب الاختبار الثاني"}

        response = await imported.get(
            "/api/works", params={"subject": "مصادر التفسير عند الشيعة", "author": author_id}
        )
        assert response.json()["items"] == []


class TestDownload:
    async def test_downloads_the_registered_file(self, imported: AsyncClient):
        response = await imported.get(f"/api/books/{BOOK_A}/download")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        body = response.json()
        assert body["bookId"] == BOOK_A
        block_texts = [b["text"] for p in body["pages"] for b in p["blocks"]]
        assert any("الإمام الصادق" in t for t in block_texts)

    async def test_content_length_matches_stored_size(self, imported: AsyncClient):
        detail = (await imported.get(f"/api/books/{BOOK_A}")).json()
        response = await imported.get(
            f"/api/books/{BOOK_A}/download", headers={"accept-encoding": "identity"}
        )
        assert int(response.headers["content-length"]) == detail["sizeBytes"]

    async def test_gzip_download_is_the_saved_copy(self, imported: AsyncClient, monkeypatch):
        monkeypatch.setattr(download_cache, "MIN_FREE_BYTES", 0)
        url = f"/api/books/{BOOK_A}/download"
        plain = await imported.get(url, headers={"accept-encoding": "identity"})
        first = await imported.get(url, headers={"accept-encoding": "gzip"})
        monkeypatch.setattr(download_cache.gzip, "compress", None)  # not compressed again
        second = await imported.get(url, headers={"accept-encoding": "gzip"})
        for r in (first, second):
            assert r.status_code == 200
            assert r.headers["content-encoding"] == "gzip"
            assert "content-length" not in r.headers
            assert r.content == plain.content  # httpx unpacks it
            for same in ("etag", "last-modified", "content-type", "content-disposition"):
                assert r.headers[same] == plain.headers[same]

    async def test_a_range_is_of_the_plain_file(self, imported: AsyncClient):
        url = f"/api/books/{BOOK_A}/download"
        plain = await imported.get(url, headers={"accept-encoding": "identity"})
        part = await imported.get(
            url, headers={"accept-encoding": "gzip", "range": "bytes=10-49"}
        )
        assert part.status_code == 206 and "content-encoding" not in part.headers
        assert part.content == plain.content[10:50]

    async def test_no_connection_is_held_while_sending(self, imported: AsyncClient, monkeypatch):
        held = []

        async def compressed(path):
            held.append(get_engine().pool.checkedout())
            return None  # as when the copy can't be saved: the book is still sent

        monkeypatch.setattr(download_cache, "compressed", compressed)
        r = await imported.get(
            f"/api/books/{BOOK_A}/download", headers={"accept-encoding": "gzip"}
        )
        assert r.status_code == 200 and r.json()["bookId"] == BOOK_A
        assert held == [0]

    async def test_unpublished_or_unknown_book_404s(self, imported: AsyncClient):
        response = await imported.get("/api/books/999999999/download")
        assert response.status_code == 404

    async def test_traversal_via_manipulated_content_path_is_rejected(self, imported: AsyncClient):
        """content_path is written by our own importer, not user input — but the spec
        explicitly requires the endpoint defend structurally, not just trust its source.
        Simulate a corrupted/malicious row directly and confirm the guard still fires."""
        async with get_sessionmaker()() as session:
            await session.execute(
                text("UPDATE books SET content_path = :p WHERE id = :i"),
                {"p": "../../../../../../etc/passwd", "i": int(BOOK_A)},
            )
            await session.commit()
        try:
            response = await imported.get(f"/api/books/{BOOK_A}/download")
            assert response.status_code in (404, 500)
            assert "escapes" in response.text or response.status_code == 404
        finally:
            async with get_sessionmaker()() as session:
                await session.execute(
                    text("UPDATE books SET content_path = :p WHERE id = :i"),
                    {"p": f"{BOOK_A}.json", "i": int(BOOK_A)},
                )
                await session.commit()


class TestLibraries:
    async def test_lists_created_library(self, imported: AsyncClient):
        response = await imported.get("/api/libraries")
        assert response.status_code == 200
        titles = {lib["title"] for lib in response.json()}
        assert "مكتبة الاختبار" in titles

    async def test_work_shows_its_library_membership(self, imported: AsyncClient):
        detail = await imported.get(f"/api/books/{BOOK_A}")
        work_id = detail.json()["workId"]

        response = await imported.get(f"/api/works/{work_id}")
        assert [lib["title"] for lib in response.json()["libraries"]] == ["مكتبة الاختبار"]
        # B1's work never joined the library -- must not pick it up by accident.
        other_detail = await imported.get(f"/api/books/{BOOK_B1}")
        assert other_detail.json()["libraries"] == []


class TestMetadata:
    async def test_categories_lists_all_subjects(self, imported: AsyncClient):
        response = await imported.get("/api/categories")
        assert response.status_code == 200
        assert len(response.json()) == 40

    async def test_languages(self, imported: AsyncClient):
        response = await imported.get("/api/languages")
        codes = {row["code"] for row in response.json()}
        assert codes == {"ar", "fa"}

    async def test_authors_includes_imported_authors(self, imported: AsyncClient):
        response = await imported.get("/api/authors")
        names = {row["name"] for row in response.json()}
        assert "مؤلف الاختبار" in names


class TestTitleAuthorSearch:
    """`q` on /api/works and /api/authors: titles and author names, for the website."""

    async def titles(self, client: AsyncClient, **params) -> list[str]:
        response = await client.get("/api/works", params={"limit": 200, **params})
        assert response.status_code == 200
        return [w["title"] for w in response.json()["items"]]

    async def test_finds_a_title_whatever_its_spelling(self, imported: AsyncClient):
        # hamza, taa marbuta, diacritics all folded as in title_norm
        assert "كتاب الاختبار الأول" in await self.titles(imported, q="كِتاب الإختبار الاول")

    async def test_every_word_must_match_title_or_author(self, imported: AsyncClient):
        found = await self.titles(imported, q="الاختبار آخر")  # title word + author word
        assert "كتاب الاختبار الثاني" in found and "كتاب الاختبار الأول" not in found

    async def test_finds_works_by_author_name(self, imported: AsyncClient):
        assert "كتاب الاختبار الأول" in await self.titles(imported, q="مؤلف الاختبار")

    async def test_exact_title_comes_first(self, imported: AsyncClient):
        found = await self.titles(imported, q="كتاب الاختبار الثاني")
        assert found[0] == "كتاب الاختبار الثاني"

    async def test_combines_with_filters_and_counts(self, imported: AsyncClient):
        response = await imported.get("/api/works", params={"q": "الاختبار", "subject": "فقه المذهب الحنفي"})
        body = response.json()
        assert [w["title"] for w in body["items"]] == ["كتاب الاختبار الثاني"] and body["total"] == 1

    async def test_like_wildcards_are_plain_characters(self, imported: AsyncClient):
        assert await self.titles(imported, q="%") == []

    async def test_authors_search(self, imported: AsyncClient):
        response = await imported.get("/api/authors", params={"q": "مؤلِّف الإختبار"})
        assert [a["name"] for a in response.json()] == ["مؤلف الاختبار"]


async def test_arabic_spelling_of_a_persian_name_finds_it(imported: AsyncClient):
    """"الكلبايكاني" for "الگلپايگاني": Arabic writes Persian names without گ پ چ ژ."""
    async with get_sessionmaker()() as session:
        await session.execute(text("UPDATE authors SET name = 'الشيخ الگلپايگاني', "
                                   "name_norm = arabic_normalize('الشيخ الگلپايگاني') WHERE name_norm = 'مؤلف اخر'"))
        await session.commit()
    try:
        for q in ("الكلبايكاني", "الگلپايگاني", "گلپایگانی"):
            authors = (await imported.get("/api/authors", params={"q": q})).json()
            assert [a["name"] for a in authors] == ["الشيخ الگلپايگاني"], q
            works = (await imported.get("/api/works", params={"q": q})).json()["items"]
            assert {w["title"] for w in works} == {"كتاب الاختبار الثاني"}, q
    finally:
        async with get_sessionmaker()() as session:
            await session.execute(text("UPDATE authors SET name = 'مؤلف آخر', name_norm = 'مؤلف اخر' "
                                       "WHERE name = 'الشيخ الگلپايگاني'"))
            await session.commit()
