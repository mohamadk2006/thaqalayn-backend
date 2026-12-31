"""Signatures and answers of the real stores' formats, with our own test keys."""

import base64
import datetime as dt
import json
import logging
import time
import uuid

import httpx
import jwt
import pytest
from appstoreserverlibrary.models.LastTransactionsItem import LastTransactionsItem
from appstoreserverlibrary.models.Status import Status
from appstoreserverlibrary.models.StatusResponse import StatusResponse
from appstoreserverlibrary.models.SubscriptionGroupIdentifierItem import (
    SubscriptionGroupIdentifierItem,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from app.services.store import health, purchases
from app.services.store.apple import Apple
from app.services.store.google import Google
from app.services.store.settings import StoreSettings
from app.services.store.state import PurchaseGone, PurchaseInvalid, StoreUnavailable, WrongApp

APP, PRODUCT, USER = "com.example.app", "thaqalayn_plus_monthly", uuid.uuid4()
T = int(time.time() * 1000)


def certificate(name, key, issuer=None, issuer_key=None, oid=None, ca=True):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    today = dt.datetime.now(dt.UTC)
    issuer_key = issuer_key or key
    b = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer.subject if issuer else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(today - dt.timedelta(days=2))
        .not_valid_after(today + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca, None), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), False
        )
    )
    if ca:
        signs = {"key_cert_sign": True, "crl_sign": True}
        other = ("digital_signature", "content_commitment", "key_encipherment", "key_agreement",
                 "data_encipherment", "encipher_only", "decipher_only")  # fmt: skip
        b = b.add_extension(x509.KeyUsage(**signs, **dict.fromkeys(other, False)), True)
    if oid:
        b = b.add_extension(
            x509.UnrecognizedExtension(x509.ObjectIdentifier(oid), b"\x05\x00"), False
        )
    return b.sign(issuer_key, hashes.SHA256())


class Chain:
    def __init__(self):
        keys = [ec.generate_private_key(ec.SECP256R1()) for _ in range(3)]
        root = certificate("root", keys[0])
        middle = certificate("middle", keys[1], root, keys[0], "1.2.840.113635.100.6.2.1")
        leaf = certificate("leaf", keys[2], middle, keys[1], "1.2.840.113635.100.6.11.1", False)
        ders = [c.public_bytes(serialization.Encoding.DER) for c in (leaf, middle, root)]
        self.root, self.key = ders[2], keys[2]
        self.x5c = [base64.b64encode(d).decode() for d in ders]

    def sign(self, payload):
        return jwt.encode(payload, self.key, "ES256", headers={"x5c": self.x5c})


CHAIN = Chain()


def transaction(**more):
    return CHAIN.sign(
        {
            "originalTransactionId": "100", "transactionId": "101", "bundleId": APP,
            "productId": PRODUCT, "environment": "Production", "signedDate": T,
            "purchaseDate": T, "expiresDate": T + 1000, "appAccountToken": str(USER),
            "inAppOwnershipType": "PURCHASED", "type": "Auto-Renewable Subscription", **more,
        }
    )  # fmt: skip


def renewal(**more):
    return CHAIN.sign(
        {"originalTransactionId": "100", "productId": PRODUCT, "autoRenewStatus": 1,
         "environment": "Production", "signedDate": T, **more}
    )  # fmt: skip


def notification(tx, environment="Production", bundle=APP, app=7, **more):
    data = {"bundleId": bundle, "environment": environment, "signedTransactionInfo": tx}
    if environment == "Production":
        data["appAppleId"] = app
    note = {"notificationType": "DID_RENEW", "notificationUUID": "u", "version": "2.0",
            "signedDate": T, "data": data, **more}  # fmt: skip
    return CHAIN.sign(note)


@pytest.fixture(scope="module")
def apple():
    settings = StoreSettings(
        apple_iap_key="k", apple_iap_key_id="k", apple_iap_issuer_id="i", apple_bundle_id=APP,
        apple_app_id=7,
    )  # fmt: skip
    assert settings.apple_ready()
    Apple(settings)  # Apple's own root certificate can be read
    return Apple(settings, [CHAIN.root])


def test_apple_transactions_are_ours_and_genuine(apple):
    assert apple.submitted(transaction()) == ("production", "100")
    assert apple.submitted(transaction(environment="Sandbox")) == ("sandbox", "100")
    other = Chain().sign({"bundleId": APP, "productId": PRODUCT, "environment": "Production"})
    head, body, sign = transaction().split(".")
    for bad in (
        "nonsense",
        "a.b.c",
        other,  # signed by a chain that is not Apple's
        f"{head}.{body[:-4]}AAAA.{sign}",  # changed after it was signed
        jwt.encode({"bundleId": APP, "productId": PRODUCT}, "x" * 32, "HS256"),
        transaction(bundleId="com.other.app"),
        transaction(productId="another_product"),
        transaction(environment="Xcode"),
        transaction(environment="LocalTesting"),
    ):
        with pytest.raises(PurchaseInvalid):
            apple.submitted(bad)


