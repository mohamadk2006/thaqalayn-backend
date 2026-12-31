"""The hourly look at the saved subscriptions, for notifications that never came.

Every hour: subscriptions whose paid time ended over an hour ago, and Google purchases not
acknowledged yet. Once a day: every subscription that is not over. What a check finds changed
should have been told by a notification, so it counts as a notification failure.

Once a day too: records of subscriptions that ended more than 12 months ago are deleted, and
the marks of refused purchases (health.refused) that old."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from sqlalchemy import and_, delete, exists, func, or_, select

from app.db import get_sessionmaker
from app.models.plan import PlanGrant
from app.models.store_purchase import StoreHealth, StorePurchase
from app.services.store import health, purchases
from app.services.store.state import (
    PurchaseGone,
    PurchaseInvalid,
    PurchaseUnknown,
    StoreUnavailable,
    kept_from,
)

log = logging.getLogger(__name__)
HOUR = dt.timedelta(hours=1)
LIVE = ("pending", "active", "grace", "hold", "paused")
CLOSED = ("expired", "revoked", "replaced")  # nothing more comes under this purchase id by itself
BATCH = 200  # records deleted at a time
FORGET = "old-purchases"  # its line in store_health: when it last ran, failures in a row
GIVE_UP = 3  # stop asking a store after this many failures in a row, until the next hour
PAUSE = 0.2  # seconds between two questions


async def worker() -> None:
    while True:
        await asyncio.sleep(300 if purchases.stores() else 3600)
        try:
            await run()
        except Exception as exc:  # noqa: BLE001 -- tried again in an hour
            log.error("store checks failed: %s", type(exc).__name__)
        try:
            await forget_old()
        except Exception as exc:  # noqa: BLE001 -- tried again in an hour
            log.error("old store purchases not deleted: %s", type(exc).__name__)
            await health.failed(FORGET, type(exc).__name__)
        await asyncio.sleep(3300)


async def run() -> None:
    for store in purchases.stores().values():
        await _check(store)


async def forget_old() -> int | None:
    """Deletes the purchases that ended more than 12 months ago (state.KEPT_MONTHS), with or
    without an account; at most once a day (None: done less than a day ago). One that never had
    a date (a payment begun and never made) counts from when it was last looked at. A record
    whose plus is in force stays. plan_grants is not touched.

    Marks of refused purchases go too, by their name: the other lines of store_health are the
    watchdog's."""
    now = dt.datetime.now(dt.UTC)
    before = kept_from(now)
    in_force = exists().where(
        PlanGrant.id == StorePurchase.grant_id,
        PlanGrant.revoked_at.is_(None),
        PlanGrant.ends_at > now,
    )
    # greatest() is the later of the two, and empty only when both are
    ended = func.greatest(StorePurchase.expires_at, StorePurchase.revoked_at)
    seen = func.greatest(StorePurchase.checked_at, StorePurchase.created_at)
    over = or_(
        and_(StorePurchase.status.in_(CLOSED), ended < before),
        and_(StorePurchase.status == "expired", ended.is_(None), seen < before),
    )
    old = (
        select(StorePurchase.id)
        .where(over, ~in_force)
        .limit(BATCH)
        .with_for_update(skip_locked=True)  # in use now: tomorrow
    )
    deleted = 0
    async with get_sessionmaker()() as session:
        last = await session.scalar(
            select(StoreHealth.last_ok_at).where(StoreHealth.name == FORGET)
        )
        if last and last > now - 24 * HOUR:
            return None
        while True:
            gone = await session.execute(
                delete(StorePurchase)
                .where(StorePurchase.id.in_(old))
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            deleted += gone.rowcount
            if gone.rowcount < BATCH:
                break
            await asyncio.sleep(PAUSE)
        marks = await session.execute(
            delete(StoreHealth)
            .where(StoreHealth.name.startswith("refused-"), StoreHealth.last_error_at < before)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
    log.info("old store purchases deleted: %d, refusals: %d", deleted, marks.rowcount)
    await health.worked(FORGET)
    return deleted


async def _due(session, store: str) -> list[int]:
    now = dt.datetime.now(dt.UTC)
    ended = and_(
        StorePurchase.expires_at < now - HOUR, StorePurchase.status.in_(("active", "grace"))
    )
    not_acknowledged = and_(
        StorePurchase.acknowledged.is_(False),
        StorePurchase.user_id.is_not(None),
        StorePurchase.status.in_(("active", "grace")),
    )
    query = (
        select(StorePurchase.id)
        .where(
            StorePurchase.store == store,
            StorePurchase.status.in_(LIVE),
            or_(ended, not_acknowledged, StorePurchase.checked_at < now - 24 * HOUR),
        )
        .order_by(StorePurchase.checked_at)
    )
    return list(await session.scalars(query))


async def _check(store) -> None:
    async with get_sessionmaker()() as session:
        due = await _due(session, store.name)
        failures, why, missed = 0, None, 0
        for purchase in due:
            row = await session.get(StorePurchase, purchase, populate_existing=True)
            if row is None:
                continue
            try:
                missed += await _one(session, store, row)
                failures = 0
            except (StoreUnavailable, PurchaseUnknown, PurchaseInvalid) as exc:
                await session.rollback()
                why = str(exc) or "a saved purchase is unknown to the store"
                failures += isinstance(exc, StoreUnavailable)
            except Exception as exc:  # noqa: BLE001 -- one bad purchase must not stop the rest
                await session.rollback()
                why = type(exc).__name__
            if failures >= GIVE_UP:
                break
            await asyncio.sleep(PAUSE)
    if why:
        await health.failed(f"{store.name}-checks", why)
    elif due:
        await health.worked(f"{store.name}-checks")
    if missed:
        await health.failed(
            f"{store.name}-notifications", f"{missed} changes came without a notification"
        )


async def _one(session, store, row: StorePurchase) -> bool:
    """Whether a change was found that no notification had told."""
    purchase, production = row.id, row.environment == "production"
    try:
        found = await purchases.refresh(session, store, row.environment, row.purchase_id)
    except (PurchaseUnknown, PurchaseInvalid) as exc:
        # Nothing is taken from the user: plus ends by itself. A wrong setting of ours looks
        # the same, so a purchase is only closed when it is long over.
        now = dt.datetime.now(dt.UTC)
        long_over = row.expires_at is None or row.expires_at < now - 7 * 24 * HOUR
        if not (isinstance(exc, PurchaseGone) or long_over):
            raise
        await session.rollback()
        row = await session.get(StorePurchase, purchase, populate_existing=True)
        row.status, row.auto_renew, row.checked_at = "expired", False, now
        await session.commit()
        return False
    row = found.purchase
    if row and row.user_id and not row.acknowledged and row.status in ("active", "grace"):
        raise StoreUnavailable("a paid purchase cannot be acknowledged: refunded after 3 days")
    return found.changed and production
