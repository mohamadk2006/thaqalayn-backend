"""Failures in a row, kept in store_health: at three the server's watchdog sends an alert."""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db import get_sessionmaker

log = logging.getLogger(__name__)


async def failed(name: str, why: str) -> None:
    """`why` is read by people in an alert: no token, key or receipt in it."""
    log.warning("%s failed: %s", name, why)
    await _write(
        "INSERT INTO store_health (name, failures, last_error, last_error_at)"
        " VALUES (:name, 1, :why, now()) ON CONFLICT (name) DO UPDATE SET"
        " failures = store_health.failures + 1, last_error = :why, last_error_at = now()",
        {"name": name, "why": why[:200]},
    )


async def worked(name: str) -> None:
    await _write(
        "INSERT INTO store_health (name, failures, last_ok_at) VALUES (:name, 0, now())"
        " ON CONFLICT (name) DO UPDATE SET failures = 0, last_ok_at = now()",
        {"name": name},
    )


async def _write(sql: str, values: dict) -> None:
    try:
        async with get_sessionmaker()() as session:
            await session.execute(text(sql), values)
            await session.commit()
    except (SQLAlchemyError, OSError) as exc:
        log.error("store_health not written: %s", type(exc).__name__)
