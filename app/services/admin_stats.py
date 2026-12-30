"""The numbers of the admin statistics page (/admin/stats): accounts, sign-in codes, chatbot
questions and notifications, read live from the database.

Per user only counts leave this module, never what they read or asked: book titles and
questions next to an email would be a record of someone's religious reading.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.services import chat_backup
from app.services.chat_limits import day_start

SIGNIN_PEOPLE = 8  # sign-in counts as broken when none of the last 8 people used their code
USERS_PER_PAGE = 25
SORTS = {
    "newest": "u.created_at DESC",
    "seen": "s.last_seen DESC NULLS LAST",
    "questions": "questions DESC, u.created_at DESC",
    "downloads": "d.n DESC NULLS LAST, u.created_at DESC",
}
# the hash email_sends keeps (email_sender.email_hash), computed in SQL
_HASH = "encode(sha256(convert_to({}, 'UTF8')), 'hex')"


def valid_tz(name: str | None) -> str:
    """The browser's time zone for the hours and days of the charts; UTC when unknown."""
    try:
        ZoneInfo(name or "UTC")
    except (KeyError, ValueError, OSError):
        return "UTC"
    return name or "UTC"


def email_limits(value: str) -> dict[str, int]:
    """{"cloudflare": 200, ...} from "cloudflare=200,brevo=300"; wrong parts are left out."""
    out = {}
    for part in value.split(","):
        name, _, number = part.partition("=")
        if name.strip() and number.strip().isdigit() and int(number) > 0:
            out[name.strip().lower()] = int(number)
    return out


async def _all(session: AsyncSession, sql: str, **params) -> list[dict]:
    return [dict(r) for r in (await session.execute(text(sql), params)).mappings()]


async def _series(
    session: AsyncSession, unit: str, count: int, tz: str, source: str, values: str, **params
) -> list[dict]:
    """The last `count` hours or days in local time, empty ones too: [{"t": ..., <values>}].
    `source` is a FROM body with a created_at column; `values` its aggregates by name."""
    names = [v.rsplit(" AS ", 1)[1].strip() for v in values.split(";")]
    rows = await _all(
        session,
        f"""
        WITH slots AS (
            SELECT generate_series(
                date_trunc('{unit}', now() AT TIME ZONE :tz) - interval '{count - 1} {unit}s',
                date_trunc('{unit}', now() AT TIME ZONE :tz), interval '1 {unit}') AS t
        ), found AS (
            SELECT date_trunc('{unit}', x.created_at AT TIME ZONE :tz) AS t,
                   {values.replace(";", ",")}
            FROM {source} x WHERE x.created_at > now() - interval '{count + 1} {unit}s'
            GROUP BY 1
        )
        SELECT to_char(slots.t, 'YYYY-MM-DD"T"HH24:MI') AS t,
               {", ".join(f"coalesce(found.{n}, 0) AS {n}" for n in names)}
        FROM slots LEFT JOIN found USING (t) ORDER BY slots.t
        """,
        tz=tz, **params,
    )
    return rows


async def _accounts(session: AsyncSession, tz: str) -> dict:
    head = (await _all(session, """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE created_at > now() - interval '1 day') AS new_24h,
               count(*) FILTER (WHERE created_at <= now() - interval '1 day'
                                AND created_at > now() - interval '2 days') AS before_24h
        FROM users WHERE deleted_at IS NULL"""))[0]
    active = (await _all(session, """
        SELECT count(DISTINCT user_id) FILTER (WHERE last_seen_at > now() - interval '1 day')
                   AS active_24h,
               count(DISTINCT user_id) AS active_7d
        FROM auth_sessions WHERE last_seen_at > now() - interval '7 days'"""))[0]
    platforms = await _all(session, """
        SELECT coalesce(lower(platform), 'other') AS name, count(DISTINCT user_id) AS people
        FROM auth_sessions WHERE last_seen_at > now() - interval '7 days'
        GROUP BY 1 ORDER BY 2 DESC""")
    source, values = "users", "count(*) AS n"
    return {
        **head, **active, "platforms": platforms,
        "hours": await _series(session, "hour", 24, tz, source, values),
        "days": await _series(session, "day", 14, tz, source, values),
    }


