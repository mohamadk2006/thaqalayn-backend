"""The traffic collector (tools/monitor/traffic_stats.py) and what /admin/stats makes of it."""

import datetime as dt
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import Settings, get_settings
from app.db import get_sessionmaker
from app.main import create_app
from app.services import admin_stats, email_delivery

_path = Path(__file__).resolve().parents[1] / "tools" / "monitor" / "traffic_stats.py"
_spec = importlib.util.spec_from_file_location("traffic_stats", _path)
ts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ts)

ANDROID, IOS = "okhttp/5.5.0", "Thaqalayn/12 CFNetwork/3860 Darwin/25.0"
FOREVER = 1e18


def line(path="/api/works/5", status=200, ms=40, agent=ANDROID, ip="203.0.113.1", **more) -> bytes:
    return json.dumps({
        "ClientHost": ip, "DownstreamContentSize": 1000, "DownstreamStatus": status,
        "Duration": ms * 1_000_000, "RequestHost": ts.API_HOST, "RequestMethod": "GET",
        "RequestPath": path, "StartUTC": "2026-12-29T10:15:00.5Z", "request_User-Agent": agent,
        **more,
    }).encode() + b"\n"


HOUR, DAY = "2026-12-29T10:00Z", "2026-12-29"


def test_counts_by_source_and_leaves_out_what_is_not_a_users_request():
    t = ts.Totals()
    for one in (
        line(), line(ms=2500), line(status=502), line(status=404), line(agent=IOS),
        line(agent="ThaqalaynWebsite/1.0"), line(agent="Mozilla/5.0 (compatible; Googlebot/2.1)"),
        line(agent="curl/8.5"), line("/admin/stats/users?q=a"), line(RequestHost="other.example"),
        b"\x00\x00{cut", b'"half a line"\n', b"[]\n",
    ):
        t.add(one)
    assert {k[1]: v[0] for k, v in t.hours.items()} == {
        "android": 4, "ios": 1, "website": 1, "bot": 1}
    requests, errors, downloads, size, times = t.hours[HOUR, "android"]
    assert (requests, errors, downloads, size) == (4, 1, 0, 4000)
    assert times[0] == 1 and times[ts.BOUNDS.index(3000)] == 1 and sum(times) == 2
    assert dict(t.errors) == {(HOUR, "GET /api/works/:id", 502): 1}
    assert {k: len(v) for k, v in t.people.items()} == {(DAY, "android"): 1, (DAY, "ios"): 1}


def test_downloads_count_whole_books_and_different_people():
    t = ts.Totals()
    for ip in ("203.0.113.1", "203.0.113.1", "203.0.113.2"):
        t.add(line("/api/books/116/download", ip=ip, ms=9000))
    t.add(line("/api/books/116/download", status=206))
    t.add(line("/api/books/116/download", status=499))
    t.add(line("/api/books/99999999999999/download"))
    [(key, (downloads, people))] = t.books.items()
    assert (key, downloads, len(people)) == ((DAY, 116), 3, 2)
    assert sum(t.hours[HOUR, "android"][4]) == 0  # a big file is not a slow answer


def test_error_routes_hold_nothing_personal_or_unescaped():
    assert ts.route_of("GET", "/api/books/12/pages/3") == "GET /api/books/:id/pages/:id"
    assert ts.route_of("GET", "/api/x@y.com/a\tb") == "GET /api/:id/:id"
    t = ts.Totals()
    t.add(line("/api/works/5", status=500, RequestMethod="A\t\\."))
    assert "A /api/works/:id\t500\t1" in ts.sql_of(t)
    assert "203.0.113" not in ts.sql_of(t)


def test_reads_only_new_lines_and_follows_the_rotation(tmp_path, monkeypatch):
    log = tmp_path / "access.log"
    monkeypatch.setattr(ts, "LOG", str(log))
    t = ts.Totals()

    def count():
        ts.read_new(t, FOREVER)
        return sum(v[0] for v in t.hours.values())

    log.write_bytes(line() * 5 + line()[:-20])  # the last one is still being written
    assert count() == 5
    log.write_bytes(line() * 7)
    assert count() == 7
    assert count() == 7
    # rotated by copy and truncate: one line was added to the old log before that
    (tmp_path / "access.log.1").write_bytes(line() * 8)
    log.write_bytes(line() * 2)
    assert count() == 10


def test_forgets_only_days_before_yesterday():
    t = ts.Totals()
    for day in ("27", "28", "29"):
        t.add(line("/api/books/1/download", StartUTC=f"2026-12-{day}T10:00:00Z"))
    t.forget(dt.date(2026, 12, 29))
    assert sorted(d for d, _ in t.books) == sorted(d for d, _ in t.people) == [
        "2026-12-28", "2026-12-29"]
    assert len(t.hours) == 2


