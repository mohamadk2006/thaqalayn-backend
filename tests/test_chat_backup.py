"""The paid backup model: when it is asked, what it is sent, and its monthly cap. No request
leaves the machine: Gemini and OpenAI are faked."""

import datetime as dt
import json

import pytest

from app.api.chat import chat_out
from app.config import Settings
from app.models.chat import ChatRequest
from app.services import chat_backup, chat_limits, chat_service

NOW = dt.datetime(2026, 12, 30, 12, tzinfo=dt.UTC)
PASSAGE = {
    "bookId": "1",
    "title": "الكافي",
    "sequence": 5,
    "page": "87",
    "text": "الصبر رأس الإيمان",
}
USAGE = {"prompt_tokens": 5000, "completion_tokens": 1000}


def settings(**changes) -> Settings:
    return Settings(
        **{"gemini_api_key": "g", "qdrant_api_key": "q", "openai_api_key": "o"} | changes
    )


def openai_reply(content, usage=USAGE):
    choice = {"message": {"content": content}, "finish_reason": "stop"}
    return 200, {"choices": [choice], "usage": usage}


@pytest.fixture
def web(monkeypatch):
    """Gemini refuses with `gemini`, OpenAI answers `openai`; the calls made are kept."""

    class Web:
        gemini = (429, "RESOURCE_EXHAUSTED")
        openai = openai_reply("الصبر رأس الإيمان [1].")
        calls = []

    Web.calls = []

    def post(url, body, headers, timeout):
        Web.calls.append((url, body, headers))
        return Web.openai if url == chat_backup.OPENAI_URL else Web.gemini

    monkeypatch.setattr(chat_service, "_post", post)
    return Web


def generate(s, passages=(PASSAGE,), on_text=None):
    result = chat_service.ChatResult(None, [], "error", "")
    chat_service._generate(s, "ما فضل الصبر؟", list(passages), result, on_text)
    return result


@pytest.mark.parametrize("refusal", [429, 503, 500, 0, 403])
def test_the_backup_answers_after_every_gemini_model_refused(web, refusal):
    web.gemini = (refusal, "no")
    result = generate(settings())
    assert result.status == "ok" and result.answer.endswith("[1].")
    assert [a["status"] for a in result.attempts] == [refusal] * 4 + [200]
    assert result.model == "gpt-6-luna" and result.error is None
    assert result.usage["promptTokenCount"] == 5000
    assert result.usage["costUsd"] == pytest.approx(
        0.001
    )  # 5000 x $0.10 + 1000 x $0.50, per million
    url, body, headers = web.calls[-1]
    assert headers == {"authorization": "Bearer o"} and body["store"] is False
    assert body["messages"][0]["content"] == chat_service.SYSTEM_PROMPT
    assert body["messages"][1]["content"].endswith(chat_backup.DETAIL)


def test_gemini_answering_costs_nothing(web):
    web.gemini = (200, {"candidates": [{"content": {"parts": [{"text": "جواب"}]}}]})
    assert generate(settings()).answer == "جواب"
    assert [url for url, *_ in web.calls if url == chat_backup.OPENAI_URL] == []


def test_without_a_key_or_past_the_cap_it_is_not_asked(web):
    for s in (settings(openai_api_key=""), chat_backup.allow(settings(), False)):
        result = generate(s)
        assert result.status == "rate_limited" and len(result.attempts) == 4
    assert not any(url == chat_backup.OPENAI_URL for url, *_ in web.calls)
    assert chat_backup.ready(settings(), 4.99) and not chat_backup.ready(settings(), 5.0)


def test_the_backup_refusing_too_is_busy_and_never_shows_the_key(web):
    web.openai = (401, "Incorrect API key provided: sk-proj-ab_c****XyZ.")
    result = generate(settings())
    assert result.status == "rate_limited"
    assert result.error.startswith("openai 401") and "XyZ" not in result.error


def test_the_rewrite_uses_it_too(web):
    web.openai = openai_reply('{"type": "content", "queries": ["فضل الصبر"], "keywords": []}')
    queries, _, _, info = chat_service._rewrite(settings(), "الصبر")
    assert queries == ["فضل الصبر"] and info["model"] == "gpt-6-luna"
    assert info["usage"]["costUsd"] > 0
    assert web.calls[-1][1]["response_format"] == {"type": "json_object"}


