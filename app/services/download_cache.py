"""Ready-compressed copies of the book files, for downloads.

Compressing a book for every download cost about a second of CPU each; with a few users
downloading the whole library this filled the server's CPU for hours (2026-12-28). A book is
now compressed once, on its first download (or ahead of time by
scripts/build_download_cache.py), and the saved copy is sent as it is.

The copies live in ".reader-index/gz" next to the books (reader_service's folder for derived
files): they survive redeploys and are left out of the backups. The file name holds the book
file's mtime and size, so a replaced book never gets its old copy.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import logging
import os
import shutil
import threading
from pathlib import Path

from app.services import reader_service

log = logging.getLogger(__name__)

LEVEL = 6  # level 9 took nearly 3 times the CPU for files 3% smaller
MIN_FREE_BYTES = 10 * 1024**3  # below this no more copies are saved
_build_slots = asyncio.Semaphore(2)  # books compressed at once, per worker process


def _folder(book: Path) -> Path:
    base = os.environ.get("READER_INDEX_DIR") or book.parent / reader_service._INDEX_FOLDER
    return Path(base) / "gz"


def _target(book: Path, st: os.stat_result) -> tuple[Path, str]:
    name = hashlib.sha1(str(book).encode()).hexdigest()[:20]
    return _folder(book) / f"{name}-{st.st_mtime_ns}-{st.st_size}.json.gz", name


def is_saved(book: Path) -> bool:
    return _target(book, book.stat())[0].is_file()


def build(book: Path) -> Path | None:
    """The saved compressed copy of the book, made now if missing. None when it cannot be
    saved (little disk left, the file changed meanwhile): the caller sends the book itself."""
    try:
        st = book.stat()
        target, name = _target(book, st)
        if target.is_file():
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(target.parent).free < MIN_FREE_BYTES:
            log.warning("little disk space left: no compressed copy of %s saved", book.name)
            return None
        packed = gzip.compress(book.read_bytes(), LEVEL, mtime=0)
        now = book.stat()
        if (now.st_mtime_ns, now.st_size) != (st.st_mtime_ns, st.st_size):
            return None  # replaced while being read
        tmp = target.with_name(f"{target.name}.{os.getpid()}-{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(packed)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        for old in target.parent.glob(f"{name}-*.json.gz"):  # copies of the replaced file
            if old != target:
                old.unlink(missing_ok=True)
        return target
    except OSError:
        log.warning("could not save a compressed copy of %s", book.name, exc_info=True)
        return None


async def compressed(book: Path) -> Path | None:
    """build(), off the event loop; a copy already saved does not wait for a free slot."""
    try:
        target, _ = _target(book, book.stat())
    except OSError:
        return None
    if target.is_file():
        return target
    async with _build_slots:
        return await asyncio.to_thread(build, book)
