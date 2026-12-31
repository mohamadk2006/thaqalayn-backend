"""The book files at Cloudflare, so that downloads do not go through this server
(docs/book_files.md).

A background job sends every published book's compressed file (download_cache.py) to a small
Worker (tools/book-files/worker.js), which keeps it in R2. GET /api/books/{id}/download then
answers with a redirect there. A book not sent yet, or changed since, is sent by this server
as before; so is everything while the switch is off or the Worker does not answer.

What was sent is remembered by empty files in ".reader-index/sent", named after the book and
its file's version, so a replaced book is never answered with its old copy.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import time
from functools import lru_cache
from pathlib import Path

import httpx
from fastapi.responses import FileResponse
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select

from app.config import REPO_ROOT, get_settings
from app.db import get_sessionmaker
from app.models.library import Book
from app.services import download_cache

log = logging.getLogger(__name__)

PAUSE = 0.3  # seconds between two files sent: the whole library in about two hours
EVERY = 600  # seconds between two looks for new, changed and withdrawn books
KEEP_OLD = 3600  # a file no longer used stays this long, for downloads under way
GIVE_UP = 3  # failures in a row before the rest waits for the next look, or downloads come back


class BookFilesSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    book_files_url: str = ""  # https://files.… ; without it and the secret nothing is sent
    book_files_secret: SecretStr = SecretStr("")  # the Worker's SECRET
    book_files_percent: int = Field(0, ge=0, le=100)  # downloads redirected, of a hundred
    book_files_try: str = ""  # book ids always redirected, to try it (comma-separated)

    def ready(self) -> bool:
        return bool(self.book_files_url and self.book_files_secret.get_secret_value())

    def trial(self) -> set[str]:
        return {x.strip() for x in self.book_files_try.split(",") if x.strip()}


@lru_cache
def get_book_files_settings() -> BookFilesSettings:
    return BookFilesSettings()


def _folder(books_root: Path) -> Path:
    base = os.environ.get("READER_INDEX_DIR") or books_root / ".reader-index"
    return Path(base) / "sent"


def _down(books_root: Path) -> Path:
    """Exists while the Worker does not answer: read by all the API's processes."""
    return _folder(books_root).with_name("book-files-down")


def _version(st: os.stat_result) -> str:
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


def _address(settings: BookFilesSettings, book_id: int | str, version: str) -> str:
    return f"{settings.book_files_url.rstrip('/')}/books/{book_id}/{version}.json"


def redirect(books_root: Path, book_id: int, book: Path) -> str | None:
    """Where the book's file is at Cloudflare; None: this server sends it."""
    s = get_book_files_settings()
    if not s.ready() or not (s.book_files_percent or s.book_files_try):
        return None
    if str(book_id) not in s.trial() and random.random() * 100 >= s.book_files_percent:
        return None
    version = _version(book.stat())
    if not (_folder(books_root) / f"{book_id}-{version}").exists() or _down(books_root).exists():
        return None
    return _address(s, book_id, version)


# ── the background job ──────────────────────────────────────────────────────────────


async def worker() -> None:
    if not get_book_files_settings().ready():
        return
    await asyncio.gather(_watch(), _keep_in_step())


async def _watch() -> None:
    """Every minute: does the Worker answer? After GIVE_UP failures this server sends the
    books again, until it does."""
    s, down, failures = get_book_files_settings(), _down(get_settings().books_root), 0
    while True:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                (await client.get(f"{s.book_files_url.rstrip('/')}/up")).raise_for_status()
            failures = 0
            if down.exists():
                down.unlink(missing_ok=True)
                log.warning("book files: Cloudflare answers again")
        except (httpx.HTTPError, OSError) as exc:
            failures += 1
            if failures == GIVE_UP:
                log.error("book files: Cloudflare does not answer (%s)", type(exc).__name__)
                try:
                    down.parent.mkdir(parents=True, exist_ok=True)
                    down.touch()
                except OSError:
                    log.exception("book files: cannot switch back to this server")
        await asyncio.sleep(60)


async def _keep_in_step() -> None:
    old: dict[str, float] = {}
    while True:
        try:
            await run(old)
        except Exception:  # noqa: BLE001 -- tried again in ten minutes
            log.exception("book files: the look for changed books failed")
        await asyncio.sleep(EVERY)


async def run(old: dict[str, float], transport: httpx.AsyncBaseTransport | None = None) -> None:
    """Sends what is missing at Cloudflare and removes what is no longer used. `old`: when each
    file was first seen unused."""
    settings, s = get_settings(), get_book_files_settings()
    root, folder = settings.books_root.resolve(), _folder(settings.books_root)
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(Book.id, Book.content_path).where(
                    Book.is_published.is_(True), Book.content_path.is_not(None)
                )
            )
        ).all()
    now_used, sent = await asyncio.to_thread(_compare, root, folder, rows)
    missing = [name for name in now_used if name not in sent]
    done = failures = 0
    headers = {"Authorization": f"Bearer {s.book_files_secret.get_secret_value()}"}
    async with httpx.AsyncClient(timeout=60, headers=headers, transport=transport) as client:
        for name in missing:
            book_id, _, version = name.partition("-")
            if await _send(client, _address(s, book_id, version), now_used[name], version):
                (folder / name).touch()
                done, failures = done + 1, 0
            else:
                failures += 1
                if failures >= GIVE_UP:
                    break
            await asyncio.sleep(PAUSE)
        if missing:
            log.info("book files: %d of %d sent to Cloudflare", done, len(missing))

        for name in [n for n in old if n in now_used or n not in sent]:
            del old[name]
        for name in sent - now_used.keys():
            if time.monotonic() - old.setdefault(name, time.monotonic()) < KEEP_OLD:
                continue
            book_id, _, version = name.partition("-")
            if not await _call(client, "DELETE", _address(s, book_id, version)):
                break
            (folder / name).unlink(missing_ok=True)


def _compare(root: Path, folder: Path, rows) -> tuple[dict[str, Path], set[str]]:
    """({name: book file} of the published books, the names already sent)."""
    folder.mkdir(parents=True, exist_ok=True)
    used = {}
    for book_id, relative in rows:
        path = (root / relative).resolve()
        try:
            if path.is_relative_to(root):
                used[f"{book_id}-{_version(path.stat())}"] = path
        except OSError:
            continue  # no file: the API answers 404 too
    return used, set(os.listdir(folder))


async def _send(client: httpx.AsyncClient, address: str, book: Path, version: str) -> bool:
    packed = await download_cache.compressed(book)
    if packed is None:
        return False
    try:
        data, st = await asyncio.to_thread(packed.read_bytes), book.stat()
    except OSError:
        return False
    if _version(st) != version or f"-{st.st_mtime_ns}-{st.st_size}." not in packed.name:
        return False  # replaced meanwhile: sent at the next look
    plain = FileResponse(book, stat_result=st)  # for the same ETag as from this server
    headers = {
        "x-sha256": hashlib.sha256(data).hexdigest(),
        "x-etag": plain.headers["etag"],
        "x-last-modified": plain.headers["last-modified"],
        "content-type": "application/octet-stream",
    }
    return await _call(client, "PUT", address, content=data, headers=headers)


async def _call(client: httpx.AsyncClient, method: str, address: str, **more) -> bool:
    try:
        answer = await client.request(method, address, **more)
    except httpx.HTTPError as exc:
        log.warning("book files: %s failed: %s", method, type(exc).__name__)
        return False
    if answer.status_code != 200:
        log.warning("book files: %s answered HTTP %d", method, answer.status_code)
    return answer.status_code == 200
