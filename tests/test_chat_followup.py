"""Messages that go on with the chat, and the whole pages behind the best passages."""

import json

import pytest

from app.config import Settings
from app.services import book_pages, chat_followup, chat_service
from app.services.chat_followup import Shown


def passage(n, book="10", **more):
    return {"bookId": book, "sequence": n, "title": f"كتاب {book}", "page": str(n),
            "text": f"نص الصفحة {n}", **more}  # fmt: skip


def typed(**out):
    return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]}


ANSWER = "الصبر رأس الإيمان [2]، وهو صبران [1، 3]."
EARLIER = [("user", "ما فضل الصبر؟"), ("assistant", ANSWER)]
SHOWN = [Shown(ANSWER, [passage(1), passage(2), passage(3), passage(4)])]


@pytest.fixture
def chat(monkeypatch):
    """Runs one message with the rewrite step's answer given; tells what was sent and searched."""
    monkeypatch.setattr(book_pages, "widen", lambda settings, passages: None)
    sent, searched = [], []
    found = [passage(2), passage(3), passage(7), passage(8)]

    def search(settings, vectors, limit=None, book_ids=None):
        searched.append(limit)
        return [dict(p) for p in found]

    async def same(passages):
        return None

    async def facts():
        return ""

    monkeypatch.setattr(chat_service, "_search", search)
    monkeypatch.setattr(chat_service, "_embed", lambda s, texts: searched.append(texts) or [[0.1]])
    monkeypatch.setattr(chat_service, "add_authors", same)
    monkeypatch.setattr(chat_service, "library_facts", facts)

    async def run(message, history=EARLIER, shown=SHOWN, **rewrite):
        def post(url, body, headers, timeout):
            system = body["systemInstruction"]["parts"][0]["text"]
            text = body["contents"][0]["parts"][0]["text"]
            sent.append((system, text))
            if system.startswith("You prepare searches"):
                return typed(**rewrite)
            return 200, {"candidates": [{"content": {"parts": [{"text": "جواب [2]"}]}}]}

        monkeypatch.setattr(chat_service, "_post", post)
        settings = Settings(gemini_api_key="g", qdrant_api_key="q", chat_word_search=False)
        return await chat_service.answer(settings, message, history=history, shown=shown)

    return run, sent, searched


async def test_a_message_about_the_answer_is_answered_from_it_without_a_search(chat):
    run, sent, searched = chat
    result = await run("اختصر", type="talk")
    assert result.status == "ok", result.error
    assert result.rewrite["type"] == "talk" and not searched and len(sent) == 2
    system, text = sent[1]
    assert system == chat_followup.TALK_PROMPT
    assert "الصبر رأس الإيمان [2]، وهو صبران [1][3]." in text
    assert text.endswith(f"رسالة المستخدم الآن: اختصر\n\n{chat_followup.TALK_REMINDER}")
    assert "المرفق" not in system  # the model repeats the words it is told with
    # only the sources the answer named are read again
    assert [p["sequence"] for p in result.sources] == [1, 2, 3]
    assert "[2] (كتاب 10، ص2)" in text


def test_two_answers_compared_keep_their_own_sources_under_different_numbers():
    first = Shown("يجوز عند الأول [1].", [passage(20, "1"), passage(21, "1")])
    second = Shown("الأحوط تركه عند الثاني [1][2]، وقيل [9].", [passage(5, "2"), passage(20, "1")])
    history = [("user", "س"), ("assistant", first.text), ("user", "والثاني؟"),
               ("assistant", second.text), ("assistant", "أقدم [4]")]  # fmt: skip
    sources, told = chat_followup.renumbered([second, first], history)
    assert [(p["bookId"], p["sequence"]) for p in sources] == [("1", 20), ("2", 5)]
    assert told[1][1] == "يجوز عند الأول [1]."
    assert told[3][1] == "الأحوط تركه عند الثاني [2][1]، وقيل ."
    assert told[4][1] == "أقدم "


@pytest.mark.parametrize(
    "history, out",
    [
        ([], {"type": "talk"}),  # the chat's first message
        (EARLIER, {"type": "talk", "queries": ["الصبر عند المعتزلة"]}),  # it found what to search
    ],
)
async def test_talk_that_needs_the_books_is_searched(chat, history, out):
    run, _, searched = chat
    result = await run("وماذا عن المعتزلة؟", history=history, **out)
    assert result.rewrite["type"] == "content" and searched


async def test_more_leaves_out_what_was_shown_and_searches_the_topic_only(chat):
    run, sent, searched = chat
    result = await run("غيرها", type="content", more=True, queries=["منزلة الصابرين"])
    assert searched[0] == ["منزلة الصابرين"]  # not «غيرها»
    assert [p["sequence"] for p in result.sources] == [7, 8]
    assert chat_followup.more_note(["منزلة الصابرين"]) in sent[1][1]
    assert sent[1][1].endswith(chat_followup.MORE_REMINDER)


