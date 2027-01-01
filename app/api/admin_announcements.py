"""/admin/announcements: the alerts the apps show when they are opened."""

from __future__ import annotations

import datetime as dt
from html import escape
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException

from app.api.admin import _msg, _render, _require_admin, _table
from app.api.errors import ApiError
from app.db import get_session
from app.models.announcement import PLATFORMS, Announcement
from app.services import announcements
from app.services.admin_stats import valid_tz
from app.services.auth_service import normalize_email

router = APIRouter(
    prefix="/admin/announcements", tags=["admin"], dependencies=[Depends(_require_admin)]
)
URL = "/admin/announcements"
PLATFORM_NAMES = {"ios": "آيفون", "android": "أندرويد", "web": "الموقع"}
DONE = {
    "test": "أُرسل إلى حساب التجربة فقط. بعد التأكد منه اضغط «نشر للجميع».",
    "live": "تم النشر: يظهر عند فتح التطبيق.",
    "stopped": "تم الإيقاف.",
    "again": "أُعيد نشر التنبيه: يظهر مرة أخرى عند فتح التطبيق، وأُوقف التنبيه السابق.",
    "saved": "تم الحفظ.",
}
# Dates are typed and shown in the browser's own time zone.
_SCRIPT = """<script>
document.querySelectorAll('time').forEach(t => t.textContent =
  new Date(t.dateTime).toLocaleString('ar-u-nu-latn', {dateStyle: 'medium', timeStyle: 'short'}));
const f = document.getElementById('new');
f.tz.value = Intl.DateTimeFormat().resolvedOptions().timeZone;
const show = () => {
  const update = f.kind.value === 'update';
  document.querySelectorAll('[data-for]').forEach(e => e.hidden = (e.dataset.for === 'update') !== update);
};
f.addEventListener('change', show); show();
</script>"""  # noqa: E501


def _boxes(chosen) -> str:
    return '<div class="chips">' + "".join(
        f'<label class="chip"><input type="checkbox" name="platforms" value="{p}"'
        f"{' checked' if p in chosen else ''}><span>{name}</span></label>"
        for p, name in PLATFORM_NAMES.items()
    ) + "</div>"  # fmt: skip


def _time(value: dt.datetime | None) -> str:
    if value is None:
        return "حتى إيقافه"
    return f'<time datetime="{value.isoformat()}">{value:%Y-%m-%d %H:%M}</time>'


def _state(a: Announcement, now: dt.datetime) -> str:
    if not a.active:
        return '<span class="tag">متوقف</span>'
    if a.ends_at and a.ends_at <= now:
        return '<span class="tag">انتهى</span>'
    if a.test_email:
        return f'<span class="tag warn">تجربة على {escape(a.test_email)}</span>'
    if a.starts_at > now:
        return '<span class="tag warn">لم يبدأ بعد</span>'
    return '<span class="tag good">يظهر الآن</span>'


def _button(a: Announcement, action: str, label: str, question: str) -> str:
    return (
        f'<form method="post" action="{URL}/{a.id}/{action}" '
        f"onsubmit=\"return confirm('{question}')\"><button>{label}</button></form> "
    )


def _row(a: Announcement, now: dt.datetime) -> list[str]:
    running = a.active and not (a.ends_at and a.ends_at <= now)
    buttons = ""
    if running and a.test_email:
        buttons += _button(a, "publish", "نشر للجميع", "نشر هذا التنبيه لجميع المستخدمين؟")
    if running:
        buttons += _button(a, "stop", "إيقاف", "إيقاف هذا التنبيه؟")
    # Not for one still to begin, nor a required update shown now: that comes at every opening
    if a.starts_at <= now and not (running and a.required):
        whom = "لحساب التجربة" if a.test_email else "لجميع المستخدمين، ومنهم من رآه من قبل"
        buttons += _button(
            a, "again", "إعادة نشر التنبيه", f"إظهار هذا التنبيه مرة أخرى {whom}؟"
        )
    extra = ""
    if a.kind == "update":
        extra = f"<small>للإصدارات الأقدم من {escape(a.below_version)}"
        extra += "، إلزامي</small>" if a.required else "</small>"
    if a.button_url:
        extra += f'<small dir="ltr">{escape(a.button_url)}</small>'
    return [
        f"<b>{escape(a.title)}</b><br>{escape(a.body)}{extra}",
        "تحديث" if a.kind == "update" else "رسالة",
        "، ".join(PLATFORM_NAMES[p] for p in a.platforms),
        _time(a.starts_at), _time(a.ends_at), _state(a, now), buttons,
    ]  # fmt: skip


