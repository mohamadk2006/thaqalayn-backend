"""Which books a question should be answered from, by what it asks for.

The library also holds the books of other schools, and a search by meaning does not know whose
ruling the user wants: one answer in five about a ruling cited a Sunni book. So the rewrite step
says what is asked for ("ruling", "hadith" or "tafsir") and here it becomes lists of books:

- a ruling: only the Shia books of fiqh, half of the places for the fatwas of the maraji';
- a hadith or a virtue, and a verse: the main books first, then the rest of the library.

Not when the user asks for another school, a comparison, or names the author or book.
The owner approved the lists on 2027-01-01.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from sqlalchemy import text

KINDS = ("ruling", "hadith", "tafsir")

FATWAS = ["فقه الشيعة - فتاوى المراجع"]
FIQH = [
    "فقه الشيعة إلى القرن الثامن",
    "فقه الشيعة من القرن الثامن",
    "مصادر الحديث الشيعية - قسم الفقه",
]
# In those subjects, but they set out the other schools' rulings beside ours, or are not Shia.
COMPARE_SCHOOLS = [1391, 2630, 5531, 5856, 6259, 14622, 14913]
FILED_ELSEWHERE = [9295]  # «جامع الأحكام الشرعية» للسبزواري: fatwas, under hadith in the catalogue

MAIN_WORKS = {  # ids of works
    "hadith": [
        *(1878, 10425, 1877),  # الكافي
        *(1226, 5252, 1102),  # من لا يحضره الفقيه، تهذيب الأحكام، الاستبصار
        *(5339, 5263, 3248, 584, 6567, 23),  # الوسائل، المستدرك، البحار، الوافي، جامع الأحاديث
        *(178, 4662, 2129, 10216, 921, 3971, 2152, 2241),  # الشيخ الصدوق
        *(3670, 3648, 14612, 18268),  # نهج البلاغة
        *(4528, 4245, 4240, 13386),  # الصحيفة السجادية
        *(1863, 5527, 2583, 569),  # كامل الزيارات، تحف العقول، المحاسن، بصائر الدرجات
        *(4043, 4045, 285, 2969),  # الغيبة (النعماني، الطوسي)، الأمالي (الطوسي، المفيد)
    ],
    "tafsir": [
        *(5341, 2770, 5064),  # الميزان، مجمع البيان، التبيان
        *(3999, 313, 604, 5484),  # القمي، العياشي، البرهان، نور الثقلين
        *(394, 5071),  # الأمثل، الصافي
    ],
}
# How much further from the question than the best passage found one of a main book may be. A
# modern book's heading often says the question itself, and a narration never does.
CLOSE = 0.08  # two places of each three
FAR = 0.13  # one of each two; beyond this it is about something else
KEEP_FOR = 3600  # seconds a list of books is kept
_kept: dict[tuple, tuple[float, list[list[int]]]] = {}


@dataclass
class Preference:
    kind: str
    groups: list[list[int]] = field(default_factory=list)  # searched apart, the first one first
    only: bool = False  # nothing outside the groups

    def info(self) -> dict:
        return {"kind": self.kind, "books": sum(len(g) for g in self.groups), "only": self.only}


async def preference(kind: str | None, other_schools: bool, language: str) -> Preference | None:
    """The books to prefer for this kind of question; None for no preference. Never raises: the
    question can be answered from the whole library."""
    if kind not in KINDS or other_schools:
        return None
    key = (kind, language == "fa")
    if key not in _kept or time.monotonic() - _kept[key][0] > KEEP_FOR:
        try:
            groups = await _books(kind, language == "fa")
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).warning("could not read the main books", exc_info=True)
            return None
        _kept[key] = (time.monotonic(), groups)
    groups = [g for g in _kept[key][1] if g]
    return Preference(kind, groups, only=kind == "ruling") if groups else None


async def _books(kind: str, persian: bool) -> list[list[int]]:
    from app.db import get_sessionmaker

    async with get_sessionmaker()() as session:
        if kind != "ruling":
            rows = await session.execute(
                text("SELECT id FROM books WHERE is_published AND work_id = ANY(:works)"),
                {"works": MAIN_WORKS[kind]},
            )
            return [[r[0] for r in rows]]
        rows = await session.execute(
            text("""
                SELECT b.id, bool_or(s.subject_id = ANY(:fatwas) OR b.work_id = ANY(:elsewhere))
                FROM books b JOIN work_subjects s ON s.work_id = b.work_id
                WHERE b.is_published AND b.work_id <> ALL(:compare)
                  AND (s.subject_id = ANY(:all) OR b.work_id = ANY(:elsewhere))
                  AND (:persian OR coalesce(b.language_code, 'ar') = 'ar')
                GROUP BY b.id"""),
            {
                "fatwas": FATWAS,
                "all": [*FATWAS, *FIQH],
                "compare": COMPARE_SCHOOLS,
                "elsewhere": FILED_ELSEWHERE,
                "persian": persian,
            },
        )
        fatwas, others = [], []
        for book_id, is_fatwa in rows:
            (fatwas if is_fatwa else others).append(book_id)
        return [fatwas, others]


def arrange(preferred: list[dict], found: list[dict]) -> list[dict]:
    """The passages of the main books with the library's best between them: two to one while
    they are about as close to the question, then one to one; those too far are left out."""
    best = max((p.get("score") or 0 for p in found), default=0)
    near = [p for p in preferred if (p.get("score") or 0) >= best - CLOSE]
    further = [p for p in preferred if best - FAR <= (p.get("score") or 0) < best - CLOSE]
    ids = {p["id"] for p in [*near, *further]}
    rest = [p for p in found if p["id"] not in ids]
    out = []
    while near or further or rest:
        take = [near.pop(0) for _ in range(min(2, len(near)))] or further[:1]
        further = [p for p in further if p not in take]
        out += take + rest[:1]
        rest = rest[1:]
    return out


def within(preference: Preference | None, passages: list[dict]) -> list[dict]:
    """The passages a ruling may be answered from."""
    if not preference or not preference.only:
        return passages
    books = {str(b) for group in preference.groups for b in group}
    return [p for p in passages if str(p["bookId"]) in books]
