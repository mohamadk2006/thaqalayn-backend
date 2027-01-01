"""Narrations the user describes instead of quoting («في رواية أن الأمر أُخّر مرتين»).

A search for the user's own words finds pages that say "delayed twice", not the narration, which
says «وقّت هذا الأمر في السبعين». So the rewrite step also writes, for each narration asked
for, how its text most likely reads and the chapter it is kept under («باب كراهية التوقيت»), and each
is searched on its own, by meaning and by its exact words. Each also gets its own places among the passages: in one shared list, the narration that is
easier to find crowded out the other. What the model remembers is only ever searched for: the
answer model never sees it.
"""

from __future__ import annotations

from itertools import zip_longest

MOST = 3  # narrations in one message
PLACES = 3  # kept for each among the passages; 2 when there are three
NOTE = (
    "ملاحظة: يصف السائل رواية أو أكثر بمعناها لا بلفظها، فقد ترد في الكتب بألفاظ أخرى: طابق المعنى، واذكر نصها كما ورد "
    "وكتابها، وأجب عن كل رواية طلبها على حدة. ولا تقدّم رواية أخرى على أنها هي. وما لم تجده منها فقل: «لم أجدها في هذا "
    "البحث، وقد تكون في المكتبة بلفظ آخر»، ولا تقل إن المكتبة خالية منها ولا إنها غير موجودة."
)


def read(value) -> list[dict]:
    """[{"text", "chapter", "words"}] from what the rewrite model wrote."""
    out = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        said, chapter, words = item.get("text"), item.get("chapter"), item.get("words")
        words = words if isinstance(words, list) else []
        words = [w.strip() for w in words if isinstance(w, str) and w.strip()][:2]
        if isinstance(said, str) and said.strip():
            chapter = chapter.strip() if isinstance(chapter, str) else ""
            said = said.strip()
            out.append({"text": said, "chapter": chapter or said, "words": words})
    return out[:MOST]


def first_places(parts: list[list[dict]], found: list[dict]) -> list[dict]:
    """`found` with the best of each narration before it, one of each in turn."""
    each = PLACES if len(parts) < MOST else PLACES - 1
    chosen = [p for turn in zip_longest(*(part[:each] for part in parts)) for p in turn if p]
    out, seen = [], set()
    for p in [*chosen, *found]:
        place = (str(p["bookId"]), p["sequence"])
        if place not in seen:
            seen.add(place)
            out.append(p)
    return out
