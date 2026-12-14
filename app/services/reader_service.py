"""Serve single pages and the table of contents of a book straight from its JSON file,
for reading without a full download.

A page is a few KB, but a book's JSON is 1.3 MB on average and up to tens of MB. Parsing
the whole file for every page request made the API CPU-bound at about 28 requests a second
(load test, 2026-12-14), so a book is parsed once into a small *index*: where each page's
JSON object sits in the file (byte offsets), plus the table of contents. A page request then
reads and parses only that page's bytes.

Indexes are kept in an in-memory LRU per process and saved on disk for all the API's worker
processes, in a hidden ".reader-index" folder next to the books so they survive redeploys
(only a cache: rebuilt when missing). Both are keyed by (path, mtime, size), so a
re-imported or edited book file misses, and its saved index is overwritten.
"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import json
import logging
import os
import re
from array import array
from collections import OrderedDict
from pathlib import Path

log = logging.getLogger(__name__)

_INDEX_VERSION = 1
_CACHE_SIZE = 1000  # per worker; a miss is a ~1 ms read of the saved index, not a rebuild
_cache: OrderedDict[tuple[str, int, int], "BookIndex"] = OrderedDict()
# Saved indexes live in a hidden ".reader-index" folder next to the books, so they survive
# redeploys (the books folder is a server volume). READER_INDEX_DIR overrides the place.
_INDEX_FOLDER = ".reader-index"

_WS = re.compile(r"[ \t\n\r]*")
_DECODER = json.JSONDecoder()


class BookIndex:
    __slots__ = ("path", "seqs", "starts", "ends", "pos", "toc", "_rseqs", "_rtitles")

    def __init__(self, path: Path, data: dict) -> None:
        self.path = path
        self.seqs = array("q", data["seqs"])
        self.starts = array("q", data["starts"])
        self.ends = array("q", data["ends"])
        self.pos = {s: i for i, s in enumerate(self.seqs)}
        self.toc: list[dict] = data["toc"]
        self._rseqs: list[int] = data["rseqs"]
        self._rtitles: list[str | None] = data["rtitles"]

    @property
    def page_count(self) -> int:
        return len(self.seqs)

    def section_title(self, sequence: int) -> str | None:
        # The last TOC entry at or before the page -- the rule paging.paginate() applies at
        # import time.
        i = bisect.bisect_right(self._rseqs, sequence)
        return self._rtitles[i - 1] if i else None

    def read_page(self, i: int) -> dict:
        with open(self.path, "rb") as f:
            f.seek(self.starts[i])
            return json.loads(f.read(self.ends[i] - self.starts[i]))


def _ws(s: str, i: int) -> int:
    return _WS.match(s, i).end()


def _scan(raw: bytes) -> tuple[list[tuple[int, str | None, int, int]], tuple[int, int] | None]:
    """Byte spans of the top-level `pages` array's objects (with their sequence and id) and
    of the `toc` value. The file is decoded as Latin-1, which maps every byte to one
    character, so string positions are byte offsets; JSON's structure is all ASCII, so the
    parse is right even though non-ASCII text comes out garbled (it is not used)."""
    s = raw.decode("latin-1")
    pages: list[tuple[int, str | None, int, int]] = []
    toc_span = None
    i = _ws(s, 0)
    if s[i] != "{":
        raise ValueError("not a JSON object")
    i = _ws(s, i + 1)
    if s[i] == "}":
        return pages, None
    while True:
        key, i = _DECODER.raw_decode(s, i)
        i = _ws(s, i)
        if s[i] != ":":
            raise ValueError("expected ':'")
        i = _ws(s, i + 1)
        if key == "pages" and s[i] == "[":
            pages = []
            i = _ws(s, i + 1)
            if s[i] != "]":
                while True:
                    obj, end = _DECODER.raw_decode(s, i)
                    pages.append((obj["sequence"], obj.get("id"), i, end))
                    i = _ws(s, end)
                    if s[i] == ",":
                        i = _ws(s, i + 1)
                    elif s[i] == "]":
                        break
                    else:
                        raise ValueError("expected ',' or ']'")
            i += 1
        else:
            start = i
            _, i = _DECODER.raw_decode(s, i)
            if key == "toc":
                toc_span = (start, i)
        i = _ws(s, i)
        if s[i] == ",":
            i = _ws(s, i + 1)
        elif s[i] == "}":
            return pages, toc_span
        else:
            raise ValueError("expected ',' or '}'")


def _build(raw: bytes) -> dict:
    found, toc_span = _scan(raw)
    found.sort(key=lambda p: p[0])  # by sequence, stable
    seqs = [p[0] for p in found]
    pos = {s: i for i, s in enumerate(seqs)}
    seq_by_id = {p[1]: p[0] for p in found}
    toc = json.loads(raw[toc_span[0]:toc_span[1]]) if toc_span else []
    toc = sorted(toc or [], key=lambda e: e.get("order", 0))

    page_numbers: dict[int, object] = {}

    def page_number(seq: int):
        if seq not in page_numbers:
            _, _, a, b = found[pos[seq]]
            page_numbers[seq] = json.loads(raw[a:b]).get("pageNumber")
        return page_numbers[seq]

    entries, rseqs, rtitles = [], [], []
    for e in toc:
        seq = seq_by_id.get(e.get("pageId"))
        entries.append({
            "id": e.get("id", ""),
            "order": e.get("order", 0),
            "title": e.get("title", ""),
            "pageSequence": seq,
            "pageNumber": page_number(seq) if seq is not None else e.get("pageNumber"),
        })
        if seq is not None:
            rseqs.append(seq)
            rtitles.append(e.get("title"))
    return {
        "v": _INDEX_VERSION,
        "seqs": seqs,
        "starts": [p[2] for p in found],
        "ends": [p[3] for p in found],
        "toc": entries,
        "rseqs": rseqs,
        "rtitles": rtitles,
    }


def _disk_path(key: tuple[str, int, int]) -> Path:
    """One saved index per book file; it is overwritten when the book changes."""
    book = Path(key[0])
    folder = Path(os.environ.get("READER_INDEX_DIR") or book.parent / _INDEX_FOLDER)
    name = hashlib.sha1(key[0].encode()).hexdigest()[:20]
    return folder / f"{name}.json"


def _read_disk(key) -> dict | None:
    try:
        data = json.loads(_disk_path(key).read_bytes())
    except (OSError, ValueError):
        return None
    if data.get("v") != _INDEX_VERSION or data.get("book") != [key[0], key[1], key[2]]:
        return None  # an older index of this book, or of another version of the code
    return data


def _write_disk(key, data: dict) -> None:
    target = _disk_path(key)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(f".{os.getpid()}.tmp")
        saved = {**data, "book": [key[0], key[1], key[2]]}
        tmp.write_text(json.dumps(saved, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        log.warning("could not save the reader index in %s", target.parent, exc_info=True)


def _stat_key(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def index_sync(path: Path, *, fresh: bool = False) -> BookIndex | None:
    key = _stat_key(path)
    if key is None:
        return None
    if not fresh:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            return hit
    data = None if fresh else _read_disk(key)
    if data is None:
        try:
            raw = path.read_bytes()
            data = _build(raw)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            return None
        if _stat_key(path) == key:  # not replaced while being read
            _write_disk(key, data)
    index = BookIndex(path, data)
    _cache[key] = index
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return index


def page_sync(index: BookIndex, sequence: int) -> tuple[dict, int | None, int | None, str | None] | None:
    i = index.pos.get(sequence)
    if i is None:
        return None
    try:
        page = index.read_page(i)
    except (OSError, ValueError):
        # The file changed under a cached index: rebuild once from the file as it is now.
        index = index_sync(index.path, fresh=True)
        i = index.pos.get(sequence) if index else None
        if i is None:
            return None
        try:
            page = index.read_page(i)
        except (OSError, ValueError):
            return None
    prev_seq = index.seqs[i - 1] if i > 0 else None
    next_seq = index.seqs[i + 1] if i + 1 < len(index.seqs) else None
    return page, prev_seq, next_seq, index.section_title(sequence)


def page_text_page(path: Path, sequence: int) -> dict | None:
    """Just the page object (for search snippets); None if the book or page is missing."""
    index = index_sync(path)
    found = page_sync(index, sequence) if index else None
    return found[0] if found else None


# Index building reads and parses the whole file: off the event loop, like page reads.
async def load_book(path: Path) -> BookIndex | None:
    return await asyncio.to_thread(index_sync, path)


async def get_page(
    book: BookIndex, sequence: int
) -> tuple[dict, int | None, int | None, str | None] | None:
    return await asyncio.to_thread(page_sync, book, sequence)


def get_toc(book: BookIndex) -> list[dict]:
    return book.toc
