"""The App Store. A purchase or a notification only names a subscription; what it is worth is
always asked from Apple's server API, so repeated, late or disordered messages do no harm."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import httpx
from appstoreserverlibrary.api_client import APIException, AsyncAppStoreServerAPIClient
from appstoreserverlibrary.models.AutoRenewStatus import AutoRenewStatus
from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.models.InAppOwnershipType import InAppOwnershipType
from appstoreserverlibrary.models.Status import Status
from appstoreserverlibrary.signed_data_verifier import (
    SignedDataVerifier,
    VerificationException,
    VerificationStatus,
)

from app.services.store.products import PRODUCTS
from app.services.store.settings import StoreSettings
from app.services.store.state import (
    Event,
    PurchaseInvalid,
    PurchaseUnknown,
    State,
    StoreUnavailable,
    WrongApp,
    as_uuid,
)

ROOT = Path(__file__).with_name("AppleRootCA-G3.cer")  # apple.com/certificateauthority
ENVIRONMENTS = {"production": Environment.PRODUCTION, "sandbox": Environment.SANDBOX}
STATUSES = {
    Status.ACTIVE: "active",
    Status.EXPIRED: "expired",
    Status.BILLING_RETRY: "hold",
    Status.BILLING_GRACE_PERIOD: "grace",
    Status.REVOKED: "revoked",
}


def when(ms: int | None) -> dt.datetime | None:
    return dt.datetime.fromtimestamp(ms / 1000, dt.UTC) if ms else None


class Apple:
    name = "apple"

    def __init__(self, settings: StoreSettings, roots: list[bytes] | None = None):
        self.settings = settings
        # No online certificate check: whatever a message says, the subscription's state is
        # then read from Apple's own server.
        self.verifiers = {
            name: SignedDataVerifier(
                roots or [ROOT.read_bytes()], False, env, settings.apple_bundle_id,
                settings.apple_app_id,
            )
            for name, env in ENVIRONMENTS.items()
        }  # fmt: skip

    def _client(self, environment: str) -> AsyncAppStoreServerAPIClient:
        s = self.settings
        key = s.apple_iap_key.get_secret_value().replace("\\n", "\n").encode()
        return AsyncAppStoreServerAPIClient(
            key, s.apple_iap_key_id, s.apple_iap_issuer_id, s.apple_bundle_id,
            ENVIRONMENTS[environment],
        )  # fmt: skip

    def _verify(self, method: str, signed: str):
        """(environment, decoded): genuine, for our app, from either environment."""
        wrong = None
        for name, verifier in self.verifiers.items():
            try:
                return name, getattr(verifier, method)(signed)
            except VerificationException as exc:
                if exc.status == VerificationStatus.INVALID_APP_IDENTIFIER:
                    wrong = exc
                elif exc.status != VerificationStatus.INVALID_ENVIRONMENT:
                    raise PurchaseInvalid(exc.status.name) from None
            except Exception as exc:  # noqa: BLE001 -- any text may be sent here
                raise PurchaseInvalid(type(exc).__name__) from None
        raise (WrongApp if wrong else PurchaseInvalid)("another app or environment")

    def submitted(self, signed_transaction: str) -> tuple[str, str]:
        """(environment, purchase id) of the transaction an app sends."""
        environment, tx = self._verify("verify_and_decode_transaction", signed_transaction)
        if tx.productId not in PRODUCTS or not tx.originalTransactionId:
            raise PurchaseInvalid("another product")
        return environment, tx.originalTransactionId

    def notification(self, signed_payload: str) -> Event | None:
        """None: genuine, but not about a subscription of ours (Apple's test message)."""
        environment, note = self._verify("verify_and_decode_notification", signed_payload)
        if not note.data or not note.data.signedTransactionInfo:
            return None
        _, tx = self._verify("verify_and_decode_transaction", note.data.signedTransactionInfo)
        if tx.productId not in PRODUCTS:
            return None
        kind = ".".join(x for x in (note.rawNotificationType, note.rawSubtype) if x)
        at = when(note.signedDate) or dt.datetime.now(dt.UTC)
        return Event(tx.originalTransactionId, environment, kind, at)

    async def _statuses(self, environment: str, purchase_id: str):
        client = self._client(environment)
        try:
            return await client.get_all_subscription_statuses(purchase_id)
        except APIException as exc:
            if exc.http_status_code == 404:
                raise PurchaseUnknown from None
            raise StoreUnavailable(f"Apple answered HTTP {exc.http_status_code}") from None
        except httpx.HTTPError as exc:
            raise StoreUnavailable(f"Apple: {type(exc).__name__}") from None
        finally:
            await client.async_close()

    async def fetch(self, environment: str, purchase_id: str) -> State:
        answer = await self._statuses(environment, purchase_id)
        item = next(
            (
                t
                for group in answer.data or []
                for t in group.lastTransactions or []
                if t.originalTransactionId == purchase_id
            ),
            None,
        )
        if item is None:
            raise PurchaseUnknown
        _, tx = self._verify("verify_and_decode_transaction", item.signedTransactionInfo)
        _, renewal = self._verify("verify_and_decode_renewal_info", item.signedRenewalInfo)
        if tx.productId not in PRODUCTS:
            raise PurchaseInvalid("another product")
        if tx.inAppOwnershipType == InAppOwnershipType.FAMILY_SHARED:
            raise PurchaseInvalid("shared by a family member")
        if item.status not in STATUSES:
            raise StoreUnavailable(f"Apple: unknown status {item.rawStatus}")
        return State(
            store="apple",
            environment=environment,
            product_id=tx.productId,
            purchase_id=purchase_id,
            status=STATUSES[item.status],
            expires_at=when(tx.expiresDate),
            auto_renew=renewal.autoRenewStatus == AutoRenewStatus.ON,
            grace_until=when(renewal.gracePeriodExpiresDate),
            period_start=when(tx.purchaseDate),
            revoked_at=when(tx.revocationDate),
            account=as_uuid(tx.appAccountToken),
            order=tx.transactionId,
        )
