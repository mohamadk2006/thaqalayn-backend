"""The admin picture of the chatbot (/admin/chat): login, the path read from each logged
question, what one question was given at each step, and never who asked or the text of a chat
its user deleted. Real database; rows are removed."""

import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.db import get_sessionmaker
from app.main import create_app
from app.models.chat import ChatPrompt
from app.services import chat_history, chat_service
from app.services.chat_flow import trace

QUESTION = "سؤال سري في مسار المحادثة"
ROW = dict.fromkeys(
    "id created_at error model attempts embed_ms search_ms word_ms llm_ms total_ms rewrite_ms "
    "type understood asked rewrite_model hits".split()
) | {"feature": "question", "status": "ok", "ready": False, "cited": False, "words_cut": False,
     "sources": 0, "cost": 0.0}  # fmt: skip
UNDERSTOOD = {"asked": [{"model": "small", "status": 200}], "rewrite_ms": 900}
ANSWERED = {"attempts": [{"model": "big", "status": 200, "ms": 4000}], "model": "big"}
SEARCHED = {"type": "content", "embed_ms": 200, "search_ms": 300, "sources": 12}


def path(**row):
    t = trace(ROW | UNDERSTOOD | row)
    return [s["node"] for s in t["steps"]], t


@pytest.mark.parametrize("row, nodes", [
    (SEARCHED | ANSWERED | {"word_ms": 50}, "content meaning words merge answer reply"),
    (SEARCHED | ANSWERED, "content meaning merge answer reply"),
    ({"type": "book", "search_ms": 40, "sources": 5} | ANSWERED, "book answer reply"),
    ({"type": "book", "search_ms": 40}, "book reply"),  # no such book: told without a model
    ({"type": "talk", "sources": 9} | ANSWERED, "talk answer reply"),
    ({"type": "help", "ready": True}, "ready reply"),
    ({"type": "content", "cited": True, "sources": 3} | ANSWERED, "page answer reply"),
    (SEARCHED | ANSWERED | {"cited": True}, "page meaning merge answer reply"),
])  # fmt: skip
def test_each_kind_of_question_takes_its_path(row, nodes):
    assert path(**row)[0] == ["ask", "gate", "understand", *nodes.split()]


def test_an_open_page_skips_the_understanding_step():
    t = trace(ROW | ANSWERED | {"feature": "explain", "sources": 1})
    assert t["edges"] == ["ask>gate", "gate>page", "page>answer", "answer>reply"]


def test_a_question_not_understood_is_still_searched():
    nodes, t = path(**SEARCHED | ANSWERED | {"type": None})
    assert "meaning" in nodes and not t["steps"][2]["ok"]


@pytest.mark.parametrize("row, reason, edge", [
    ({"type": "content", "status": "error", "error": "RuntimeError: embedder 0: URLError"},
     "search", "meaning>failed"),
    ({"type": "content", "status": "error", "embed_ms": 90, "word_ms": None,
      "error": "RuntimeError: qdrant 0: TimeoutError: timed out"}, "search", "meaning>failed"),
    (SEARCHED | {"status": "rate_limited", "attempts": [{"model": "big", "status": 429}]},
     "quota", "answer>failed"),
    (SEARCHED | {"status": "rate_limited", "attempts": [{"model": "big", "status": 503}]},
     "busy", "answer>failed"),
    (SEARCHED | {"status": "error", "attempts": [{"model": "big", "status": 0}],
                 "error": "gemini 0: TimeoutError: The read operation timed out"},
     "timeout", "answer>failed"),
    (SEARCHED | {"status": "no_results", "sources": 0}, "nothing", "meaning>failed"),
])  # fmt: skip
def test_a_failure_is_shown_where_it_happened(row, reason, edge):
    t = path(**row)[1]
    assert (t["reason"], t["edges"][-1]) == (reason, edge)


async def _clean():
    async with get_sessionmaker()() as s:
        await s.execute(text("DELETE FROM chat_requests WHERE message = :q"), {"q": QUESTION})
        await s.commit()


async def _add(**row):
    row = {"message": QUESTION, "answer": QUESTION, "who": "u:secret-person", "status": "ok"} | row
    values = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in row.items()}
    marks = [f"CAST(:{k} AS jsonb)" if isinstance(row[k], (dict, list)) else f":{k}" for k in row]
    async with get_sessionmaker()() as s:
        sql = f"INSERT INTO chat_requests ({', '.join(row)}) VALUES ({', '.join(marks)})"
        await s.execute(text(sql), values)
        await s.commit()


@pytest.fixture
async def admin():
    await _clean()
    s = get_settings()
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test",
        auth=(s.admin_username, s.admin_password),
    ) as c:
        yield c
    await _clean()


