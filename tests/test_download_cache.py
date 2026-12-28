"""The saved compressed copies of the book files (app/services/download_cache.py)."""

import asyncio
import gzip
import os

import pytest

from app.services import download_cache


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.delenv("READER_INDEX_DIR", raising=False)
    monkeypatch.setattr(download_cache, "MIN_FREE_BYTES", 0)
    path = tmp_path / "7.json"
    path.write_text('{"title": "كتاب"}' * 500, encoding="utf-8")
    return path


def saved(book):
    return sorted((book.parent / ".reader-index" / "gz").iterdir())


def test_made_once_and_reused(book):
    first = download_cache.build(book)
    assert gzip.decompress(first.read_bytes()) == book.read_bytes()
    made = first.stat().st_mtime_ns
    assert download_cache.build(book) == first and first.stat().st_mtime_ns == made
    assert download_cache.is_saved(book) and saved(book) == [first]


def test_a_replaced_book_gets_a_new_copy_and_the_old_one_goes(book):
    old = download_cache.build(book)
    text = book.read_text(encoding="utf-8").replace("كتاب", "باتك")  # the same size
    book.write_text(text, encoding="utf-8")
    os.utime(book, ns=(1, 1))
    assert not download_cache.is_saved(book)
    new = download_cache.build(book)
    assert new != old and saved(book) == [new]
    assert gzip.decompress(new.read_bytes()) == book.read_bytes()


def test_nothing_is_saved_when_the_disk_is_nearly_full(book, monkeypatch):
    monkeypatch.setattr(download_cache, "MIN_FREE_BYTES", 1 << 62)
    assert download_cache.build(book) is None and saved(book) == []


def test_a_folder_that_cannot_be_written_is_not_an_error(book):
    (book.parent / ".reader-index").write_text("a file in the way")
    assert download_cache.build(book) is None


async def test_many_downloads_at_once(book):
    copies = await asyncio.gather(*(download_cache.compressed(book) for _ in range(20)))
    assert len(set(copies)) == 1 and saved(book) == [copies[0]]
    assert gzip.decompress(copies[0].read_bytes()) == book.read_bytes()
