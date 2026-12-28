"""Compress every published book for downloads ahead of time (app/services/download_cache.py),
so the first download of each book does not have to.

    python scripts/build_download_cache.py [--pause 0.2] [--limit N]

One book at a time with a pause between them, to leave the CPU to the API. Books already done
are skipped, so it can be stopped and run again.
"""

import argparse
import asyncio
import os
import time

from sqlalchemy import select

from app.config import get_settings
from app.db import dispose_engine, get_sessionmaker
from app.models import Book
from app.services import download_cache


async def _paths() -> list[str]:
    async with get_sessionmaker()() as session:
        rows = await session.scalars(
            select(Book.content_path)
            .where(Book.is_published.is_(True), Book.content_path.is_not(None))
            .order_by(Book.id)
        )
        paths = list(rows)
    await dispose_engine()
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pause", type=float, default=0.2, help="seconds between two books")
    parser.add_argument("--limit", type=int, help="stop after this many new copies")
    args = parser.parse_args()
    os.nice(19)
    root = get_settings().books_root.resolve()
    made = skipped = failed = 0
    for relative in asyncio.run(_paths()):
        book = (root / relative).resolve()
        if not book.is_file():
            failed += 1
            continue
        if download_cache.is_saved(book):
            skipped += 1
            continue
        if download_cache.build(book) is None:
            failed += 1
            continue
        made += 1
        if made % 500 == 0:
            print(f"{made} made, {skipped} there already, {failed} failed", flush=True)
        if args.limit and made >= args.limit:
            break
        time.sleep(args.pause)
    print(f"done: {made} made, {skipped} there already, {failed} failed", flush=True)


if __name__ == "__main__":
    main()
