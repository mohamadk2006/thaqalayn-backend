"""/admin/plans: who has the plus plan; giving it by hand to an account, and taking it back."""

from __future__ import annotations

import uuid
from html import escape

from fastapi import APIRouter, Depends, Form
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin import _OPTIONAL, _msg, _render, _require_admin, _table
from app.api.errors import ApiError
from app.db import get_session
from app.services import plans
from app.services.auth_service import normalize_email

router = APIRouter(
    prefix="/admin/plans", tags=["admin"], dependencies=[Depends(_require_admin)]
)
SOURCES = {"manual": "يدوي", "apple": "Apple", "google": "Google"}


async def _page(session: AsyncSession, message: str = "") -> HTMLResponse:
    rows = await plans.holders(session)
    take_back = (
        '<form method="post" action="/admin/plans/{id}/take-back" '
        "onsubmit=\"return confirm('إلغاء الاشتراك اليدوي؟')\"><button>إلغاء</button></form>"
    )
    table = _table(
        ["الحساب", "ينتهي في", "المصدر", "ملاحظة", ""],
        [
            [
                f'<span dir="ltr">{escape(r.email)}</span>',
                f"{r.ends_at:%Y-%m-%d}",
                escape("، ".join(SOURCES[s] for s in r.sources)),
                escape(r.note or ""),
                take_back.format(id=r.user_id) if "manual" in r.sources else "",
            ]
            for r in rows
        ],
        "لا يوجد مشتركون بعد.",
    )
    return _render(
        "الاشتراكات",
        f"<h1>مشتركو بلس ({len(rows)})</h1>{message}"
        '<form class="card" method="post" action="/admin/plans"><h2>منح بلس لحساب</h2>'
        '<label class="f"><span>البريد الإلكتروني للحساب</span>'
        '<input name="email" type="email" required dir="ltr"></label>'
        '<div class="two"><label class="f"><span>عدد الأيام</span>'
        '<input name="days" type="number" min="1" max="366" value="30" required></label>'
        f'<label class="f"><span>ملاحظة {_OPTIONAL}</span><input name="note" maxlength="200"></label></div>'
        '<button class="main">منح بلس</button></form>'
        f'<div class="card"><h2>المشتركون</h2>{table}</div>',
        "plans",
    )


@router.get("", response_class=HTMLResponse)
async def page(session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    return await _page(session)


@router.post("", response_class=HTMLResponse)
async def give(
    email: str = Form(..., max_length=320),
    days: int = Form(..., ge=1, le=366),
    note: str = Form("", max_length=200),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    try:
        grant = await plans.give(session, normalize_email(email), days, note.strip())
    except ApiError:
        grant = None
    if grant is None:
        return await _page(session, _msg("لا يوجد حساب بهذا البريد: يجب أن يسجّل الدخول أولاً.", False))
    return await _page(session, _msg(f"تم منح بلس حتى {grant.ends_at:%Y-%m-%d}.", True))


@router.post("/{user_id}/take-back", response_class=HTMLResponse)
async def take_back(
    user_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> HTMLResponse:
    await plans.take_back(session, user_id)
    return await _page(session, _msg("تم إلغاء الاشتراك اليدوي.", True))
