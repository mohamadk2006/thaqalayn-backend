"""Google Play. As with Apple, a notification only says which purchase changed: its state is
always read from Google. Purchases not acknowledged within three days are refunded by Google;
the server does it, after the purchase is saved (purchases.py)."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import time
from urllib.parse import quote

import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token, service_account

from app.services.store.products import PRODUCTS
from app.services.store.settings import StoreSettings
from app.services.store.state import (
    Event,
    PurchaseGone,
    PurchaseInvalid,
    PurchaseUnknown,
    State,
    StoreUnavailable,
    WrongApp,
    as_uuid,
)

API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
SCOPE = "https://www.googleapis.com/auth/androidpublisher"
STATUSES = {
    "SUBSCRIPTION_STATE_PENDING": "pending",
    "SUBSCRIPTION_STATE_ACTIVE": "active",
    "SUBSCRIPTION_STATE_CANCELED": "active",  # paid until its end; auto-renew is off
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD": "grace",
    "SUBSCRIPTION_STATE_ON_HOLD": "hold",
    "SUBSCRIPTION_STATE_PAUSED": "paused",
    "SUBSCRIPTION_STATE_EXPIRED": "expired",
    "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED": "expired",
}
KINDS = {
    1: "RECOVERED", 2: "RENEWED", 3: "CANCELED", 4: "PURCHASED", 5: "ON_HOLD",
    6: "IN_GRACE_PERIOD", 7: "RESTARTED", 9: "DEFERRED", 10: "PAUSED",
    11: "PAUSE_SCHEDULE_CHANGED", 12: "REVOKED", 13: "EXPIRED",
}  # fmt: skip
REVOKED = 12


def when(text: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


class _KeepKeys:
    """Google's public keys, read once an hour instead of for every notification."""

    def __init__(self):
        self.request, self.kept = google_requests.Request(), {}

    def __call__(self, url, method="GET", **more):
        at, answer = self.kept.get(url, (0, None))
        if answer is None or time.monotonic() - at > 3600:
            answer = self.request(url, method=method, timeout=15)
            if answer.status == 200:
                self.kept[url] = (time.monotonic(), answer)
        return answer


class Google:
    name = "google"

    def __init__(self, settings: StoreSettings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings, self.transport = settings, transport
        self.keys = _KeepKeys()
        self._credentials = None
        self._lock = asyncio.Lock()

    async def _token(self) -> str:
        async with self._lock:
            try:
                if self._credentials is None:
                    info = json.loads(self.settings.google_play_service_account.get_secret_value())
                    self._credentials = service_account.Credentials.from_service_account_info(
                        info, scopes=[SCOPE]
                    )
                if not self._credentials.valid:
                    await asyncio.to_thread(self._credentials.refresh, google_requests.Request())
            except (GoogleAuthError, ValueError) as exc:
                raise StoreUnavailable(f"Google sign-in: {type(exc).__name__}") from None
            return self._credentials.token

    async def _call(self, method: str, path: str, **more) -> httpx.Response:
        headers = {"Authorization": f"Bearer {await self._token()}"}
        url = f"{API}/{quote(self.settings.google_play_package, safe='')}/purchases/{path}"
        try:
            async with httpx.AsyncClient(timeout=20, transport=self.transport) as client:
                answer = await client.request(method, url, headers=headers, **more)
        except httpx.HTTPError as exc:
            raise StoreUnavailable(f"Google: {type(exc).__name__}") from None
        if answer.status_code == 410:
            raise PurchaseGone
        if answer.status_code == 404:
            raise PurchaseUnknown
        if answer.status_code == 400:
            # Google documents no code for another app's token: only its text can tell
            if "packagename" in answer.text.lower().replace(" ", ""):
                raise WrongApp("another app")
            raise PurchaseInvalid("Google refused the purchase token")
        if answer.status_code >= 300:
            raise StoreUnavailable(f"Google answered HTTP {answer.status_code}")
        return answer

    def submitted(self, purchase_token: str) -> tuple[str, str]:
        return "production", purchase_token  # fetch() says whether it is a test

    async def fetch(self, environment: str, purchase_id: str) -> State:
        """Asked under our own package name: another app's token is not found."""
        got = (
            await self._call("GET", f"subscriptionsv2/tokens/{quote(purchase_id, safe='')}")
        ).json()
        line = next((x for x in got.get("lineItems") or [] if x.get("productId") in PRODUCTS), None)
        if line is None:
            raise PurchaseInvalid("another product")
        status = STATUSES.get(got.get("subscriptionState"))
        if status is None:
            raise StoreUnavailable(f"Google: unknown state {got.get('subscriptionState')}")
        # A subscription taken up again from the Play Store page names the account of the old one
        outside = got.get("outOfAppPurchaseContext") or {}
        ids = got.get("externalAccountIdentifiers") or {}
        old = outside.get("expiredExternalAccountIdentifiers") or {}
        account = ids.get("obfuscatedExternalAccountId") or old.get("obfuscatedExternalAccountId")
        plan = line.get("autoRenewingPlan") or {}
        return State(
            store="google",
            environment="sandbox" if "testPurchase" in got else "production",
            product_id=line["productId"],
            purchase_id=purchase_id,
            status=status,
            expires_at=when(line.get("expiryTime")),
            auto_renew=bool(plan.get("autoRenewEnabled")),
            account=as_uuid(account),
            order=line.get("latestSuccessfulOrderId"),
            replaces=got.get("linkedPurchaseToken") or outside.get("expiredPurchaseToken"),
            acknowledged=got.get("acknowledgementState") != "ACKNOWLEDGEMENT_STATE_PENDING",
        )

    async def acknowledge(self, product_id: str, purchase_id: str) -> None:
        path = f"subscriptions/{product_id}/tokens/{quote(purchase_id, safe='')}:acknowledge"
        await self._call("POST", path, json={})

    async def notification(self, authorization: str | None, body: dict) -> Event | None:
        """The Pub/Sub message, once its signature is Google's and its sender ours."""
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise PurchaseInvalid("no signature")
        s = self.settings
        try:
            claims = await asyncio.to_thread(
                id_token.verify_oauth2_token, token, self.keys, s.google_push_audience, 10
            )
        except GoogleAuthError as exc:
            if "certificates" in str(exc):
                raise StoreUnavailable("Google's public keys cannot be read") from None
            raise PurchaseInvalid("bad signature") from None
        except ValueError:
            raise PurchaseInvalid("bad signature") from None
        except Exception as exc:  # noqa: BLE001 -- the network, while reading the keys
            raise StoreUnavailable(f"Google's public keys: {type(exc).__name__}") from None
        verified = str(claims.get("email_verified")).lower() == "true"
        if not verified or claims.get("email") != s.google_push_account:
            raise PurchaseInvalid("another sender")
        try:
            note = json.loads(base64.b64decode(body["message"]["data"]))
            at = dt.datetime.fromtimestamp(int(note["eventTimeMillis"]) / 1000, dt.UTC)
        except (KeyError, TypeError, ValueError):
            raise PurchaseInvalid("unreadable") from None
        if note.get("packageName") != s.google_play_package:
            raise WrongApp("another app")
        if sub := note.get("subscriptionNotification"):
            number = sub.get("notificationType")
            kind = KINDS.get(number, str(number))
            return Event(sub["purchaseToken"], "production", kind, at, refund=number == REVOKED)
        voided = note.get("voidedPurchaseNotification")
        if voided and voided.get("productType") == 1:
            return Event(
                voided["purchaseToken"], "production", "VOIDED", at, True, voided.get("orderId")
            )
        return None  # a test message, or not about a subscription