def test_apple_notifications(apple):
    event = apple.notification(notification(transaction(), subtype="BILLING_RECOVERY"))
    assert (event.purchase_id, event.environment) == ("100", "production")
    assert event.kind == "DID_RENEW.BILLING_RECOVERY"
    sandbox = notification(transaction(environment="Sandbox"), "Sandbox")
    assert apple.notification(sandbox).environment == "sandbox"
    test = CHAIN.sign({"notificationType": "TEST", "notificationUUID": "u", "signedDate": T,
                       "data": {"bundleId": APP, "environment": "Sandbox"}})  # fmt: skip
    assert apple.notification(test) is None
    with pytest.raises(WrongApp):
        apple.notification(notification(transaction(), bundle="com.other.app"))
    with pytest.raises(WrongApp):
        apple.notification(notification(transaction(), app=8))


async def test_apple_states(apple, monkeypatch):
    async def ask(tx, status, info=None):
        async def statuses(environment, purchase_id):
            item = LastTransactionsItem(
                status=status, originalTransactionId="100", signedTransactionInfo=tx,
                signedRenewalInfo=info or renewal(),
            )  # fmt: skip
            group = SubscriptionGroupIdentifierItem(lastTransactions=[item])
            return StatusResponse(data=[group])

        monkeypatch.setattr(apple, "_statuses", statuses)
        return await apple.fetch("production", "100")

    s = await ask(transaction(), Status.ACTIVE)
    assert (s.status, s.auto_renew, s.account, s.order) == ("active", True, USER, "101")
    assert s.expires_at.timestamp() * 1000 == pytest.approx(T + 1000)
    assert not (await ask(transaction(), Status.ACTIVE, renewal(autoRenewStatus=0))).auto_renew
    grace = renewal(gracePeriodExpiresDate=T + 9000)
    s = await ask(transaction(), Status.BILLING_GRACE_PERIOD, grace)
    assert s.status == "grace" and s.grace_until > s.expires_at
    s = await ask(transaction(revocationDate=T), Status.REVOKED)
    assert s.status == "revoked" and s.revoked_at
    assert (await ask(transaction(), Status.BILLING_RETRY)).status == "hold"
    assert (await ask(transaction(appAccountToken=None), Status.EXPIRED)).account is None
    with pytest.raises(PurchaseInvalid):
        await ask(transaction(inAppOwnershipType="FAMILY_SHARED"), Status.ACTIVE)


# ── Google ──────────────────────────────────────────────────────────────────────────

KEY = rsa.generate_private_key(65537, 2048)
AUDIENCE, SENDER = "https://example.com/google", "push@example.iam.gserviceaccount.com"


@pytest.fixture
def google(monkeypatch):
    shop = Google(
        StoreSettings(google_play_package=APP, google_play_service_account="{}",
                      google_push_audience=AUDIENCE, google_push_account=SENDER)
    )  # fmt: skip
    shop.calls, shop.answer = [], (200, {})

    def reply(request):
        shop.calls.append(request)
        return httpx.Response(shop.answer[0], json=shop.answer[1])

    async def token():
        return "t"

    shop.transport = httpx.MockTransport(reply)
    monkeypatch.setattr(shop, "_token", token)

    class Keys:
        status, data = 200, json.dumps({"k1": certificate_for_google()}).encode()

    shop.keys = lambda url, method="GET", **_: Keys
    return shop


def certificate_for_google():
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "google")])
    today = dt.datetime.now(dt.UTC)
    made = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(KEY.public_key()).serial_number(1)
        .not_valid_before(today - dt.timedelta(days=1))
        .not_valid_after(today + dt.timedelta(days=1)).sign(KEY, hashes.SHA256())
    )  # fmt: skip
    return made.public_bytes(serialization.Encoding.PEM).decode()


def bearer(key=KEY, **more):
    now = int(time.time())
    claims = {"iss": "https://accounts.google.com", "aud": AUDIENCE, "email": SENDER,
              "email_verified": True, "iat": now, "exp": now + 3600, **more}  # fmt: skip
    return "Bearer " + jwt.encode(claims, key, "RS256", headers={"kid": "k1"})


def message(package=APP, **note):
    note = {"version": "1.0", "packageName": package, "eventTimeMillis": str(T), **note}
    return {"message": {"data": base64.b64encode(json.dumps(note).encode()).decode()}}


RENEWED = {"subscriptionNotification": {"notificationType": 2, "purchaseToken": "tok"}}