def test_a_list_of_books_is_not_asked_for_in_detail(web):
    generate(settings(), [{**PASSAGE, "kind": "book"}])
    assert chat_backup.DETAIL not in web.calls[-1][1]["messages"][1]["content"]


def streaming(monkeypatch, chunks):
    def lines(url, body, headers, timeout):
        if url != chat_backup.OPENAI_URL:
            raise chat_service.StreamError(429, "RESOURCE_EXHAUSTED")
        assert body["stream_options"] == {"include_usage": True}
        for chunk in chunks:
            yield "data: " + json.dumps(chunk)
        yield "data: [DONE]"

    monkeypatch.setattr(chat_service, "_stream_lines", lines)


def piece(text, finish=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}


def test_a_streamed_answer_arrives_piece_by_piece(monkeypatch):
    streaming(
        monkeypatch,
        [
            piece("الصبر "),
            piece("رأس الإيمان"),
            piece(None, "stop"),
            {"choices": [], "usage": USAGE},
        ],
    )
    sent = []
    result = generate(settings(), on_text=sent.append)
    assert sent == ["الصبر ", "رأس الإيمان"] and result.answer == "الصبر رأس الإيمان"
    assert result.finish_reason == "STOP" and result.usage["costUsd"] == pytest.approx(0.001)


def test_a_looping_stream_is_stopped_and_still_priced(monkeypatch):
    streaming(monkeypatch, [piece("لا جواب ")] + [piece("(الطبق ")] * 400)
    sent = []
    result = generate(settings(), on_text=sent.append)
    assert len(sent) < 20 and result.finish_reason == "REPETITION"
    assert result.usage["costUsd"] > 0


def test_more_questions_a_day_while_the_backup_is_on():
    def code(everyone, spent=0.0, **changes):
        c = chat_limits.Counts(day=0, minute=0, everyone=everyone, backup_spent=spent)
        return chat_limits.decide(c, settings(**changes), NOW, busy=False)

    assert code(450).code is None and code(450).backup
    assert code(750).code == "service_limit"
    assert code(450, spent=5.0).code == "service_limit"
    assert not code(0, spent=5.0).backup and code(0, spent=5.0).code is None
    assert code(450, openai_api_key="").code == "service_limit"


def test_a_plus_user_gets_what_they_left_unused():
    def verdict(day, six_days=0, plus=True, **changes):
        c = chat_limits.Counts(day=day, minute=0, everyone=0, six_days=six_days)
        c.plus_until, c.plus_this_month = (NOW, 1) if plus else (None, 0)
        v = chat_limits.decide(c, settings(**changes), NOW, busy=False)
        return v.code, v.limit, v.remaining, v.extra

    assert verdict(10) == (None, 50, 40, 50)  # shown as 50 until it is reached
    assert verdict(50) == (None, 100, 50, 0)
    assert verdict(99) == (None, 100, 1, 0)
    assert verdict(100) == ("daily_limit", 100, 0, 0)
    assert verdict(50, six_days=280) == (None, 70, 20, 0)  # 20 left unused
    assert verdict(49, six_days=450) == (None, 50, 1, 0)  # 50 are always theirs
    assert verdict(50, six_days=300) == ("daily_limit", 50, 0, 0)
    assert verdict(50, chat_plus_extra=0) == ("daily_limit", 50, 0, 0)
    assert verdict(10, plus=False) == ("daily_limit", 10, 0, 0)
    assert verdict(60, chat_plus_daily_limit=0)[0] is None  # 0 = no limit


def test_the_answer_to_the_50th_question_shows_the_extra():
    def quota(remaining, extra, limit=50):
        v = chat_limits.Verdict(None, limit=limit, remaining=remaining, reset_at=NOW, extra=extra)
        q = chat_out(chat_service.ChatResult("ج", [], "ok", "m"), 1, v).quota
        return q.limit, q.remaining

    assert quota(2, 50) == (50, 1) and quota(1, 50) == (100, 50)
    assert quota(1, 0) == (50, 0) and quota(0, 0, limit=0) == (0, 0)


