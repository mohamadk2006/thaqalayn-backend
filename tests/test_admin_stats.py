"""The admin statistics page: login, right numbers, and counts only next to an email.

Real database; rows made here use @stats.invalid emails and are removed afterwards. Totals are
compared before and after, since the database may hold other rows.
"""

import hashlib
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.db import get_sessionmaker
from app.main import create_app
from app.services import admin_stats

PATHS = ("", "/data", "/users", "/unfinished")
QUESTION = "سؤال سري لا يظهر"


async def run(sql, **params):
    async with get_sessionmaker()() as s:
        await s.execute(text(sql), params)
        await s.commit()


async def _clean():
    await run("DELETE FROM chat_requests WHERE message = :q", q=QUESTION)
    await run("DELETE FROM users WHERE email LIKE '%@stats.invalid'")
    await run("DELETE FROM email_codes WHERE email LIKE '%@stats.invalid'")
    await run("DELETE FROM email_sends WHERE provider = 'fakestats'")


@pytest.fixture
async def admin():
    await _clean()
    s = get_settings()
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test",
        auth=(s.admin_username, s.admin_password),
    ) as c:
        yield c
    await _clean()


async def add_user(name, platform="ios"):
    uid = uuid.uuid4()
    await run("INSERT INTO users (id, email) VALUES (:i, :e)", i=uid, e=f"{name}@stats.invalid")
    await run(
        """INSERT INTO auth_sessions (id, user_id, device_id, platform, access_hash, refresh_hash,
                                      access_expires_at, refresh_expires_at)
           VALUES (:s, :i, 'd', :p, :a, :r, now(), now())""",
        s=uuid.uuid4(), i=uid, p=platform, a=uuid.uuid4().hex, r=uuid.uuid4().hex,
    )
    return uid


async def add_code(name, minutes, used=False, sent=True):
    email = f"{name}@stats.invalid"
    await run(
        """INSERT INTO email_codes (email, code_hash, expires_at, created_at, used_at)
           VALUES (:e, 'x', now() + make_interval(mins => 10 - :m),
                   now() - make_interval(mins => :m), CASE WHEN :u THEN now() END)""",
        e=email, m=minutes, u=used,
    )
    await run(
        """INSERT INTO email_sends (provider, email_hash, ok, created_at)
           VALUES ('fakestats', :h, :ok, now() - make_interval(mins => :m))""",
        h=hashlib.sha256(email.encode()).hexdigest(), ok=sent, m=minutes,
    )


async def ask(uid, status="ok"):
    await run(
        "INSERT INTO chat_requests (message, status, who, total_ms) VALUES (:q, :s, :w, 9000)",
        q=QUESTION, s=status, w=f"u:{uid}",
    )


@pytest.mark.parametrize("path", PATHS)
async def test_requires_the_admin_login(path):
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        assert (await c.get("/admin/stats" + path)).status_code == 401


@pytest.mark.parametrize("path", PATHS)
async def test_answers_and_is_never_stored(admin, path):
    r = await admin.get("/admin/stats" + path)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"


async def test_overview_counts_what_happened(admin):
    before = (await admin.get("/admin/stats/data")).json()
    uid = await add_user("one", "android")
    await add_code("one", 0, used=True)
    await add_code("two", 0)
    await ask(uid)
    await ask(uid, "error")
    await ask(uid, "rate_limited")
    await run("INSERT INTO push_outbox (user_id, kind, title, body, status, error)"
              " VALUES (:u, 'chat_answer', 't', 'b', 'failed', 'why')", u=uid)
    after = (await admin.get("/admin/stats/data?tz=Asia/Beirut")).json()

    def grew(*keys):
        a, b = after, before
        for k in keys:
            a, b = a[k], b[k]
        return a - b

    assert grew("accounts", "total") == grew("accounts", "new_24h") == 1
    assert (grew("signin", "asked"), grew("signin", "entered")) == (2, 1)
    assert (grew("chat", "asked"), grew("chat", "failed"), grew("chat", "people")) == (3, 1, 1)
    assert (grew("chat", "refused"), grew("chat", "today")) == (1, 3)
    assert grew("push", "failed") == 1
    assert next(p for p in after["signin"]["providers"] if p["name"] == "fakestats")["sent"] == 2
    assert len(after["accounts"]["hours"]) == 24 and len(after["accounts"]["days"]) == 14
    assert after["accounts"]["hours"][-1]["n"] >= 1


async def _backup(admin, **changes):
    settings = get_settings().model_copy(update={"chat_backup_monthly_usd": 5.0} | changes)
    async with get_sessionmaker()() as s:
        return await admin_stats._backup(s, settings)


