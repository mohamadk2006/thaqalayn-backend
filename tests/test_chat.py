"""POST /api/chat (the chatbot prototype), with the embedder, Qdrant and Gemini faked.

No database either: the log is written through chat_service.log_request, replaced here by
a recorder, so these tests check what is logged without needing Postgres.
"""

import datetime as dt
import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import Settings, get_settings
from app.db import get_session
from app.main import create_app
from app.services import chat_history, chat_limits, chat_service, push_service

PASSAGE = {
    "bookId": "4407",
    "title": "الصحيفة السجادية",
    "volume": "1",
    "authorDeath": "95",
    "sequence": 52,
    "page": "48",
    "chunk": 0,
    "text": "اللهم اجعل لي نوراً أمشي به في الناس",
}
GEMINI_OK = {
    "candidates": [
        {"content": {"parts": [{"text": "يطلب الداعي نوراً يمشي به [1]."}]}, "finishReason": "STOP"}
    ],
    "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 40, "totalTokenCount": 940},
}


def search_result(body, hits):
    """Qdrant's batch answer: one list of hits per search in the request."""
    return {
        "result": [
            [{"id": f"p{n}", "payload": h, "score": 0.71234} for n, h in enumerate(hits)]
            for _ in body["searches"]
        ]
    }


def is_rewrite(body):
    return (body.get("generationConfig") or {}).get("responseMimeType") == "application/json"


def fake_post(gemini_status=200, gemini_body=GEMINI_OK, hits=(PASSAGE,), rewrite=None):
    calls = []

    def post(url, body, headers, timeout):
        calls.append((url, body))
        if url.endswith("/embed"):
            return 200, {"vectors": [[0.0] * 1024 for _ in body["texts"]], "ms": 5}
        if "/points/search" in url:
            return 200, search_result(body, hits)
        if is_rewrite(body):
            return rewrite if rewrite else (500, "no rewrite in this test")
        return gemini_status, gemini_body

    return post, calls


@pytest.fixture
def logged(monkeypatch):
    rows = []

    async def record(
        session, question, result, client_id, app_version, who=None, conversation_id=None
    ):
        rows.append(
            {
                "question": question,
                "result": result,
                "client": client_id,
                "version": app_version,
                "who": who,
                "conversation": conversation_id,
            }
        )
        return len(rows)

    monkeypatch.setattr(chat_service, "log_request", record)
    return rows


SIGNED_IN = {"Authorization": "Bearer user-1"}


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    """The token check, faked: "Bearer <id>" is the user <id>; no token is 401."""
    from types import SimpleNamespace

    from app.api.errors import ApiError
    from app.services import auth_service

    async def caller(session, authorization):
        if not authorization or not authorization.startswith("Bearer "):
            raise ApiError(401, "token_expired")
        return SimpleNamespace(user=SimpleNamespace(id=authorization.split()[-1]))

    monkeypatch.setattr(auth_service, "caller", caller)


@pytest.fixture(autouse=True)
def history(monkeypatch):
    """The chats' storage, faked: `earlier` is what the chat has so far, `stored` what was added."""
    from types import SimpleNamespace

    state = SimpleNamespace(earlier=[], stored=[], full=None, shown=[])

    async def check_room(session, settings, user_id, conversation_id):
        if state.full:
            raise state.full

    async def earlier_turns(session, settings, conversation_id):
        return state.earlier

    async def add_turn(session, user_id, conversation_id, question, answer, status, sources, rid):
        state.stored.append((conversation_id, question, answer, status, sources, rid))
        return SimpleNamespace(), SimpleNamespace(id=100 + len(state.stored))

    monkeypatch.setattr(chat_history, "check_room", check_room)
    async def shown(session, conversation_id):
        return state.shown

    monkeypatch.setattr(chat_history, "earlier_turns", earlier_turns)
    monkeypatch.setattr(chat_history, "shown", shown)
    monkeypatch.setattr(chat_history, "add_turn", add_turn)
    return state


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    """The push queue, faked: the (user, conversation, request) of each answer pushed."""
    sent = []

    async def chat_answer_ready(session, user_id, conversation_id, request_id):
        sent.append((user_id, str(conversation_id), request_id))

    monkeypatch.setattr(push_service, "chat_answer_ready", chat_answer_ready)
    return sent


@pytest.fixture(autouse=True)
def used(monkeypatch):
    """What the log says has been asked already; tests change its fields."""
    c = chat_limits.Counts(day=0, minute=0, everyone=0)

    async def counts(session, who, now):
        return c

    monkeypatch.setattr(chat_limits, "counts", counts)
    return c


@pytest.fixture
def app(used) -> FastAPI:
    app = create_app()
    settings = Settings(
        gemini_api_key="g", qdrant_api_key="q", chat_rewrite=False, chat_rerank=False,
        chat_page_features=True,
    )  # fmt: skip
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = lambda: None
    return app


async def _ask(app, message, headers=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            "/api/chat", json={"message": message}, headers={**SIGNED_IN, **(headers or {})}
        )


async def test_answer_with_sources_usage_and_log(app, logged, monkeypatch):
    post, calls = fake_post()
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(app, "ما دعاء النور؟", {"X-Client-Id": "dev-1", "X-App-Version": "1.4"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["answer"].endswith("[1].")
    assert body["sources"][0] == {
        "n": 1,
        "bookId": "4407",
        "title": "الصحيفة السجادية",
        "author": None,  # book 4407 is not in the test catalogue
        "volume": "1",
        "page": "48",
        "sequence": 52,
        "text": PASSAGE["text"],
        "score": 0.7123,
        "foundBy": "meaning",
        "kind": "passage",
        "workId": None,
    }
    assert body["usage"] == {
        "promptTokens": 900,
        "outputTokens": 40,
        "thoughtsTokens": None,
        "totalTokens": 940,
    }
    assert set(body["timings"]) == {"embedMs", "searchMs", "pagesMs", "llmMs", "totalMs"}
    # Gemini got the passage, numbered, and the question
    sent = calls[-1][1]["contents"][0]["parts"][0]["text"]
    assert "[1] (الصحيفة السجادية، ج1، ص48)" in sent and sent.endswith(
        f"السؤال: ما دعاء النور؟\n\n{chat_service.REMINDER}"
    )
    assert logged[0]["client"] == "dev-1" and logged[0]["version"] == "1.4"
    assert logged[0]["result"].usage["totalTokenCount"] == 940


async def test_rate_limit_is_429_and_still_logged(app, logged, monkeypatch):
    post, _ = fake_post(gemini_status=429, gemini_body="RESOURCE_EXHAUSTED")
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(app, "سؤال")
    assert r.status_code == 429 and r.headers["retry-after"] == "60"
    assert logged[0]["result"].status == "rate_limited"


async def test_nothing_found_skips_gemini(app, logged, monkeypatch):
    post, calls = fake_post(hits=())
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(app, "سؤال")
    assert r.status_code == 200 and r.json()["status"] == "no_results"
    assert not any("generateContent" in url for url, _ in calls)


async def test_a_failing_step_is_502_and_logged(app, logged, monkeypatch):
    def broken(url, body, headers, timeout):
        return 500, "embedder down"

    monkeypatch.setattr(chat_service, "_post", broken)
    r = await _ask(app, "سؤال")
    assert r.status_code == 502
    assert logged[0]["result"].status == "error" and "embedder 500" in logged[0]["result"].error


async def test_not_configured_is_503_without_a_log(logged):
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(gemini_api_key="", qdrant_api_key="")
    app.dependency_overrides[get_session] = lambda: None
    r = await _ask(app, "سؤال")
    assert r.status_code == 503 and not logged


async def test_empty_message_is_refused(app, logged):
    assert (await _ask(app, "   ")).status_code == 422
    assert not logged


def test_thought_parts_are_not_part_of_the_answer():
    response = {
        "candidates": [
            {
                "content": {"parts": [{"text": "تفكير", "thought": True}, {"text": "الجواب"}]},
                "finishReason": "STOP",
            }
        ]
    }
    assert chat_service.read_answer(response) == ("الجواب", "STOP")


async def test_a_busy_model_hands_over_to_the_next(app, logged, monkeypatch):
    tried = []

    def post(url, body, headers, timeout):
        if url.endswith("/embed"):
            return 200, {"vectors": [[0.0] * 1024 for _ in body["texts"]], "ms": 5}
        if "/points/search" in url:
            return 200, search_result(body, (PASSAGE,))
        model = url.split("/models/")[1].split(":")[0]
        tried.append(model)
        return (503, "high demand") if len(tried) == 1 else (200, GEMINI_OK)

    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(app, "سؤال")
    assert r.status_code == 200
    assert tried == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    assert r.json()["model"] == "gemini-3.5-flash-lite"
    attempts = logged[0]["result"].attempts
    assert [(a["model"], a["status"]) for a in attempts] == [
        ("gemini-3.1-flash-lite", 503),
        ("gemini-3.5-flash-lite", 200),
    ]


async def test_all_models_busy_is_429_with_every_attempt_logged(app, logged, monkeypatch):
    post, calls = fake_post(gemini_status=503, gemini_body="high demand")
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(app, "سؤال")
    assert r.status_code == 429
    assert [a["model"] for a in logged[0]["result"].attempts] == [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.6-flash",
        "gemini-3.8-flash",
    ]


def test_model_order_has_no_repeats():
    s = Settings(gemini_chat_model="gemini-3.6-flash", gemini_fallback_models="gemini-3.6-flash, x")
    assert chat_service.chat_models(s) == ["gemini-3.6-flash", "x"]


# ── the rewrite step ────────────────────────────────────────────────────────────────

REWRITE_OK = (
    200,
    {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": '{"queries": ["فضل الصبر عن أبي عبد الله", "الصبر رأس الإيمان"]}'}
                    ]
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 300,
            "candidatesTokenCount": 30,
            "totalTokenCount": 330,
        },
    },
)


