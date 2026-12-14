import json
import os

from app.services import reader_service


def _book(path, texts):
    pages = [{"sequence": i + 1, "type": "text", "text": t} for i, t in enumerate(texts)]
    path.write_text(json.dumps({"pages": pages}, ensure_ascii=False), encoding="utf-8")


def test_saved_index_sits_next_to_the_books_and_follows_edits(tmp_path, monkeypatch):
    monkeypatch.delenv("READER_INDEX_DIR", raising=False)
    book = tmp_path / "500001.json"
    _book(book, ["أول", "ثاني"])

    index = reader_service.index_sync(book)
    assert index is not None and index.page_count == 2
    saved = list((tmp_path / ".reader-index").glob("*.json"))
    assert len(saved) == 1

    # A new process (empty memory cache) reads the saved index instead of rebuilding.
    reader_service._cache.clear()
    monkeypatch.setattr(reader_service, "_build", lambda raw: (_ for _ in ()).throw(AssertionError("rebuilt")))
    assert reader_service.index_sync(book).page_count == 2
    monkeypatch.undo()

    # An edited book misses, and its one saved index is replaced, not added to.
    _book(book, ["أول", "ثاني", "ثالث"])
    st = book.stat()
    os.utime(book, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    reader_service._cache.clear()
    assert reader_service.index_sync(book).page_count == 3
    assert list((tmp_path / ".reader-index").glob("*.json")) == saved
