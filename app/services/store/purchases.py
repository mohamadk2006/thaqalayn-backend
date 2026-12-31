"""Keeps store_purchases and plan_grants in step with what the stores say.

Every way in (an app's purchase or restore, a notification, the hourly checks) ends in
refresh(): ask the store for the subscription's state now, then settle it. Doing it twice, late
or out of order gives the same result.

plan_grants: one row per unbroken period. A renewal moves only its ends_at; after a gap or a
refund a new row starts. A refund sets revoked_at to the time of the refund.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.account import User
from app.models.plan import PlanGrant
from app.models.store_purchase import StorePurchase
from app.services.store.apple import Apple
from app.services.store.google import Google
from app.services.store.products import PRODUCTS
from app.services.store.settings import get_store_settings
from app.services.store.state import (
    Event,
    PurchaseInvalid,
    PurchaseUnknown,
    State,
    StoreUnavailable,
    kept_from,
    plus_end,
)

log = logging.getLogger(__name__)
OVER = ("hold", "paused", "expired", "revoked")


@lru_cache
def stores() -> dict:
    """The stores that are switched on: {"apple": Apple, "google": Google}."""
    settings, on = get_store_settings(), {}
    if settings.apple_ready():
        on["apple"] = Apple(settings)
    if settings.google_ready():
        on["google"] = Google(settings)
    return on


@dataclass(frozen=True)
class Outcome:
    purchase: StorePurchase | None  # None: a test purchase of an account not made for tests
    changed: bool = False  # a purchase known before has another status or end
    too_old: bool = False  # over for longer than records are kept: not saved (again)


async def refresh(
    session: AsyncSession,
    store,
    environment: str,
    purchase_id: str,
    *,
    submitter: uuid.UUID | None = None,
    event: Event | None = None,
) -> Outcome:
    for _ in range(3):
        await session.commit()  # nothing stays open or locked while the store answers
        asked = dt.datetime.now(dt.UTC)
        state = await store.fetch(environment, purchase_id)
        if _too_old(state, asked) and not await _known(session, state):
            await session.rollback()
            return Outcome(None, too_old=True)
        row = await _locked(session, state)
        if row.checked_at is None or row.checked_at <= asked:
            break  # else: another answer, asked for after this one, was saved meanwhile
    before = (row.status, row.expires_at) if row.checked_at else None
    if not await _settle(session, row, state, submitter, event):
        await session.rollback()
        return Outcome(None)
    row.checked_at = asked
    if event and (row.last_event_at is None or event.at >= row.last_event_at):
        row.last_event, row.last_event_at = event.kind, event.at
    changed = before is not None and before != (row.status, row.expires_at)
    await session.commit()
    await acknowledge(session, store, row)
    return Outcome(row, changed)


async def acknowledge(session: AsyncSession, store, row: StorePurchase) -> None:
    """Google only, and only once the purchase is saved and has an owner. When it fails the
    hourly checks try again; Google waits three days."""
    if row.acknowledged or row.user_id is None or row.status not in ("active", "grace"):
        return
    try:
        await store.acknowledge(row.product_id, row.purchase_id)
    except (StoreUnavailable, PurchaseInvalid, PurchaseUnknown) as exc:
        log.warning("purchase %s not acknowledged yet: %s", row.id, exc or type(exc).__name__)
        return
    row.acknowledged = True
    await session.commit()


def _too_old(state: State, now: dt.datetime) -> bool:
    """Over for so long that its record is deleted (checks.forget_old): sent again by an app
    or told late by the store, it must not be saved anew."""
    dates = [d for d in (state.expires_at, state.revoked_at) if d]
    return state.status in ("expired", "revoked") and bool(dates) and max(dates) < kept_from(now)


async def _known(session: AsyncSession, state: State) -> bool:
    query = select(StorePurchase.id).where(
        StorePurchase.store == state.store, StorePurchase.purchase_id == state.purchase_id
    )
    return await session.scalar(query) is not None


async def _locked(session: AsyncSession, state: State) -> StorePurchase:
    await session.execute(
        insert(StorePurchase)
        .values(
            store=state.store, environment=state.environment, product_id=state.product_id,
            purchase_id=state.purchase_id, status="pending",
        )
        .on_conflict_do_nothing(constraint="uq_store_purchases_purchase")
    )  # fmt: skip
    row = await _find(session, state.store, state.purchase_id)
    return row or await _locked(session, state)  # None: deleted as too old in this very moment


async def _find(session: AsyncSession, store: str, purchase_id: str) -> StorePurchase | None:
    return await session.scalar(
        select(StorePurchase)
        .where(StorePurchase.store == store, StorePurchase.purchase_id == purchase_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _settle(session, row, state: State, submitter, event) -> bool:
    now = dt.datetime.now(dt.UTC)
    if row.status == "replaced":
        return True  # its successor counts now
    was = row.status
    revoked_at = _revoked_at(row, state, event, now)
    end = None if revoked_at else plus_end(state, now)
    gives = end is not None and end > now
    grant = await session.get(PlanGrant, row.grant_id) if row.grant_id else None
    old = None
    if gives and state.replaces and grant is None:
        old = await _find(session, state.store, state.replaces)
        if old is not None and old.status == "replaced":
            old = None

    fresh = gives and _new_period(was, grant, state, now)
    owner = await _owner(session, row, state, submitter, old, fresh)
    if owner is None and state.environment == "sandbox":
        return False
    if owner != row.user_id:
        row.user_id, grant = owner, None
        fresh = True

    if old is not None:
        replaced = await session.get(PlanGrant, old.grant_id) if old.grant_id else None
        if replaced is not None and replaced.user_id == owner:
            grant, fresh = replaced, _new_period(old.status, replaced, state, now)
        elif replaced is not None:
            _end(replaced, now)
        old.status, old.auto_renew, old.grant_id = "replaced", False, None

    if gives and owner is not None:
        if grant is None or fresh:
            grant = PlanGrant(
                user_id=owner, plan=PRODUCTS[state.product_id], source=state.store,
                starts_at=now, ends_at=end,
            )  # fmt: skip
            session.add(grant)
            await session.flush()
        else:
            grant.ends_at = end
        row.grant_id = grant.id
    elif grant is not None:
        if revoked_at and grant.revoked_at is None:
            grant.revoked_at = max(revoked_at, grant.starts_at)
        elif not revoked_at:
            _end(grant, now)

    row.environment, row.product_id = state.environment, state.product_id
    row.status = "revoked" if revoked_at else state.status
    row.expires_at = (state.grace_until if row.status == "grace" else None) or state.expires_at
    row.auto_renew = state.auto_renew and not revoked_at
    row.acknowledged = state.acknowledged
    return True


def _revoked_at(row, state: State, event, now) -> dt.datetime | None:
    """When the payment for the current period was refunded; None when it was not."""
    if state.store == "apple":  # Apple's state says it, and says when a refund is reversed
        row.revoked_at = (state.revoked_at or now) if state.status == "revoked" else None
        return row.revoked_at
    # Google's state does not say why a subscription ended: its notification does. The refund
    # of one payment is remembered with its order, so a later payment counts again.
    if event and event.refund and event.order in (None, state.order):
        if row.revoked_at is None or row.revoked_order != state.order:
            row.revoked_at, row.revoked_order = event.at, state.order
    if row.revoked_at and row.revoked_order == state.order:
        return row.revoked_at
    row.revoked_at = row.revoked_order = None
    return None


def _new_period(was: str, grant, state: State, now) -> bool:
    """Whether plus starts again after a gap, instead of going on."""
    if grant is None:
        return was in OVER
    if grant.revoked_at is not None:
        return True
    if grant.ends_at > now:
        return False
    # A renewal we only hear of late is no gap; the store's own dates tell them apart
    return was in OVER or bool(state.period_start and state.period_start > grant.ends_at)


async def _owner(session, row, state: State, submitter, old, fresh) -> uuid.UUID | None:
    """One purchase, one account: the one it has; else the one named in the purchase; else the
    one whose subscription it continues; else the signed-in account that sends it.

    When a subscription that was over is bought again and the store names another account of
    ours, that account paid for the new period and gets it (Apple keeps the purchase id)."""
    named = await _live(session, state, state.account)
    if row.user_id is not None and not (fresh and named and named != row.user_id):
        return row.user_id
    if state.account is not None and named is None and await _exists(session, state.account):
        return None  # a test purchase named for an account not made for tests
    for user_id in (old and old.user_id, submitter):
        if named is None:
            named = await _live(session, state, user_id)
    return named


async def _exists(session, user_id) -> bool:
    query = select(User.id).where(User.id == user_id, User.deleted_at.is_(None))
    return await session.scalar(query) is not None


async def _live(session, state: State, user_id) -> uuid.UUID | None:
    """The account, if it exists and may use this purchase."""
    if user_id is None:
        return None
    email = await session.scalar(
        select(User.email).where(User.id == user_id, User.deleted_at.is_(None))
    )
    if email is None:
        return None
    if state.environment == "sandbox":
        allowed = get_store_settings().test_accounts(get_settings().review_email)
        if email.lower() not in allowed:
            return None
    return user_id


def _end(grant: PlanGrant, now: dt.datetime) -> None:
    """Plus stops now; a period already over keeps its end."""
    if grant.revoked_at is None and grant.ends_at > now:
        grant.ends_at = now


async def of_user(session: AsyncSession, user_id: uuid.UUID) -> list[StorePurchase]:
    query = (
        select(StorePurchase)
        .where(StorePurchase.user_id == user_id, StorePurchase.status != "replaced")
        .order_by(StorePurchase.expires_at.desc().nulls_last())
        .limit(10)
    )
    return list(await session.scalars(query))