def _form(v: dict) -> str:
    """The form of a new alert, with what was typed (`v`) when it was refused."""
    def field(name, label, attrs="", hint=""):
        return (
            f'<label class="f"><span>{label}</span>'
            f'<input name="{name}" value="{escape(v.get(name, ""))}" {attrs}>'
            f"{f'<small>{hint}</small>' if hint else ''}</label>"
        )

    kind = v.get("kind", "message")
    return (
        f'<form class="card" method="post" action="{URL}" id="new"><h2>تنبيه جديد</h2>'
        '<input type="hidden" name="tz"><div class="chips" role="group" aria-label="النوع">'
        + "".join(
            f'<label class="chip"><input type="radio" name="kind" value="{k}"'
            f'{" checked" if k == kind else ""}><span>{name}</span></label>'
            for k, name in (("message", "رسالة"), ("update", "طلب تحديث التطبيق"))
        )
        + "</div>"
        + field("title", "العنوان", 'required maxlength="120"')
        + '<label class="f"><span>النص</span><textarea name="body" rows="4"'
        f' maxlength="1000" required>{escape(v.get("body", ""))}</textarea></label>'
        + '<div class="two">'
        + field("button_url", "رابط الزر", 'type="url" dir="ltr" placeholder="https://"',
                "اختياري للرسالة. لطلب التحديث: رابط التطبيق في المتجر.")
        + field("button_text", "نص الزر", 'maxlength="40" placeholder="فتح"')
        + '</div><div class="f" role="group" aria-label="يظهر في"><span>يظهر في</span>'
        + _boxes(v.get("platforms", PLATFORMS)) + "</div>"
        + '<div class="card" data-for="update">'
        + field("below_version", "للإصدارات الأقدم من", 'dir="ltr" placeholder="1.1"',
                "لا يظهر لمن لديه هذا الإصدار أو أحدث. اختر منصة واحدة، فلكل متجر رقمه ورابطه.")
        + '<label class="sw"><span><b>إلزامي</b><small>لا يمكن إغلاقه ولا استعمال التطبيق قبل التحديث'
        '</small></span><input type="checkbox" role="switch" name="required" value="1"'
        f'{" checked" if v.get("required") else ""}></label></div><div class="two">'
        + field("starts", "يبدأ في", 'type="datetime-local"', "اتركه فارغاً ليبدأ الآن.")
        + field("ends", "ينتهي في", 'type="datetime-local"', "اتركه فارغاً ليبقى حتى توقفه.")
        + "</div>"
        + field("test_email", "تجربة على حساب واحد أولاً", 'type="email" dir="ltr"',
                "اكتب بريد حسابك ليظهر لك وحدك، ثم انشره للجميع. اتركه فارغاً للنشر مباشرة.")
        + '<button class="main">حفظ ونشر</button></form>'
    )  # fmt: skip


