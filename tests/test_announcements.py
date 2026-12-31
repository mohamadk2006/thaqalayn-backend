"""Alerts inside the apps: who gets which, the automatic one about new books, and the admin page.

Real database; rows made here are removed afterwards."""

import datetime as dt
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.db import get_sessionmaker
from app.main import create_app
from app.services import announcements
from app.services.auth_service import token_hash
from tests.test_api_search import BOOK_ID, imported  # noqa: F401 -- a published book

EMAIL = "tester@alerts.invalid"
STORE = "https://apps.apple.com/app/id1"


async def run(sql, **params):
    async with get_sessionmaker()() as s:
        result = await s.execute(text(sql), params)
        rows = result.all() if result.returns_rows else None
        await s.commit()
        return rows


async def _clean():
    await run("DELETE FROM announcements WHERE kind <> 'new_books'")
    await run("UPDATE announcements SET active = true, platforms = '{ios,android,web}'")
    await run("DELETE FROM users WHERE email = :e", e=EMAIL)


@pytest.fixture
async def client():
    await _clean()
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c
    await _clean()


def login():
    s = get_settings()
    return (s.admin_username, s.admin_password)


async def create(client, expect=303, **form):
    data = {"kind": "message", "title": "عنوان", "body": "نص", "platforms": ["ios", "android"]}
    r = await client.post("/admin/announcements", data=data | form, auth=login())
    assert r.status_code == expect, r.text
    return r


async def ask(client, platform="ios", headers=None, **params):
    r = await client.get(
        "/api/announcements", params={"platform": platform, **params}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()


async def titles(client, *args, **kwargs):
    return [a["title"] for a in (await ask(client, *args, **kwargs))["announcements"]]


@pytest.mark.parametrize("method,path", [
    ("GET", ""), ("POST", ""), ("POST", "/new-books"), ("POST", "/1/stop"), ("POST", "/1/publish"),
    ("POST", "/1/again"),
])  # fmt: skip
async def test_the_page_requires_the_admin_login(client, method, path):
    assert (await client.request(method, "/admin/announcements" + path)).status_code == 401


async def test_a_message_reaches_its_platforms_until_it_is_stopped(client):
    await create(client, title="صيانة <b>", button_url="https://example.com/a")
    [alert] = (await ask(client))["announcements"]
    assert alert.pop("id").isdigit()
    assert alert == {
        "type": "message", "title": "صيانة <b>", "body": "نص", "required": False,
        "button": {"text": "فتح", "url": "https://example.com/a"},
    }  # fmt: skip
    assert await titles(client, "web") == []
    page = (await client.get("/admin/announcements", auth=login())).text
    assert "صيانة &lt;b&gt;" in page and "صيانة <b>" not in page
    [(id_,)] = await run("SELECT id FROM announcements WHERE kind = 'message'")
    await client.post(f"/admin/announcements/{id_}/stop", auth=login())
    assert await titles(client) == []


async def test_times_are_the_admins_own(client):
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=90)  # 90 minutes from now in Beirut
    from zoneinfo import ZoneInfo

    local = soon.astimezone(ZoneInfo("Asia/Beirut")).strftime("%Y-%m-%dT%H:%M")
    await create(client, title="لاحق", starts=local, tz="Asia/Beirut")
    await create(client, title="ينتهي", ends=local, tz="Asia/Beirut")
    assert await titles(client) == ["ينتهي"]
    [(starts,)] = await run("SELECT starts_at FROM announcements WHERE title = 'لاحق'")
    assert abs(starts - soon) < dt.timedelta(minutes=1)
    await run("UPDATE announcements SET ends_at = now() - interval '1 second' WHERE title='ينتهي'")
    assert await titles(client) == []


async def test_only_older_versions_are_asked_to_update(client):
    update = {"kind": "update", "platforms": ["ios"], "button_url": STORE, "required": "1"}
    await create(client, title="حدّث", below_version="1.10", **update)
    await create(client, title="خبر")
    for version, expected in {
        "1.9": ["حدّث", "خبر"],  # required first, though the message is newer
        "1.10": ["خبر"], "1.10.0": ["خبر"], "2": ["خبر"], "": ["خبر"], "1.x": ["خبر"],
    }.items():  # fmt: skip
        assert await titles(client, version=version) == expected, version
    assert (await ask(client, version="1"))["announcements"][0]["required"] is True
    assert await titles(client, "android", version="1.0") == ["خبر"]


