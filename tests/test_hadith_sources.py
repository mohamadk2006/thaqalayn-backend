"""POST /api/hadith/sources: the searches are faked; the checking, grouping, ordering and
labelling are real."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import hadith as hadith_api
from app.config import Settings, get_settings
from app.db import get_session
from app.main import create_app
from app.services import hadith_sources as hs

HADITH = "الصبر من الإيمان بمنزلة الرأس من الجسد فإذا ذهب الرأس ذهب الجسد"
SIGNED_IN = {"Authorization": "Bearer user-1"}

PAGES = {
    # al-Kafi, two editions: the hadith in full; the older Musannaf: part of it
    (1918, 87): "قال أبو عبد الله عليه السلام: الصَّبْرُ مِنَ الإِيمَانِ بِمَنْزِلَةِ الرَّأْسِ مِنَ الْجَسَدِ فَإِذَا ذَهَبَ الرَّأْسُ ذَهَبَ الْجَسَدُ",
    (1917, 87): "الصبر من الإيمان « 1 » بمنزلة الرأس من الجسد ؛ فإذا ذهب الرأس ذهب الجسد « 2 »",
    (500, 229): "وقال علي: الصبر من الإيمان بمنزلة الرأس من الجسد، ولا إيمان لمن لا صبر له",
    # a commentary that runs onto its next page
    (700, 10): "قوله عليه السلام الصبر من الإيمان بمنزلة الرأس",
    (700, 11): "من الجسد فإذا ذهب الرأس ذهب الجسد، أي أن الصبر أصل",
    # a page with the phrase but not the hadith
    (900, 5): "باب الصبر من الإيمان وفيه كلام كثير عن الصبر والشكر",
}
BOOKS = {
    "1918": {"workId": 1, "title": "الكافي", "authorId": 9, "author": "الكليني", "deathLabel": "329 هـ",
             "deathYear": 329, "subjects": [("مصادر الحديث الشيعية - القسم العام", "shia")]},
    # the same author under a second record, without a death year
    "1917": {"workId": 2, "title": "الكافي ( مُشَكَّل )", "authorId": 99, "author": "الكليني",
             "deathLabel": None, "deathYear": None, "subjects": [("مصادر الحديث الشيعية - القسم العام", "shia")]},
    "500": {"workId": 3, "title": "المصنف", "authorId": 4, "author": "ابن أبي شيبة", "deathLabel": "235 هـ",
            "deathYear": 235, "subjects": [("مصادر الحديث السنية - القسم العام", "other")]},
    "700": {"workId": 4, "title": "شرح أصول الكافي", "authorId": 5, "author": "المازندراني",
            "deathLabel": "قرن 11", "deathYear": 11, "subjects": [("مصادر الحديث الشيعية - القسم العام", "shia")]},
    "900": {"workId": 5, "title": "كتاب آخر", "authorId": 6, "author": "مؤلف", "deathLabel": None,
            "deathYear": None, "subjects": []},
}


@pytest.fixture
def fakes(monkeypatch):
    async def common_words():
        return {"من": 0.5, "الجسد": 0.001}

    async def phrase_pages(settings, phrase):
        return [
            SimpleNamespace(bookId=str(b), pageSequence=s, volume=2, page=str(s))
            for (b, s), text in PAGES.items()
            if hs.normalize(phrase) in hs.normalize(text)
        ]

    def page_text(settings, book_id, sequence, cache):
        return PAGES.get((book_id, sequence))

    meaning = []

    def meaning_passages(settings, text):
        return meaning

    async def book_info(ids):
        return {str(i): BOOKS[str(i)] for i in ids}

    monkeypatch.setattr(hs, "common_words", common_words)
    monkeypatch.setattr(hs, "phrase_pages", phrase_pages)
    monkeypatch.setattr(hs, "page_text", page_text)
    monkeypatch.setattr(hs, "meaning_passages", meaning_passages)
    monkeypatch.setattr(hs, "book_info", book_info)
    return SimpleNamespace(meaning=meaning)


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    from app.api.errors import ApiError
    from app.services import auth_service

    async def caller(session, authorization):
        if not authorization or not authorization.startswith("Bearer "):
            raise ApiError(401, "token_expired")
        return SimpleNamespace(user=SimpleNamespace(id=authorization.split()[-1]))

    monkeypatch.setattr(auth_service, "caller", caller)
    hadith_api._recent.clear()


async def _post(body, headers=SIGNED_IN):
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings()
    app.dependency_overrides[get_session] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/api/hadith/sources", json=body, headers=headers)


async def test_sources_are_checked_grouped_and_oldest_first(fakes):
    r = await _post({"text": HADITH})
    assert r.status_code == 200
    sources = r.json()["sources"]
    # the page that only has a phrase is not a source; the commentary is found across its two pages
    assert [s["title"] for s in sources] == ["المصنف", "الكافي", "شرح أصول الكافي"]
    musannaf, kafi, sharh = sources
    assert musannaf["match"] == "partial" and musannaf["sect"] == "sunni" and musannaf["role"] == "hadith"
    # two editions, one source, the vowelled text matched like the plain one
    assert kafi["match"] == "full" and kafi["score"] == 1.0 and kafi["placeCount"] == 2
    assert {e["title"] for e in kafi["editions"]} == {"الكافي", "الكافي ( مُشَكَّل )"}
    assert kafi["sect"] == "shia" and kafi["role"] == "hadith" and kafi["deathYear"] == 329
    # «قرن 11» sorts as 1050, not as the year 11
    assert sharh["deathYear"] == 1050 and sharh["role"] == "commentary"
    place = kafi["places"][0]
    assert place["snippet"][place["matchStart"] : place["matchEnd"]]  # the matched phrase, for highlighting
    assert place["foundBy"] == ["words"]


async def test_only_one_sect(fakes):
    r = await _post({"text": HADITH, "sect": "sunni"})
    assert [s["title"] for s in r.json()["sources"]] == ["المصنف"]


async def test_a_page_found_by_meaning_only_is_checked_too(fakes):
    fakes.meaning.append(
        {"bookId": "900", "sequence": 99, "volume": None, "page": "99",
         "text": "روي أن الصبر من الإيمان بمنزلة الرأس من الجسد فإذا ذهب الرأس ذهب الجسد"}
    )
    sources = (await _post({"text": HADITH})).json()["sources"]
    found = next(s for s in sources if s["title"] == "كتاب آخر")
    assert found["places"][0]["foundBy"] == ["meaning"] and found["deathYear"] is None
    assert sources[-1]["title"] == "كتاب آخر"  # no death year: last


async def test_sign_in_length_and_rate_limit(fakes):
    assert (await _post({"text": HADITH}, headers={})).status_code == 401
    r = await _post({"text": "الصبر من الإيمان"})
    assert r.status_code == 422 and r.json()["code"] == "text_too_short"
    hadith_api._recent.clear()
    codes = [(await _post({"text": HADITH})).status_code for _ in range(hs_limit() + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {200}


def hs_limit():
    return hadith_api.HADITH_PER_MINUTE


def test_helpers():
    assert hs.death_year("قرن 7", 7) == 650 and hs.death_year("٣٢٩ هـ", 329) == 329
    assert hs.death_year("قرن ١٣", None) == 1250 and hs.death_year(None, None) is None
    assert hs.base_title("الكافي ( دار الحديث )") == "الكافي"
    assert hs.role_of("الحاشية على أصول الكافي", []) == "commentary"
    assert hs.role_of("مشكاة الأنوار", ["مصادر الحديث الشيعية - القسم العام"]) == "hadith"
    assert hs.sect_of([("فقه المذهب الحنفي", "other")]) == "sunni"
    assert hs.sect_of([("مصادر التاريخ والجغرافيا", "other")]) is None
    # phrases of only very common words are not searched
    assert hs.probes_of("من في على من في على من".split(), {"من": 0.5, "في": 0.5, "على": 0.5}) == []