async def _signin(session: AsyncSession, tz: str, settings: Settings) -> dict:
    # email_codes keeps about a day; email_sends 90 days
    people = (await _all(session, """
        SELECT count(*) AS asked, count(*) FILTER (WHERE used) AS entered FROM (
            SELECT bool_or(used_at IS NOT NULL) AS used FROM email_codes
            WHERE created_at > now() - interval '1 day' GROUP BY email) p"""))[0]
    last = (await _all(session, """
        SELECT count(*) AS asked, count(*) FILTER (WHERE used) AS entered FROM (
            SELECT bool_or(used_at IS NOT NULL) AS used FROM email_codes
            WHERE created_at BETWEEN now() - interval '1 day' AND now() - interval '5 minutes'
            GROUP BY email ORDER BY max(created_at) DESC LIMIT :n) p""", n=SIGNIN_PEOPLE))[0]
    sent = {r["name"]: r for r in await _all(session, """
        SELECT provider AS name, count(*) FILTER (WHERE ok) AS sent,
               count(*) FILTER (WHERE NOT ok) AS failed
        FROM email_sends
        WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
        GROUP BY 1""")}  # today (UTC), as the limits are per day
    limits = email_limits(settings.email_daily_limits)
    order = [n.strip().lower() for n in settings.email_providers.split(",")]
    in_use = [n for n in order if n in sent or (n in limits and _has_key(settings, n))]
    in_use += [n for n in sent if n not in in_use]
    return {
        **people,
        "broken": last["asked"] >= SIGNIN_PEOPLE and last["entered"] == 0,
        "providers": [
            {"name": n, "sent": sent.get(n, {}).get("sent", 0),
             "failed": sent.get(n, {}).get("failed", 0), "limit": limits.get(n)}
            for n in in_use
        ],
        "hours": await _series(
            session, "hour", 24, tz,
            "(SELECT max(created_at) AS created_at, bool_or(used_at IS NOT NULL) AS used"
            " FROM email_codes GROUP BY email)",
            "count(*) AS asked; count(*) FILTER (WHERE x.used) AS entered",
        ),
    }


def _has_key(settings: Settings, provider: str) -> bool:
    return bool({
        "cloudflare": settings.cloudflare_email_token,
        "brevo": settings.brevo_api_key,
        "resend": settings.resend_api_key,
    }.get(provider))


async def _chat(session: AsyncSession, tz: str, settings: Settings) -> dict:
    head = (await _all(session, """
        SELECT count(*) FILTER (WHERE created_at >= :day) AS today,
               count(*) FILTER (WHERE recent) AS asked,
               count(DISTINCT who) FILTER (WHERE recent) AS people,
               count(*) FILTER (WHERE recent AND status = 'error') AS failed,
               count(*) FILTER (WHERE recent AND status = 'rate_limited') AS refused,
               round((percentile_cont(0.5) WITHIN GROUP (ORDER BY total_ms)
                      FILTER (WHERE recent AND status = 'ok') / 1000)::numeric, 1)::float
                   AS seconds
        FROM (SELECT *, created_at > now() - interval '1 day' AS recent FROM chat_requests
              WHERE created_at > now() - interval '2 days') c""",
        day=day_start(dt.datetime.now(dt.UTC))))[0]  # the day the limit itself counts
    return {
        **head, "limit": settings.chat_global_daily_limit or None,
        "backup": await _backup(session, settings),
        "days": await _series(session, "day", 14, tz, "chat_requests",
                              "count(*) AS n; count(DISTINCT x.who) AS people"),
    }


