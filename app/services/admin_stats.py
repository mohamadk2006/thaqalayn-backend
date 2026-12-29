"""The numbers of the admin statistics page (/admin/stats): accounts, sign-in codes, chatbot
questions and notifications, read live from the database.

Per user only counts leave this module, never what they read or asked: book titles and
questions next to an email would be a record of someone's religious reading.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings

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
        SELECT count(*) FILTER (WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
                                AT TIME ZONE 'UTC') AS today_utc,
               count(*) FILTER (WHERE recent) AS asked,
               count(DISTINCT who) FILTER (WHERE recent) AS people,
               count(*) FILTER (WHERE recent AND status = 'error') AS failed,
               count(*) FILTER (WHERE recent AND status = 'rate_limited') AS refused,
               round((percentile_cont(0.5) WITHIN GROUP (ORDER BY total_ms)
                      FILTER (WHERE recent AND status = 'ok') / 1000)::numeric, 1)::float
                   AS seconds
        FROM (SELECT *, created_at > now() - interval '1 day' AS recent FROM chat_requests
              WHERE created_at > now() - interval '2 days') c"""))[0]
    return {
        **head, "limit": settings.chat_global_daily_limit or None,
        "days": await _series(session, "day", 14, tz, "chat_requests",
                              "count(*) AS n; count(DISTINCT x.who) AS people"),
    }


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
    if chat["limit"] and chat["today_utc"] >= 0.8 * chat["limit"]:
        level = "bad" if chat["today_utc"] >= chat["limit"] else "warn"
        out.append(
            {"level": level, "code": "chat_quota", "n": chat["today_utc"], "of": chat["limit"]}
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