async def test_a_test_alert_is_shown_to_one_account_until_it_is_published(client):
    uid = uuid.uuid4()
    await run("INSERT INTO users (id, email) VALUES (:i, :e)", i=uid, e=EMAIL)
    await run(
        """INSERT INTO auth_sessions (id, user_id, device_id, platform, access_hash, refresh_hash,
                                      access_expires_at, refresh_expires_at)
           VALUES (:s, :i, 'd', 'ios', :a, :r, now() + interval '1 hour', now())""",
        s=uuid.uuid4(), i=uid, a=token_hash("good-token"), r=uuid.uuid4().hex,
    )  # fmt: skip
    await create(client, title="للجميع")
    await create(client, title="تجربة", test_email=EMAIL.upper())
    mine = {"Authorization": "Bearer good-token"}
    assert await titles(client, headers=mine) == ["تجربة", "للجميع"]
    assert await titles(client) == ["للجميع"]
    assert await titles(client, headers={"Authorization": "Bearer old"}) == ["للجميع"]
    [(id_,)] = await run("SELECT id FROM announcements WHERE title = 'تجربة'")
    await client.post(f"/admin/announcements/{id_}/publish", auth=login())
    assert await titles(client) == ["تجربة", "للجميع"]


@pytest.mark.parametrize("wrong", [
    {"title": " "}, {"platforms": []}, {"button_url": "http://example.com"},
    {"button_url": "javascript:alert(1)"}, {"ends": "2020-01-01T10:00"}, {"starts": "tomorrow"},
    {"test_email": "nobody"},
    {"kind": "update", "platforms": ["ios"], "button_url": STORE},  # no version
    {"kind": "update", "platforms": ["ios"], "below_version": "1.1"},  # no link
    {"kind": "update", "button_url": STORE, "below_version": "1.1"},  # two stores, one link
])  # fmt: skip
async def test_a_wrong_alert_is_refused_and_what_was_typed_is_kept(client, wrong):
    r = await create(client, expect=422, body="نص طويل كتبته", **wrong)
    assert "نص طويل كتبته" in r.text and 'class="msg err"' in r.text
    assert await run("SELECT 1 FROM announcements WHERE kind <> 'new_books'") == []


async def test_new_books_are_told_once_and_not_to_new_users(client, imported):  # noqa: F811
    await run("DELETE FROM push_book_versions WHERE book_id = :b", b=int(BOOK_ID))
    await run(
        "INSERT INTO push_book_versions (book_id, content_version, first_seen_at)"
        " VALUES (:b, 1, now() - interval '2 days')", b=int(BOOK_ID),
    )  # fmt: skip
    now = dt.datetime.now(dt.UTC)
    before = (now - dt.timedelta(days=3)).isoformat()

    first = await ask(client)
    assert first["newBooks"] is None  # just installed: only the cursor
    cursor = dt.datetime.fromisoformat(first["newBooksCursor"])
    assert dt.timedelta(0) < now - cursor < dt.timedelta(minutes=2)

    told = (await ask(client, since=before))["newBooks"]
    assert told["count"] >= 1
    [work] = [w for w in told["works"] if w["title"] == "كتاب اختبار البحث"]
    assert (await client.get(f"/api/works/{work['workId']}")).status_code == 200

    after = (now - dt.timedelta(days=1)).isoformat()
    later = (await ask(client, since=after))["newBooks"]
    assert later is None or work not in later["works"]
    assert (await ask(client, since=first["newBooksCursor"]))["newBooks"] is None

    await run("UPDATE push_book_versions SET first_seen_at = now() - interval '40 days'"
              " WHERE book_id = :b", b=int(BOOK_ID))  # fmt: skip
    old = (await ask(client, since="2020-01-01T00:00:00"))["newBooks"]
    assert old is None or work not in old["works"]