async def test_what_was_said_is_seen_whole_when_more_is_asked_for(chat):
    run, sent, _ = chat
    history = [("user", "س"), ("assistant", "ا" * 3000), ("user", "اختصر"), ("assistant", "ب")]
    await run("المزيد", history=history, type="content", more=True, queries=["الصبر"])
    await run("وعند الصادق؟", history=history, type="content", queries=["الصبر"])
    assert "ا" * 3000 in sent[1][1] and "ا" * 1300 not in sent[3][1]
    assert sent[3][1].endswith(chat_service.REMINDER)


async def test_more_with_nothing_new_still_answers(chat):
    run, _, _ = chat
    told = [Shown("[1][2][3][4]", [passage(2), passage(3), passage(7), passage(8)])]
    result = await run("المزيد", shown=told, type="content", more=True, queries=["الصبر"])
    assert result.status == "ok" and len(result.sources) == 4


@pytest.mark.parametrize("held, note", [(3, "more"), (2, "none")])
async def test_other_books_than_those_listed(chat, monkeypatch, held, note):
    run, sent, _ = chat
    books = [passage(1, str(i), kind="book", workId=str(i)) for i in range(1, held + 1)]

    async def find(settings, question, rewrite):
        return [dict(b) for b in books]

    monkeypatch.setattr(chat_service, "_find_books", find)
    shown = [Shown("**كتاب** [1] و**كتاب** [2]", books[:2])]
    result = await run("غيرها", shown=shown, type="book", more=True, titleWords=["الصبر"])
    assert [b["workId"] for b in result.sources] == (["3"] if held == 3 else ["1", "2"])
    notes = {"more": chat_followup.more_note([]), "none": chat_followup.NO_MORE_BOOKS_NOTE}
    assert notes[note] in sent[1][1]


def test_the_last_answer_is_read_whole_and_the_rewrite_sees_more_of_it():
    long = "ا" * 5000
    text = chat_followup.build("ترجمه", [], [("user", "س"), ("assistant", long)], chat_service._where)
    assert long in text
    seen = chat_service.format_history([("user", "س"), ("assistant", long)], chat_service.LAST_CHARS)
    assert seen.count("ا") < 2600 and chat_service.format_history([]) == ""


@pytest.fixture
def book(monkeypatch):
    pages = {1: "نهاية السؤال السابق", 2: "س 50 : هل يجوز للنساء التَّغَنِّي في زفاف العروس ؟ ج : لا بأس",
             3: "على النحو المتعارف ، وأما في غيرها فلا يجوز بحال ."}  # fmt: skip
    monkeypatch.setattr(book_pages, "_text", lambda s, b, n: pages.get(n))
    return pages


def test_a_passage_is_read_with_its_page_and_the_ones_around_it(book):
    p = passage(2, text="هل يجوز للنساء التغني في زفاف العروس")
    book_pages.widen(None, [p])
    assert "فلا يجوز بحال" in p["full"] and "نهاية السؤال السابق" in p["full"]
    assert p["text"] == "هل يجوز للنساء التغني في زفاف العروس"  # what the app shows
    assert "فلا يجوز بحال" in chat_service.build_contents("س", [p])


def test_neighbours_are_sent_once_and_a_passage_not_on_its_page_is_left_alone(book):
    two, three = passage(2, text=book[2][:60]), passage(3, text=book[3])
    lost = passage(1, text="كلام ليس في هذه الصفحة من الكتاب أبداً")
    again = passage(2, text=book[2][:60])
    book_pages.widen(None, [two, three, lost, again])
    assert "فلا يجوز بحال" not in two["full"] and "full" not in lost and "full" not in again


def test_a_book_that_cannot_be_read_does_not_stop_the_answer(monkeypatch):
    def broken(*a):
        raise OSError("gone")

    monkeypatch.setattr(book_pages, "_text", broken)
    p = passage(2)
    book_pages.widen(None, [p])
    assert "full" not in p


def test_a_rewrite_that_is_not_json_is_asked_of_the_next_model(monkeypatch):
    replies = [(200, {"candidates": [{"content": {"parts": [{"text": '{"type": "cont'}]}}]}),
               typed(type="content", more=True, queries=["الصبر"])]  # fmt: skip
    monkeypatch.setattr(chat_service, "_post", lambda *a: replies.pop(0))
    settings = Settings(
        gemini_api_key="g", gemini_rewrite_model="a", gemini_rewrite_fallback_models="b"
    )
    queries, _, _, info = chat_service._rewrite(settings, "المزيد", EARLIER)
    assert queries == ["الصبر"] and info["more"] and info["model"] == "b"


@pytest.mark.parametrize(
    "message, which",
    [
        ("ايهم افضل للمبتدئ", True),
        ("أيهم أفضل؟", True),
        ("انصحني بواحد", True),
        ("أفضل واحد بينهم", True),
        ("أفضل كتاب في الأخلاق", False),
        ("أفضل الأعمال", False),
        ("غيرها", False),
        ("أريد كتباً في الفقه", False),
    ],
)
def test_choosing_among_the_listed_books_is_not_a_new_request(monkeypatch, message, which):
    assert chat_followup.asks_which(message) is which
    monkeypatch.setattr(chat_service, "_post", lambda *a: typed(type="book", queries=["كتب"]))
    _, _, _, info = chat_service._rewrite(Settings(gemini_api_key="g"), message, EARLIER)
    assert info["type"] == ("talk" if which else "book")