def test_plus_has_a_budget_of_its_own():
    def verdict(spent, on_plus, plus=True):
        c = chat_limits.Counts(day=0, minute=0, everyone=9000, backup_spent=spent)
        c.plus_until, c.plus_this_month = (NOW, on_plus) if plus else (None, 0)
        return chat_limits.decide(c, settings(), NOW, busy=False)

    assert verdict(9.9, 4).backup and not verdict(10.0, 4).backup  # 4 users, 2.5 dollars each
    assert verdict(10.0, 4).code is None  # Gemini may still answer
    assert verdict(1.0, 0, plus=False).code == "service_limit"


async def test_the_month_s_cost_is_added_up_from_the_log(session):
    before = await chat_backup.spent(session, NOW)
    paid = {"costUsd": 0.5}
    for created, usage, rewrite in (
        (NOW, paid, {"usage": {"costUsd": 0.25}}),
        (NOW, {"totalTokenCount": 9}, {"usage": {}}),  # Gemini's
        (NOW, None, {"usage": {"costUsd": 0.125}}),
        (dt.datetime(2026, 11, 30, 23, tzinfo=dt.UTC), paid, None),  # last month
    ):
        session.add(
            ChatRequest(message="س", status="ok", created_at=created, usage=usage, rewrite=rewrite)
        )
    await session.flush()
    assert await chat_backup.spent(session, NOW) - before == pytest.approx(0.875)


def test_letters_of_another_script_are_dropped_from_an_arabic_answer(monkeypatch):
    chunks = [piece("المقصود: أ意"), piece("ُراد به الدولة. "), piece("Фин"), piece(".", "stop")]
    streaming(monkeypatch, chunks)
    got = []
    result = generate(settings(), on_text=got.append)
    assert "".join(got).strip() == result.answer == "المقصود: أُراد به الدولة. ."
    # someone who writes in that script is answered in it, and Latin letters always stay
    assert chat_service.drop_stray("Что такое терпение?", "Терпение") == "Терпение"
    assert chat_service.drop_stray("ما هو DNA؟", "الحمض DNA") == "الحمض DNA"


@pytest.mark.parametrize(
    ("message", "author", "kind"),
    [
        ("مؤلفات السيد علي السيستاني", "السيد علي السيستاني", "book"),
        ("ما هي كتب الشيخ المفيد في المكتبة؟", "الشيخ المفيد", "book"),
        ("مؤلفاته؟", "الشيخ المفيد", "book"),
        ("في كتب السيد صادق الروحاني", "السيد صادق الروحاني", "content"),  # a follow-up
        ("كتب الشيخ المفيد عن الغيبة ماذا تقول", "الشيخ المفيد", "content"),
        ("رأي الشيخ المفيد في الغيبة", "الشيخ المفيد", "content"),
    ],
)
def test_asking_only_for_someones_books_is_a_book_request(web, message, author, kind):
    said = {"type": "content", "queries": ["كتب"], "keywords": ["ك"], "authors": [author]}
    web.openai = openai_reply(json.dumps(said, ensure_ascii=False))
    _, keywords, named, info = chat_service._rewrite(settings(), message)
    assert info["type"] == kind and named["authors"] == [author]
    assert ("titleWords" in info and keywords == []) == (kind == "book")


def test_the_rewrite_is_told_how_many_books_there_are(web):
    web.openai = openai_reply('{"type": "help", "reply": "9145", "queries": [], "keywords": []}')
    chat_service._rewrite(settings(), "كم كتاب هنا؟", facts="\n\nthe library has 9145 books")
    assert web.calls[-1][1]["messages"][0]["content"].endswith("has 9145 books")


async def test_the_number_of_books_is_counted_once_an_hour(monkeypatch):
    from app import db

    monkeypatch.setattr(chat_service, "_facts", (0.0, ""))

    def down():
        raise RuntimeError("no database")

    with monkeypatch.context() as m:
        m.setattr(db, "get_sessionmaker", down)
        assert await chat_service.library_facts() == ""  # the question goes on without it
    monkeypatch.setattr(chat_service, "_facts", (chat_service.time.monotonic(), "kept"))
    monkeypatch.setattr(db, "get_sessionmaker", down)
    assert await chat_service.library_facts() == "kept"