async def test_what_the_paid_backup_has_cost(admin):
    before = await _backup(admin, openai_api_key="o")
    assert before["limit"] == 5.0
    add = ("INSERT INTO chat_requests (message, status, usage, rewrite, created_at)"
           " VALUES (:q, 'ok', CAST(:u AS jsonb), CAST(:r AS jsonb), {})")
    cost, free = '{"costUsd": 0.002}', '{"totalTokenCount": 9}'
    # the answer and the rewrite both paid; only the rewrite; a free question; an old one
    await run(add.format("now()"), q=QUESTION, u=cost, r='{"usage": {"costUsd": 0.001}}')
    await run(add.format("now()"), q=QUESTION, u="null", r='{"usage": {"costUsd": 0.001}}')
    await run(add.format("now()"), q=QUESTION, u=free, r="null")
    await run(add.format("now() - interval '40 days'"), q=QUESTION, u=cost, r="null")
    after = await _backup(admin, openai_api_key="o")
    assert after["questions"] - before["questions"] == 2
    assert after["day"] - before["day"] == pytest.approx(0.004)
    assert after["month"] - before["month"] == pytest.approx(0.004)
    assert await _backup(admin, openai_api_key="") == after  # switched off: what it cost stays
    shown = (await admin.get("/admin/stats/data")).json()["chat"]["backup"]
    assert shown["month"] == pytest.approx(after["month"])


async def test_no_backup_is_shown_while_it_is_off_and_cost_nothing(admin):
    await run("DELETE FROM chat_requests WHERE message = :q", q=QUESTION)
    if not (await _backup(admin, openai_api_key="o"))["month"]:
        assert await _backup(admin, openai_api_key="") is None


async def test_users_show_counts_and_never_titles_or_questions(admin):
    uid = await add_user("reader")
    await add_user("other", "android")
    await ask(uid)
    await run("INSERT INTO push_user_books (user_id, book_id) VALUES (:u, 1), (:u, 2)", u=uid)
    r = await admin.get("/admin/stats/users?q=@STATS.invalid&sort=downloads")
    assert QUESTION not in r.text
    reader, other = r.json()["items"]
    assert set(reader) == {"email", "created_at", "last_seen", "platforms", "questions",
                           "downloads"}
    assert (reader["questions"], reader["downloads"], reader["platforms"]) == (1, 2, ["ios"])
    assert (other["questions"], other["downloads"]) == (0, None)  # not reported, not zero


async def test_every_sort_works_and_search_is_literal(admin):
    await add_user("a_b")
    await add_user("axb")
    for sort in [*admin_stats.SORTS, "id; DROP TABLE users"]:
        r = await admin.get("/admin/stats/users", params={"q": "a_b@stats", "sort": sort})
        assert [u["email"] for u in r.json()["items"]] == ["a_b@stats.invalid"]


async def test_unfinished_says_what_happened_to_the_code(admin):
    await add_code("waiting", 2)
    await add_code("unused", 30)
    await add_code("refused", 40, sent=False)
    await add_code("entered", 50, used=True)
    items = (await admin.get("/admin/stats/unfinished?q=@stats.invalid")).json()["items"]
    assert [(i["email"].split("@")[0], i["state"]) for i in items] == [
        ("waiting", "waiting"), ("unused", "unused"), ("refused", "failed"),
    ]


def test_unknown_time_zone_and_wrong_limits_are_ignored():
    assert admin_stats.valid_tz("Asia/Beirut") == "Asia/Beirut"
    assert {admin_stats.valid_tz(t) for t in (None, "", "Mars/Base", "../etc/passwd")} == {"UTC"}
    assert admin_stats.email_limits("cloudflare=2000, brevo=x,,resend=0") == {"cloudflare": 2000}


def _alerts(signin=None, chat=None, push=None):
    return [(a["code"], a["level"]) for a in admin_stats.alerts(
        {"broken": False, "providers": [], **(signin or {})},
        {"limit": 450, "today": 0, "asked": 0, "failed": 0, **(chat or {})},
        {"sent": 0, "failed": 0, **(push or {})},
    )]


def test_alerts():
    assert _alerts() == []
    assert _alerts(push={"failed": 3}) == [("push_failing", "bad")]
    assert _alerts(push={"failed": 3, "sent": 5}) == []
    assert _alerts(chat={"today": 360}) == [("chat_quota", "warn")]
    assert _alerts(chat={"today": 450}, signin={"broken": True}) == [
        ("signin_broken", "bad"), ("chat_quota", "bad"),
    ]
    full, room = {"sent": 200, "limit": 200}, {"sent": 0, "limit": 300}
    assert _alerts(signin={"providers": [full, room]}) == []  # the next service takes over
    over = {"sent": 675, "limit": 300}
    assert _alerts(signin={"providers": [{"sent": 16, "limit": 200}, over]}) == []
    assert _alerts(signin={"providers": [full]}) == [("email_quota", "bad")]