@pytest.mark.parametrize("url", ["/admin/chat", "/admin/chat/data", "/admin/chat/chats"])
async def test_requires_the_admin_login_and_is_never_stored(admin, url):
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        assert (await c.get(url)).status_code == 401
    r = await admin.get(url)
    assert (r.status_code, r.headers["cache-control"]) == (200, "no-store")


async def test_counts_models_and_cost_and_never_who_asked(admin):
    before = (await admin.get("/admin/chat/data")).json()
    model = get_settings().gemini_chat_model
    await _add(
        rewrite={"type": "content", "status": 200, "queries": [QUESTION], "ms": 800,
                 "attempts": [{"model": "small", "status": 200}], "usage": {"costUsd": 0.001}},
        rewrite_ms=800, embed_ms=100, search_ms=200, llm_ms=5000, total_ms=6500, model="paid",
        attempts=[{"model": model, "status": 429, "ms": 90},
                  {"model": "paid", "status": 200, "ms": 4900}],
        sources=[{"bookId": 1}], usage={"costUsd": 0.002},
        word_search={"keywords": [QUESTION], "hits": 3, "ms": 40, "timedOut": [QUESTION]},
        word_ms=40,
    )  # fmt: skip
    await _add(status="rate_limited", attempts=[{"model": model, "status": 429, "ms": 90}])
    r = await admin.get("/admin/chat/data")
    after = r.json()
    assert "secret-person" not in r.text
    assert after["total"] - before["total"] == 2
    assert after["cost"] - before["cost"] == pytest.approx(0.003)
    assert after["today"]["asked"] - before["today"]["asked"] == 2
    asked = {m["model"]: m for m in after["models"]["answer"]}
    was = {m["model"]: m for m in before["models"]["answer"]}
    assert asked[model]["quota"] - was[model]["quota"] == 2 and asked["paid"]["ok"] >= 1
    failed, good = after["recent"][:2]
    assert good["question"] == QUESTION
    assert failed["reason"] == "quota" and after["problems"][0] == failed
    assert [s["node"] for s in good["steps"]][-3:] == ["merge", "answer", "reply"]
    assert (await admin.get("/admin/chat/data?span=week")).json()["total"] >= after["total"]
    assert (await admin.get("/admin/chat/data?span=year")).status_code == 422


async def _sql(sql, **params):
    async with get_sessionmaker()() as s:
        found = await s.execute(text(sql), params)
        rows = found.all() if found.returns_rows else None
        await s.commit()
        return rows


async def _log(conversation=None, status="ok", prompts=True) -> int:
    result = chat_service.ChatResult("الجواب", [{"bookId": 5, "foundBy": "meaning"}], status, "big")
    result.rewrite = {"type": "content", "ms": 5, "queries": ["عبارة"], "status": 200}
    if prompts:
        result.prompts = {"answer": {"system": "النظام", "user": "المقاطع والسؤال"}}
    async with get_sessionmaker()() as s:
        return await chat_service.log_request(
            s, QUESTION, result, None, None, "u:secret-person", conversation
        )


async def test_one_question_shows_what_was_sent_and_answered(admin):
    request = await _log()
    r = await admin.get(f"/admin/chat/runs/{request}")
    run = r.json()
    assert (run["question"], run["answer"]) == (QUESTION, "الجواب")
    assert run["prompts"]["answer"] == {"system": "النظام", "user": "المقاطع والسؤال"}
    assert run["understood"]["queries"] == ["عبارة"] and run["sources"][0]["bookId"] == 5
    assert "secret-person" not in r.text and r.headers["cache-control"] == "no-store"
    bare = await _log(prompts=False)
    assert (await admin.get(f"/admin/chat/runs/{bare}")).json()["prompts"] == {}
    assert (await admin.get("/admin/chat/runs/0")).status_code == 404


async def test_a_deleted_chat_is_not_shown_and_its_prompts_go(admin):
    user, chat = uuid.uuid4(), uuid.uuid4()
    await _sql("INSERT INTO users (id, email) VALUES (:u, :e)", u=user, e=f"{user}@flow.invalid")
    try:
        await _sql("INSERT INTO chat_conversations (id, user_id, title) VALUES (:c, :u, 't')",
                   c=chat, u=user)  # fmt: skip
        request = await _log(chat)
        assert (await admin.get(f"/admin/chat/runs/{request}")).json()["question"] == QUESTION
        await _sql("UPDATE chat_conversations SET deleted_at = now() WHERE id = :c", c=chat)
        r = await admin.get(f"/admin/chat/runs/{request}")
        assert r.json()["deleted"] and QUESTION not in r.text and "المقاطع" not in r.text
        listed = (await admin.get("/admin/chat/data")).json()["recent"]
        assert next(p for p in listed if p["id"] == request)["question"] is None
        kept, old = await _log(), await _log()
        await _sql("UPDATE chat_prompts SET created_at = now() - interval '8 days'"
                   " WHERE request_id = :r", r=old)  # fmt: skip
        async with get_sessionmaker()() as s:
            await chat_history.purge(s)
        left = await _sql("SELECT request_id FROM chat_prompts WHERE request_id = ANY(:i)",
                          i=[request, kept, old])  # fmt: skip
        assert [x[0] for x in left] == [kept]
        await _sql("DELETE FROM chat_conversations WHERE id = :c", c=chat)  # removed for good
        assert (await admin.get(f"/admin/chat/runs/{request}")).json()["deleted"]
    finally:
        await _sql("DELETE FROM users WHERE id = :u", u=user)


