"""Who may ask the chatbot now: limits that keep the free Gemini quota from running out.

Each question costs at least two Gemini calls (rewrite and answer), so the limits are
counted in questions, from the chat_requests log. Per asker (a signed-in user, else the app
install's X-Client-Id, else the address): a daily quota, a per-minute rate and one question
at a time. For the free users together: a daily total. All are settings (CHAT_*), 0 = no limit.

A day is Google's: its quotas start again at midnight Pacific time (08:00 UTC, 07:00 in
summer). Counting UTC days let the free quota run out on 2026-12-29 with our count at 193.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.chat import ChatRequest
from app.services import chat_backup, plans

QUOTA_ZONE = ZoneInfo("America/Los_Angeles")
_in_flight: set[str] = set()  # askers with a question being answered (this process)


@dataclass
class Counts:
    day: int  # this asker's answered questions today (Google's day)
    minute: int  # this asker's questions in the last minute
    everyone: int  # the free users' questions today, failed ones too (they used Gemini calls)
    explained: int = 0  # pages explained to this asker today (not in `day`)
    plus_until: dt.datetime | None = None  # when the asker's plus plan ends; None: free
    plus_users: int = 0  # how many users are on plus now
    # dollars the paid backup model has cost this month, for the users of the asker's plan
    backup_spent: float = 0
    plus_this_month: int = 0  # for a plus asker: how many users were on plus this month
    six_days: int = 0  # for a plus asker: their answered questions in the six days before today


@dataclass
class Verdict:
    code: str | None  # None: allowed
    detail: str = ""
    retry_after: int = 0
    limit: int = 0
    remaining: int = 0
    reset_at: dt.datetime | None = None
    plus: bool = False
    backup: bool = False  # the paid backup model may be asked if Gemini refuses
    extra: int = 0  # questions still given above `limit` once it is reached (plus)


def day_start(now: dt.datetime, days: int = 0) -> dt.datetime:
    """The last midnight Pacific time, in UTC; `days` later with days=1, the next one."""
    day = now.astimezone(QUOTA_ZONE).date() + dt.timedelta(days=days)
    return dt.datetime.combine(day, dt.time(), QUOTA_ZONE).astimezone(dt.UTC)


async def answered_before(session: AsyncSession, who: str, now: dt.datetime) -> int:
    """The asker's answered questions in the six days before today."""
    return (
        await session.scalar(
            select(func.count()).where(
                ChatRequest.who == who,
                ChatRequest.status.in_(("ok", "no_results")),
                ChatRequest.feature != "explain",
                ChatRequest.created_at >= day_start(now, days=-6),
                ChatRequest.created_at < day_start(now),
            )
        )
        or 0
    )


async def counts(session: AsyncSession, who: str, now: dt.datetime) -> Counts:
    today, minute_ago = day_start(now), now - dt.timedelta(minutes=1)
    answered = ChatRequest.status.in_(("ok", "no_results"))
    row = (
        await session.execute(
            select(
                func.count().filter(
                    (ChatRequest.who == who) & answered & (ChatRequest.feature != "explain")
                ),
                func.count().filter(
                    (ChatRequest.who == who) & (ChatRequest.created_at >= minute_ago)
                ),
                func.count().filter(~plans.asked_on_plus()),
                func.count().filter(
                    (ChatRequest.who == who) & answered & (ChatRequest.feature == "explain")
                ),
            ).where(ChatRequest.created_at >= today)
        )
    ).one()
    kind, _, user_id = who.partition(":")
    until = await plans.plus_until(session, uuid.UUID(user_id), now) if kind == "u" else None
    return Counts(
        day=row[0], minute=row[1], everyone=row[2], explained=row[3], plus_until=until,
        plus_users=await plans.plus_users(session, now),
        backup_spent=await chat_backup.spent(session, now, plus=bool(until)),
        plus_this_month=await plans.plus_users_since(session, chat_backup.month_start(now), now)
        if until else 0,
        six_days=await answered_before(session, who, now) if until else 0,
    )  # fmt: skip


def allowed(c: Counts, settings: Settings) -> tuple[int, int]:
    """(questions, pages explained) a day on the asker's plan; 0 = no limit."""
    if c.plus_until:
        return settings.chat_plus_daily_limit, settings.chat_plus_explain_daily_limit
    return settings.chat_daily_limit, settings.chat_explain_daily_limit


def extra(c: Counts, settings: Settings) -> int:
    """Questions a plus user may ask today above the daily limit: what they left unused in the
    six days before, up to CHAT_PLUS_EXTRA."""
    if not c.plus_until:
        return 0
    unused = 6 * settings.chat_plus_daily_limit - c.six_days
    return max(0, min(settings.chat_plus_extra, unused))


def for_everyone(c: Counts, settings: Settings, backup: bool) -> int:
    """The free users' questions a day, all together; 0 = no limit."""
    everyone = settings.chat_global_daily_limit
    if not everyone:
        return 0
    if backup:  # past the free quota, the backup answers
        everyone += settings.chat_backup_daily_limit
    # the last questions of a busy day are kept for those who pay
    return max(1, everyone - min(settings.chat_plus_reserve, 10 * c.plus_users))


def decide(
    c: Counts, settings: Settings, now: dt.datetime, busy: bool, explain: bool = False
) -> Verdict:
    reset = day_start(now, days=1)
    wait_day = max(1, int((reset - now).total_seconds()))
    daily = allowed(c, settings)[explain]
    used = c.explained if explain else c.day
    more = extra(c, settings) if daily and not explain else 0
    if used >= daily:  # told only when it is needed: the apps show 50 until then
        daily, more = daily + more, 0
    remaining = max(0, daily - used) if daily else 0
    backup = chat_backup.ready(settings, c.backup_spent, c.plus_this_month)
    base = {
        "limit": daily, "remaining": remaining, "reset_at": reset, "plus": bool(c.plus_until),
        "backup": backup, "extra": more,
    }  # fmt: skip
    # those who pay are never stopped by how much the others asked
    everyone = 0 if c.plus_until else for_everyone(c, settings, backup)
    if everyone and c.everyone >= everyone:
        return Verdict("service_limit", retry_after=wait_day, **base)
    if daily and used >= daily:
        return Verdict("explain_limit" if explain else "daily_limit", retry_after=wait_day, **base)
    if busy:
        return Verdict("in_progress", retry_after=15, **base)
    if settings.chat_per_minute and c.minute >= settings.chat_per_minute:
        return Verdict("too_fast", retry_after=60, **base)
    return Verdict(None, **base)


async def check(
    session: AsyncSession, settings: Settings, who: str, explain: bool = False
) -> Verdict:
    now = dt.datetime.now(dt.UTC)
    return decide(await counts(session, who, now), settings, now, who in _in_flight, explain)


def busy(who: str) -> bool:
    return who in _in_flight


def begin(who: str) -> None:
    _in_flight.add(who)


def end(who: str) -> None:
    _in_flight.discard(who)
