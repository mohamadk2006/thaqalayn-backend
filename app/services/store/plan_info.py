"""What the apps show about a user's plan: its source, its date, whether it renews.

plan_grants alone decides who has plus. The date shown is the store's own, without the hours
kept for a late renewal (state.py)."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plan import PlanGrant
from app.models.store_purchase import StorePurchase
from app.services.plans import in_force


@dataclass(frozen=True)
class PlanInfo:
    plan: str = "free"  # free | plus
    until: dt.datetime | None = None
    source: str | None = None  # apple | google | manual
    will_renew: bool | None = None  # None: not known, or given by hand
    status: str | None = None  # active | grace | billing_problem

    def fields(self) -> dict:
        return {
            "planUntil": self.until.isoformat() if self.until else None,
            "planSource": self.source,
            "willRenew": self.will_renew,
            "planStatus": self.status,
        }


async def describe(session: AsyncSession, user_id: uuid.UUID, now: dt.datetime) -> PlanInfo:
    query = (
        select(PlanGrant, StorePurchase)
        .outerjoin(StorePurchase, StorePurchase.grant_id == PlanGrant.id)
        .where(PlanGrant.user_id == user_id, in_force(now))
        .execution_options(populate_existing=True)
    )
    found = [_of(grant, bought) for grant, bought in (await session.execute(query)).all()]
    if found:
        # A subscription that goes on charging comes first, so that its store is shown even
        # beside days given by hand; else what lasts longest
        return max(found, key=lambda p: (bool(p.will_renew) or p.status == "grace", p.until))
    failed = await session.scalar(
        select(StorePurchase.store)
        .where(StorePurchase.user_id == user_id, StorePurchase.status == "hold")
        .order_by(StorePurchase.expires_at.desc().nulls_last())
        .limit(1)
    )
    # Free, but the store is still trying to charge: the app sends the user to that store
    return PlanInfo(source=failed, status="billing_problem") if failed else PlanInfo()


def _of(grant: PlanGrant, bought: StorePurchase | None) -> PlanInfo:
    if bought is None:
        return PlanInfo("plus", grant.ends_at, grant.source, None, "active")
    status = "grace" if bought.status == "grace" else "active"
    until = bought.expires_at or grant.ends_at
    return PlanInfo("plus", until, bought.store, bought.auto_renew, status)
