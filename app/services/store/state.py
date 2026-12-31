"""What a store says about one subscription now, in the same words for every store."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass

# A renewal can reach us after the paid period ended: plus lasts this much longer meanwhile.
MARGIN = dt.timedelta(hours=3)
# Google goes on calling a subscription active for up to a day while it retries the payment,
# without a word ("silent grace period"): as long as the store says active, so do we.
SILENT = dt.timedelta(hours=24)

KEPT_MONTHS = 12  # a purchase's record is deleted this long after its subscription ended


def kept_from(now: dt.datetime) -> dt.datetime:
    """What ended before this moment is no longer kept."""
    years, month = divmod(now.year * 12 + now.month - 1 - KEPT_MONTHS, 12)
    for day in range(now.day, 27, -1):  # 29 February: the 28th, a year before
        try:
            return now.replace(year=years, month=month + 1, day=day)
        except ValueError:
            continue
    return now.replace(year=years, month=month + 1)


class PurchaseInvalid(Exception):
    """Not a genuine purchase of our product in our app."""


class WrongApp(PurchaseInvalid):
    """Signed by the store, but for another app: our settings may be wrong."""


class PurchaseUnknown(Exception):
    """The store does not know this purchase."""


class PurchaseGone(PurchaseUnknown):
    """The store has forgotten it: over for a long time (Google, after 60 days)."""


class StoreUnavailable(Exception):
    """The store cannot be asked now. The text goes to the logs: no token in it."""


@dataclass(frozen=True)
class State:
    store: str
    environment: str  # production | sandbox
    product_id: str
    purchase_id: str
    status: str  # pending | active | grace | hold | paused | expired | revoked
    expires_at: dt.datetime | None = None
    auto_renew: bool = False
    grace_until: dt.datetime | None = None
    period_start: dt.datetime | None = None  # of the period paid for now, when the store tells
    revoked_at: dt.datetime | None = None
    account: uuid.UUID | None = None  # our user's id, sent by the app with the purchase
    order: str | None = None  # the last payment
    replaces: str | None = None  # the purchase id this one continues (Google)
    acknowledged: bool = True


@dataclass(frozen=True)
class Event:
    """A genuine notification: something changed in this purchase."""

    purchase_id: str
    environment: str
    kind: str
    at: dt.datetime
    refund: bool = False  # Google only: Apple's state says it by itself
    order: str | None = None


def plus_end(state: State, now: dt.datetime) -> dt.datetime | None:
    """Until when the subscription gives plus; None when it gives none."""
    if state.status == "grace":
        return state.grace_until or state.expires_at
    if state.status != "active" or state.expires_at is None:
        return None
    if not state.auto_renew:
        return state.expires_at
    return max(state.expires_at, min(now, state.expires_at + SILENT)) + MARGIN


def as_uuid(value: str | uuid.UUID | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None