def test_the_page_reads_the_same_time_slots():
    assert ts.BOUNDS == admin_stats.TIME_BOUNDS
    slots = [0] * 13
    assert admin_stats.typical_ms(slots) is None
    slots[1] = 10  # all between 50 and 100 ms
    assert admin_stats.typical_ms(slots) == 75
    slots[12] = 100
    assert admin_stats.typical_ms(slots) == 10000


TABLES = ("traffic_hours", "traffic_people", "traffic_errors", "book_downloads", "server_samples")


@pytest.fixture
async def admin():
    async def empty():
        async with get_sessionmaker()() as s:
            for table in TABLES:
                await s.execute(text(f"DELETE FROM {table}"))
            await s.commit()

    await empty()
    s = get_settings()
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test",
        auth=(s.admin_username, s.admin_password),
    ) as c:
        yield c
    await empty()


async def test_traffic_before_the_first_run(admin):
    d = (await admin.get("/admin/stats/traffic")).json()
    assert d["updated"] is None and d["server"] is None and d["requests"] == 0
    assert len(d["hours"]) == 24 and len(d["people"]) == 14


async def test_traffic_adds_up(admin):
    slots = [0] * 13
    slots[1], slots[10] = 90, 10
    async with get_sessionmaker()() as s:
        for source, errors in (("android", 3), ("ios", 0)):
            await s.execute(
                text("INSERT INTO traffic_hours VALUES (date_trunc('hour', now()), :s, 100, :e,"
                     " 7, 5000, :t)"), {"s": source, "e": errors, "t": slots})
            await s.execute(
                text("INSERT INTO traffic_people VALUES ((now() AT TIME ZONE 'UTC')::date, :s, 4)"),
                {"s": source})
        await s.execute(text("INSERT INTO traffic_errors VALUES"
                             " (date_trunc('hour', now()), :r, 502, 3)"),
                        {"r": "GET /api/works/:id"})
        await s.execute(text("INSERT INTO book_downloads VALUES"
                             " ((now() AT TIME ZONE 'UTC')::date, 2147483600, 14, 2)"))
        await s.execute(text("INSERT INTO server_samples VALUES (now(), 40, 10, 60, 76, 5000)"))
        await s.commit()
    d = (await admin.get("/admin/stats/traffic?tz=Asia/Beirut")).json()
    assert (d["requests"], d["errors"], d["downloads"], d["bytes"]) == (200, 3, 14, 10000)
    assert d["slowShare"] == 0.1 and 50 <= d["typicalMs"] <= 100
    assert d["failures"] == [{"route": "GET /api/works/:id", "status": 502, "n": 3}]
    assert d["hours"][-1]["requests"] == 200 and d["downloadDays"][-1]["n"] == 14
    assert (d["people"][-1]["android"], d["people"][-1]["ios"]) == (4, 4)
    assert d["books"] == [{"title": "#2147483600", "downloads": 14, "people": 2}]
    assert (d["server"]["cpu"], d["server"]["steal"], d["server"]["hours"][-1]["busy"]) == (
        40, 10, 50)


@pytest.mark.parametrize("path", ["/traffic", "/delivery"])
async def test_requires_the_admin_login(path):
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        assert (await c.get("/admin/stats" + path)).status_code == 401


def _event(n, status, cause="", last=1):
    return {"count": n, "dimensions": {
        "status": status, "errorCause": cause, "isLastEvent": last}}


@pytest.mark.parametrize("answer, expected", [
    ({"errors": [{"message": "no", "extensions": {"code": "authz"}}]}, {"state": "no_permission"}),
    ({"errors": [{"message": "bad query"}]}, {"state": "failed"}),
    ({"data": None}, {"state": "failed"}),
    ({"data": {"viewer": {"accounts": [{"emailSendingAdaptiveGroups": [
        _event(9, "delivered"), _event(9, "delivered", last=0), _event(2, "deliveryFailed", "x"),
        _event(1, "spamRejection"), _event(4, "new status")]}]}}},
     {"state": "ok", "days": 7, "delivered": 9, "bounced": 2, "spam": 1, "other": 4,
      "causes": [{"cause": "x", "n": 2}]}),
])
async def test_delivery_reads_cloudflares_answer(monkeypatch, answer, expected):
    calls = []

    async def post(self, url, **kwargs):
        calls.append(url)
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(email_delivery, "_kept", None)
    settings = Settings(cloudflare_account_id="a", cloudflare_email_token="t")
    assert await email_delivery.delivery(settings) == expected
    assert await email_delivery.delivery(settings) == expected
    assert len(calls) == 1  # the answer is kept


async def test_delivery_is_off_without_cloudflare():
    settings = Settings(cloudflare_account_id="", cloudflare_email_token="")
    assert await email_delivery.delivery(settings) == {"state": "off"}


def test_a_download_sent_to_cloudflare_is_a_download():
    t = ts.Totals()
    for status in (200, 302, 404, 429):
        t.add(line("/api/books/12/download", status=status))
    assert t.hours[HOUR, "android"][2] == 2 and t.books[DAY, 12][0] == 2
