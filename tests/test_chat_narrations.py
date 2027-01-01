"""Narrations the user describes: what is searched for them, and their places in the answer."""

import json

import pytest

from app.config import Settings
from app.services import book_pages, chat_narrations, chat_service, chat_sources
from app.services.chat_sources import Preference

TWO = [
    {"text": "نص الأولى", "chapter": "باب الأولى", "words": ["كلمات الأولى", "غيرها", "ثالثة"]},
    {"text": "نص الثانية"},
]


def p(book, page, score=0.5):
    return {"id": f"{book}:{page}", "bookId": str(book), "sequence": page, "score": score,
            "text": f"نص {book} {page}", "title": "ك"}  # fmt: skip


def test_what_the_model_wrote_is_read_with_care():
    first, second = chat_narrations.read(TWO)
    assert first["words"] == ["كلمات الأولى", "غيرها"]
    assert second == {"text": "نص الثانية", "chapter": "نص الثانية", "words": []}
    assert chat_narrations.read([{"text": " "}, "x", {"words": ["a"]}, {"text": 5}]) == []
    assert chat_narrations.read(None) == [] and len(chat_narrations.read(TWO * 3)) == 3


def test_each_narration_has_its_own_places():
    a, b = [p(1, n) for n in range(1, 6)], [p(2, 1)]
    found = [p(1, 1), p(3, 1)]
    order = [x["id"] for x in chat_narrations.first_places([a, b], found)]
    assert order == ["1:1", "2:1", "1:2", "1:3", "3:1"]
    assert len(chat_narrations.first_places([a, b, []], [])) == 3
    assert chat_narrations.first_places([[], []], found) == found


@pytest.fixture
def ask(monkeypatch):
    seen = {"embedded": [], "searched": [], "words": [], "sent": ""}

    def embed(settings, texts):
        seen["embedded"].append(texts)
        return [[t] for t in texts]

    def search(settings, vectors, limit=None, book_ids=None):
        told = [v[0] for v in vectors]
        seen["searched"].append((told, book_ids))
        if seen.get("broken") and told[0].startswith("نص ال"):
            raise RuntimeError("qdrant")
        return [p(7 if told[0].startswith("نص الأولى") else 8 if told[0] == "نص الثانية" else 9, 20)]

    async def words(settings, keywords, scope=None):
        seen["words"].append(keywords)
        return [], {"ms": 1}

    async def nothing(*_):
        return ""

    async def prefer(kind, other, language):
        return Preference(kind, [[21]], kind == "ruling") if kind else None

    monkeypatch.setattr(book_pages, "widen", lambda *_: None)
    monkeypatch.setattr(chat_service, "_embed", embed)
    monkeypatch.setattr(chat_service, "_search", search)
    monkeypatch.setattr(chat_service, "_word_search", words)
    monkeypatch.setattr(chat_service, "add_authors", nothing)
    monkeypatch.setattr(chat_service, "library_facts", nothing)
    monkeypatch.setattr(chat_sources, "preference", prefer)

    async def run(**rewrite):
        def post(url, body, headers, timeout):
            if body["systemInstruction"]["parts"][0]["text"].startswith("You prepare"):
                said = json.dumps({"type": "content", "queries": ["بحث"], **rewrite})
            else:
                said, seen["sent"] = "جواب [1]", json.dumps(body, ensure_ascii=False)
            return 200, {"candidates": [{"content": {"parts": [{"text": said}]}}]}

        monkeypatch.setattr(chat_service, "_post", post)
        result = await chat_service.answer(Settings(gemini_api_key="g", qdrant_api_key="q"), "سؤال")
        return [s["bookId"] for s in result.sources]

    return run, seen


async def test_each_is_searched_on_its_own_in_the_main_books(ask):
    run, seen = ask
    assert (await run(about="hadith", narrations=TWO))[:2] == ["7", "8"]
    assert len(seen["embedded"]) == 1  # one call for all the texts
    assert (["نص الأولى", "باب الأولى"], [21]) in seen["searched"]
    assert (["نص الثانية", "نص الثانية"], [21]) in seen["searched"]
    assert (["سؤال", "بحث"], None) in seen["searched"]
    assert ["كلمات الأولى", "غيرها"] in seen["words"]
    assert "لم أجدها في هذا البحث" in seen["sent"]
    assert "نص الأولى" not in seen["sent"]  # a guess is never shown to the answer model


async def test_not_for_a_ruling_or_when_none_is_described(ask):
    run, seen = ask
    assert await run(about="ruling", narrations=TWO) == ["9"]
    assert await run(about="hadith", narrations=[]) == ["9"]
    assert "لم أجدها في هذا البحث" not in seen["sent"]


async def test_the_usual_searches_answer_when_it_fails(ask):
    run, seen = ask
    seen["broken"] = True
    assert await run(about="hadith", narrations=TWO) == ["9"]
