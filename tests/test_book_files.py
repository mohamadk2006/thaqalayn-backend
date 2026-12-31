"""Book files at Cloudflare: what is sent, what is redirected, and when it is not."""

import gzip
import hashlib
import os

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session
from app.main import create_app
from app.models.library import Author, Book, Work
from app.services import book_files
from app.services.book_files import BookFilesSettings

URL = "https://files.example.com"
BODY = b'{"pages": ["' + "بسم الله ".encode() * 300 + b'"]}'


class Cloudflare:
    def __init__(self):
        self.files, self.calls, self.fails = {}, [], False

    def __call__(self, request):
        self.calls.append(request.method)
        assert request.headers["authorization"] == "Bearer s3"
        if self.fails:
            return httpx.Response(500)
        path = request.url.path
        if request.method == "PUT":
            assert hashlib.sha256(request.content).hexdigest() == request.headers["x-sha256"]
            self.files[path] = (request.content, dict(request.headers))
        else:
            self.files.pop(path, None)
        return httpx.Response(200)


@pytest.fixture
async def shelf(session, tmp_path, monkeypatch):
    """Two published books and a draft, in a library folder of their own."""
    settings = get_settings().model_copy(update={"books_root": tmp_path})
    switch = {"book_files_url": URL + "/", "book_files_secret": "s3"}
    monkeypatch.setattr(book_files, "get_settings", lambda: settings)
    monkeypatch.setattr(book_files, "PAUSE", 0)
    monkeypatch.setattr(book_files.download_cache, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(book_files, "get_book_files_settings", lambda: BookFilesSettings(**switch))
    monkeypatch.delenv("READER_INDEX_DIR", raising=False)

    async def stays_open():  # the download gives its session back early; here it is shared
        pass

    monkeypatch.setattr(session, "close", stays_open)

    class Same:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(book_files, "get_sessionmaker", lambda: Same)
    # Only these books: what else the test database holds has no file in this folder
    author = Author(name="مؤلف", name_norm="مؤلف")
    session.add(author)
    await session.flush()
    work = Work(title="كتاب", title_norm="كتاب", author_id=author.id)
    session.add(work)
    await session.flush()
    books = []
    for n in range(3):
        (tmp_path / f"{n}.json").write_bytes(BODY + str(n).encode())
        name = f"كتاب {n}"
        book = Book(id=990_000 + n, title=name, title_norm=name, content_path=f"{n}.json",
                    work_id=work.id, is_published=n < 2)  # fmt: skip
        session.add(book)
        books.append(book)
    await session.flush()
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_settings] = lambda: settings
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        class Shelf:
            cloud, old, root = Cloudflare(), {}, tmp_path
            ids = [b.id for b in books]

            @staticmethod
            def switch(**more):
                switch.update(more)

            async def run(self):
                await book_files.run(self.old, httpx.MockTransport(self.cloud))

            @staticmethod
            async def get(book_id, **headers):
                return await client.get(f"/api/books/{book_id}/download", headers=headers)

        yield Shelf()


async def test_published_books_are_sent_once_as_they_are(shelf):
    await shelf.run()
    assert len(shelf.cloud.files) == 2
    for path, (content, headers) in shelf.cloud.files.items():
        n = int(path.split("/")[2]) - 990_000
        assert n < 2 and gzip.decompress(content) == BODY + str(n).encode()
        ours = await shelf.get(shelf.ids[n])
        assert ours.status_code == 200  # the switch is still at 0 of 100
        assert headers["x-etag"] == ours.headers["etag"]
        assert headers["x-last-modified"] == ours.headers["last-modified"]
    calls = len(shelf.cloud.calls)
    await shelf.run()
    assert len(shelf.cloud.calls) == calls