async def _backup(session: AsyncSession, settings: Settings) -> dict | None:
    """What OpenAI, the chatbot's paid backup, has cost in dollars; the month is the one its
    limit counts (UTC). None while it is off and has cost nothing this month."""
    spent = await chat_backup.spent(session, dt.datetime.now(dt.UTC))
    if not spent and not chat_backup.on(settings):
        return None
    day = (await _all(session, """
        SELECT coalesce(sum(cost), 0)::float AS spent, count(*) FILTER (WHERE cost > 0) AS questions
        FROM (SELECT coalesce((usage->>'costUsd')::float8, 0)
                     + coalesce((rewrite->'usage'->>'costUsd')::float8, 0) AS cost
              FROM chat_requests WHERE created_at > now() - interval '1 day') c"""))[0]
    return {"month": spent, "limit": settings.chat_backup_monthly_usd,
            "day": day["spent"], "questions": day["questions"]}


async def _push(session: AsyncSession) -> dict:
    head = (await _all(session, """
        SELECT count(*) FILTER (WHERE status = 'sent') AS sent,
               count(*) FILTER (WHERE status = 'failed') AS failed,
               count(*) FILTER (WHERE status = 'skipped') AS skipped,
               count(*) FILTER (WHERE status = 'pending') AS pending
        FROM push_outbox WHERE created_at > now() - interval '1 day'"""))[0]
    devices = await session.scalar(
        text("SELECT count(*) FROM push_devices WHERE disabled_at IS NULL"))
    errors = await _all(session, """
        SELECT left(error, 80) AS error, count(*) AS n FROM push_outbox
        WHERE status = 'failed' AND created_at > now() - interval '1 day'
        GROUP BY 1 ORDER BY 2 DESC LIMIT 3""")
    return {**head, "devices": devices, "errors": errors}


def alerts(signin: dict, chat: dict, push: dict) -> list[dict]:
    """What needs attention now, worst first: [{"level": "bad" | "warn", "code", ...}]."""
    out = []
    if signin["broken"]:
        out.append({"level": "bad", "code": "signin_broken", "n": SIGNIN_PEOPLE})
    if push["failed"] and not push["sent"]:
        out.append({"level": "bad", "code": "push_failing", "n": push["failed"]})
    limited = [p for p in signin["providers"] if p["limit"]]
    if limited and len(limited) == len(signin["providers"]):
        # what one service took past its limit is no room lost at the next
        used = sum(min(p["sent"], p["limit"]) for p in limited)
        room = sum(p["limit"] for p in limited)
        if used >= 0.8 * room:
            level = "bad" if used >= room else "warn"
            out.append({"level": level, "code": "email_quota", "n": used, "of": room})
    if chat["limit"] and chat["today"] >= 0.8 * chat["limit"]:
        level = "bad" if chat["today"] >= chat["limit"] else "warn"
        out.append(
            {"level": level, "code": "chat_quota", "n": chat["today"], "of": chat["limit"]}
        )
    if chat["asked"] >= 20 and chat["failed"] >= 0.05 * chat["asked"]:
        out.append(
            {"level": "warn", "code": "chat_errors", "n": chat["failed"], "of": chat["asked"]}
        )
    return sorted(out, key=lambda a: a["level"] != "bad")


async def overview(session: AsyncSession, settings: Settings, tz: str) -> dict:
    signin = await _signin(session, tz, settings)
    chat = await _chat(session, tz, settings)
    push = await _push(session)
    return {
        "alerts": alerts(signin, chat, push),
        "accounts": await _accounts(session, tz),
        "signin": signin, "chat": chat, "push": push,
    }