async def _page(
    session: AsyncSession, message: str = "", values: dict | None = None, status: int = 200
) -> HTMLResponse:
    now = await session.scalar(select(func.now()))
    rows = (
        await session.scalars(
            select(Announcement)
            .where(Announcement.kind != "new_books")
            .order_by(Announcement.id.desc())
            .limit(50)
        )
    ).all()
    auto = await session.scalar(select(Announcement).where(Announcement.kind == "new_books"))
    recent = await announcements.works_added(session, now - announcements.NEW_BOOKS_BACK, now)
    listed = "".join(
        f"<li>{escape(w.title)}{f' — {escape(w.author)}' if w.author else ''}</li>"
        for w in recent[:5]
    )
    more = f"<li>… و{recent[0].total - 5} غيرها</li>" if recent and recent[0].total > 5 else ""
    body = (
        f"<h1>الإعلانات</h1>{message}"
        '<p class="muted">تنبيهات تظهر داخل التطبيق عند فتحه، مرة واحدة لكل مستخدم. '
        "تظهر فقط في إصدارات التطبيق التي تدعمها.</p>"
        f"{_form(values or {})}"
        f'<form class="card" method="post" action="{URL}/new-books">'
        "<h2>تنبيه الكتب الجديدة (تلقائي)</h2>"
        '<label class="sw"><span><b>مفعّل</b><small>عند إضافة كتب يظهر لكل مستخدم ما أُضيف منذ آخر '
        "تنبيه رآه، مرة في اليوم على الأكثر.</small></span>"
        '<input type="checkbox" role="switch" name="active" value="1"'
        f"{' checked' if auto and auto.active else ''}></label>"
        '<div class="f" role="group" aria-label="يظهر في"><span>يظهر في</span>'
        f"{_boxes(auto.platforms if auto else ())}</div>"
        f"<div><p>أُضيف في آخر 30 يوماً: {recent[0].total if recent else 0}</p>"
        f'<ul class="plain">{listed}{more}</ul></div>'
        '<button class="main">حفظ</button></form>'
        '<div class="card"><h2>التنبيهات السابقة</h2>'
        + _table(
            ["التنبيه", "النوع", "يظهر في", "يبدأ", "ينتهي", "الحالة", ""],
            [_row(a, now) for a in rows],
            "لا توجد تنبيهات بعد.",
        )
        + f"</div>{_SCRIPT}"
    )
    answer = _render("الإعلانات", body, "announcements")
    answer.status_code = status
    return answer


def _back(done: str) -> RedirectResponse:
    return RedirectResponse(f"{URL}?done={done}", status_code=303)


@router.get("", response_class=HTMLResponse)
async def page(done: str = "", session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    return await _page(session, _msg(DONE[done], True) if done in DONE else "")


def _when(value: str, tz: str) -> dt.datetime | None:
    if not value:
        return None
    return dt.datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(tz))


def _checked(v: dict, tz: str) -> Announcement:
    """The alert of the form; ValueError with what is wrong, in Arabic."""
    title, body, url = v["title"].strip(), v["body"].strip(), v["button_url"].strip()
    if not title or not body:
        raise ValueError("اكتب العنوان والنص.")
    if not v["platforms"]:
        raise ValueError("اختر أين يظهر التنبيه.")
    if url and (urlsplit(url).scheme != "https" or not urlsplit(url).netloc):
        raise ValueError("يجب أن يبدأ الرابط بـ https://")
    below = None
    if v["kind"] == "update":
        below = v["below_version"].strip()
        if announcements.version_key(below) is None:
            raise ValueError("اكتب رقم الإصدار مثل 1.1")
        if not url:
            raise ValueError("اكتب رابط التطبيق في المتجر.")
        if len(v["platforms"]) != 1 or v["platforms"] == ["web"]:
            raise ValueError("اختر آيفون أو أندرويد فقط لطلب التحديث.")
    try:
        starts, ends = _when(v["starts"], tz), _when(v["ends"], tz)
    except ValueError:
        raise ValueError("التاريخ غير صحيح.") from None
    if ends and ends <= (starts or dt.datetime.now(dt.UTC)):
        raise ValueError("يجب أن يكون وقت الانتهاء بعد وقت البدء وفي المستقبل.")
    try:
        email = normalize_email(v["test_email"]) if v["test_email"].strip() else None
    except ApiError:
        raise ValueError("بريد التجربة غير صحيح.") from None
    default = "تحديث" if below else "فتح"
    return Announcement(
        kind=v["kind"], title=title, body=body, button_url=url or None,
        button_text=(v["button_text"].strip() or default) if url else None,
        platforms=v["platforms"], below_version=below, required=bool(below and v["required"]),
        test_email=email, starts_at=starts or dt.datetime.now(dt.UTC), ends_at=ends,
    )  # fmt: skip