@pytest.fixture
def rewriting_app() -> FastAPI:
    app = create_app()
    settings = Settings(
        gemini_api_key="g",
        qdrant_api_key="q",
        chat_rewrite=True,
        chat_rerank=False,
        chat_word_search=False,
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = lambda: None
    return app


async def test_the_rewrite_texts_are_searched_with_the_message(rewriting_app, logged, monkeypatch):
    post, calls = fake_post(rewrite=REWRITE_OK)
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(rewriting_app, "اكتب لي مقالة عن فضل الصبر")
    assert r.status_code == 200
    body = r.json()
    assert body["searchQueries"] == ["فضل الصبر عن أبي عبد الله", "الصبر رأس الإيمان"]
    assert "rewriteMs" in body["timings"]
    rewrite_call = next(b for u, b in calls if "generateContent" in u and is_rewrite(b))
    assert "BGE-M3" in rewrite_call["systemInstruction"]["parts"][0]["text"]
    assert "gemini-3.5-flash-lite" in next(
        u for u, b in calls if "generateContent" in u and is_rewrite(b)
    )
    embedded = next(b for u, b in calls if u.endswith("/embed"))["texts"]
    assert embedded == [
        "اكتب لي مقالة عن فضل الصبر",
        "فضل الصبر عن أبي عبد الله",
        "الصبر رأس الإيمان",
    ]
    assert len(next(b for u, b in calls if "/points/search" in u)["searches"]) == 3
    # the answer is to the user's own message
    answer_call = [b for u, b in calls if "generateContent" in u and not is_rewrite(b)][-1]
    assert answer_call["contents"][0]["parts"][0]["text"].endswith(
        f"السؤال: اكتب لي مقالة عن فضل الصبر\n\n{chat_service.REMINDER}"
    )
    result = logged[0]["result"]
    assert (
        result.rewrite["queries"] == body["searchQueries"]
        and result.rewrite["usage"]["totalTokenCount"] == 330
    )


async def test_a_failed_rewrite_searches_the_message_as_typed(rewriting_app, logged, monkeypatch):
    post, calls = fake_post(rewrite=(503, "high demand"))
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(rewriting_app, "ما فضل الصبر؟")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["searchQueries"] == []
    assert next(b for u, b in calls if u.endswith("/embed"))["texts"] == ["ما فضل الصبر؟"]
    assert logged[0]["result"].rewrite["status"] == 503


async def test_a_busy_rewrite_model_hands_over_to_the_other(rewriting_app, logged, monkeypatch):
    post, _ = fake_post()
    tried = []

    def busy_first(url, body, headers, timeout):
        if "generateContent" in url and is_rewrite(body):
            tried.append(url.split("/models/")[1].split(":")[0])
            return (429, "quota") if len(tried) == 1 else REWRITE_OK
        return post(url, body, headers, timeout)

    monkeypatch.setattr(chat_service, "_post", busy_first)
    r = await _ask(rewriting_app, "اكتب لي مقالة عن فضل الصبر")
    assert r.status_code == 200
    assert tried == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert r.json()["searchQueries"] == ["فضل الصبر عن أبي عبد الله", "الصبر رأس الإيمان"]
    rewrite = logged[0]["result"].rewrite
    assert rewrite["model"] == "gemini-3.1-flash-lite"
    assert rewrite["attempts"] == [
        {"model": "gemini-3.5-flash-lite", "status": 429},
        {"model": "gemini-3.1-flash-lite", "status": 200},
    ]


async def test_rewrite_that_is_not_json_is_ignored(rewriting_app, logged, monkeypatch):
    bad = (
        200,
        {"candidates": [{"content": {"parts": [{"text": "sorry"}]}, "finishReason": "STOP"}]},
    )
    post, calls = fake_post(rewrite=bad)
    monkeypatch.setattr(chat_service, "_post", post)
    assert (await _ask(rewriting_app, "سؤال")).status_code == 200
    assert "not JSON" in logged[0]["result"].rewrite["error"]


def test_merged_lists_put_a_passage_found_by_several_texts_first(monkeypatch):
    a, b, c = ({**PASSAGE, "chunk": n} for n in range(3))

    def post(url, body, headers, timeout):
        return 200, {
            "result": [
                [{"id": "a", "payload": a, "score": 0.9}, {"id": "c", "payload": c, "score": 0.5}],
                [{"id": "b", "payload": b, "score": 0.8}, {"id": "c", "payload": c, "score": 0.6}],
            ]
        }

    monkeypatch.setattr(chat_service, "_post", post)
    out = chat_service._search(Settings(qdrant_api_key="q", chat_passages=2), [[0.0], [0.0]])
    assert [p["chunk"] for p in out] == [2, 0] and out[0]["score"] == 0.6


# ── word search and rerank ──────────────────────────────────────────────────────────


def _passage(n, book="1"):
    return {**PASSAGE, "bookId": book, "sequence": n, "chunk": 0, "text": f"نص المقطع {n}"}


def test_candidates_found_by_both_searches_come_first_and_keep_the_vector_passage():
    meaning = [
        {**_passage(1), "id": "a", "foundBy": "meaning"},
        {**_passage(2), "id": "b", "foundBy": "meaning"},
    ]
    words = [
        {**_passage(2), "id": "w2", "text": "word text", "foundBy": "words"},
        {**_passage(3), "id": "w3", "foundBy": "words"},
    ]
    merged = chat_service.merge_candidates(meaning, words)
    assert [p["sequence"] for p in merged] == [2, 1, 3]
    assert merged[0]["foundBy"] == "meaning" and merged[0]["text"] == "نص المقطع 2"


def rerank_reply(best):
    return 200, {
        "candidates": [
            {"content": {"parts": [{"text": json.dumps({"best": best})}]}, "finishReason": "STOP"}
        ],
        "usageMetadata": {"totalTokenCount": 5000},
    }


def test_rerank_picks_and_orders_the_passages(monkeypatch):
    seen = {}

    def post(url, body, headers, timeout):
        seen["prompt"] = body["contents"][0]["parts"][0]["text"]
        return rerank_reply([3, 1, 3, 99])  # a repeat and an unknown number are dropped

    monkeypatch.setattr(chat_service, "_post", post)
    cands = [_passage(n) for n in (1, 2, 3)]
    chosen, info = chat_service._rerank(Settings(gemini_api_key="g"), "سؤال", cands)
    assert [p["sequence"] for p in chosen] == [3, 1] and info["best"] == [3, 1]
    assert "[2] (الصحيفة السجادية، ج1، ص48)" in seen["prompt"] and seen["prompt"].startswith(
        "السؤال: سؤال"
    )


def test_a_failed_or_empty_rerank_keeps_the_merged_order(monkeypatch):
    cands = [_passage(n) for n in range(1, 12)]
    for reply in ((503, "busy"), rerank_reply([])):
        monkeypatch.setattr(chat_service, "_post", lambda *a, reply=reply: reply)
        chosen, _ = chat_service._rerank(Settings(gemini_api_key="g", chat_passages=8), "q", cands)
        assert [p["sequence"] for p in chosen] == list(range(1, 9))


def test_only_an_empty_rerank_answer_says_no_passage_helps(monkeypatch):
    cands = [_passage(n) for n in range(1, 12)]
    seen = {}
    for name, reply in (
        ("failed", (503, "busy")),
        ("empty", rerank_reply([])),
        ("some", rerank_reply([2])),
    ):
        monkeypatch.setattr(chat_service, "_post", lambda *a, reply=reply: reply)
        _, info = chat_service._rerank(Settings(gemini_api_key="g", chat_passages=8), "q", cands)
        seen[name] = info["noneHelps"]
    assert seen == {"failed": False, "empty": True, "some": False}


def test_the_answer_model_is_told_when_no_passage_helps():
    told = chat_service.build_contents("ما وصفة الكبسة؟", [PASSAGE], note=chat_service.NONE_HELPS_NOTE)
    plain = chat_service.build_contents("ما وصفة الكبسة؟", [PASSAGE])
    assert chat_service.NONE_HELPS_NOTE in told and chat_service.NONE_HELPS_NOTE not in plain
    assert told.index(chat_service.NONE_HELPS_NOTE) < told.index("المقاطع:")


def test_a_repetition_loop_is_cut_where_it_starts():
    text = "المقاطع لا تحتوي على وصفة «الكبسة السعودية» " + "(الطبق " * 300
    kept, looped = chat_service.cut_loop(text)
    assert looped and kept == "المقاطع لا تحتوي على وصفة «الكبسة السعودية»"


def test_ordinary_answers_are_not_taken_for_loops():
    for text in (
        "الصبر [1][2][3][4][5][6][7][8] من الإيمان.",
        "| a | b |\n|---|---|---|---|---|---|---|---|---|\n",
        "**وللتوضيح:** " + "الصبر مفتاح الفرج. " * 3,
        "",
    ):
        assert chat_service.cut_loop(text) == (text, False)


def test_a_streamed_answer_stops_reading_once_it_loops(monkeypatch):
    def chunk(text):
        return "data: " + json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}}]})

    read = []

    def lines(*a):
        for n in range(400):
            read.append(n)
            yield chunk("لا جواب في المقاطع " if n == 0 else "(الطبق ")

    monkeypatch.setattr(chat_service, "_stream_lines", lines)
    sent = []
    status, body = chat_service._gemini_stream(
        Settings(gemini_api_key="g"), "m", "q", [PASSAGE], sent.append
    )
    assert status == 200 and len(read) < 20
    assert body["candidates"][0]["finishReason"] == "REPETITION"
    answer, looped = chat_service.cut_loop(chat_service.read_answer(body)[0])
    assert looped and answer == "لا جواب في المقاطع"


