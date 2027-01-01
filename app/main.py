"""FastAPI application factory.

Routers are mounted under /api so that Nginx on the VPS can proxy a single prefix, and
so the eventual static/file routes never collide with the JSON API.
"""

import asyncio
import logging
import os
import re
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware

from app import __version__
from app.api import (
    account,
    admin,
    admin_announcements,
    admin_chat,
    admin_plans,
    admin_stats,
    announcements,
    books,
    catalog_sync,
    chat,
    conversations,
    errors,
    hadith,
    health,
    metadata,
    push,
    search,
    store,
    sync,
    toc_search,
    works,
)
from app.config import get_settings
from app.db import dispose_engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    logging.getLogger(__name__).info(
        "starting thaqalayn-backend %s (books_root=%s, covers_root=%s)",
        __version__,
        settings.books_root,
        settings.covers_root,
    )
    # The API may run as several worker processes (uvicorn --workers); the background jobs
    # must run in one of them only, or every push notification would go out once per worker.
    # The first worker to take the lock runs them; the others keep trying, so the jobs move
    # to another worker if that one dies.
    background = asyncio.create_task(_background_jobs(settings))
    yield
    background.cancel()
    await dispose_engine()


def _take_background_lock():
    import fcntl

    path = Path(tempfile.gettempdir()) / "thaqalayn-api-background.lock"
    f = open(path, "w")  # noqa: SIM115 -- held for the life of the process
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


async def _background_jobs(settings) -> None:
    while (lock := _take_background_lock()) is None:
        await asyncio.sleep(60)
    logging.getLogger(__name__).info("this worker (pid %s) runs the background jobs", os.getpid())
    tasks = [asyncio.create_task(_daily_cleanup())]
    if settings.push_worker:
        from app.db import get_sessionmaker
        from app.services import push_service

        tasks.append(asyncio.create_task(push_service.worker(settings, get_sessionmaker())))
    if settings.chat_keep_warm:
        from app.services import chat_service

        if chat_service.configured(settings):
            tasks.append(asyncio.create_task(chat_service.keep_warm(settings)))
    from app.services import book_files
    from app.services.store import checks as store_checks

    tasks.append(asyncio.create_task(store_checks.worker()))
    tasks.append(asyncio.create_task(book_files.worker()))
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for t in tasks:
            t.cancel()
        lock.close()
    await dispose_engine()


async def _daily_cleanup() -> None:
    """Old sign-in codes, rate-limit rows, email send logs and ended logins, once a day."""
    from app.db import get_sessionmaker
    from app.services import auth_service, chat_history

    while True:
        try:
            async with get_sessionmaker()() as session:
                await auth_service.cleanup(session)
                await chat_history.purge(session)
        except Exception:  # noqa: BLE001 -- a failed cleanup is retried tomorrow
            logging.getLogger(__name__).exception("daily account cleanup failed")
        await asyncio.sleep(24 * 3600)


class _HideSearchText(logging.Filter):
    """The server's request log must not hold what users search for: the value of `q` in an
    access-log line (search, meaning search, titles, authors, contents) is replaced."""

    _Q = re.compile(r"([?&]q=)[^&\s]*")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], self._Q.sub(r"\1…", args[2]), *args[3:])
        return True


_NO_DOCS = {"docs_url": None, "redoc_url": None, "openapi_url": None}


def create_app() -> FastAPI:
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _HideSearchText) for f in access_log.filters):
        access_log.addFilter(_HideSearchText())
    app = FastAPI(
        title="Thaqalayn Library API",
        version=__version__,
        description="Catalog, download, and Arabic full-text search for the Thaqalayn library.",
        lifespan=lifespan,
        **({} if get_settings().api_docs else _NO_DOCS),
    )
    # Gzip transport for responses over 1KB (Arabic text compresses 70-80%+). TEMPORARY:
    # when Nginx goes in front on the VPS (the HTTPS/Nginx milestone), decide whether
    # Nginx's own `gzip on` replaces this middleware or whether both stay — double
    # compression isn't broken (gzip won't recompress an already-gzip Content-Encoding),
    # just pointless CPU. Remove this if Nginx takes over the job.
    # Books are sent already compressed (app/services/download_cache.py). Level 6: the
    # default 9 takes nearly 3 times the CPU for answers about 3% smaller.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

    # HTTPS only from now on for browsers that have seen the API once (accounts send tokens).
    @app.middleware("http")
    async def _hsts(request, call_next):
        response = await call_next(request)
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    # Lets the public website (its own domain) call the API from the browser: reading the
    # library, and signing in, syncing and chatting (POST/PATCH/DELETE with a bearer token
    # in the Authorization header). Without cookies or credentials: /admin's HTTP Basic
    # login is never sent cross-site. ETag is exposed so the site can use
    # /api/catalog/version's If-None-Match the way the app does; Retry-After so it can
    # read how long a 429 asks it to wait.
    settings = get_settings()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?"
        if settings.cors_allow_localhost
        else None,
        allow_methods=["GET", "HEAD", "POST", "PATCH", "DELETE"],
        allow_headers=["*"],
        expose_headers=["ETag", "Retry-After"],
        allow_credentials=False,
        max_age=86400,
    )

    app.include_router(health.router, prefix="/api")
    app.include_router(works.router, prefix="/api")
    app.include_router(catalog_sync.router, prefix="/api")  # before books: /books/changes
    app.include_router(books.router, prefix="/api")
    app.include_router(metadata.router, prefix="/api")
    app.include_router(search.router, prefix="/api")
    app.include_router(toc_search.router, prefix="/api")
    app.include_router(chat.router, prefix="/api")
    app.include_router(hadith.router, prefix="/api")
    app.include_router(conversations.router, prefix="/api")
    app.include_router(push.router, prefix="/api")
    app.include_router(announcements.router, prefix="/api")
    app.include_router(account.router, prefix="/api")
    app.include_router(sync.router, prefix="/api")
    app.include_router(store.router, prefix="/api")
    errors.register(app)
    app.include_router(admin.router)
    app.include_router(admin_stats.router)
    app.include_router(admin_chat.router)
    app.include_router(admin_announcements.router)
    app.include_router(admin_plans.router)
    return app


app = create_app()
