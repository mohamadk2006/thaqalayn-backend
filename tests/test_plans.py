"""The plus plan: grants, the limits read from them, and the admin page (real Postgres)."""

import datetime as dt
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.db import get_session
from app.main import create_app
from app.models.account import User
from app.models.chat import ChatRequest
from app.models.library import Author, Book, Page, Work
from app.models.plan import PlanGrant
from app.services import book_pages, chat_backup, chat_limits, chat_scope, plans

NOW = dt.datetime.now(dt.UTC)
DAY = dt.timedelta(days=1)


@pytest.fixture
async def user(session):
    user = User(id=uuid.uuid4(), email="reader@example.com")
    session.add(user)
    await session.flush()
    return user


@pytest.fixture
async def admin(session, user):
    app, settings = create_app(), get_settings()
    app.dependency_overrides[get_session] = lambda: session
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        auth=(settings.admin_username, settings.admin_password),
    ) as client:
        yield client


async def test_only_a_grant_in_force_counts(session, user):
    def grant(start, end, **more):
        return PlanGrant(
            user_id=user.id, source="manual", starts_at=NOW + start, ends_at=NOW + end, **more
        )

    session.add_all([grant(-9 * DAY, -DAY), grant(DAY, 9 * DAY), grant(-DAY, DAY, revoked_at=NOW)])
    await session.flush()
    assert await plans.plus_until(session, user.id, NOW) is None
    assert await plans.plus_users(session, NOW) == 0
    session.add(grant(-DAY, 5 * DAY))
    await session.flush()
    assert await plans.plus_until(session, user.id, NOW) == NOW + 5 * DAY
    assert await plans.plus_users(session, NOW) == 1


async def test_more_days_are_added_to_what_is_left(session, user):
    first = await plans.give(session, user.email, 30, "تجربة")
    second = await plans.give(session, user.email, 10, None)
    assert second.ends_at - first.ends_at == 10 * DAY
    assert await plans.give(session, "nobody@example.com", 30, None) is None


async def test_taking_back_leaves_a_plan_bought_in_a_store(session, user):
    await plans.give(session, user.email, 60, None)
    bought = NOW + 20 * DAY
    session.add(PlanGrant(user_id=user.id, source="apple", starts_at=NOW, ends_at=bought))
    await session.flush()
    await plans.take_back(session, user.id)
    assert await plans.plus_until(session, user.id, NOW + DAY) == bought


async def test_pages_and_questions_are_counted_apart(session, user):
    who = f"u:{user.id}"
    for feature in ("question", "book", "explain"):
        session.add(ChatRequest(who=who, message="س", status="ok", feature=feature))
    session.add(ChatRequest(who=who, message="س", status="ok"))  # as before the plans
    await session.flush()
    await plans.give(session, user.email, 30, None)
    c = await chat_limits.counts(session, who, dt.datetime.now(dt.UTC))
    assert (c.day, c.explained, c.plus_users) == (3, 1, 1) and c.plus_until


async def test_plus_questions_and_costs_are_kept_apart_from_the_free_ones(session, user):
    now, who = dt.datetime.now(dt.UTC), f"u:{user.id}"
    month = chat_backup.month_start(now)
    free_before = await chat_backup.spent(session, now)
    counted = (await chat_limits.counts(session, "c:other", now)).everyone
    session.add(
        PlanGrant(
            user_id=user.id, source="manual", starts_at=now - dt.timedelta(minutes=10),
            ends_at=now + DAY, revoked_at=now - dt.timedelta(minutes=2),
        )
    )  # fmt: skip
    # one question before plus, one on it, one after it was taken back, one of somebody else
    for asker, minutes, cost in ((who, 11, 1), (who, 5, 2), (who, 1, 4), ("c:x", 5, 8)):
        session.add(
            ChatRequest(who=asker, message="س", status="ok", usage={"costUsd": cost},
                        created_at=now - dt.timedelta(minutes=minutes))
        )  # fmt: skip
    await session.flush()
    in_month = [c for m, c in ((11, 1), (1, 4), (5, 8)) if now - dt.timedelta(minutes=m) >= month]
    assert await chat_backup.spent(session, now, plus=True) == 2
    assert await chat_backup.spent(session, now) - free_before == pytest.approx(sum(in_month))
    assert (await chat_limits.counts(session, "c:other", now)).everyone - counted == 3
    assert await plans.plus_users_since(session, month, now) == 1  # taken back, still this month's
    assert await plans.plus_users(session, now) == 0


