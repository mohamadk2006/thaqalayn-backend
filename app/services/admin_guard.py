"""Two guards for the HTTP-Basic tools (the /admin panel and the conversion workbench).

- Cross-site requests (CSRF): the browser re-sends a Basic login by itself, so a page on
  another site could post a hidden form to /admin while the admin is signed in. Every
  request that changes something must come from a page on the same host: its Origin (or,
  failing that, its Referer) must name this host. Requests with neither header (scripts,
  tests) are not browser forms and pass.
- Password guessing: after FAILS_ALLOWED wrong logins from one address within WINDOW the
  address is refused (429) until the window has passed, even with the right password.
  Kept in memory per process: a restart forgets it, which is fine for a lockout.
"""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from fastapi import Request
from starlette.exceptions import HTTPException

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
FAILS_ALLOWED = 10
WINDOW = 15 * 60  # seconds


def client_ip(request: Request) -> str | None:
    """The caller's address: the last one the server's proxy (Traefik) added to
    X-Forwarded-For (earlier entries can be forged by anyone)."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip() or None
    return request.client.host if request.client else None


def check_same_origin(request: Request) -> None:
    """403 when a request that changes something was sent by a page on another site."""
    if request.method in SAFE_METHODS:
        return
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return
    host = request.headers.get("host", "").lower()
    if source == "null" or urlsplit(source).netloc.lower() != host:
        raise HTTPException(403, "Cross-site request refused")


class LoginGuard:
    """Counts wrong logins per address; refuses an address that made too many."""

    def __init__(self, allowed: int = FAILS_ALLOWED, window: float = WINDOW, clock=time.monotonic):
        self.allowed, self.window, self.clock = allowed, window, clock
        self._fails: dict[str, list[float]] = {}

    def _recent(self, ip: str) -> list[float]:
        cutoff = self.clock() - self.window
        fails = [t for t in self._fails.get(ip, []) if t > cutoff]
        if fails:
            self._fails[ip] = fails
        else:
            self._fails.pop(ip, None)
        return fails

    def check(self, ip: str | None) -> None:
        """429 while the address is locked out."""
        fails = self._recent(ip or "unknown")
        if len(fails) >= self.allowed:
            wait = int(fails[0] + self.window - self.clock()) + 1
            raise HTTPException(429, "Too many wrong logins, try again later",
                                headers={"Retry-After": str(max(wait, 1))})

    def failed(self, ip: str | None) -> None:
        ip = ip or "unknown"
        self._recent(ip)
        self._fails.setdefault(ip, []).append(self.clock())
        if len(self._fails) > 10_000:  # a flood of addresses: forget the oldest
            for old in list(self._fails)[:5_000]:
                del self._fails[old]