async def test_the_switch(shelf):
    await shelf.run()
    shelf.switch(book_files_try=f"1, {shelf.ids[0]}")
    r = await shelf.get(shelf.ids[0])
    assert r.status_code == 302 and r.headers["cache-control"] == "no-store"
    assert r.headers["location"].removeprefix(URL) in shelf.cloud.files
    assert (await shelf.get(shelf.ids[1])).status_code == 200
    shelf.switch(book_files_try="", book_files_percent=100)
    assert (await shelf.get(shelf.ids[1])).status_code == 302
    # as before for who cannot take gzip, or asks for a part; and a draft stays hidden
    assert (await shelf.get(shelf.ids[1], **{"accept-encoding": "identity"})).status_code == 200
    assert (await shelf.get(shelf.ids[1], range="bytes=0-9")).status_code == 206
    assert (await shelf.get(shelf.ids[2])).status_code == 404
    shelf.switch(book_files_percent=30)
    got = [(await shelf.get(shelf.ids[1])).status_code for _ in range(300)]
    assert 50 < got.count(302) < 130
    shelf.switch(book_files_percent=100, book_files_secret="")
    assert (await shelf.get(shelf.ids[1])).status_code == 200


async def test_a_changed_book_is_never_its_old_copy(shelf, monkeypatch):
    shelf.switch(book_files_percent=100)
    await shelf.run()
    book = shelf.root / "0.json"
    before = (await shelf.get(shelf.ids[0])).headers["location"]
    book.write_bytes(BODY + b"new")
    os.utime(book, (2_000_000_000, 2_000_000_000))
    r = await shelf.get(shelf.ids[0])
    assert r.status_code == 200 and r.content.endswith(b"new")  # ours, until it is sent
    await shelf.run()
    after = (await shelf.get(shelf.ids[0])).headers["location"]
    assert after != before
    assert before.removeprefix(URL) in shelf.cloud.files  # kept an hour, for who is on the way
    monkeypatch.setattr(book_files, "KEEP_OLD", 0)
    await shelf.run()
    assert before.removeprefix(URL) not in shelf.cloud.files
    assert after.removeprefix(URL) in shelf.cloud.files


async def test_a_withdrawn_book_is_removed(shelf, session, monkeypatch):
    await shelf.run()
    monkeypatch.setattr(book_files, "KEEP_OLD", 0)
    book = await session.scalar(select(Book).where(Book.id == shelf.ids[0]))
    book.is_published = False
    await session.flush()
    shelf.cloud.fails = True
    await shelf.run()
    assert len(shelf.cloud.files) == 2
    shelf.cloud.fails = False
    await shelf.run()  # not forgotten
    assert [p.split("/")[2] for p in shelf.cloud.files] == [str(shelf.ids[1])]


async def test_cloudflare_failing_changes_nothing_for_users(shelf, monkeypatch):
    shelf.switch(book_files_percent=100)
    shelf.cloud.fails = True
    await shelf.run()
    assert (await shelf.get(shelf.ids[0])).status_code == 200
    shelf.cloud.fails = False
    await shelf.run()
    assert (await shelf.get(shelf.ids[0])).status_code == 302

    answers, real = [500, 500, 500, 200], httpx.AsyncClient
    seen = []

    def up(request):
        return httpx.Response(answers.pop(0))

    class Stop(Exception):
        pass

    async def sleep(_):
        seen.append((await shelf.get(shelf.ids[0])).status_code)
        if not answers:
            raise Stop

    monkeypatch.setattr(
        book_files.httpx, "AsyncClient",
        lambda **k: real(**{**k, "transport": k.get("transport") or httpx.MockTransport(up)}),
    )  # fmt: skip
    monkeypatch.setattr(book_files.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        await book_files._watch()
    assert seen == [302, 302, 200, 302]  # ours after three failures, then Cloudflare's again


async def test_off_without_settings(monkeypatch):
    monkeypatch.setattr(book_files, "get_book_files_settings", lambda: BookFilesSettings())
    await book_files.worker()  # ends at once
