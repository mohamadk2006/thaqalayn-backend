"""Plus bought in a store: accounts, periods, refunds, checks (real Postgres, a pretend store)."""

import asyncio
import datetime as dt
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from app.api import store as api
from app.api.account import signed_in
from app.db import get_session, get_sessionmaker
from app.main import create_app
from app.models.account import User
from app.models.plan import PlanGrant
from app.models.store_purchase import StoreHealth, StorePurchase
from app.services import auth_service, plans
from app.services.auth_service import Caller
from app.services.store import checks, health, purchases
from app.services.store.settings import StoreSettings
from app.services.store.state import (
    Event,
    PurchaseGone,
    PurchaseInvalid,
    PurchaseUnknown,
    State,
    StoreUnavailable,
    WrongApp,
    kept_from,
    plus_end,
)

DAY, HOUR = dt.timedelta(days=1), dt.timedelta(hours=1)
MARGIN = 3 * HOUR


def now():
    return dt.datetime.now(dt.UTC)


def near(a, b):
    return abs(a - b) < dt.timedelta(seconds=20)


class Pretend:
    """A store whose answers the test writes."""

    def __init__(self, name):
        self.name, self.says, self.acknowledged, self.asked = name, {}, [], 0
        self.acknowledge_fails = False
        self.event = None

    def submitted(self, proof):
        if proof == "forged":
            raise PurchaseInvalid("bad signature")
        return "production", proof

    async def fetch(self, environment, purchase_id):
        self.asked += 1
        answer = self.says.get(purchase_id, PurchaseUnknown())
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def acknowledge(self, product_id, purchase_id):
        if self.acknowledge_fails:
            raise StoreUnavailable("Google answered HTTP 500")
        self.acknowledged.append(purchase_id)
        self.says[purchase_id] = replace(self.says[purchase_id], acknowledged=True)

    def put(self, purchase_id="p1", **more):
        base = {
            "status": "active", "expires_at": now() + 30 * DAY, "auto_renew": True, "order": "o1",
            "environment": "production", "product_id": "thaqalayn_plus_monthly",
        }  # fmt: skip
        kept = self.says.get(purchase_id)
        if isinstance(kept, State):
            self.says[purchase_id] = replace(kept, **more)
        else:
            self.says[purchase_id] = State(
                store=self.name, purchase_id=purchase_id, **{**base, **more}
            )


@pytest.fixture
def failures(monkeypatch):
    seen = []

    async def failed(name, why):
        seen.append((name, why))

    async def worked(name):
        seen.append((name, None))

    async def refused(store, why, user_id):
        seen.append((f"refused-{store}", why))

    monkeypatch.setattr(health, "failed", failed)
    monkeypatch.setattr(health, "worked", worked)
    monkeypatch.setattr(health, "refused", refused)
    return seen


@pytest.fixture
def shops(monkeypatch, failures):
    both = {"apple": Pretend("apple"), "google": Pretend("google")}
    monkeypatch.setattr(purchases, "stores", lambda: both)
    monkeypatch.setattr(
        purchases, "get_store_settings", lambda: StoreSettings(store_test_emails="T@example.com")
    )
    monkeypatch.setattr(checks, "PAUSE", 0)
    api._sent.clear()
    return both


@pytest.fixture
async def people(session):
    made = [User(id=uuid.uuid4(), email=f"{n}@example.com") for n in ("a", "b", "t")]
    session.add_all(made)
    await session.flush()
    return [SimpleNamespace(id=u.id, email=u.email) for u in made]