async def test_the_six_days_before_today_are_counted(session, user):
    now, who = dt.datetime.now(dt.UTC), f"u:{user.id}"
    today, first = chat_limits.day_start(now), chat_limits.day_start(now, days=-6)
    second = dt.timedelta(seconds=1)
    for at, status, feature in (
        (first - second, "ok", "question"),  # too old
        (first, "ok", "question"),
        (today - second, "no_results", "question"),
        (today - second, "error", "question"),  # not answered
        (today - second, "ok", "explain"),
        (today, "ok", "question"),  # today's
    ):
        row = ChatRequest(who=who, message="س", status=status, feature=feature, created_at=at)
        session.add(row)
    await session.flush()
    assert (await chat_limits.counts(session, who, now)).six_days == 0  # not on plus
    await plans.give(session, user.email, 30, None)
    on_plus = now + dt.timedelta(seconds=1)  # the plan began after `now` was read
    assert (await chat_limits.counts(session, who, on_plus)).six_days == 2


async def test_the_admin_page_gives_and_takes_back(admin, session, user):
    r = await admin.post("/admin/plans", data={"email": " Reader@Example.com ", "days": 30})
    assert "msg ok" in r.text and user.email in r.text
    r = await admin.post("/admin/plans", data={"email": "nobody@example.com", "days": 30})
    assert "msg err" in r.text
    assert (await admin.post("/admin/plans", data={"email": user.email, "days": 0})).status_code == 422
    r = await admin.post(f"/admin/plans/{user.id}/take-back")
    assert user.email not in r.text
    assert await plans.plus_until(session, user.id, dt.datetime.now(dt.UTC)) is None


async def test_the_admin_page_needs_the_login_and_the_same_site(admin, user):
    data = {"email": user.email, "days": 30}
    r = await admin.post("/admin/plans", data=data, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    admin.auth = None
    assert (await admin.get("/admin/plans")).status_code == 401
    assert (await admin.post("/admin/plans", data=data)).status_code == 401


async def test_the_open_page_and_the_one_book_are_found(session):
    i = 7_900_001
    session.add(Author(id=i, name="مؤلف", name_norm="مؤلف"))
    await session.flush()
    session.add(Work(id=i, title="كتاب", title_norm="كتاب", author_id=i, language_code="ar"))
    await session.flush()
    for book_id, published in ((i, True), (i + 1, True), (i + 2, False)):
        session.add(
            Book(
                id=book_id, work_id=i, title="كتاب", title_norm="كتاب", author_id=i,
                language_code="ar", is_published=published,
            )
        )  # fmt: skip
    await session.flush()
    for sequence, number in ((1, "0.1"), (2, "1")):
        session.add(
            Page(
                book_id=i, sequence=sequence, page_number=number, page_type="main", search_tsv=""
            )
        )
    await session.flush()
    about = await book_pages.locate(session, i, 2)
    assert (about.title, about.author, about.labels) == ("كتاب", "مؤلف", {1: "0.1", 2: "1"})
    assert (await book_pages.locate(session, i, None)).sequence is None
    assert await book_pages.locate(session, i, 9) is None
    assert await book_pages.locate(session, i + 2, None) is None  # not published
    scope = await chat_scope.one_work(session, i, "كتاب")
    assert sorted(scope.book_ids) == [i, i + 1] and scope.strict
