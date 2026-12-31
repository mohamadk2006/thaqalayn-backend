"""Who is on the plus plan (plan_grants): read by the chat's limits, changed in the admin panel."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import User
from app.models.chat import ChatRequest
from app.models.plan import PlanGrant


def in_force(now: dt.datetime):
    return (
        PlanGrant.revoked_at.is_(None) & (PlanGrant.starts_at <= now) & (PlanGrant.ends_at > now)
    )


def asked_on_plus():
    """SQL: whether a chat_requests row was asked while its user was on plus."""
    return exists().where(
        ChatRequest.who == func.concat("u:", PlanGrant.user_id),
        PlanGrant.starts_at <= ChatRequest.created_at,
        # least() passes over an empty revoked_at
        func.least(PlanGrant.ends_at, PlanGrant.revoked_at) > ChatRequest.created_at,
    )


async def plus_until(
    session: AsyncSession, user_id: uuid.UUID, now: dt.datetime
) -> dt.datetime | None:
    """When the user's plus plan ends; None on the free plan."""
    ends = select(func.max(PlanGrant.ends_at)).where(PlanGrant.user_id == user_id, in_force(now))
    return await session.scalar(ends)


async def plus_users(session: AsyncSession, now: dt.datetime) -> int:
    count = select(func.count(func.distinct(PlanGrant.user_id))).where(in_force(now))
    return await session.scalar(count) or 0


async def plus_users_since(session: AsyncSession, start: dt.datetime, now: dt.datetime) -> int:
    """How many users were on plus at some time between `start` and `now`."""
    return (
        await session.scalar(
            select(func.count(func.distinct(PlanGrant.user_id))).where(
                PlanGrant.starts_at <= now,
                func.least(PlanGrant.ends_at, PlanGrant.revoked_at) > start,
            )
        )
        or 0
    )


async def give(session: AsyncSession, email: str, days: int, note: str | None) -> PlanGrant | None:
    """Plus for `days` more days (after the time the user still has); None: no such account."""
    now = dt.datetime.now(dt.UTC)
    user_id = await session.scalar(
        select(User.id).where(User.email == email, User.deleted_at.is_(None)).with_for_update()
    )
    if user_id is None:
        return None
    start = await plus_until(session, user_id, now) or now
    grant = PlanGrant(
        user_id=user_id, source="manual", starts_at=now, ends_at=start + dt.timedelta(days=days),
        note=note or None,
    )  # fmt: skip
    session.add(grant)
    await session.commit()
    return grant


async def take_back(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Ends the plus given by hand. A plan bought in a store is the store's to end."""
    await session.execute(
        update(PlanGrant)
        .where(
            PlanGrant.user_id == user_id,
            PlanGrant.source == "manual",
            PlanGrant.revoked_at.is_(None),
        )
        .values(revoked_at=func.now())
    )
    await session.commit()


async def holders(session: AsyncSession) -> list:
    """[(user_id, email, ends_at, sources, note)] of everyone on plus, the first to end first."""
    now = dt.datetime.now(dt.UTC)
    ends = func.max(PlanGrant.ends_at)
    query = (
        select(
            User.id.label("user_id"),
            User.email,
            ends.label("ends_at"),
            func.array_agg(func.distinct(PlanGrant.source)).label("sources"),
            func.string_agg(func.distinct(PlanGrant.note), "، ").label("note"),
        )
        .join(User, User.id == PlanGrant.user_id)
        .where(in_force(now))
        .group_by(User.id, User.email)
        .order_by(ends)
    )
    return (await session.execute(query)).all()