def _like(q: str) -> str:
    escaped = q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def users(session: AsyncSession, q: str = "", sort: str = "newest", page: int = 1) -> dict:
    """The accounts, with counts only. `downloads` is None when no device of the user has
    reported any (only the iPhone app does so far): unknown, not zero."""
    where = "u.deleted_at IS NULL" + (" AND u.email LIKE :q" if q.strip() else "")
    params = {"q": _like(q)} if q.strip() else {}
    total = await session.scalar(text(f"SELECT count(*) FROM users u WHERE {where}"), params)
    items = await _all(session, f"""
        SELECT u.email, u.created_at, s.last_seen, coalesce(s.platforms, '{{}}') AS platforms,
               coalesce(c.n, 0) AS questions, d.n AS downloads
        FROM users u
        LEFT JOIN (SELECT user_id, max(last_seen_at) AS last_seen,
                          array_agg(DISTINCT lower(platform)) FILTER (WHERE platform IS NOT NULL)
                              AS platforms
                   FROM auth_sessions GROUP BY 1) s ON s.user_id = u.id
        LEFT JOIN (SELECT who, count(*) AS n FROM chat_requests GROUP BY 1) c
               ON c.who = 'u:' || u.id
        LEFT JOIN (SELECT user_id, count(*) AS n FROM push_user_books GROUP BY 1) d
               ON d.user_id = u.id
        WHERE {where}
        ORDER BY {SORTS.get(sort, SORTS["newest"])}, u.id
        LIMIT :limit OFFSET :offset""",
        limit=USERS_PER_PAGE, offset=(page - 1) * USERS_PER_PAGE, **params)
    return {"total": total, "page": page, "perPage": USERS_PER_PAGE, "items": items}


async def unfinished(session: AsyncSession, q: str = "", page: int = 1) -> dict:
    """People who asked for a code in the last day and used none: who may not have received
    it. `state`: failed (no service took the email), waiting (the code still works) or
    unused (accepted by a service, never entered: not received, or left)."""
    where = "WHERE c.email LIKE :q" if q.strip() else ""
    params = {"q": _like(q)} if q.strip() else {}
    base = f"""
        SELECT c.email, count(*) AS asked, max(c.created_at) AS last_asked,
               max(c.expires_at) > now() AS open,
               EXISTS (SELECT 1 FROM users u WHERE u.email = c.email AND u.deleted_at IS NULL)
                   AS has_account
        FROM email_codes c {where}
        GROUP BY c.email
        HAVING bool_and(c.used_at IS NULL) AND max(c.created_at) > now() - interval '1 day'"""
    total = await session.scalar(text(f"SELECT count(*) FROM ({base}) p"), params)
    items = await _all(session, f"""
        SELECT p.email, p.asked, p.last_asked, p.has_account, e.provider,
               CASE WHEN e.ok IS NOT TRUE THEN 'failed' WHEN p.open THEN 'waiting'
                    ELSE 'unused' END AS state
        FROM (SELECT * FROM ({base}) b ORDER BY last_asked DESC LIMIT :limit OFFSET :offset) p
        LEFT JOIN LATERAL (
            SELECT provider, ok FROM email_sends
            WHERE email_hash = {_HASH.format("p.email")}
              AND created_at > now() - interval '2 days'
            ORDER BY id DESC LIMIT 1) e ON true
        ORDER BY p.last_asked DESC""",
        limit=USERS_PER_PAGE, offset=(page - 1) * USERS_PER_PAGE, **params)
    return {"total": total, "page": page, "perPage": USERS_PER_PAGE, "items": items}


# ── requests, downloads and the server (from tools/monitor/traffic_stats.py) ─────────────

# upper bounds (ms) of the slots of traffic_hours.times; the same list as the collector's
TIME_BOUNDS = (50, 100, 200, 300, 500, 750, 1000, 1500, 2000, 3000, 5000, 10000)
SLOW_MS = 2000


def typical_ms(times: list[int]) -> int | None:
    """The median of the requests counted in these slots, estimated inside its slot."""
    total, seen = sum(times), 0
    if not total:
        return None
    for i, n in enumerate(times):
        if n and seen + n >= total / 2:
            low = TIME_BOUNDS[i - 1] if i else 0
            high = TIME_BOUNDS[i] if i < len(TIME_BOUNDS) else TIME_BOUNDS[-1]
            return round(low + (high - low) * (total / 2 - seen) / n)
        seen += n
    return None


