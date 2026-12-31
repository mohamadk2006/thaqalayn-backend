"""Plus bought in a store (docs/plus_api.md, section 6).

    POST /api/plus/purchases             (bearer) a purchase or a restore -> the user's plus
    GET  /api/plus/purchases             (bearer) the user's plus and subscriptions
    POST /api/store/apple/notifications  App Store Server Notifications V2
    POST /api/store/google/notifications Google Play, through a signed Pub/Sub push

The notification addresses have no rate limit: the stores send in bursts, and each message is
only believed for its signature. Nothing here logs a purchase, a token or a key.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
import uuid
from collections import deque

from fastapi import APIRouter, Body, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.account import signed_in
from app.api.errors import ApiError
from app.db import get_session
from app.schemas.store import PurchaseIn
from app.services import auth_service as auth
from app.services.store import health, plan_info, purchases
from app.services.store.state import (
    PurchaseGone,
    PurchaseInvalid,
    PurchaseUnknown,
    StoreUnavailable,
    WrongApp,
)

log = logging.getLogger(__name__)
router = APIRouter(tags=["plus"])

DETAILS = {
    "purchase_pending": "الدفع قيد المعالجة في المتجر، ويُفعَّل الاشتراك عند اكتماله.",
    "test_purchase": "هذه عملية شراء تجريبية ولا تُفعّل الاشتراك في هذا الحساب.",
    "purchase_on_other_account": "هذا الاشتراك مرتبط بحساب آخر. سجّل الدخول بالحساب الذي اشتريت به.",
    "purchase_invalid": "تعذّر التحقق من عملية الشراء.",
    "store_unavailable": "تعذّر الاتصال بالمتجر الآن، سنعيد المحاولة. لا تدفع مرة أخرى.",
}
PER_MINUTE = 10  # purchases sent by one user, in each worker process
MAX_NOTIFICATION = 256 * 1024
_sent: dict[uuid.UUID, deque] = {}


def refuse(status: int, code: str, retry_after: int | None = None) -> ApiError:
    return ApiError(status, code, retry_after=retry_after, detail=DETAILS[code])


def _not_too_often(user_id: uuid.UUID) -> None:
    now = time.monotonic()
    if len(_sent) > 5000:
        for other in [u for u, times in _sent.items() if now - times[-1] > 60]:
            del _sent[other]
    times = _sent.setdefault(user_id, deque(maxlen=PER_MINUTE))
    if len(times) == PER_MINUTE and now - times[0] < 60:
        raise ApiError(429, "rate_limited", retry_after=int(60 - (now - times[0])) + 1)
    times.append(now)


async def _answer(session: AsyncSession, user_id: uuid.UUID) -> dict:
    info = await plan_info.describe(session, user_id, dt.datetime.now(dt.UTC))
    return {
        "plan": info.plan,
        **info.fields(),
        "accountToken": str(user_id),
        "purchases": [
            {
                "store": p.store,
                "productId": p.product_id,
                "status": p.status,
                "expiresAt": p.expires_at.isoformat() if p.expires_at else None,
                "autoRenew": p.auto_renew,
            }
            for p in await purchases.of_user(session, user_id)
        ],
    }


@router.get("/plus/purchases")
async def my_purchases(
    who: auth.Caller = Depends(signed_in), session: AsyncSession = Depends(get_session)
):
    return await _answer(session, who.user.id)


@router.post("/plus/purchases")
async def send_purchase(
    body: PurchaseIn = Body(...),
    who: auth.Caller = Depends(signed_in),
    session: AsyncSession = Depends(get_session),
):
    user_id = who.user.id
    _not_too_often(user_id)
    store = purchases.stores().get(body.store)
    if store is None:
        raise refuse(503, "store_unavailable", 3600)
    proof = body.signedTransaction if body.store == "apple" else body.purchaseToken
    try:
        environment, purchase_id = store.submitted(proof)
        found = await purchases.refresh(session, store, environment, purchase_id, submitter=user_id)
    except (PurchaseInvalid, PurchaseUnknown) as exc:
        log.info("%s purchase refused: %s", body.store, exc or type(exc).__name__)
        if isinstance(exc, WrongApp):
            await health.refused(body.store, "a purchase for another app id", user_id)
        elif isinstance(exc, PurchaseUnknown) and not isinstance(exc, PurchaseGone):
            await health.refused(body.store, "a purchase the store does not know", user_id)
        raise refuse(422, "purchase_invalid") from None
    except StoreUnavailable as exc:
        await health.failed(f"{body.store}-purchases", str(exc))
        raise refuse(503, "store_unavailable", 60) from None
    await health.worked(f"{body.store}-purchases")
    if found.too_old:  # over for more than a year: nothing to save, the app can finish it
        return await _answer(session, user_id)
    if found.purchase is None:
        raise refuse(403, "test_purchase")
    if found.purchase.user_id != user_id:
        raise refuse(409, "purchase_on_other_account")
    answer = await _answer(session, user_id)
    if found.purchase.status == "pending":
        pending = {"code": "purchase_pending", "detail": DETAILS["purchase_pending"]}
        return JSONResponse({**pending, **answer}, status_code=202)
    return answer


async def _read(request: Request) -> dict:
    raw = b""
    async for part in request.stream():
        raw += part
        if len(raw) > MAX_NOTIFICATION:
            raise ApiError(413, "payload_too_large")
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise refuse(400, "purchase_invalid")
    return body


def _on(name: str):
    store = purchases.stores().get(name)
    if store is None:
        raise refuse(503, "store_unavailable", 3600)
    return store


@router.post("/store/apple/notifications", include_in_schema=False)
async def apple_notification(request: Request, session: AsyncSession = Depends(get_session)):
    store, body = _on("apple"), await _read(request)
    try:
        event = store.notification(str(body.get("signedPayload") or ""))
    except WrongApp:
        await health.failed("apple-notifications", "a notification for another app: check the ids")
        raise refuse(400, "purchase_invalid") from None
    except PurchaseInvalid as exc:
        log.info("apple notification refused: %s", exc)
        raise refuse(400, "purchase_invalid") from None
    return await _take(session, store, event)


@router.post("/store/google/notifications", include_in_schema=False)
async def google_notification(request: Request, session: AsyncSession = Depends(get_session)):
    store, body = _on("google"), await _read(request)
    try:
        event = await store.notification(request.headers.get("authorization"), body)
    except StoreUnavailable as exc:
        await health.failed("google-notifications", str(exc))
        raise refuse(503, "store_unavailable", 60) from None
    except WrongApp:
        await health.failed("google-notifications", "a notification for another app")
        raise refuse(400, "purchase_invalid") from None
    except PurchaseInvalid as exc:
        log.info("google notification refused: %s", exc)
        raise refuse(401, "purchase_invalid") from None
    return await _take(session, store, event)


async def _take(session: AsyncSession, store, event) -> Response:
    """200 once the change is saved; 503 makes the store send the message again."""
    name = f"{store.name}-notifications"
    if event is not None:
        try:
            await purchases.refresh(
                session, store, event.environment, event.purchase_id, event=event
            )
        except (PurchaseInvalid, PurchaseUnknown) as exc:
            # Genuine, but nothing to give plus for: sending it again would not help
            log.info("%s %s left out: %s", name, event.kind, exc or type(exc).__name__)
        except StoreUnavailable as exc:
            await health.failed(name, str(exc))
            raise refuse(503, "store_unavailable", 60) from None
        except Exception as exc:  # noqa: BLE001 -- its text may hold the purchase
            await session.rollback()
            await health.failed(name, type(exc).__name__)
            raise refuse(503, "store_unavailable", 60) from None
    await health.worked(name)
    return Response(status_code=200)