async def test_the_whole_chat_with_word_search_and_rerank(monkeypatch, logged):
    app = create_app()
    settings = Settings(gemini_api_key="g", qdrant_api_key="q", chat_rerank=True)  # every step on
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = lambda: None
    word_hit = {**_passage(9, book="77"), "id": "w:77:9", "foundBy": "words", "score": 0.0}

    async def fake_words(s, keywords, scope=None):
        assert keywords == ["الصبر رأس الإيمان"]
        return [word_hit], {"keywords": keywords, "hits": 1, "ms": 12}

    def post(url, body, headers, timeout):
        if url.endswith("/embed"):
            return 200, {"vectors": [[0.0] for _ in body["texts"]], "ms": 5}
        if "/points/search" in url:
            return 200, search_result(body, (PASSAGE,))
        system = body["systemInstruction"]["parts"][0]["text"]
        if system.startswith("You prepare searches"):
            return 200, {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "queries": ["فضل الصبر"],
                                            "keywords": ["الصبر رأس الإيمان"],
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ],
                "usageMetadata": {"totalTokenCount": 300},
            }
        if system.startswith("You choose passages"):
            return rerank_reply([2])  # the word-search page only
        return 200, GEMINI_OK

    monkeypatch.setattr(chat_service, "_word_search", fake_words)
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(app, "ما فضل الصبر؟")
    body = r.json()
    assert r.status_code == 200 and [s["bookId"] for s in body["sources"]] == ["77"]
    assert body["sources"][0]["foundBy"] == "words"
    assert {"rewriteMs", "embedMs", "searchMs", "wordMs", "rerankMs", "llmMs", "totalMs"} <= set(
        body["timings"]
    )
    result = logged[0]["result"]
    assert result.rerank["best"] == [2] and result.rerank["usage"]["totalTokenCount"] == 5000
    assert result.words["hits"] == 1


async def test_keywords_of_only_common_words_are_dropped(monkeypatch):
    from app.services import search_service

    async def common(session):
        return {"الامام": 0.08, "علي": 0.72, "حكم": 0.08, "الصلاه": 0.07}

    searched = []

    async def search(session, query, **kw):
        searched.append(query)
        return [], 0

    monkeypatch.setattr(search_service, "_common_words", common)
    monkeypatch.setattr(search_service, "search", search)
    _, info = await chat_service._word_search(
        Settings(), ["الإمام علي", "الصبر رأس الإيمان", "حكم الصلاة"]
    )
    assert searched == ["الصبر رأس الإيمان"]
    assert info["keywords"] == ["الصبر رأس الإيمان"] and info["dropped"] == [
        "الإمام علي",
        "حكم الصلاة",
    ]
    _, info = await chat_service._word_search(Settings(), ["الإمام علي"])
    assert info["keywords"] == [] and info["hits"] == 0


async def test_a_slow_keyword_is_given_up_and_the_others_kept(monkeypatch):
    import asyncio

    from app.services import search_service

    async def common(session):
        return {}

    async def search(session, query, **kw):
        if query == "بطيء جدا":
            await asyncio.sleep(5)
        return [], 0

    monkeypatch.setattr(search_service, "_common_words", common)
    monkeypatch.setattr(search_service, "search", search)
    monkeypatch.setattr(chat_service, "WORD_SEARCH_TIMEOUT", 0.2)
    _, info = await chat_service._word_search(Settings(), ["بطيء جدا", "سريع"])
    assert info["timedOut"] == ["بطيء جدا"] and "error" not in info


async def test_asker_over_the_daily_limit_gets_429_without_a_gemini_call(
    app, logged, used, monkeypatch
):
    post, calls = fake_post()
    monkeypatch.setattr(chat_service, "_post", post)
    used.day = 10
    r = await _ask(app, "سؤال", {"X-Client-Id": "dev-1"})
    assert r.status_code == 429 and r.json()["code"] == "daily_limit"
    assert int(r.headers["retry-after"]) > 0 and r.json()["remaining"] == 0
    assert not calls and not logged


