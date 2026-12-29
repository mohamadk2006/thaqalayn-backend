"""What became of the sign-in emails after Cloudflare took them: delivered, bounced or refused
as spam, from its analytics (kept 31 days there). Totals only, no addresses.

Needs "Account Analytics: Read" on the token that sends the emails (CLOUDFLARE_EMAIL_TOKEN).
"""

from __future__ import annotations

import datetime as dt
import logging
import time

import httpx

from app.config import Settings

log = logging.getLogger(__name__)

URL = "https://api.cloudflare.com/client/v4/graphql"
DAYS = 7
KEEP_SECONDS = 600  # one answer serves this long, so an open page asks Cloudflare rarely
_QUERY = """
query ($account: string!, $since: Date!) {
  viewer { accounts(filter: {accountTag: $account}) {
    emailSendingAdaptiveGroups(filter: {date_geq: $since}, limit: 1000) {
      count dimensions { status errorCause isLastEvent }
    }
  } }
}"""
_kept: tuple[float, dict] | None = None


def summarise(rows: list[dict]) -> dict:
    """{"delivered", "bounced", "spam", "other", "causes": [{"cause", "n"}]}. An email can have
    several events; only its last one counts."""
    out = {"delivered": 0, "bounced": 0, "spam": 0, "other": 0}
    names = {"delivered": "delivered", "deliveryFailed": "bounced", "spamRejection": "spam"}
    causes: dict[str, int] = {}
    for r in rows:
        d, n = r["dimensions"], r["count"]
        if not d.get("isLastEvent", 1):
            continue
        name = names.get(d["status"], "other")
        out[name] += n
        if name in ("bounced", "spam") and d.get("errorCause"):
            causes[d["errorCause"]] = causes.get(d["errorCause"], 0) + n
    top = sorted(causes.items(), key=lambda c: -c[1])[:4]
    return {**out, "causes": [{"cause": c, "n": n} for c, n in top]}


async def _ask(settings: Settings) -> dict:
    since = dt.datetime.now(dt.UTC).date() - dt.timedelta(days=DAYS - 1)
    body = {
        "query": _QUERY,
        "variables": {"account": settings.cloudflare_account_id, "since": str(since)},
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                URL, json=body,
                headers={"authorization": f"Bearer {settings.cloudflare_email_token}"},
            )
        answer = r.json()
        if errors := answer.get("errors"):
            code = (errors[0].get("extensions") or {}).get("code")
            log.warning("Cloudflare email analytics: %s", str(errors[0].get("message"))[:200])
            refused = code == "authz" or r.status_code in (401, 403)
            return {"state": "no_permission" if refused else "failed"}
        accounts = answer["data"]["viewer"]["accounts"]
        rows = accounts[0]["emailSendingAdaptiveGroups"] if accounts else []
        return {"state": "ok", "days": DAYS, **summarise(rows)}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("Cloudflare email analytics failed: %s", type(exc).__name__)
        return {"state": "failed"}


async def delivery(settings: Settings) -> dict:
    global _kept
    if not (settings.cloudflare_account_id and settings.cloudflare_email_token):
        return {"state": "off"}
    if _kept is None or time.monotonic() - _kept[0] > KEEP_SECONDS:
        _kept = (time.monotonic(), await _ask(settings))
    return _kept[1]