async def test_the_new_books_alert_can_be_switched_off(client, imported):  # noqa: F811
    await run(
        "INSERT INTO push_book_versions (book_id, content_version, first_seen_at)"
        " VALUES (:b, 1, now() - interval '2 days') ON CONFLICT (book_id)"
        " DO UPDATE SET first_seen_at = EXCLUDED.first_seen_at", b=int(BOOK_ID),
    )  # fmt: skip
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=3)).isoformat()
    url = "/admin/announcements/new-books"
    await client.post(url, data={"active": "1", "platforms": ["ios"]}, auth=login())
    assert (await ask(client, since=since))["newBooks"]
    assert (await ask(client, "android", since=since))["newBooks"] is None
    await client.post(url, data={"platforms": ["ios"]}, auth=login())
    assert (await ask(client, since=since))["newBooks"] is None


def test_titles_follow_arabic_counting():
    said = {n: announcements.new_books_title(n, "ar") for n in (1, 2, 3, 10, 11, 100, 103)}
    assert said[1] == "أُضيف كتاب جديد إلى المكتبة"
    assert said[2] == "أُضيف كتابان جديدان إلى المكتبة"
    assert "أُضيفت 3 كتب جديدة" in said[3] and "10 كتب جديدة" in said[10]
    assert "11 كتاباً جديداً" in said[11] and "100 كتاب جديد " in said[100]
    assert "103 كتب جديدة" in said[103]
    assert announcements.new_books_title(1, "en") == "A new book in the library"


async def _rows():
    return await run(
        "SELECT id, active, title, body, button_text, button_url, platforms, below_version,"
        " required, test_email, starts_at, ends_at FROM announcements WHERE kind <> 'new_books'"
        " ORDER BY id"
    )


async def test_an_alert_published_again_is_a_new_one(client):
    await create(
        client, kind="update", platforms=["android"], button_url=STORE, below_version="1.1"
    )
    (first,) = await _rows()
    r = await client.post(f"/admin/announcements/{first.id}/again", auth=login())
    assert r.status_code == 303 and r.headers["location"].endswith("done=again")
    old, new = await _rows()
    assert (old.id, old.active, new.active) == (first.id, False, True)
    assert new.id > old.id and new[2:10] == old[2:10] and new.ends_at is None
    r = await client.get("/api/announcements", params={"platform": "android", "version": "1.0.7"})
    assert [a["id"] for a in r.json()["announcements"]] == [str(new.id)]
    r = await client.get("/api/announcements", params={"platform": "android", "version": "1.1"})
    assert r.json()["announcements"] == []  # those who have updated are left alone


async def test_published_again_it_lasts_as_long_and_a_test_stays_a_test(client):
    await create(client, test_email=EMAIL)
    await run(
        "UPDATE announcements SET starts_at = now() - interval '9 days',"
        " ends_at = now() - interval '2 days' WHERE kind <> 'new_books'"
    )
    (ended,) = await _rows()
    await client.post(f"/admin/announcements/{ended.id}/again", auth=login())
    new = (await _rows())[1]
    assert new.ends_at - new.starts_at == dt.timedelta(days=7) and new.test_email == EMAIL
    assert abs(new.starts_at - dt.datetime.now(dt.UTC)) < dt.timedelta(seconds=20)


async def test_which_alerts_have_the_button_to_publish_again(client):
    async def has_button():
        page = (await client.get("/admin/announcements", auth=login())).text
        return "إعادة نشر التنبيه</button>" in page

    assert not await has_button()
    await create(client)
    assert await has_button()
    await run("UPDATE announcements SET starts_at = now() + interval '1 day' WHERE kind='message'")
    assert not await has_button()  # not begun yet
    await run("DELETE FROM announcements WHERE kind = 'message'")
    await create(
        client, kind="update", platforms=["ios"], button_url=STORE, below_version="2", required="1"
    )
    assert not await has_button()  # required and running: shown at every opening anyway
    await run("UPDATE announcements SET active = false WHERE kind = 'update'")
    assert await has_button()
    book = (await run("SELECT id FROM announcements WHERE kind = 'new_books'"))[0].id
    for id_ in (book, 10**9):
        r = await client.post(f"/admin/announcements/{id_}/again", auth=login())
        assert r.status_code == 404
