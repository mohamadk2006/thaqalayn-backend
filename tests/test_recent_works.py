"""GET /api/works/recent: what is listed, in which order, and what is told about each work.

Real database. As in test_push.py the record of seen books is emptied; the works made here are
removed afterwards."""

import datetime as dt

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.db import get_sessionmaker
from app.main import create_app

URL = "/api/works/recent"
AUTHOR = 8_870_000


async def run(sql, **params):
    async with get_sessionmaker()() as s:
        await s.execute(text(sql), params)
        await s.commit()


async def add(work, *books, author=None):
    """A work whose books were first seen `hours` ago: (hours, published)."""
    wid = AUTHOR + work
    await run(
        "INSERT INTO works (id, title, title_norm, author_id) VALUES (:i, :t, :t, :a)",
        i=wid, t=f"عمل {work}", a=author,
    )  # fmt: skip
    for n, (hours, published) in enumerate(books):
        bid = wid * 10 + n
        await run(
            "INSERT INTO books (id, work_id, title, title_norm, is_published)"
            " VALUES (:b, :w, 'ك', 'ك', :p)", b=bid, w=wid, p=published,
        )  # fmt: skip
        await run(
            "INSERT INTO push_book_versions (book_id, content_version, first_seen_at) VALUES (:b,"
            " 1, CASE WHEN :h < 0 THEN 'epoch' ELSE now() - make_interval(hours => :h) END)",
            b=bid, h=hours,
        )  # fmt: skip


async def _clean():
    await run("DELETE FROM push_book_versions")
    await run("DELETE FROM works WHERE id BETWEEN :a AND :a + 999", a=AUTHOR)
    await run("DELETE FROM authors WHERE id = :a", a=AUTHOR)
    await run("UPDATE announcements SET active = true WHERE kind = 'new_books'")


@pytest.fixture
async def client():
    await _clean()
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c
    await _clean()


async def ask(client, **params):
    r = await client.get(URL, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def works(body):
    return [int(i["workId"]) - AUTHOR for i in body["items"]]


async def test_nothing_recent_is_an_empty_list(client):
    assert await ask(client) == {"page": 1, "limit": 50, "total": 0, "items": []}


async def test_what_is_told_about_a_work(client):
    await run("INSERT INTO authors (id, name, name_norm) VALUES (:a, 'مؤلف', 'مؤلف')", a=AUTHOR)
    await add(1, (30, True), (29, True), (1, False), author=AUTHOR)
    [item] = (await ask(client))["items"]
    added = dt.datetime.strptime(item.pop("addedAt"), "%Y-%m-%dT%H:%M:%SZ")
    age = dt.datetime.now(dt.UTC).replace(tzinfo=None) - added
    assert dt.timedelta(hours=29) <= age < dt.timedelta(hours=29, minutes=1)
    assert item == {
        "workId": str(AUTHOR + 1), "title": "عمل 1", "author": "مؤلف", "language": None,
        "volumeCount": 2, "isNewWork": True,
    }  # fmt: skip
    await add(2, (5, True))
    assert (await ask(client))["items"][0]["author"] == ""


async def test_newest_first_and_pages_without_repeats_or_gaps(client):
    for n in range(1, 8):
        await add(n, (50 if n in (2, 3, 4) else n, True))
    # one publication time shared by three works: the higher id comes first
    await run("UPDATE push_book_versions SET first_seen_at = now() - interval '50 hours'"
              " WHERE book_id / 10 IN (:a + 2, :a + 3, :a + 4)", a=AUTHOR)  # fmt: skip
    everything = [1, 5, 6, 7, 4, 3, 2]
    assert works(await ask(client)) == everything
    pages = [await ask(client, page=p, limit=3) for p in (1, 2, 3, 4)]
    assert [w for p in pages for w in works(p)] == everything
    assert [p["total"] for p in pages] == [7, 7, 7, 7]
    assert pages[3]["items"] == []


async def test_days_unpublished_books_and_the_starting_library(client):
    await add(1, (24 * 10, True))
    await add(2, (24 * 100, True))
    await add(3, (1, False))  # no published book left
    await add(4, (-1, True))  # there from the start
    assert works(await ask(client)) == [1]
    assert works(await ask(client, days=9)) == []
    assert works(await ask(client, days=365)) == [1, 2]


async def test_a_new_volume_is_told_apart_from_a_new_work(client):
    await add(1, (-1, True), (3, True))  # in the starting library
    await add(2, (24 * 200, True), (4, True))  # added long ago
    await add(3, (20, True), (5, True))  # volumes published over the same day
    new = {int(i["workId"]) - AUTHOR: i["isNewWork"] for i in (await ask(client))["items"]}
    assert new == {1: False, 2: False, 3: True}


async def test_the_alert_switched_off_changes_nothing(client):
    await add(1, (48, True))
    await run("UPDATE announcements SET active = false WHERE kind = 'new_books'")
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=3)).isoformat()
    params = {"platform": "ios", "since": since}
    assert (await client.get("/api/announcements", params=params)).json()["newBooks"] is None
    assert works(await ask(client)) == [1]


async def test_an_unchanged_list_is_a_304(client):
    await add(1, (2, True))
    etag = (await client.get(URL)).headers["etag"]
    same = await client.get(URL, headers={"If-None-Match": etag})
    assert (same.status_code, same.content) == (304, b"")
    await add(2, (1, True))
    assert (await client.get(URL, headers={"If-None-Match": etag})).status_code == 200


async def test_a_work_id_still_opens_the_work(client):
    await add(1, (2, True))
    r = await client.get(f"/api/works/{AUTHOR + 1}")
    assert (r.status_code, r.json()["title"]) == (200, "عمل 1")
    assert (await client.get("/api/works/1999999999")).status_code == 404


@pytest.mark.parametrize("wrong", [{"page": 0}, {"limit": 201}, {"days": 366}, {"days": 0}])
async def test_wrong_values_are_refused(client, wrong):
    assert (await client.get(URL, params=wrong)).status_code == 422