async def traffic(session: AsyncSession, tz: str) -> dict:
    """Requests to the API, whole books downloaded and the server's load. `updated` is None
    until the collector has written once."""
    updated = await session.scalar(text("SELECT max(at) FROM server_samples"))
    head = (await _all(session, """
        SELECT coalesce(sum(requests), 0)::bigint AS requests,
               coalesce(sum(errors), 0)::bigint AS errors,
               coalesce(sum(downloads), 0)::bigint AS downloads,
               coalesce(sum(bytes), 0)::bigint AS bytes
        FROM traffic_hours WHERE hour > now() - interval '1 day'"""))[0]
    slots = await _all(session, """
        SELECT i, sum(n)::bigint AS n
        FROM traffic_hours, unnest(times) WITH ORDINALITY AS t(n, i)
        WHERE hour > now() - interval '1 day' GROUP BY i ORDER BY i""")
    times = [r["n"] for r in slots]
    slow = sum(times[TIME_BOUNDS.index(SLOW_MS) + 1:])
    source = "(SELECT hour AS created_at, * FROM traffic_hours)"
    return {
        "updated": updated, **head,
        "typicalMs": typical_ms(times),
        "slowShare": round(slow / sum(times), 4) if sum(times) else None,
        "sources": await _all(session, """
            SELECT source AS name, sum(requests)::bigint AS n FROM traffic_hours
            WHERE hour > now() - interval '1 day' GROUP BY 1 ORDER BY 2 DESC"""),
        "failures": await _all(session, """
            SELECT route, status, sum(n)::bigint AS n FROM traffic_errors
            WHERE hour > now() - interval '1 day' GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 6"""),
        "hours": await _series(
            session, "hour", 24, tz, source,
            "sum(x.requests)::bigint AS requests; sum(x.errors)::bigint AS errors"),
        "downloadDays": await _series(
            session, "day", 14, tz, source, "sum(x.downloads)::bigint AS n"),
        "people": await _all(session, """
            SELECT to_char(d, 'YYYY-MM-DD"T"00:00') AS t,
                   coalesce(sum(people) FILTER (WHERE source = 'android'), 0)::bigint AS android,
                   coalesce(sum(people) FILTER (WHERE source = 'ios'), 0)::bigint AS ios
            FROM generate_series((now() AT TIME ZONE 'UTC')::date - 13,
                                 (now() AT TIME ZONE 'UTC')::date, interval '1 day') d
            LEFT JOIN traffic_people p ON p.day = d::date
            GROUP BY d ORDER BY d"""),
        "books": await _all(session, """
            SELECT coalesce(b.title, '#' || t.book_id) AS title, t.downloads, t.people
            FROM (SELECT book_id, sum(downloads)::bigint AS downloads,
                         sum(people)::bigint AS people
                  FROM book_downloads WHERE day > (now() AT TIME ZONE 'UTC')::date - 7
                  GROUP BY 1 ORDER BY 3 DESC, 2 DESC, 1 LIMIT 10) t
            LEFT JOIN books b ON b.id = t.book_id
            ORDER BY t.people DESC, t.downloads DESC, t.book_id"""),
        "server": await _server(session, tz),
    }


async def _server(session: AsyncSession, tz: str) -> dict | None:
    now = await _all(session, """
        SELECT round(avg(cpu)::numeric)::int AS cpu, round(avg(steal)::numeric)::int AS steal,
               round(avg(memory)::numeric)::int AS memory, round(max(disk)::numeric)::int AS disk,
               min(disk_free)::bigint AS disk_free
        FROM (SELECT * FROM server_samples WHERE at > now() - interval '10 minutes'
              ORDER BY at DESC LIMIT 5) s HAVING count(*) > 0""")
    if not now:
        return None
    return {**now[0], "hours": await _series(
        session, "hour", 24, tz, "(SELECT at AS created_at, * FROM server_samples)",
        "round(avg(x.cpu + x.steal)::numeric)::int AS busy;"
        " round(avg(x.steal)::numeric)::int AS steal")}