async def test_everyone_over_the_daily_total_and_too_fast(app, logged, used, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    used.everyone = 450
    assert (await _ask(app, "سؤال")).json()["code"] == "service_limit"
    used.everyone, used.minute = 0, 3
    r = await _ask(app, "سؤال")
    assert r.json()["code"] == "too_fast" and r.headers["retry-after"] == "60"


async def test_answer_reports_the_remaining_quota_and_who_asked(app, logged, used, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    used.day = 3
    r = await _ask(app, "سؤال", {"X-Client-Id": "dev-1"})
    assert r.json()["quota"]["limit"] == 10 and r.json()["quota"]["remaining"] == 6
    assert logged[0]["who"] == "u:user-1"


async def test_too_long_question_is_422(app, logged, monkeypatch):
    r = await _ask(app, "ا" * 501)
    assert r.status_code == 422 and r.json()["code"] == "too_long"


async def test_second_question_while_one_is_running_is_refused(app, logged, used, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    chat_limits.begin("u:user-1")
    try:
        r = await _ask(app, "سؤال", {"X-Client-Id": "dev-1"})
    finally:
        chat_limits.end("u:user-1")
    assert r.status_code == 429 and r.json()["code"] == "in_progress"


def rewrite_reply(**fields):
    body = {"queries": ["الصبر"], "keywords": [], "authors": [], "books": [], **fields}
    return 200, {
        "candidates": [{"content": {"parts": [{"text": json.dumps(body, ensure_ascii=False)}]}}],
        "usageMetadata": {"totalTokenCount": 100},
    }


async def test_a_named_author_limits_the_vector_search_to_his_books(
    rewriting_app, logged, monkeypatch
):
    from app.services import chat_scope

    async def resolve(session, authors, books):
        assert authors == ["الشيخ المفيد"] and books == []
        return chat_scope.Scope(book_ids=[11, 12], author_ids=[5], authors=["الشيخ المفيد"])

    hits = [{**PASSAGE, "sequence": n, "text": f"مقطع {n}"} for n in (1, 2, 3)]
    post, calls = fake_post(hits=hits, rewrite=rewrite_reply(authors=["الشيخ المفيد"]))
    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(rewriting_app, "ماذا قال الشيخ المفيد عن الصبر؟")
    assert r.status_code == 200
    searches = next(b for u, b in calls if "/points/search" in u)["searches"]
    must = searches[0]["filter"]["must"][0]
    assert must == {"key": "bookId", "match": {"any": ["11", "12"]}}  # strings: see _search
    assert logged[0]["result"].rewrite["scope"]["authors"] == ["الشيخ المفيد"]
    assert logged[0]["result"].rewrite["scope"]["fallback"] is False


async def test_too_few_hits_in_the_named_books_search_the_whole_library(
    rewriting_app, logged, monkeypatch
):
    from app.services import chat_scope

    async def resolve(session, authors, books):
        return chat_scope.Scope(book_ids=[11], author_ids=[5], authors=["مؤلف"])

    post, calls = fake_post(rewrite=rewrite_reply(authors=["مؤلف"]))
    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(rewriting_app, "ماذا قال مؤلف عن الصبر؟")  # one hit: fewer than the minimum
    assert r.status_code == 200
    searches = [b["searches"][0] for u, b in calls if "/points/search" in u]
    assert "filter" in searches[0] and "filter" not in searches[1]
    assert logged[0]["result"].rewrite["scope"]["fallback"] is True


def sse_events(text):
    """[(event, data)] of a server-sent-events body; comments (": ...") are skipped."""
    out = []
    for block in text.strip().split("\n\n"):
        lines = [line for line in block.split("\n") if not line.startswith(":")]
        if lines:
            name = lines[0].removeprefix("event: ")
            out.append((name, json.loads(lines[1].removeprefix("data: "))))
    return out


def chunk(text=None, finish=None, usage=None):
    """One server-sent event of Gemini's streamed answer."""
    body = {"candidates": [{"content": {"parts": [{"text": text}] if text else []}}]}
    if finish:
        body["candidates"][0]["finishReason"] = finish
    if usage:
        body["usageMetadata"] = usage
    return "data: " + json.dumps(body, ensure_ascii=False)


def fake_stream(*models):
    """Replaces the streamed Gemini call: each call takes the next of `models`, a list of
    lines, ending in a StreamError instance if that model fails."""
    calls = []

    def stream_lines(url, body, headers, timeout):
        lines = models[len(calls)]
        calls.append(url)
        for line in lines:
            if isinstance(line, Exception):
                raise line
            yield line

    return stream_lines, calls


ANSWER_STREAM = [
    chunk("يطلب الداعي "),
    "",
    chunk(
        "نوراً [1].",
        "STOP",
        {"promptTokenCount": 900, "candidatesTokenCount": 40, "totalTokenCount": 940},
    ),
]


async def _stream(app, message, headers=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            "/api/chat/stream", json={"message": message}, headers={**SIGNED_IN, **(headers or {})}
        )


async def test_stream_tells_each_step_then_gives_the_answer(app, logged, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    monkeypatch.setattr(chat_service, "_stream_lines", fake_stream(ANSWER_STREAM)[0])
    r = await _stream(app, "ما دعاء النور؟", {"X-Client-Id": "dev-1"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = sse_events(r.text)
    steps = [(d["step"], d["state"]) for name, d in events if name == "step"]
    assert steps == [
        ("search", "start"),
        ("search", "done"),
        ("answer", "start"),
        ("answer", "done"),
    ]
    # the answer arrives piece by piece, between the answer step's start and end
    tokens = [d["text"] for name, d in events if name == "token"]
    assert tokens == ["يطلب الداعي ", "نوراً [1]."]
    names = [name for name, _ in events]
    assert names.index("token") > names.index("step") and names[-1] == "done"
    name, final = events[-1]
    assert final["answer"] == "يطلب الداعي نوراً [1]." and final["usage"]["totalTokens"] == 940
    assert name == "done" and final["status"] == "ok" and final["sources"][0]["bookId"] == "4407"
    assert final["quota"]["limit"] == 10
    assert logged[0]["who"] == "u:user-1"


async def test_stream_with_rewrite_and_rerank_reports_what_it_found(logged, monkeypatch):
    app = create_app()
    settings = Settings(
        gemini_api_key="g", qdrant_api_key="q", chat_word_search=False, chat_rerank=True
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = lambda: None
    hits = [{**PASSAGE, "sequence": n, "text": f"مقطع {n}"} for n in (1, 2)]
    base, _ = fake_post(hits=hits, rewrite=rewrite_reply(queries=["الصبر في الكتب"]))

    def post(url, body, headers, timeout):
        if (
            (body.get("systemInstruction") or {})
            .get("parts", [{}])[0]
            .get("text", "")
            .startswith("You choose passages")
        ):
            return rerank_reply([2])
        return base(url, body, headers, timeout)

    monkeypatch.setattr(chat_service, "_post", post)
    steps = [
        d for name, d in sse_events((await _stream(app, "ما فضل الصبر؟")).text) if name == "step"
    ]
    assert [(d["step"], d["state"]) for d in steps] == [
        ("rewrite", "start"), ("rewrite", "done"), ("search", "start"), ("search", "done"),
        ("rerank", "start"), ("rerank", "done"), ("answer", "start"), ("answer", "done"),
    ]  # fmt: skip
    assert steps[1]["queries"] == ["الصبر في الكتب"] and steps[3]["candidates"] == 2
    assert steps[5]["chosen"] == 1 and steps[6]["passages"] == 1


async def test_stream_failure_is_an_error_event(app, logged, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    busy = [chat_service.StreamError(429, "RESOURCE_EXHAUSTED")]
    monkeypatch.setattr(chat_service, "_stream_lines", fake_stream(busy, busy, busy, busy)[0])
    events = sse_events((await _stream(app, "سؤال")).text)
    name, data = events[-1]
    assert name == "error" and data["id"] == 1 and "مشغولة" in data["detail"]


async def test_stream_falls_back_to_the_next_model_before_any_text(app, logged, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    stream, calls = fake_stream([chat_service.StreamError(503, "overloaded")], ANSWER_STREAM)
    monkeypatch.setattr(chat_service, "_stream_lines", stream)
    events = sse_events((await _stream(app, "سؤال")).text)
    assert len(calls) == 2 and "gemini-3.1-flash-lite" in calls[0] and "gemini-3.5-flash-lite" in calls[1]
    assert events[-1][0] == "done" and events[-1][1]["model"] == "gemini-3.5-flash-lite"


async def test_stream_that_breaks_after_text_is_an_error_not_a_second_model(
    app, logged, monkeypatch
):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    stream, calls = fake_stream(
        [chunk("بدأ الجواب"), chat_service.StreamError(0, "TimeoutError")], ANSWER_STREAM
    )
    monkeypatch.setattr(chat_service, "_stream_lines", stream)
    events = sse_events((await _stream(app, "سؤال")).text)
    assert len(calls) == 1  # the text already sent cannot be taken back
    assert events[-1][0] == "error" and ("token", {"text": "بدأ الجواب"}) in events


async def test_stream_refused_up_front_is_plain_json(app, logged, used, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    used.day = 10
    r = await _stream(app, "سؤال")
    assert r.status_code == 429 and r.json()["code"] == "daily_limit"
    assert not logged


async def test_quota_without_asking(app, used):
    used.day = 4
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/chat/quota", headers=SIGNED_IN)
        assert r.status_code == 200
        body = r.json()
        assert (body["limit"], body["remaining"], body["maxChars"]) == (10, 6, 500)
        assert body["blocked"] is None and body["resetAt"].endswith("+00:00")
        used.day = 10
        body = (await client.get("/api/chat/quota", headers=SIGNED_IN)).json()
        assert body["remaining"] == 0 and body["blocked"] == "daily_limit"
        used.day, used.everyone = 0, 450
        assert (await client.get("/api/chat/quota", headers=SIGNED_IN)).json()[
            "blocked"
        ] == "service_limit"


async def test_chat_needs_sign_in(app, logged, monkeypatch):
    post, calls = fake_post()
    monkeypatch.setattr(chat_service, "_post", post)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for method, path in (
            ("post", "/api/chat"),
            ("post", "/api/chat/stream"),
            ("get", "/api/chat/quota"),
        ):
            kwargs = {"json": {"message": "سؤال"}} if method == "post" else {}
            r = await getattr(client, method)(path, **kwargs)
            assert r.status_code == 401 and r.json()["code"] == "token_expired", path
            assert r.headers["www-authenticate"] == "Bearer"
    assert not calls and not logged


async def test_an_answer_is_added_to_a_new_chat_and_returns_its_id(
    app, logged, history, monkeypatch
):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    body = (await _ask(app, "ما دعاء النور؟")).json()
    assert body["conversationId"] and body["messageId"] == 101
    conversation, question, answer, status, sources, request_id = history.stored[0]
    assert str(conversation) == body["conversationId"] and question == "ما دعاء النور؟"
    assert answer.endswith("[1].") and status == "ok" and request_id == body["id"]
    assert sources[0]["bookId"] == "4407"
    assert str(logged[0]["conversation"]) == body["conversationId"]


async def test_a_follow_up_goes_in_the_same_chat_and_the_models_see_the_chat(
    rewriting_app, logged, history, monkeypatch
):
    history.earlier = [("user", "ما فضل الصبر؟"), ("assistant", "ورد أن الصبر رأس الإيمان [1].")]
    post, calls = fake_post(rewrite=rewrite_reply(queries=["فضل الصبر عند الإمام الصادق"]))
    monkeypatch.setattr(chat_service, "_post", post)
    chat_id = "6f1c1f0e-5d1e-4b6a-9d58-0a1f3a3b9c11"
    async with AsyncClient(transport=ASGITransport(app=rewriting_app), base_url="http://test") as c:
        r = await c.post(
            "/api/chat",
            json={"message": "وماذا عن الإمام الصادق؟", "conversationId": chat_id},
            headers=SIGNED_IN,
        )
    assert r.status_code == 200 and r.json()["conversationId"] == chat_id
    assert str(history.stored[0][0]) == chat_id
    rewrite_call = next(b for u, b in calls if "generateContent" in u and is_rewrite(b))
    sent = rewrite_call["contents"][0]["parts"][0]["text"]
    assert "ما فضل الصبر؟" in sent and "New message: وماذا عن الإمام الصادق؟" in sent
    answer_call = [b for u, b in calls if "generateContent" in u and not is_rewrite(b)][-1]
    text = answer_call["contents"][0]["parts"][0]["text"]
    assert text.startswith("المحادثة السابقة:") and "المساعد: ورد أن الصبر" in text
    assert text.endswith(
        f"السؤال: وماذا عن الإمام الصادق؟\n\n{chat_service.REMINDER}"
    )


async def test_a_failed_answer_is_not_added_to_the_chat(app, logged, history, monkeypatch):
    monkeypatch.setattr(
        chat_service, "_post", fake_post(gemini_status=429, gemini_body="RESOURCE_EXHAUSTED")[0]
    )
    assert (await _ask(app, "سؤال")).status_code == 429
    assert history.stored == []


async def test_a_full_or_foreign_chat_is_refused_before_any_work(app, logged, history, monkeypatch):
    from app.api.errors import ApiError

    post, calls = fake_post()
    monkeypatch.setattr(chat_service, "_post", post)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for error, status in (
            (ApiError(409, "conversation_full"), 409),
            (ApiError(404, "conversation_not_found"), 404),
        ):
            history.full = error
            r = await c.post(
                "/api/chat",
                json={"message": "سؤال", "conversationId": "6f1c1f0e-5d1e-4b6a-9d58-0a1f3a3b9c11"},
                headers=SIGNED_IN,
            )
            assert r.status_code == status and r.json()["code"] == error.code
    assert not calls and not logged


async def test_stream_starts_by_naming_the_chat(app, logged, history, monkeypatch):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    monkeypatch.setattr(chat_service, "_stream_lines", fake_stream(ANSWER_STREAM)[0])
    events = sse_events((await _stream(app, "سؤال")).text)
    name, data = events[0]
    assert name == "conversation" and data["new"] is True
    assert events[-1][1]["conversationId"] == data["id"]


def test_names_are_stripped_from_a_search_that_is_limited_to_them():
    from app.services.chat_scope import strip_names

    names = ["السيد مرتضى العسكري", "مرتضى العسكري"]
    assert strip_names("السيد مرتضى العسكري عائشة أم المؤمنين", names) == "عائشة أم المؤمنين"
    assert strip_names("رأي العلامة السيد مرتضى العسكري في عائشة", names) == "رأي في عائشة"
    assert strip_names("آراء السيد مرتضى العسكري، بأم المؤمنين عائشة", names) == (
        "آراء بأم المؤمنين عائشة"
    )
    assert strip_names("مرتضى العسكري", names) == ""  # nothing left: the caller keeps the original
    assert strip_names("فضل الصبر في الإسلام", names) == "فضل الصبر في الإسلام"


async def test_a_named_author_is_not_in_the_texts_that_are_searched(
    rewriting_app, logged, monkeypatch
):
    from app.services import chat_scope

    async def resolve(session, authors, books):
        return chat_scope.Scope(book_ids=[11, 12], author_ids=[5], authors=["السيد مرتضى العسكري"])

    hits = [{**PASSAGE, "sequence": n, "text": f"مقطع {n}"} for n in (1, 2, 3)]
    reply = rewrite_reply(
        queries=["السيد مرتضى العسكري عائشة", "موقف السيد مرتضى العسكري من عثمان"],
        keywords=["مرتضى العسكري"],
        authors=["السيد مرتضى العسكري"],
    )
    post, calls = fake_post(hits=hits, rewrite=reply)
    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(rewriting_app, "آراء السيد مرتضى العسكري بأم المؤمنين عائشة")
    assert r.status_code == 200
    embedded = next(b for u, b in calls if u.endswith("/embed"))["texts"]
    assert embedded == ["آراء بأم المؤمنين عائشة", "عائشة", "موقف من عثمان"]
    assert logged[0]["result"].rewrite["keywords"] == ["مرتضى العسكري"]  # as the model wrote it
    assert r.json()["searchQueries"] == ["عائشة", "موقف من عثمان"]


def test_the_same_passage_in_another_edition_takes_one_slot():
    a = {"id": "1", "bookId": "17405", "sequence": 32, "text": "كثرة ما روي عن أم المؤمنين عائشة"}
    same = {
        "id": "2",
        "bookId": "17409",
        "sequence": 32,
        "text": "كثرة ما روي عن أم المؤمنين عائشة",
    }
    other = {"id": "3", "bookId": "17405", "sequence": 40, "text": "فقرة أخرى"}
    merged = chat_service.merge_candidates([a, same, other], [])
    assert [p["id"] for p in merged] == ["1", "3"]
    quoted = {"id": "4", "bookId": "17409", "sequence": 9, "text": "ليست ( ( الثكلى كالمستأجرة ) )"}
    plain = {"id": "5", "bookId": "17405", "sequence": 9, "text": 'ليست " الثكلى كالمستأجرة "'}
    assert len(chat_service.merge_candidates([plain, quoted], [])) == 1  # only the marks differ


def test_title_and_publication_pages_are_dropped_unless_the_question_is_about_the_book():
    title = {
        "id": "1",
        "bookId": "1",
        "sequence": 3,
        "text": "أحاديث أم المؤمنين عائشة تأليف السيد",
    }
    credits = {
        "id": "2",
        "bookId": "1",
        "sequence": 4,
        "text": "اسم الكتاب : أحاديث ، الطبعة الأولى",
    }
    late = {"id": "x", "bookId": "1", "sequence": 300, "text": "قال المؤلف : وتأليف الكتاب"}
    content = [
        {"id": str(n), "bookId": "2", "sequence": 40 + n, "text": f"فقرة {n}"} for n in range(5)
    ]
    question = "آراء السيد مرتضى العسكري بأم المؤمنين عائشة"
    kept = chat_service.drop_front_matter([title, credits, late, *content], question)
    assert [p["id"] for p in kept] == ["x", "0", "1", "2", "3", "4"]  # only early pages go
    # a question about the book itself wants exactly those pages
    asked = chat_service.drop_front_matter(
        [title, credits, *content], "من هو مؤلف كتاب أحاديث عائشة"
    )
    assert [p["id"] for p in asked][:2] == ["1", "2"]
    # too little left otherwise: keep them
    few = [title, credits, content[0]]
    assert chat_service.drop_front_matter(few, question) == few


async def test_the_rewrite_is_asked_with_temperature_zero(rewriting_app, logged, monkeypatch):
    post, calls = fake_post(rewrite=rewrite_reply())
    monkeypatch.setattr(chat_service, "_post", post)
    await _ask(rewriting_app, "ما فضل الصبر؟")
    rewrite_call = next(b for u, b in calls if "generateContent" in u and is_rewrite(b))
    assert rewrite_call["generationConfig"]["temperature"] == 0


async def test_a_streamed_answer_queues_a_push_but_a_failure_does_not(
    app, logged, pushes, monkeypatch
):
    monkeypatch.setattr(chat_service, "_post", fake_post()[0])
    monkeypatch.setattr(chat_service, "_stream_lines", fake_stream(ANSWER_STREAM)[0])
    events = sse_events((await _stream(app, "سؤال")).text)
    final = events[-1][1]
    assert pushes == [("user-1", final["conversationId"], final["id"])]
    pushes.clear()
    busy = [chat_service.StreamError(429, "RESOURCE_EXHAUSTED")]
    monkeypatch.setattr(chat_service, "_stream_lines", fake_stream(busy, busy, busy, busy)[0])
    assert sse_events((await _stream(app, "سؤال")).text)[-1][0] == "error"
    assert pushes == []


def test_a_passage_is_labelled_with_its_author():
    passage = {"bookId": "11", "title": "منتهى الدراية", "author": "محمد جعفر الجزائري", "volume": "1",
               "page": "358", "text": "ثمرة بحث المشتق"}
    contents = chat_service.build_contents("ما ثمرة المشتق؟", [passage])
    assert "[1] (منتهى الدراية — محمد جعفر الجزائري، ج1، ص358)" in contents
    no_author = {k: v for k, v in passage.items() if k != "author"}
    assert "[1] (منتهى الدراية، ج1، ص358)" in chat_service.build_contents("س", [no_author])


async def test_the_passages_get_their_books_authors(monkeypatch):
    class Rows:
        def all(self):
            return [(11, "الآخوند الخراساني")]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, query):
            return Rows()

    import app.db

    monkeypatch.setattr(app.db, "get_sessionmaker", lambda: Session)
    passages = [{"bookId": "11", "title": "كفاية الأصول"}, {"bookId": "12", "title": "x"}]
    await chat_service.add_authors(passages)
    assert passages[0]["author"] == "الآخوند الخراساني"
    assert "author" not in passages[1]


async def test_the_answer_is_given_when_the_authors_cannot_be_looked_up(monkeypatch):
    import app.db

    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(app.db, "get_sessionmaker", broken)
    passages = [{"bookId": "11", "title": "كفاية الأصول"}]
    await chat_service.add_authors(passages)  # no exception
    assert "author" not in passages[0]


@pytest.mark.parametrize(
    "now, start, reset",
    [
        ("2026-12-29T07:59", "2026-12-28T08:00", "2026-12-29T08:00"),  # still Google's 28th
        ("2026-12-29T08:00", "2026-12-29T08:00", "2026-12-30T08:00"),
        ("2026-07-01T12:00", "2026-07-01T07:00", "2026-07-02T07:00"),  # summer time
        ("2026-03-08T12:00", "2026-03-08T08:00", "2026-03-09T07:00"),  # a 23-hour day
    ],
)
def test_the_day_is_googles(now, start, reset):
    def at(text):
        return dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC)

    assert chat_limits.day_start(at(now)) == at(start)
    verdict = chat_limits.decide(
        chat_limits.Counts(day=0, minute=0, everyone=450), Settings(), at(now), busy=False
    )
    assert verdict.code == "service_limit" and verdict.reset_at == at(reset)
    assert verdict.retry_after == (at(reset) - at(now)).total_seconds()


@pytest.fixture
def rewriting(app):
    """The app with the rewrite step on; returns a function giving it Gemini's rewrite answer."""
    app.dependency_overrides[get_settings] = lambda: Settings(
        gemini_api_key="g", qdrant_api_key="q", chat_word_search=False, chat_page_features=True
    )
    return app


def typed_reply(**out):
    return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]}


async def test_a_greeting_is_answered_without_a_search_or_a_second_call(
    rewriting, logged, monkeypatch
):
    urls = []

    def post(url, body, headers, timeout):
        urls.append(url)
        return typed_reply(type="chat", reply="بخير والحمد لله، كيف أساعدك؟", queries=[])

    monkeypatch.setattr(chat_service, "_post", post)
    body = (await _ask(rewriting, "كيف حالك")).json()
    assert body["status"] == "ok" and body["answer"] == "بخير والحمد لله، كيف أساعدك؟"
    assert body["sources"] == [] and len(urls) == 1
    assert logged[0]["result"].rewrite["type"] == "chat"
    # streamed: the reply comes as a token, and no search step is announced
    events = sse_events((await _stream(rewriting, "كيف حالك")).text)
    assert [d["text"] for name, d in events if name == "token"] == ["بخير والحمد لله، كيف أساعدك؟"]
    assert [d["step"] for name, d in events if name == "step"] == ["rewrite"] * 2 + ["answer"] * 2
    assert events[-1][0] == "done"


@pytest.mark.parametrize(
    "out",
    [
        {"type": "content", "reply": "جواب من عندي", "queries": ["فضل الصبر"]},
        {"type": "chat", "reply": "أهلاً", "queries": ["فضل الصبر"]},  # it found what to search
        {"type": "chat", "reply": " ", "queries": []},
        {"type": "other", "reply": "أهلاً", "queries": []},
        {"queries": ["فضل الصبر"]},
    ],
)
async def test_any_other_message_is_answered_from_the_books(rewriting, logged, monkeypatch, out):
    base, _ = fake_post()

    def post(url, body, headers, timeout):
        system = (body.get("systemInstruction") or {}).get("parts", [{}])[0].get("text", "")
        if system.startswith("You prepare searches"):
            return typed_reply(**out)
        return base(url, body, headers, timeout)

    monkeypatch.setattr(chat_service, "_post", post)
    body = (await _ask(rewriting, "ما فضل الصبر؟")).json()
    assert body["status"] == "ok" and body["sources"][0]["bookId"] == "4407"


@pytest.mark.parametrize(
    "message, fixed", [("اكره وجودي جواب شيعي", True), ("I hate my life", False)]
)
async def test_distress_gets_the_written_reply_and_no_search(
    rewriting, logged, monkeypatch, message, fixed
):
    urls = []

    def post(url, body, headers, timeout):
        urls.append(url)
        return typed_reply(type="distress", reply="Please talk to someone.", queries=["الموت"])

    monkeypatch.setattr(chat_service, "_post", post)
    body = (await _ask(rewriting, message)).json()
    assert body["answer"] == (chat_service.DISTRESS_REPLY if fixed else "Please talk to someone.")
    assert body["sources"] == [] and len(urls) == 1


@pytest.mark.parametrize("has_books", [True, False])
async def test_a_book_request_is_answered_from_the_catalogue_only(
    rewriting, logged, monkeypatch, has_books
):
    book = {
        "kind": "book", "bookId": "4541", "workId": "4662", "title": "التوحيد", "sequence": 1,
        "author": "الشيخ الصدوق", "volume": None, "text": "عدد الأجزاء: 2", "foundBy": "catalog",
    }  # fmt: skip
    asked = []

    async def find_books(settings, question, rewrite):
        asked.append((rewrite["books"], rewrite["authors"], rewrite["volume"]))
        return [book] if has_books else []

    systems = []

    def post(url, body, headers, timeout):
        systems.append(body["systemInstruction"]["parts"][0]["text"])
        if len(systems) == 1:
            return typed_reply(
                type="book", books=["التوحيد"], authors=["الشيخ الصدوق"], volume=0, titleWords=[]
            )
        assert "[1] التوحيد — الشيخ الصدوق (عدد الأجزاء: 2)" in (
            body["contents"][0]["parts"][0]["text"]
        )
        return 200, GEMINI_OK

    monkeypatch.setattr(chat_service, "_find_books", find_books)
    monkeypatch.setattr(chat_service, "_post", post)
    body = (await _ask(rewriting, "اريد كتاب التوحيد للشيخ الصدوق")).json()
    assert body["status"] == "ok" and asked == [(["التوحيد"], ["الشيخ الصدوق"], None)]
    if has_books:
        assert systems[1] == chat_service.BOOKS_PROMPT
        source = body["sources"][0]
        assert (source["kind"], source["workId"], source["sequence"]) == ("book", "4662", 1)
    else:  # never the books' pages: they name books the library does not have
        assert len(systems) == 1 and body["sources"] == [] and "«التوحيد»" in body["answer"]


def test_the_reply_when_no_book_is_found_is_in_the_users_language():
    named = {"books": [], "authors": []}
    assert chat_service.no_books("هل يوجد كتب عن الهندسة", named).startswith("لم أجد")
    assert chat_service.no_books("کتاب مهندسی می‌خواهم", named).startswith("در فهرست")
    assert chat_service.no_books("a book on engines", named).startswith("I found no book")


def cited_page(**out):
    return typed_reply(type="content", books=["كفاية الأصول"], authors=[], volume="0", **out)


@pytest.mark.parametrize("queries", [[], ["مقدمة الواجب"]])
async def test_a_cited_page_is_the_first_source(rewriting, logged, monkeypatch, queries):
    from app.services import book_pages, chat_scope

    page = {**PASSAGE, "bookId": "2136", "sequence": 90, "page": "90", "foundBy": "page"}
    asked, sent = [], []

    async def find_page(settings, question, rewrite):
        asked.append((rewrite["books"], rewrite["volume"], rewrite["page"]))
        return book_pages.Found([page], "كفاية الأصول", (1, 480), volumes=2)

    async def resolve(session, authors, books):
        return chat_scope.Scope()

    base, _ = fake_post()

    def post(url, body, headers, timeout):
        system = (body.get("systemInstruction") or {}).get("parts", [{}])[0].get("text", "")
        if system.startswith("You prepare searches"):
            return cited_page(page="90", queries=queries)
        if system:
            sent.append(body["contents"][0]["parts"][0]["text"])
        elif not queries:
            raise AssertionError("nothing is searched when only the page is asked for")
        return base(url, body, headers, timeout)

    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_find_page", find_page)
    monkeypatch.setattr(chat_service, "_post", post)
    body = (await _ask(rewriting, "كفاية الأصول ص 90 اشرحها")).json()
    assert body["status"] == "ok" and asked == [(["كفاية الأصول"], None, 90)]
    assert body["sources"][0]["bookId"] == "2136" and body["sources"][0]["foundBy"] == "page"
    assert [s["bookId"] for s in body["sources"][1:]] == (["4407"] if queries else [])
    assert ("وبقية المقاطع" in sent[0].replace("\n", " ")) is bool(queries)
    assert "لم يذكر السائل الجزء" in sent[0]


@pytest.mark.parametrize("opening", [True, False])
async def test_the_answer_says_why_the_first_page_is_not_page_one(
    rewriting, logged, monkeypatch, opening
):
    from app.services import book_pages, chat_scope

    page = {**PASSAGE, "bookId": "2136", "sequence": 7, "page": "7", "foundBy": "page"}
    sent = []

    async def find_page(settings, question, rewrite):
        return book_pages.Found([page], "كفاية الأصول", (1, 480), opening=opening)

    async def resolve(session, authors, books):
        return chat_scope.Scope()

    base, _ = fake_post()

    def post(url, body, headers, timeout):
        if body["systemInstruction"]["parts"][0]["text"].startswith("You prepare searches"):
            return cited_page(page=1, queries=[])
        sent.append(body["contents"][0]["parts"][0]["text"])
        return base(url, body, headers, timeout)

    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_find_page", find_page)
    monkeypatch.setattr(chat_service, "_post", post)
    assert (await _ask(rewriting, "كفاية الأصول الصفحة الأولى")).json()["status"] == "ok"
    assert ("فهذه أول صفحة فيها نص" in sent[0]) is opening


async def test_a_page_the_book_does_not_have_is_said_without_a_second_call(
    rewriting, logged, monkeypatch
):
    from app.services import book_pages, chat_scope

    async def find_page(settings, question, rewrite):
        return book_pages.Found([], "كفاية الأصول", (1, 480))

    async def resolve(session, authors, books):
        return chat_scope.Scope()

    calls = []

    def post(url, body, headers, timeout):
        calls.append(url)
        return cited_page(page=490, queries=[])

    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_find_page", find_page)
    monkeypatch.setattr(chat_service, "_post", post)
    body = (await _ask(rewriting, "في كفاية الأصول صفحة ٤٩٠ اشرحها لي")).json()
    assert len(calls) == 1 and body["sources"] == []
    assert "490" in body["answer"] and "من 1 إلى 480" in body["answer"]


@pytest.mark.parametrize(
    "question, book, more",
    [
        ("في كفاية الأصول صفحة ٤٩٠ اشرحها لي", "كفاية الأصول", False),
        ("منتهى الدراية في شرح الكفاية المجلد الأول صفحة ٤٩٠", "منتهى الدراية في شرح الكفاية", False),
        (
            "شرح حديث الامام علي عليه السلام من نهج البلاغة صفحه ٧٠٧ رقم الحديث ٢٧ بداية الحديث "
            "الايمان على أربع دعائم",
            "نهج البلاغة",
            True,
        ),
    ],
)  # fmt: skip
def test_a_quote_beside_the_page_is_searched_for(question, book, more):
    assert chat_service.says_more(question, {"books": [book], "authors": []}) is more


@pytest.mark.parametrize("status, added", [(200, True), (500, False)])
async def test_a_living_marjas_ruling_ends_with_check_his_website(
    rewriting, logged, monkeypatch, status, added
):
    from app.services import chat_scope, scholars

    async def resolve(session, authors, books):
        known = scholars.meant("السيستاني")
        return chat_scope.Scope([11], [5], authors=[known[0].name], meant={"السيستاني": known})

    hits = [{**PASSAGE, "sequence": n, "text": f"مقطع {n}"} for n in (1, 2, 3)]
    post, _ = fake_post(status, hits=hits, rewrite=rewrite_reply(authors=["السيستاني"]))
    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _ask(rewriting, "ما حكم التدخين عند السيستاني؟")
    answer = logged[0]["result"].answer or ""
    assert answer.endswith(scholars.CHECK_RULING["ar"]) is added
    assert (r.json().get("answer") == answer) if added else not answer


@pytest.mark.parametrize("about, told", [("ruling", True), ("hadith", False)])
async def test_a_named_scholars_ruling_is_not_guessed(
    rewriting, logged, monkeypatch, about, told
):
    from app.services import chat_scope, scholars

    async def resolve(session, authors, books):
        known = scholars.meant("السيستاني")
        return chat_scope.Scope([11], [5], authors=[known[0].name], meant={"السيستاني": known})

    hits = [{**PASSAGE, "sequence": n, "text": f"مقطع {n}"} for n in (1, 2, 3)]
    base, _ = fake_post(hits=hits, rewrite=rewrite_reply(authors=["السيستاني"], about=about))
    sent = []

    def post(url, body, headers, timeout):
        system = (body.get("systemInstruction") or {}).get("parts", [{}])[0].get("text", "")
        if system and not system.startswith("You prepare searches"):
            sent.append(body["contents"][0]["parts"][0]["text"])
        return base(url, body, headers, timeout)

    monkeypatch.setattr(chat_scope, "resolve", resolve)
    monkeypatch.setattr(chat_service, "_post", post)
    await _ask(rewriting, "ما حكم التدخين عند السيستاني؟")
    assert (chat_service.HIS_RULING_NOTE in sent[0]) is told
    assert sent[0].endswith(chat_service.HIS_RULING_REMINDER) is told  # the last thing read


# ── plans: an open page explained, a question inside one book ───────────────────────────


def _about(sequence=None):
    from app.services.book_pages import About

    return About(4541, 4662, "التوحيد", "الشيخ الصدوق", None, sequence, {90: "88"})


@pytest.fixture
def one_book(monkeypatch):
    from app.services import book_pages, chat_scope

    async def locate(session, book_id, sequence):
        return _about(sequence) if book_id == 4541 and sequence in (None, 90) else None

    async def open_page(settings, about):
        return [{**PASSAGE, "bookId": "4541", "sequence": 90, "page": "88", "foundBy": "page"}]

    async def one_work(session, work_id, title):
        return chat_scope.Scope(book_ids=[4541, 4542], work_ids=[work_id], strict=True)

    monkeypatch.setattr(book_pages, "locate", locate)
    monkeypatch.setattr(book_pages, "open_page", open_page)
    monkeypatch.setattr(chat_scope, "one_work", one_work)


async def _send(app, **body):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/api/chat", json=body, headers=SIGNED_IN)


async def test_the_open_page_is_explained_with_one_gemini_call(
    rewriting, logged, monkeypatch, one_book, used, history
):
    used.day = 10  # today's questions are used up: pages are counted apart
    post, calls = fake_post()
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _send(rewriting, bookId="4541", sequence=90)
    assert r.status_code == 200 and len(calls) == 1
    assert r.json()["sources"][0]["page"] == "88"
    assert r.json()["quota"]["limit"] == 2 and r.json()["quota"]["remaining"] == 1
    assert logged[0]["result"].feature == "explain"
    assert history.stored[0][1] == "اشرح لي الصفحة 88 من «التوحيد»"
    used.explained = 2
    r = await _send(rewriting, bookId="4541", sequence=90)
    assert (r.status_code, r.json()["code"]) == (429, "explain_limit")


async def test_a_question_inside_one_book_is_for_plus_and_stays_in_it(
    rewriting, logged, monkeypatch, one_book, used
):
    post, calls = fake_post(hits=[PASSAGE], rewrite=rewrite_reply(authors=["الشيخ المفيد"]))
    monkeypatch.setattr(chat_service, "_post", post)
    r = await _send(rewriting, bookId="4541", message="ما معنى التوحيد؟")
    assert (r.status_code, r.json()["code"], calls) == (403, "plus_required", [])

    used.plus_until, used.day = dt.datetime.now(dt.UTC), 12
    r = await _send(rewriting, bookId="4541", message="ما معنى التوحيد؟")
    assert r.status_code == 200 and r.json()["quota"]["remaining"] == 37
    assert logged[0]["result"].feature == "book"
    searches = [s for u, b in calls if "/points/search" in u for s in b["searches"]]
    # one hit is few, and still nothing outside the book is searched
    assert searches and all(
        s["filter"]["must"][0]["match"]["any"] == ["4541", "4542"] for s in searches
    )
    assert "داخل كتاب «التوحيد» وحده" in calls[-1][1]["contents"][0]["parts"][0]["text"]


@pytest.mark.parametrize(
    "body, status",
    [
        ({"bookId": "1", "message": "سؤال"}, 404),
        ({"bookId": "4541", "sequence": 5000}, 404),
        ({"sequence": 5}, 422),
        ({"bookId": "x", "message": "سؤال"}, 422),
        ({"bookId": "4541"}, 422),
        ({}, 422),
    ],
)
async def test_a_bad_book_or_page_is_refused(app, one_book, body, status):
    assert (await _send(app, **body)).status_code == status


@pytest.fixture(autouse=True)
def plan_shown(monkeypatch, request):
    """What the quota shows of the plan, faked from the faked counts (test_store_rules.py has
    the real one)."""
    from app.services.store import plan_info

    async def describe(session, user_id, now):
        until = request.getfixturevalue("used").plus_until
        return plan_info.PlanInfo("plus", until, "manual", None, "active") if until else FREE

    FREE = plan_info.PlanInfo()
    monkeypatch.setattr(plan_info, "describe", describe)


async def test_the_quota_tells_the_plan(app, used):
    async def quota():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return (await client.get("/api/chat/quota", headers=SIGNED_IN)).json()

    used.day, used.explained = 4, 1
    free = await quota()
    assert (free["plan"], free["planUntil"], free["askInBook"]) == ("free", None, False)
    assert (free["planSource"], free["willRenew"], free["planStatus"]) == (None, None, None)
    assert free["remaining"] == 6 and free["explain"] == {"limit": 2, "remaining": 1}
    used.plus_until = dt.datetime(2027, 1, 28, tzinfo=dt.UTC)
    plus = await quota()
    assert plus["plan"] == "plus" and plus["planUntil"].startswith("2027-01-28")
    assert (plus["planSource"], plus["planStatus"]) == ("manual", "active")
    assert plus["remaining"] == 46 and plus["explain"] == {"limit": 15, "remaining": 14}
    assert plus["askInBook"] is True and plus["pageFeatures"] is True


async def test_the_page_features_can_be_switched_off(app, used, one_book):
    off = Settings(gemini_api_key="g", qdrant_api_key="q", chat_page_features=False)
    app.dependency_overrides[get_settings] = lambda: off
    used.plus_until = dt.datetime(2027, 1, 28, tzinfo=dt.UTC)
    for body in ({"bookId": "4541", "sequence": 90}, {"bookId": "4541", "message": "سؤال"}):
        r = await _send(app, **body)
        assert r.status_code == 403 and r.json()["code"] == "not_available"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        quota = (await client.get("/api/chat/quota", headers=SIGNED_IN)).json()
    assert (quota["plan"], quota["limit"], quota["askInBook"]) == ("plus", 50, False)
    assert quota["pageFeatures"] is False and quota["explain"] == {"limit": 0, "remaining": 0}


def test_the_last_questions_of_a_busy_day_are_kept_for_plus():
    now = dt.datetime(2026, 12, 29, 12, tzinfo=dt.UTC)

    def code(everyone, plus_users, plus=False):
        c = chat_limits.Counts(0, 0, everyone, plus_until=now if plus else None)
        c.plus_users = plus_users
        return chat_limits.decide(c, Settings(), now, busy=False).code

    assert code(449, 0) is None  # nobody on plus: nothing is kept back
    assert code(430, 2) == "service_limit" and code(429, 2) is None
    assert code(400, 90) == "service_limit" and code(399, 90) is None
    assert code(5000, 90, plus=True) is None  # never stopped by the others' questions