@router.post("", response_class=HTMLResponse)
async def create(
    kind: Literal["message", "update"] = Form("message"),
    title: str = Form("", max_length=120),
    body: str = Form("", max_length=1000),
    button_url: str = Form("", max_length=500),
    button_text: str = Form("", max_length=40),
    platforms: list[Literal["ios", "android", "web"]] = Form(default_factory=list),  # noqa: B008
    below_version: str = Form("", max_length=32),
    required: bool = Form(False),
    starts: str = Form("", max_length=32),
    ends: str = Form("", max_length=32),
    test_email: str = Form("", max_length=320),
    tz: str = Form("", max_length=64),
    session: AsyncSession = Depends(get_session),
):
    values = {
        "kind": kind, "title": title, "body": body, "button_url": button_url,
        "button_text": button_text, "platforms": platforms, "below_version": below_version,
        "required": required, "starts": starts, "ends": ends, "test_email": test_email,
    }  # fmt: skip
    try:
        row = _checked(values, valid_tz(tz))
    except ValueError as e:
        return await _page(session, _msg(str(e), False), values, status=422)
    session.add(row)
    test = row.test_email is not None
    await session.commit()
    return _back("test" if test else "live")


@router.post("/new-books")
async def set_new_books(
    active: bool = Form(False),
    platforms: list[Literal["ios", "android", "web"]] = Form(default_factory=list),  # noqa: B008
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    await session.execute(
        update(Announcement)
        .where(Announcement.kind == "new_books")
        .values(active=active, platforms=platforms)
    )
    await session.commit()
    return _back("saved")


async def _change(session: AsyncSession, id_: int, **values) -> None:
    done = await session.execute(
        update(Announcement)
        .where(Announcement.id == id_, Announcement.kind != "new_books")
        .values(**values)
    )
    if not done.rowcount:
        raise HTTPException(404, "Unknown announcement")
    await session.commit()


@router.post("/{id_}/publish")
async def publish(id_: int, session: AsyncSession = Depends(get_session)) -> RedirectResponse:
    await _change(session, id_, test_email=None)
    return _back("live")


@router.post("/{id_}/stop")
async def stop(id_: int, session: AsyncSession = Depends(get_session)) -> RedirectResponse:
    await _change(session, id_, active=False)
    return _back("stopped")


@router.post("/{id_}/again")
async def again(id_: int, session: AsyncSession = Depends(get_session)) -> RedirectResponse:
    """The same alert as a new one, from now and for as long as before. The apps remember the ids
    they have shown, so only a new id is shown again; the old alert stops."""
    old = await session.scalar(
        select(Announcement)
        .where(Announcement.id == id_, Announcement.kind != "new_books")
        .with_for_update()
    )
    if old is None:
        raise HTTPException(404, "Unknown announcement")
    now = dt.datetime.now(dt.UTC)
    session.add(
        Announcement(
            kind=old.kind, title=old.title, body=old.body, button_text=old.button_text,
            button_url=old.button_url, platforms=old.platforms, below_version=old.below_version,
            required=old.required, test_email=old.test_email, starts_at=now,
            ends_at=now + (old.ends_at - old.starts_at) if old.ends_at else None,
        )
    )  # fmt: skip
    old.active = False
    await session.commit()
    return _back("again")