@pytest.fixture
async def client(session, people, shops):
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    app.state.who = people[0]
    app.dependency_overrides[signed_in] = lambda: Caller(app.state.who, None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.app = app
        yield c


async def send(client, who, store="apple", proof="p1"):
    client.app.state.who = who
    field = "signedTransaction" if store == "apple" else "purchaseToken"
    return await client.post("/api/plus/purchases", json={"store": store, field: proof})


async def grants(session, user):
    query = select(PlanGrant).where(PlanGrant.user_id == user.id).order_by(PlanGrant.id)
    return list(await session.scalars(query.execution_options(populate_existing=True)))


async def told(session, shop, kind="X", purchase_id="p1", **more):
    event = Event(purchase_id, "production", kind, more.pop("at", now()), **more)
    return await purchases.refresh(session, shop, "production", purchase_id, event=event)


async def shift(session, by):
    """Time passes: everything saved moves into the past."""
    for table, columns in (
        ("plan_grants", ("starts_at", "ends_at", "revoked_at")),
        ("store_purchases", ("expires_at", "checked_at", "last_event_at")),
    ):
        moved = ", ".join(f"{c} = {c} - CAST(:by AS interval)" for c in columns)
        await session.execute(text(f"UPDATE {table} SET {moved}"), {"by": by})
    session.expire_all()


# ── until when ──────────────────────────────────────────────────────────────────────


def test_until_when_a_subscription_gives_plus():
    t = now()
    s = State("apple", "production", "x", "p", "active", t + DAY, True)
    assert plus_end(s, t) == t + DAY + MARGIN
    assert plus_end(replace(s, auto_renew=False), t) == t + DAY  # cancelled: the exact end
    # The renewal is late, the store still says active: plus goes on, for a day at most
    assert plus_end(replace(s, expires_at=t - 5 * HOUR), t) == t + MARGIN
    assert plus_end(replace(s, expires_at=t - 3 * DAY), t) < t
    assert plus_end(replace(s, status="grace", grace_until=t + 6 * DAY), t) == t + 6 * DAY
    for status in ("pending", "hold", "paused", "expired", "revoked"):
        assert plus_end(replace(s, status=status), t) is None


# ── buying and restoring ────────────────────────────────────────────────────────────


async def test_buying_and_restoring_twice_is_one_grant(client, session, people, shops):
    a = people[0]
    shops["apple"].put(account=a.id)
    first = await send(client, a)
    again = await send(client, a)
    assert first.status_code == again.status_code == 200
    body = again.json()
    assert body["plan"] == "plus" and body["accountToken"] == str(a.id)
    assert [p["status"] for p in body["purchases"]] == ["active"]
    (grant,) = await grants(session, a)
    assert grant.source == "apple" and near(grant.starts_at, now())
    assert near(grant.ends_at, now() + 30 * DAY + MARGIN)
    client.app.state.who = people[1]
    other = (await client.get("/api/plus/purchases")).json()
    assert (other["plan"], other["purchases"]) == ("free", [])


async def test_a_purchase_belongs_to_one_account(client, session, people, shops):
    a, b, _ = people
    shops["apple"].put(account=a.id)
    r = await send(client, b)  # sent by b, but bought by a
    assert r.status_code == 409 and r.json()["code"] == "purchase_on_other_account"
    assert "example.com" not in r.text and str(a.id) not in r.text
    assert len(await grants(session, a)) == 1 and not await grants(session, b)


async def test_without_an_account_in_it_the_first_sender_gets_it(client, session, people, shops):
    a, b, _ = people
    shops["google"].put(acknowledged=False)
    await told(session, shops["google"])  # the notification comes before any account is known
    assert shops["google"].acknowledged == []
    assert (await send(client, a, "google")).json()["plan"] == "plus"
    assert shops["google"].acknowledged == ["p1"]
    assert (await send(client, b, "google")).status_code == 409
    assert not await grants(session, b)


async def test_after_the_account_is_deleted_another_can_restore(client, session, people, shops):
    a, b, _ = people
    a_id = a.id
    shops["apple"].put(account=a_id)
    await send(client, a)
    await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": a_id})
    session.expire_all()
    await told(session, shops["apple"])  # a renewal with nobody to give it to
    row = await session.scalar(select(StorePurchase))
    assert row.user_id is None and row.grant_id is None
    assert (await send(client, b)).json()["plan"] == "plus"


async def test_a_finished_subscription_bought_again_by_another_account(
    client, session, people, shops
):
    a, b, _ = people
    shops["apple"].put(account=a.id, auto_renew=False)
    await send(client, a)
    await shift(session, 40 * DAY)
    # Apple keeps the same id when the same Apple Account subscribes again
    shops["apple"].put(account=b.id, auto_renew=True, period_start=now())
    assert (await send(client, b)).status_code == 200
    (old,) = await grants(session, a)
    assert old.ends_at < now()
    assert (await grants(session, b))[0].ends_at > now()


async def test_test_purchases_only_for_test_accounts(client, session, people, shops):
    a, _, t = people
    shops["apple"].put(environment="sandbox", account=a.id)
    r = await send(client, a)
    assert r.status_code == 403 and r.json()["code"] == "test_purchase"
    assert (await send(client, t)).status_code == 403  # named for another account
    assert not list(await session.scalars(select(StorePurchase)))
    shops["apple"].put(account=t.id)
    assert (await send(client, t)).json()["plan"] == "plus"
    assert not await grants(session, a)


async def test_the_answers_that_are_not_yes(client, session, people, shops, failures):
    a = people[0]
    assert (await send(client, a, proof="forged")).json()["code"] == "purchase_invalid"
    assert (await send(client, a, proof="unknown")).status_code == 422
    shops["apple"].says["p1"] = StoreUnavailable("Apple answered HTTP 500")
    r = await send(client, a)
    assert (r.status_code, r.headers["retry-after"]) == (503, "60")
    assert ("apple-purchases", "Apple answered HTTP 500") in failures
    shops["google"].put(status="pending", expires_at=None, acknowledged=False)
    r = await send(client, a, "google")
    assert (r.status_code, r.json()["code"], r.json()["plan"]) == (202, "purchase_pending", "free")
    assert shops["google"].acknowledged == []
    shops["google"].put(status="active", expires_at=now() + 30 * DAY)
    await told(session, shops["google"], "PURCHASED")  # the payment went through
    assert await plans.plus_until(session, a.id, now()) and shops["google"].acknowledged == ["p1"]


async def test_which_refusals_raise_an_alert(client, people, shops, failures):
    a, shop = people[0], shops["google"]
    for answer, alert in (
        (WrongApp("another app or environment"), "a purchase for another app id"),
        (PurchaseUnknown(), "a purchase the store does not know"),
        (PurchaseGone(), None),  # over for long
        (PurchaseInvalid("another product"), None),
    ):
        failures.clear()
        shop.says["p1"] = answer
        assert (await send(client, a, "google")).status_code == 422
        assert failures == ([("refused-google", alert)] if alert else [])


async def test_ten_a_minute(client, people, shops):
    shops["apple"].put(account=people[0].id)
    codes = [(await send(client, people[0])).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]
    assert (await send(client, people[1])).status_code == 409  # counted for each user


async def test_a_store_not_set_up(client, people, monkeypatch):
    monkeypatch.setattr(purchases, "stores", dict)
    assert (await send(client, people[0])).status_code == 503
    assert (await client.post("/api/store/apple/notifications", json={})).status_code == 503


# ── the life of a subscription ──────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["apple", "google"])
async def test_a_renewal_moves_only_the_end(client, session, people, shops, name):
    a, shop = people[0], shops[name]
    shop.put(account=a.id)
    await send(client, a, name)
    await shift(session, 30 * DAY + HOUR)
    (before,) = await grants(session, a)
    start = before.starts_at
    shop.put(expires_at=now() + 30 * DAY, order="o2", period_start=now() - HOUR)
    await told(session, shop, "RENEWED")
    await told(session, shop, "RENEWED")
    (grant,) = await grants(session, a)
    assert grant.starts_at == start and near(grant.ends_at, now() + 30 * DAY + MARGIN)


async def test_a_renewal_heard_of_late_is_no_gap(client, session, people, shops):
    a, shop = people[0], shops["apple"]
    shop.put(account=a.id)
    await send(client, a)
    await shift(session, 31 * DAY)  # nothing heard for a day after the end
    shop.put(expires_at=now() + 29 * DAY, period_start=now() - DAY)
    await told(session, shop)
    assert len(await grants(session, a)) == 1


async def test_cancelling_keeps_plus_to_the_paid_end(client, session, people, shops):
    a, shop = people[0], shops["google"]
    shop.put(account=a.id)
    await send(client, a, "google")
    paid = shop.says["p1"].expires_at
    shop.put(auto_renew=False)
    await told(session, shop, "CANCELED")
    (grant,) = await grants(session, a)
    assert grant.ends_at == paid and grant.revoked_at is None


@pytest.mark.parametrize("name", ["apple", "google"])
async def test_grace_then_hold_then_paid_again(client, session, people, shops, name):
    a, shop = people[0], shops[name]
    shop.put(account=a.id)
    await send(client, a, name)
    await shift(session, 30 * DAY)
    shop.put(status="grace", expires_at=now() - HOUR, grace_until=now() + 3 * DAY)
    r = await told(session, shop)
    assert near(r.purchase.expires_at, now() + 3 * DAY)
    assert near(await plans.plus_until(session, a.id, now()), now() + 3 * DAY)
    shop.put(status="hold")
    await told(session, shop)
    assert await plans.plus_until(session, a.id, now()) is None
    (first,) = await grants(session, a)
    assert first.ends_at <= now()
    ended = first.ends_at
    shop.put(status="active", expires_at=now() + 30 * DAY, period_start=now(), order="o2")
    await told(session, shop)
    first, second = await grants(session, a)
    assert first.ends_at == ended and near(second.starts_at, now())


async def test_an_apple_refund_and_its_reversal(client, session, people, shops):
    a, shop = people[0], shops["apple"]
    shop.put(account=a.id)
    await send(client, a)
    await shift(session, 5 * DAY)
    refund = now() - 2 * HOUR
    shop.put(status="revoked", revoked_at=refund)
    await told(session, shop, "REFUND")
    await told(session, shop, "REFUND")
    (grant,) = await grants(session, a)
    assert grant.revoked_at == refund and grant.ends_at > now()
    shop.put(status="active", revoked_at=None)
    await told(session, shop, "REFUND_REVERSED")
    first, second = await grants(session, a)
    assert first.revoked_at == refund and second.revoked_at is None


async def test_a_google_refund_counts_for_its_own_payment(client, session, people, shops):
    a, shop = people[0], shops["google"]
    shop.put(account=a.id)
    await send(client, a, "google")
    await shift(session, 5 * DAY)
    await told(session, shop, "VOIDED", refund=True, order="an older payment")
    assert await plans.plus_until(session, a.id, now())
    refund = now() - HOUR
    await told(session, shop, "VOIDED", refund=True, order="o1", at=refund)
    r = await told(session, shop)  # Google still says active for the same payment
    assert r.purchase.status == "revoked"
    (grant,) = await grants(session, a)
    assert grant.revoked_at == refund
    shop.put(order="o2", expires_at=now() + 60 * DAY)  # and a later payment counts again
    await told(session, shop, "RENEWED")
    assert len(await grants(session, a)) == 2
    assert await plans.plus_until(session, a.id, now())


async def test_revoked_by_google(client, session, people, shops):
    a, shop = people[0], shops["google"]
    shop.put(account=a.id)
    await send(client, a, "google")
    shop.put(status="expired", expires_at=now())
    r = await told(session, shop, "REVOKED", refund=True)
    assert r.purchase.status == "revoked"
    assert (await grants(session, a))[0].revoked_at


async def test_a_new_google_token_goes_on_with_the_old_one(client, session, people, shops):
    a, shop = people[0], shops["google"]
    shop.put(account=a.id)
    await send(client, a, "google")
    shop.put("p2", replaces="p1")  # says no account: the old one's
    await told(session, shop, purchase_id="p2")
    (grant,) = await grants(session, a)
    shop.put(status="expired")
    await told(session, shop, "EXPIRED")  # the old token's end takes nothing away
    assert (await grants(session, a))[0].ends_at == grant.ends_at > now()
    body = (await client.get("/api/plus/purchases")).json()
    assert len(body["purchases"]) == 1


async def test_plus_given_by_hand_and_bought_do_not_touch_each_other(
    client, session, people, shops
):
    a, shop = people[0], shops["apple"]
    await plans.give(session, a.email, 5, None)
    shop.put(account=a.id)
    await send(client, a)
    await plans.take_back(session, a.id)
    assert await plans.plus_until(session, a.id, now())
    await plans.give(session, a.email, 5, None)
    shop.put(status="revoked", revoked_at=now())
    await told(session, shop)
    assert await plans.plus_until(session, a.id, now())  # by hand


# ── what the apps show ─────────────────────────────────────────────────────────────


async def shown(client):
    """The quota's fields; what a purchase is answered with says the same."""
    quota = (await client.get("/api/chat/quota", headers={"Authorization": "Bearer x"})).json()
    mine = (await client.get("/api/plus/purchases")).json()
    names = ("plan", "planUntil", "planSource", "willRenew", "planStatus")
    assert [quota[n] for n in names] == [mine[n] for n in names]
    return tuple(quota[n] for n in names)


@pytest.fixture
def quota(client, monkeypatch):
    async def caller(session, authorization):
        return Caller(client.app.state.who, None)

    monkeypatch.setattr(auth_service, "caller", caller)


@pytest.mark.parametrize("name", ["apple", "google"])
async def test_the_plan_shown_through_a_subscription(client, quota, session, people, shops, name):
    a, shop = people[0], shops[name]
    free = ("free", None, None, None, None)
    assert await shown(client) == free
    shop.put(account=a.id)
    await send(client, a, name)
    end = shop.says["p1"].expires_at
    # The store's own date, while plus itself is kept 3 hours longer
    assert await shown(client) == ("plus", end.isoformat(), name, True, "active")
    assert (await grants(session, a))[0].ends_at == end + MARGIN
    shop.put(auto_renew=False)
    await told(session, shop)
    assert await shown(client) == ("plus", end.isoformat(), name, False, "active")
    grace = now() + 3 * DAY
    shop.put(auto_renew=True, status="grace", expires_at=now() - HOUR, grace_until=grace)
    await told(session, shop)
    assert await shown(client) == ("plus", grace.isoformat(), name, True, "grace")
    shop.put(status="hold")
    await told(session, shop)
    assert await shown(client) == ("free", None, name, None, "billing_problem")
    shop.put(status="expired", auto_renew=False)
    await told(session, shop)
    assert await shown(client) == free


async def test_a_late_renewal_shows_the_stores_date(client, quota, session, people, shops):
    a = people[0]
    shops["apple"].put(account=a.id)
    await send(client, a)
    await shift(session, 30 * DAY + HOUR)
    plan, until, *rest = await shown(client)
    assert plan == "plus" and near(dt.datetime.fromisoformat(until), now() - HOUR)
    assert rest == ["apple", True, "active"]


async def test_the_plan_shown_beside_days_given_by_hand(client, quota, session, people, shops):
    a, shop = people[0], shops["apple"]
    given = (await plans.give(session, a.email, 90, None)).ends_at.isoformat()
    by_hand = ("plus", given, "manual", None, "active")
    assert await shown(client) == by_hand
    shop.put(account=a.id)
    await send(client, a)
    assert (await shown(client))[2:4] == ("apple", True)  # it goes on charging: show its store
    shop.put(auto_renew=False)
    await told(session, shop)
    assert await shown(client) == by_hand  # what lasts longest
    shop.put(status="hold")
    await told(session, shop)
    assert await shown(client) == by_hand  # still plus: no billing problem to show


# ── the checks ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def checked(session, monkeypatch):
    class Same:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(checks, "get_sessionmaker", lambda: Same)


async def test_checks_find_what_no_notification_told(
    client, session, people, shops, failures, checked
):
    a, shop = people[0], shops["apple"]
    shop.put(account=a.id)
    await send(client, a)
    asked = shop.asked
    await checks.run()
    assert shop.asked == asked  # nothing due yet
    await shift(session, 30 * DAY + 2 * HOUR)
    failures.clear()
    shop.put(status="expired")
    await checks.run()
    assert (await grants(session, a))[0].ends_at <= now()
    assert [n for n, why in failures if why] == ["apple-notifications"]


async def test_the_silent_day_of_google(client, session, people, shops, failures, checked):
    a, shop = people[0], shops["google"]
    shop.put(account=a.id)
    await send(client, a, "google")
    await shift(session, 30 * DAY + 2 * HOUR)
    shop.put(expires_at=(await session.scalar(select(StorePurchase))).expires_at)
    failures.clear()
    await checks.run()  # still "active" after its end: plus goes on, nothing was missed
    assert near((await grants(session, a))[0].ends_at, now() + MARGIN)
    assert failures == [("google-checks", None)]


async def test_acknowledging_is_tried_again(client, session, people, shops, failures, checked):
    a, shop = people[0], shops["google"]
    shop.put(account=a.id, acknowledged=False)
    shop.acknowledge_fails = True
    assert (await send(client, a, "google")).json()["plan"] == "plus"
    await checks.run()
    assert failures[-1][0] == "google-checks" and failures[-1][1]
    shop.acknowledge_fails = False
    await checks.run()
    assert shop.acknowledged == ["p1"] and failures[-1] == ("google-checks", None)


async def test_a_store_out_of_order_takes_nothing_away(
    client, session, people, shops, failures, checked
):
    a, shop = people[0], shops["google"]
    for n in range(5):
        shop.put(f"p{n}", account=a.id)
        await send(client, a, "google", f"p{n}")
    await shift(session, 2 * DAY)
    until = await plans.plus_until(session, a.id, now())
    asked = shop.asked
    for n in range(5):
        shop.says[f"p{n}"] = StoreUnavailable("Google answered HTTP 503")
    await checks.run()
    assert shop.asked - asked == checks.GIVE_UP
    assert failures[-1] == ("google-checks", "Google answered HTTP 503")
    for n in range(5):
        shop.says[f"p{n}"] = PurchaseUnknown()  # a wrong setting of ours looks like this
    await checks.run()
    assert await plans.plus_until(session, a.id, now()) == until
    shop.says["p0"] = PurchaseGone()
    await checks.run()
    row = await session.scalar(select(StorePurchase).where(StorePurchase.purchase_id == "p0"))
    assert row.status == "expired"


# ── deleted 12 months after the end ─────────────────────────────────────────────────


def ago(months):
    return now() - months * dt.timedelta(days=30.44)


async def kept(session):
    rows = await session.scalars(select(StorePurchase.purchase_id))
    return set(rows)


@pytest.fixture
async def saved(session, people):
    """Writes a record as the server would have left it."""

    async def save(purchase_id, status, expires=None, revoked=None, user=people[0], **more):
        session.add(
            StorePurchase(
                store="google", environment="production", product_id="thaqalayn_plus_monthly",
                purchase_id=purchase_id, status=status, expires_at=expires, revoked_at=revoked,
                user_id=user and user.id, checked_at=ago(11), **more,
            )
        )  # fmt: skip
        await session.flush()

    return save


def test_twelve_months_back():
    def day(*d):
        return dt.datetime(*d, 5, tzinfo=dt.UTC)

    assert kept_from(day(2027, 3, 31)) == day(2026, 3, 31)
    assert kept_from(day(2028, 2, 29)) == day(2027, 2, 28)
    assert kept_from(day(2027, 12, 1)) == day(2026, 12, 1)


async def test_only_what_ended_long_ago_is_deleted(session, saved, failures, checked, caplog):
    await saved("ended 11 months ago", "expired", ago(11))
    await saved("ended 13 months ago", "expired", ago(13))
    await saved("no account any more", "expired", ago(13), user=None)
    await saved("continued by another", "replaced", ago(13))
    await saved("refunded long ago", "revoked", ago(13), ago(13.5))
    await saved("refunded later than its end", "revoked", ago(13), ago(11))
    await saved("refunded before its end", "revoked", ago(11), ago(13))
    await saved("refund date alone", "revoked", None, ago(13))
    await saved("no date at all", "expired")
    await saved("end still to come", "expired", now() + DAY)
    for status in ("active", "grace", "hold", "paused", "pending"):
        await saved(status, status, ago(13))
    with caplog.at_level("INFO"):
        assert await checks.forget_old() == 5
    assert await kept(session) == {
        "ended 11 months ago", "refunded later than its end", "refunded before its end",
        "no date at all", "end still to come", "active", "grace", "hold", "paused", "pending",
    }  # fmt: skip
    assert [r.getMessage() for r in caplog.records if "old store" in r.getMessage()] == [
        "old store purchases deleted: 5, refusals: 0"
    ]
    assert failures == [("old-purchases", None)]
    assert await checks.forget_old() == 0  # a second run


async def test_records_without_any_date(session, saved, failures, checked):
    async def undated(name, status, looked_at, made):
        await saved(name, status, created_at=made)
        await session.execute(
            text("UPDATE store_purchases SET checked_at = :t WHERE purchase_id = :p"),
            {"t": looked_at, "p": name},
        )

    await undated("closed long ago", "expired", ago(13), ago(14))
    await undated("never looked at", "expired", None, ago(13))
    await undated("looked at since", "expired", ago(11), ago(14))
    await undated("made since", "expired", ago(13), ago(11))
    for status in ("pending", "revoked", "replaced", "active", "grace", "hold", "paused"):
        await undated(status, status, ago(13), ago(14))
    assert await checks.forget_old() == 2
    assert await kept(session) == {
        "looked at since", "made since", "pending", "revoked", "replaced", "active", "grace",
        "hold", "paused",
    }  # fmt: skip
    assert await checks.forget_old() == 0


async def test_old_refusals_go_and_the_watchdogs_lines_stay(session, failures, checked, caplog):
    await session.execute(text("DELETE FROM store_health"))
    old, new = {"last_error": "x", "last_error_at": ago(13)}, {"last_error_at": ago(11)}
    lines = [
        f"{store}-{part}"
        for store in ("apple", "google")
        for part in ("purchases", "notifications", "checks")
    ]
    for name in lines:  # as old as can be, and failing
        session.add(StoreHealth(name=name, failures=4, last_ok_at=ago(14), **old))
    session.add(StoreHealth(name="old-purchases", failures=2, last_ok_at=ago(13), **old))
    session.add(StoreHealth(name="refused-apple-0123456789abcdef", failures=0, **old))
    session.add(StoreHealth(name="refused-google-0123456789abcdef", failures=0, **old))
    session.add(StoreHealth(name="refused-google-fedcba9876543210", failures=0, **new))
    await session.flush()
    everything = text(
        "SELECT name, failures, last_error, last_error_at, last_ok_at FROM store_health"
        " WHERE name NOT LIKE 'refused-%' ORDER BY name"
    )
    before = (await session.execute(everything)).all()
    with caplog.at_level("INFO"):
        assert await checks.forget_old() == 0
    assert "old store purchases deleted: 0, refusals: 2" in caplog.text
    assert (await session.execute(everything)).all() == before and len(before) == 7
    left = text("SELECT name FROM store_health WHERE name LIKE 'refused-%'")
    assert list(await session.scalars(left)) == ["refused-google-fedcba9876543210"]


async def test_deleting_goes_in_batches_and_once_a_day(session, saved, shops, checked, monkeypatch):
    monkeypatch.setattr(checks, "BATCH", 2)
    for n in range(5):
        await saved(f"p{n}", "expired", ago(13))
    session.add(StoreHealth(name="old-purchases", failures=0, last_ok_at=now() - 23 * HOUR))
    await session.flush()
    assert await checks.forget_old() is None and len(await kept(session)) == 5
    await session.execute(text("UPDATE store_health SET last_ok_at = now() - interval '25 hours'"))
    assert await checks.forget_old() == 5 and not await kept(session)


async def test_deleting_changes_nobodys_plan(client, session, people, shops, saved, checked):
    a, b, _ = people
    by_hand = PlanGrant(user_id=a.id, plan="plus", source="manual", ends_at=now() + 9 * DAY)
    was = PlanGrant(user_id=a.id, plan="plus", source="google", starts_at=ago(14), ends_at=ago(13))
    # never so in practice: a purchase that is over while its plus still runs
    odd = PlanGrant(user_id=b.id, plan="plus", source="google", ends_at=now() + DAY)
    session.add_all([by_hand, was, odd])
    await session.flush()
    await saved("old", "expired", ago(13), grant_id=was.id)
    await saved("odd", "expired", ago(13), user=b, grant_id=odd.id)
    shops["apple"].put("new", account=a.id)
    await send(client, a, "apple", "new")
    before = [(g.id, g.starts_at, g.ends_at, g.revoked_at) for g in await grants(session, a)]
    until = [await plans.plus_until(session, u.id, now()) for u in (a, b)]
    assert await checks.forget_old() == 1
    assert await kept(session) == {"odd", "new"}
    after = [(g.id, g.starts_at, g.ends_at, g.revoked_at) for g in await grants(session, a)]
    assert after == before and len(after) == 3
    assert [await plans.plus_until(session, u.id, now()) for u in (a, b)] == until


@pytest.mark.parametrize("name", ["apple", "google"])
@pytest.mark.parametrize("status", ["expired", "revoked"])
async def test_a_deleted_purchase_that_comes_again(
    client, session, people, shops, failures, checked, name, status
):
    a, b, _ = people
    shop = shops[name]
    shop.put(account=a.id, expires_at=now() + DAY)
    await send(client, a, name)
    shop.put(status=status, auto_renew=False, revoked_at=ago(13) if status == "revoked" else None)
    await told(session, shop, "EXPIRED")
    await session.execute(
        text("UPDATE store_purchases SET expires_at = :t, revoked_at = NULL"), {"t": ago(13)}
    )
    shop.put(expires_at=ago(13))
    assert await checks.forget_old() == 1
    had = [(g.id, g.ends_at, g.revoked_at) for g in await grants(session, a)]
    failures.clear()

    # a late notification, also of a refund; then the app, of its buyer and of somebody else
    assert (await told(session, shop, "EXPIRED")).too_old
    assert (await told(session, shop, "VOIDED", refund=True, order="o1")).too_old
    late = Event("p1", "production", "EXPIRED", now())
    assert (await api._take(session, shop, late)).status_code == 200  # the store stops sending it
    for who in (a, b, a):
        answer = await send(client, who, name)
        assert answer.status_code == 200
        assert (answer.json()["plan"], answer.json()["purchases"]) == ("free", [])
    assert not await kept(session)  # not saved again
    assert [(g.id, g.ends_at, g.revoked_at) for g in await grants(session, a)] == had
    assert not [why for _, why in failures if why]
    if name == "google":  # forgotten by Google itself
        shop.says["p1"] = PurchaseGone()
        assert (await send(client, a, name)).status_code == 422
        assert not [why for _, why in failures if why]


async def test_a_deleted_subscription_bought_again_gives_plus(
    client, session, people, shops, saved, checked
):
    """Apple keeps the purchase id: what is paid now counts, whatever was deleted."""
    a, shop = people[0], shops["apple"]
    shop.put(account=a.id, status="expired", expires_at=ago(13))
    assert (await told(session, shop)).too_old
    shop.put(status="active", expires_at=now() + 30 * DAY)
    await told(session, shop, "SUBSCRIBED.RESUBSCRIBE")
    (grant,) = await grants(session, a)
    assert near(grant.starts_at, now()) and grant.ends_at > now()


async def test_deleted_in_the_moment_it_is_asked_for(session, people, shops, saved, monkeypatch):
    a, shop, real, turns = people[0], shops["google"], purchases._find, []
    await saved("p1", "expired", ago(13))
    shop.put(account=a.id)

    async def find(session, store, purchase_id):
        if not turns:
            turns.append(1)
            await session.execute(text("DELETE FROM store_purchases"))
        return await real(session, store, purchase_id)

    monkeypatch.setattr(purchases, "_find", find)
    assert (await told(session, shop)).purchase.status == "active"


async def test_an_old_purchase_refunded_now_is_kept_from_the_refund(session, people, shops):
    a, shop = people[0], shops["apple"]
    shop.put(account=a.id, status="revoked", expires_at=ago(13), revoked_at=now())
    await told(session, shop, "REFUND")
    assert await kept(session) == {"p1"} and not await grants(session, a)


async def test_an_older_answer_does_not_win(client, session, people, shops):
    a, shop = people[0], shops["apple"]
    shop.put(account=a.id)
    await send(client, a)
    real, turns = shop.fetch, []

    async def slow(environment, purchase_id):
        answer = await real(environment, purchase_id)
        if not turns:  # while this answer is on its way, a newer one is saved
            turns.append(1)
            await session.execute(text("UPDATE store_purchases SET checked_at = clock_timestamp()"))
        else:
            turns.append(2)
        return answer

    shop.fetch = slow
    await told(session, shop)
    assert turns == [1, 2]  # asked again


async def test_ten_at_once_make_one_grant(shops):
    """A purchase, its notification and a restore can arrive together: real, separate sessions."""
    user, proof, shop = User(id=uuid.uuid4(), email="crowd@example.com"), "crowd", shops["google"]
    shop.put(proof, account=user.id, acknowledged=False)
    user_id = user.id
    async with get_sessionmaker()() as s:
        s.add(user)
        await s.commit()

    async def one():
        async with get_sessionmaker()() as s:
            return await purchases.refresh(s, shop, "production", proof)

    try:
        await asyncio.gather(*(one() for _ in range(10)))
        async with get_sessionmaker()() as s:
            count = select(func.count()).select_from(PlanGrant)
            assert await s.scalar(count.where(PlanGrant.user_id == user_id)) == 1
    finally:
        async with get_sessionmaker()() as s:
            await s.execute(text("DELETE FROM store_purchases WHERE purchase_id = 'crowd'"))
            await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
            await s.commit()


# ── health ──────────────────────────────────────────────────────────────────────────


async def test_failures_in_a_row_are_counted(session):
    name = f"test-{uuid.uuid4()}"
    query = text("SELECT failures, last_error FROM store_health WHERE name = :name")
    for _ in range(3):
        await health.failed(name, "HTTP 500")
    assert (await session.execute(query, {"name": name})).one() == (3, "HTTP 500")
    await health.worked(name)
    assert (await session.execute(query, {"name": name})).one()[0] == 0
    async with get_sessionmaker()() as own:
        await own.execute(text("DELETE FROM store_health WHERE name = :name"), {"name": name})
        await own.commit()


async def test_a_refused_purchase_is_written_once_without_the_user(session):
    """However often the app sends it: the watchdog alerts for new rows only."""
    a, b, store = uuid.uuid4(), uuid.uuid4(), f"test{uuid.uuid4().hex[:8]}"
    rows = text(
        "SELECT name, failures, last_error, last_error_at FROM store_health"
        " WHERE name LIKE :like ORDER BY last_error_at"
    )
    like = {"like": f"refused-{store}-%"}
    try:
        await health.refused(store, "a purchase for another app id", a)
        (first,) = (await session.execute(rows, like)).all()
        for _ in range(5):
            await health.refused(store, "a purchase for another app id", a)
        assert (await session.execute(rows, like)).all() == [first]
        assert first[1:3] == (0, f"{store}: a purchase for another app id")
        assert str(a) not in str(first) and a.hex not in str(first)
        await health.refused(store, "a purchase for another app id", b)
        assert len((await session.execute(rows, like)).all()) == 2
    finally:
        async with get_sessionmaker()() as own:
            await own.execute(text("DELETE FROM store_health WHERE name LIKE :like"), like)
            await own.commit()
