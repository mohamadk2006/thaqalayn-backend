"""The /admin panel and the workbench refuse cross-site form posts (CSRF) and lock out an
address after too many wrong logins (app/services/admin_guard.py)."""
import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from starlette.exceptions import HTTPException

from app.api import admin
from app.config import get_settings
from app.main import create_app
from app.services import admin_guard


def _request(method, headers):
    scope = {"type": "http", "method": method, "path": "/admin/x", "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    return Request(scope)


@pytest.mark.parametrize("headers", [
    {"host": "api.example.org", "origin": "https://api.example.org"},
    {"host": "api.example.org", "referer": "https://api.example.org/admin/books/1"},
    {"host": "api.example.org"},  # no browser headers: a script, not a cross-site form
])
def test_same_site_posts_pass(headers):
    admin_guard.check_same_origin(_request("POST", headers))


@pytest.mark.parametrize("headers", [
    {"host": "api.example.org", "origin": "https://evil.example"},
    {"host": "api.example.org", "origin": "null"},
    {"host": "api.example.org", "referer": "https://evil.example/page"},
    {"host": "api.example.org", "origin": "https://api.example.org.evil.example"},
])
def test_cross_site_posts_are_refused(headers):
    with pytest.raises(HTTPException) as e:
        admin_guard.check_same_origin(_request("POST", headers))
    assert e.value.status_code == 403


def test_reading_is_never_refused():
    admin_guard.check_same_origin(_request("GET", {"host": "a.org", "origin": "https://evil.example"}))


def test_lockout_after_too_many_wrong_logins_then_released():
    t = [0.0]
    guard = admin_guard.LoginGuard(allowed=3, window=60, clock=lambda: t[0])
    for _ in range(3):
        guard.check("198.51.100.1")
        guard.failed("198.51.100.1")
    with pytest.raises(HTTPException) as e:
        guard.check("198.51.100.1")
    assert e.value.status_code == 429 and int(e.value.headers["Retry-After"]) > 0
    guard.check("198.51.100.2")  # other addresses are not affected
    t[0] = 61
    guard.check("198.51.100.1")  # the window has passed


@pytest.fixture
async def panel(monkeypatch):
    monkeypatch.setattr(admin, "_logins", admin_guard.LoginGuard(allowed=3))
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_admin_panel_refuses_a_cross_site_post(panel):
    s = get_settings()
    r = await panel.post("/admin/categories/move", data={"subject_id": "1", "direction": "up"},
                         auth=(s.admin_username, s.admin_password),
                         headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


async def test_admin_panel_locks_out_password_guessing(panel):
    s = get_settings()
    for _ in range(3):
        assert (await panel.get("/admin", auth=(s.admin_username, "wrong"))).status_code == 401
    r = await panel.get("/admin", auth=(s.admin_username, s.admin_password))
    assert r.status_code == 429  # even the right password, until the window passes


async def test_admin_upload_is_size_limited(monkeypatch, panel):
    monkeypatch.setattr(admin, "MAX_UPLOAD_BYTES", 10)
    s = get_settings()
    r = await panel.post("/admin/books/new/json", files={"file": ("b.json", b"x" * 11)},
                         auth=(s.admin_username, s.admin_password))
    assert r.status_code == 413


async def test_api_docs_can_be_switched_off(monkeypatch):
    settings = get_settings().model_copy(update={"api_docs": False})
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await c.get(path)).status_code == 404