async def test_a_first_question_that_failed_has_no_chat_and_is_shown(admin):
    request = await _log(uuid.uuid4(), status="error")
    assert (await admin.get(f"/admin/chat/runs/{request}")).json()["question"] == QUESTION


async def test_prompts_that_cannot_be_kept_do_not_lose_the_answer(admin, monkeypatch):
    def broken(**kwargs):
        return ChatPrompt(request_id=-1, prompts=kwargs["prompts"])  # no such question

    monkeypatch.setattr(chat_service, "ChatPrompt", broken)
    request = await _log()
    run = (await admin.get(f"/admin/chat/runs/{request}")).json()
    assert run["answer"] == "الجواب" and run["prompts"] == {}


def test_what_is_kept_is_what_each_model_was_sent(monkeypatch):
    sent = []

    def post(url, body, headers, timeout):
        sent.append(body)
        said = json.dumps({"type": "content", "queries": ["الصبر"], "more": False})
        return 200, {"candidates": [{"content": {"parts": [{"text": said}]}}]}

    monkeypatch.setattr(chat_service, "_post", post)
    s = get_settings().model_copy(update={"gemini_api_key": "g", "openai_api_key": ""})
    *_, info = chat_service._rewrite(s, "ما الصبر؟", facts=" حقائق")
    result = chat_service.ChatResult(None, [], "error", "x")
    chat_service._generate(s, "ما الصبر؟", [{"title": "الكافي", "text": "نص"}], result)
    for kept, body in zip((info["sent"], result.prompts["answer"]), sent, strict=True):
        assert kept["system"] == body["systemInstruction"]["parts"][0]["text"]
        assert kept["user"] == body["contents"][0]["parts"][0]["text"]
    assert info["sent"]["result"]["queries"] == ["الصبر"]


async def test_a_chat_is_followed_question_by_question(admin):
    user, chat, single = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _sql("INSERT INTO users (id, email) VALUES (:u, :e)", u=user, e=f"{user}@flow.invalid")
    try:
        for c in (chat, single):
            await _sql("INSERT INTO chat_conversations (id, user_id, title) VALUES (:c, :u, 't')",
                       c=c, u=user)  # fmt: skip
        await _log(single)
        ids = [await _log(chat), await _log(chat, status="error"), await _log(chat)]
        await _sql("UPDATE chat_requests SET rewrite = rewrite || '{\"more\": true}'"
                   " WHERE id = :r", r=ids[2])  # fmt: skip
        listed = {c["id"]: c for c in (await admin.get("/admin/chat/chats")).json()}
        assert str(single) not in listed  # one question: nothing to follow
        found = listed[str(chat)]
        assert (found["questions"], found["problems"], found["first"]) == (3, 1, QUESTION)
        r = await admin.get(f"/admin/chat/chats/{chat}")
        turns = r.json()
        assert [t["id"] for t in turns] == ids and "secret-person" not in r.text
        assert [t["more"] for t in turns] == [False, False, True]
        assert turns[0]["searched"] == ["عبارة"] and turns[0]["answer"] == "الجواب"
        assert turns[1]["reason"] and turns[0]["steps"][-1]["node"] == "reply"
        one = (await admin.get(f"/admin/chat/runs/{ids[0]}")).json()
        assert (one["chat"], one["chatQuestions"]) == (str(chat), 3)
        await _sql("UPDATE chat_conversations SET deleted_at = now() WHERE id = :c", c=chat)
        assert (await admin.get(f"/admin/chat/chats/{chat}")).status_code == 404
        assert str(chat) not in {c["id"] for c in (await admin.get("/admin/chat/chats")).json()}
        assert (await admin.get(f"/admin/chat/chats/{uuid.uuid4()}")).status_code == 404
    finally:
        await _sql("DELETE FROM users WHERE id = :u", u=user)


def test_every_answer_prompt_says_how_to_address_the_reader():
    talk = chat_service.chat_followup.TALK_PROMPT
    for prompt in (chat_service.SYSTEM_PROMPT, chat_service.BOOKS_PROMPT, talk):
        assert "لا\n  تخاطبه بالمؤنث إلا إذا ظهر من كلامه" in prompt
    assert "general masculine" in chat_service.REWRITE_PROMPT