async def test_google_notifications(google):
    event = await google.notification(bearer(), message(**RENEWED))
    assert (event.purchase_id, event.kind, event.refund) == ("tok", "RENEWED", False)
    revoked = {"subscriptionNotification": {"notificationType": 12, "purchaseToken": "tok"}}
    assert (await google.notification(bearer(), message(**revoked))).refund
    voided = {"purchaseToken": "tok", "orderId": "o1", "productType": 1, "refundType": 1}
    event = await google.notification(bearer(), message(voidedPurchaseNotification=voided))
    assert event.refund and event.order == "o1"
    test = message(testNotification={"version": "1.0"})
    assert await google.notification(bearer(), test) is None
    another = rsa.generate_private_key(65537, 2048)
    for bad in (
        None,
        "Bearer x",
        bearer(another),
        bearer(aud="https://other.example"),
        bearer(email="someone@example.iam.gserviceaccount.com"),
        bearer(iss="https://evil.example"),
        bearer(exp=int(time.time()) - 60),
        bearer(email_verified=False),
    ):
        with pytest.raises(PurchaseInvalid):
            await google.notification(bad, message(**RENEWED))
    with pytest.raises(WrongApp):
        await google.notification(bearer(), message("com.other.app", **RENEWED))
    with pytest.raises(PurchaseInvalid):
        await google.notification(bearer(), {"message": {"data": "%%%"}})


def subscription(state="ACTIVE", product=PRODUCT, **more):
    line = {"productId": product, "expiryTime": "2027-01-31T10:00:00.123Z",
            "latestSuccessfulOrderId": "o1",
            "autoRenewingPlan": {"autoRenewEnabled": True}}  # fmt: skip
    return {
        "subscriptionState": f"SUBSCRIPTION_STATE_{state}", "lineItems": [line],
        "acknowledgementState": "ACKNOWLEDGEMENT_STATE_PENDING",
        "externalAccountIdentifiers": {"obfuscatedExternalAccountId": str(USER)}, **more,
    }  # fmt: skip


async def test_google_states(google, caplog):
    caplog.set_level(logging.INFO)
    google.answer = (200, subscription())
    s = await google.fetch("production", "tok")
    assert (s.status, s.environment, s.account, s.acknowledged, s.order, s.auto_renew) == (
        "active", "production", USER, False, "o1", True,
    )  # fmt: skip
    assert f"/applications/{APP}/purchases/subscriptionsv2/tokens/tok" in str(google.calls[0].url)
    assert "tok" not in caplog.text and "androidpublisher" in caplog.text  # not in the logs
    google.answer = (200, subscription(testPurchase={}, linkedPurchaseToken="old"))
    s = await google.fetch("production", "tok")
    assert (s.environment, s.replaces) == ("sandbox", "old")
    for name, status in (("ON_HOLD", "hold"), ("CANCELED", "active"), ("EXPIRED", "expired")):
        google.answer = (200, subscription(name))
        assert (await google.fetch("production", "tok")).status == status
    for answer, error in (
        ((200, subscription(product="other")), PurchaseInvalid),
        ((400, {}), PurchaseInvalid),
        ((400, {"error": {"message": "It does not match the package name."}}), WrongApp),
        ((410, {}), PurchaseGone),
        ((401, {}), StoreUnavailable),
        ((503, {}), StoreUnavailable),
        ((200, subscription("NEW_ONE")), StoreUnavailable),
    ):
        google.answer = answer
        with pytest.raises(error):
            await google.fetch("production", "tok")
    google.answer = (200, {})
    await google.acknowledge(PRODUCT, "tok")
    assert str(google.calls[-1].url).endswith(f"/subscriptions/{PRODUCT}/tokens/tok:acknowledge")


async def test_the_notification_addresses(google, apple, monkeypatch):
    seen, took = [], []

    async def failed(name, why):
        seen.append((name, why))

    async def worked(name):
        seen.append((name, None))

    async def refresh(session, store, environment, purchase_id, **more):
        took.append((store.name, purchase_id))
        if purchase_id == "down":
            raise StoreUnavailable("HTTP 500")
        if purchase_id == "bug":
            raise RuntimeError("the text may hold a token")

    monkeypatch.setattr(health, "failed", failed)
    monkeypatch.setattr(health, "worked", worked)
    monkeypatch.setattr(purchases, "refresh", refresh)
    monkeypatch.setattr(purchases, "stores", lambda: {"apple": apple, "google": google})
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as c:

        async def tell_google(token, authorization):
            note = {"notificationType": 2, "purchaseToken": token}
            r = await c.post(
                "/api/store/google/notifications",
                json=message(subscriptionNotification=note),
                headers={"Authorization": authorization},
            )
            return r.status_code

        async def tell_apple(payload):
            r = await c.post("/api/store/apple/notifications", json={"signedPayload": payload})
            return r.status_code

        assert await tell_google("tok", bearer(aud="x")) == 401
        assert await tell_apple("forged") == 400
        assert (took, seen) == ([], [])  # forged ones change nothing and raise no alert
        # The stores send in bursts, without a browser's headers: none is refused
        assert {await tell_google("tok", bearer()) for _ in range(40)} == {200}
        assert await tell_apple(notification(transaction())) == 200
        assert took[-1] == ("apple", "100")
        assert await tell_google("down", bearer()) == 503
        assert seen[-1] == ("google-notifications", "HTTP 500")
        assert await tell_google("bug", bearer()) == 503
        assert seen[-1] == ("google-notifications", "RuntimeError")
        big = await c.post("/api/store/apple/notifications", content=b"x" * 300_000)
        assert big.status_code == 413
        assert (await c.post("/api/store/apple/notifications", content=b"[]")).status_code == 400
