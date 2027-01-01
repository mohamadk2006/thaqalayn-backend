"""The well-known scholars by the short names people use for them ("العراقي", "صاحب الجواهر").

The library's authors cannot be found by such a name alone: «الخوئي» is in 23 author names, most
of them his students' records of his lessons, and «يوسف البحراني» is listed as «المحقق البحراني».
Here each name leads to the scholar meant by it, as the library writes him, with those records
("تقرير بحث النائيني للكاظمي"). A name several scholars share leads to all of them, and the
answer is told to say whose view each one is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.arabic import normalize


@dataclass(frozen=True)
class Scholar:
    name: str  # as the answer should call him
    spellings: tuple[str, ...]  # the library's author names for him
    aliases: tuple[str, ...]  # what people call him, besides the spellings
    lessons: str = ""  # his name inside "تقرير بحث ... لفلان"


def _s(name: str, spellings: str, aliases: str = "", lessons: str = "") -> Scholar:
    def split(value: str) -> tuple[str, ...]:
        return tuple(v.strip() for v in value.split("|") if v.strip())

    return Scholar(name, split(spellings), split(aliases), lessons)


SCHOLARS = {
    "iraqi": _s("آقا ضياء الدين العراقي", "آقا ضياء العراقي", "العراقي|ضياء الدين العراقي|ضياء العراقي|آغا ضياء العراقي|آقا ضياء|آقا ضياء الدين العراقي", "آقا ضياء"),
    "naini": _s("الميرزا محمد حسين النائيني", "ميرزا محمد حسين النائيني", "النائيني|محمد حسين النائيني", "النائيني"),
    "khoei": _s("السيد أبو القاسم الخوئي", "السيد الخوئي", "الخوئي|أبو القاسم الخوئي|الإمام الخوئي", "الخوئي"),
    "khomeini": _s("السيد روح الله الخميني", "السيد الخميني", "الخميني|روح الله الخميني|الإمام الخميني|روح الله الموسوي الخميني", "الخميني"),
    "mustafa_khomeini": _s("السيد مصطفى الخميني", "السيد مصطفى الخميني", "مصطفى الخميني"),
    "sistani": _s("السيد علي السيستاني", "السيد السيستاني|السيد علي الحسيني السيستاني", "السيستاني|علي السيستاني|علي الحسيني السيستاني", "السيستاني"),
    "khamenei": _s("السيد علي الخامنئي", "السيد الخامنئي", "الخامنئي|علي الخامنئي|الإمام الخامنئي|السيد القائد|الإمام القائد"),
    "borujerdi": _s("السيد حسين البروجردي", "السيد البروجردي", "البروجردي|حسين البروجردي", "البروجردي"),
    "isfahani": _s("الشيخ محمد حسين الأصفهاني (الكمباني)", "الشيخ الأصفهاني", "محمد حسين الأصفهاني|المحقق الأصفهاني|الكمباني|المحقق الكمباني|الأصفهاني الكمباني|الغروي الأصفهاني", "الأصفهاني"),
    "abulhasan": _s("السيد أبو الحسن الأصفهاني", "السيد أبو الحسن الموسوي الإصفهاني", "السيد الأصفهاني|أبو الحسن الأصفهاني"),
    "akhund": _s("الآخوند الخراساني", "الآخوند الخراساني", "الآخوند|المحقق الخراساني|صاحب الكفاية|محمد كاظم الخراساني"),
    "wahid": _s("الشيخ وحيد الخراساني", "الشيخ وحيد الخراساني", "الوحيد الخراساني|وحيد الخراساني|حسين الوحيد الخراساني|الشيخ وحيد|الشيخ الوحيد"),
    "ansari": _s("الشيخ مرتضى الأنصاري", "الشيخ الأنصاري", "الأنصاري|مرتضى الأنصاري|الشيخ الأعظم|الشيخ الأعظم الأنصاري"),
    "yazdi": _s("السيد محمد كاظم اليزدي", "السيد اليزدي|السيد محمد كاظم الطباطبائي اليزدي", "اليزدي|كاظم اليزدي|محمد كاظم اليزدي|صاحب العروة|الطباطبائي اليزدي"),
    "jawahiri": _s("الشيخ محمد حسن النجفي (صاحب الجواهر)", "الشيخ الجواهري", "صاحب الجواهر|محمد حسن النجفي"),
    "yusuf_bahrani": _s("الشيخ يوسف البحراني (صاحب الحدائق)", "المحقق البحراني", "يوسف البحراني|صاحب الحدائق|الشيخ البحراني"),
    "hashim_bahrani": _s("السيد هاشم البحراني", "السيد هاشم البحراني", "هاشم البحراني|السيد البحراني"),
    "behbahani": _s("الوحيد البهبهاني", "محمد باقر الوحيد البهبهاني", "البهبهاني|الوحيد البهبهاني"),
    "ahmad_naraqi": _s("المولى أحمد النراقي", "المحقق النراقي|ملا أحمد النراقي", "أحمد النراقي"),
    "mahdi_naraqi": _s("المولى محمد مهدي النراقي", "ملا محمد مهدي النراقي", "مهدي النراقي|محمد مهدي النراقي"),
    "karaki": _s("المحقق الكركي", "المحقق الكركي", "الكركي|المحقق الثاني|علي الكركي"),
    "ardabili": _s("المحقق الأردبيلي", "المحقق الأردبيلي", "الأردبيلي|المقدس الأردبيلي"),
    "sabzawari": _s("المحقق السبزواري", "المحقق السبزواري", ""),
    "abdulala": _s("السيد عبد الأعلى السبزواري", "السيد عبد الأعلى السبزواري", "السيد السبزواري|عبد الأعلى السبزواري"),
    "hadi_sabzawari": _s("الملا هادي السبزواري", "حاج ملا هادي السبزواري", "هادي السبزواري|ملا هادي السبزواري|الحكيم السبزواري"),
    "allama_hilli": _s("العلامة الحلي", "العلامة الحلي", ""),
    "muhaqqiq_hilli": _s("المحقق الحلي", "المحقق الحلي", "المحقق|صاحب الشرائع"),
    "ibn_idris": _s("ابن إدريس الحلي", "ابن إدريس الحلي", "ابن إدريس"),
    "shahid1": _s("الشهيد الأول", "الشهيد الأول", ""),
    "shahid2": _s("الشهيد الثاني", "الشهيد الثاني", ""),
    "tusi": _s("الشيخ الطوسي", "الشيخ الطوسي", "الطوسي|شيخ الطائفة|شيخ الطائفة الطوسي"),
    "nasir_tusi": _s("الخواجة نصير الدين الطوسي", "خواجه نصير الدين الطوسي", "المحقق الطوسي|نصير الدين الطوسي|الخواجة الطوسي|الخواجة نصير الدين الطوسي"),
    "mufid": _s("الشيخ المفيد", "الشيخ المفيد", "المفيد"),
    "saduq": _s("الشيخ الصدوق", "الشيخ الصدوق", "الصدوق|ابن بابويه|ابن بابويه القمي"),
    "kulayni": _s("الشيخ الكليني", "الشيخ الكليني", "الكليني|محمد بن يعقوب الكليني|ثقة الإسلام الكليني"),
    "murtada": _s("الشريف المرتضى", "الشريف المرتضى", "المرتضى|السيد المرتضى|علم الهدى"),
    "radi": _s("الشريف الرضي", "الشريف الرضي", "الرضي|السيد الرضي"),
    "majlisi": _s("العلامة محمد باقر المجلسي", "العلامة المجلسي", "المجلسي|محمد باقر المجلسي|المجلسي الثاني|صاحب البحار"),
    "majlisi1": _s("محمد تقي المجلسي (المجلسي الأول)", "محمد تقي المجلسي ( الأول )|محمد تقي المجلسي (الأول)", "المجلسي الأول|محمد تقي المجلسي"),
    "hurr": _s("الحر العاملي", "الحر العاملي", "صاحب الوسائل|محمد بن الحسن الحر العاملي"),
    "nuri": _s("الميرزا حسين النوري", "ميرزا حسين النوري الطبرسي", "النوري|المحدث النوري|حسين النوري|الميرزا النوري|النوري الطبرسي|حسين النوري الطبرسي|صاحب المستدرك"),
    "tabrisi": _s("الشيخ الطبرسي", "الشيخ الطبرسي", "الطبرسي|أمين الإسلام الطبرسي|صاحب مجمع البيان"),
    "tabatabai": _s("السيد محمد حسين الطباطبائي", "السيد الطباطبائي|السيد محمدحسين الطباطبائي|السيد محمد حسين الطباطبائي", "الطباطبائي|محمد حسين الطباطبائي|صاحب الميزان|صاحب تفسير الميزان"),
    "riyad": _s("السيد علي الطباطبائي (صاحب الرياض)", "السيد علي الطباطبائي", "صاحب الرياض"),
    "bahai": _s("الشيخ البهائي", "الشيخ البهائي العاملي", "البهائي|البهائي العاملي"),
    "fayd": _s("الفيض الكاشاني", "الفيض الكاشاني", "الكاشاني|محسن الفيض الكاشاني|الفيض"),
    "sadra": _s("صدر المتألهين الشيرازي (ملا صدرا)", "صدر الدين محمد الشيرازي ( صدر المتألهين )", "ملا صدرا|الملا صدرا|صدرا|صدر المتألهين|صدر المتألهين الشيرازي|صدر الدين الشيرازي"),
    "mirza_qummi": _s("الميرزا القمي", "الميرزا القمي", "صاحب القوانين|المحقق القمي"),
    "abbas_qummi": _s("الشيخ عباس القمي", "الشيخ عباس القمي", "عباس القمي|المحدث القمي"),
    "baqir_sadr": _s("السيد محمد باقر الصدر", "السيد محمد باقر الصدر", "محمد باقر الصدر|باقر الصدر|الشهيد الصدر|الشهيد الأول الصدر|الشهيد الصدر الأول", "محمد باقر الصدر"),
    "muhammad_sadr": _s("السيد محمد الصدر", "السيد محمد الصدر", "محمد الصدر|الشهيد الصدر الثاني|محمد محمد صادق الصدر|محمد صادق الصدر"),
    "muhsin_hakim": _s("السيد محسن الحكيم", "السيد محسن الحكيم", "محسن الحكيم|الإمام الحكيم|الإمام محسن الحكيم"),
    "said_hakim": _s("السيد محمد سعيد الحكيم", "السيد محمد سعيد الحكيم", "محمد سعيد الحكيم|سعيد الحكيم"),
    "makarem": _s("الشيخ ناصر مكارم الشيرازي", "الشيخ ناصر مكارم الشيرازي", "مكارم الشيرازي|ناصر مكارم الشيرازي|ناصر مكارم|الشيخ الشيرازي"),
    "muhammad_shirazi": _s("السيد محمد الحسيني الشيرازي", "السيد محمد الحسيني الشيرازي", "محمد الشيرازي|محمد الحسيني الشيرازي|الإمام الشيرازي"),
    "sadiq_shirazi": _s("السيد صادق الشيرازي", "السيد صادق الحسيني الشيرازي", "صادق الشيرازي|صادق الحسيني الشيرازي"),
    "golpaygani": _s("السيد محمد رضا الگلپايگاني", "السيد الگلپايگاني", "الگلپايگاني|محمد رضا الگلپايگاني", "الگلپايگاني"),
    "safi": _s("الشيخ لطف الله الصافي الگلپايگاني", "الشيخ لطف الله الصافي الگلپايگاني", "الصافي الگلپايگاني|لطف الله الصافي|الشيخ الصافي"),
    "tabrizi": _s("الميرزا جواد التبريزي", "الميرزا جواد التبريزي", "التبريزي|جواد التبريزي"),
    "maliki": _s("الميرزا جواد الملكي التبريزي", "ميرزا جواد آغا الملكي التبريزي", "الملكي التبريزي|جواد الملكي التبريزي"),
    "zanjani": _s("السيد موسى الشبيري الزنجاني", "السيد موسى الشبيري الزنجاني", "الزنجاني|الشبيري الزنجاني|موسى الشبيري الزنجاني"),
    "sadiq_rouhani": _s("السيد محمد صادق الروحاني", "السيد محمد صادق الروحاني|السيد محمد صادق الحسيني الروحاني", "محمد صادق الروحاني|صادق الروحاني"),
    "muhammad_rouhani": _s("السيد محمد الروحاني", "السيد محمد الروحاني", "محمد الروحاني", "محمد الروحاني"),
    "lankarani": _s("الشيخ فاضل اللنكراني", "الشيخ فاضل اللنكراني", "اللنكراني|الفاضل اللنكراني|فاضل اللنكراني|محمد الفاضل اللنكراني", "فاضل اللنكراني"),
    "sobhani": _s("الشيخ جعفر السبحاني", "الشيخ السبحاني", "السبحاني|جعفر السبحاني", "السبحاني"),
    "fayyad": _s("الشيخ محمد إسحاق الفياض", "الشيخ محمد إسحاق الفياض", "الفياض|إسحاق الفياض|محمد إسحاق الفياض"),
    "bashir": _s("الشيخ بشير النجفي", "الشيخ بشير النجفي", "بشير النجفي"),
    "modarresi": _s("السيد محمد تقي المدرسي", "السيد محمد تقي المدرسي", "المدرسي|محمد تقي المدرسي|تقي المدرسي"),
    "fadlallah": _s("السيد محمد حسين فضل الله", "السيد محمد حسين فضل الله", "محمد حسين فضل الله|السيد فضل الله|فضل الله"),
    "muzaffar": _s("الشيخ محمد رضا المظفر", "الشيخ محمد رضا المظفر", "المظفر|محمد رضا المظفر|رضا المظفر"),
    "amini": _s("العلامة عبد الحسين الأميني", "الشيخ الأميني|العلامة الأميني", "الأميني|عبد الحسين الأميني|صاحب الغدير"),
    "motahhari": _s("الشيخ مرتضى مطهري", "مرتضى مطهري", "مطهري|المطهري|الشهيد مطهري|الشهيد المطهري|مرتضى المطهري"),
    "mughniyya": _s("الشيخ محمد جواد مغنية", "محمد جواد مغنية", "مغنية|جواد مغنية"),
    "shubbar": _s("السيد عبد الله شبر", "السيد عبد الله شبر", "شبر|عبد الله شبر"),
    "kurani": _s("الشيخ علي الكوراني", "الشيخ علي الكوراني العاملي", "الكوراني|علي الكوراني"),
    "jafar_murtada": _s("السيد جعفر مرتضى العاملي", "السيد جعفر مرتضى العاملي", "جعفر مرتضى|جعفر مرتضى العاملي"),
    "askari": _s("السيد مرتضى العسكري", "السيد مرتضى العسكري", "السيد العسكري|العلامة العسكري|مرتضى العسكري"),
    "ayyashi": _s("محمد بن مسعود العياشي", "محمد بن مسعود العياشي", "العياشي"),
    "irbili": _s("علي بن أبي الفتح الإربلي", "علي بن أبي الفتح الإربلي", "الإربلي|صاحب كشف الغمة"),
    "numani": _s("ابن أبي زينب النعماني", "ابن أبي زينب النعماني", "النعماني"),
    "huwayzi": _s("الشيخ عبد علي الحويزي", "الشيخ الحويزي", "الحويزي|صاحب نور الثقلين"),
}  # fmt: skip

# Names that several of them share: all are searched.
SHARED = {
    "الصدر": ("baqir_sadr", "muhammad_sadr"),
    "الشهيد": ("shahid1", "shahid2"),
    "الشهيدين": ("shahid1", "shahid2"),
    "الحكيم": ("muhsin_hakim", "said_hakim"),
    "الشيرازي": ("makarem", "muhammad_shirazi", "sadiq_shirazi"),
    "السيد الشيرازي": ("muhammad_shirazi", "sadiq_shirazi"),
    "الأصفهاني": ("isfahani", "abulhasan"),
    "الخراساني": ("akhund", "wahid"),
    "البحراني": ("yusuf_bahrani", "hashim_bahrani"),
    "النراقي": ("ahmad_naraqi", "mahdi_naraqi"),
    "السبزواري": ("sabzawari", "abdulala", "hadi_sabzawari"),
    "الروحاني": ("sadiq_rouhani", "muhammad_rouhani"),
    "الحلي": ("allama_hilli", "muhaqqiq_hilli", "ibn_idris"),
    "القمي": ("mirza_qummi", "abbas_qummi"),
    "العلامة": ("allama_hilli", "tabatabai"),
}

MIN_MISSPELLED = 7  # letters, «ال» among them: shorter names are one letter from too many others

# Those who give rulings today: what a printed book says may not be their ruling any more.
MARJAS_TODAY = {
    SCHOLARS[k]
    for k in (
        "sistani", "khamenei", "wahid", "makarem", "sadiq_shirazi", "zanjani", "fayyad", "bashir",
        "sobhani", "modarresi",
    )
}  # fmt: skip
_RULING = re.compile(
    r"(?<![ء-ي])[وفبل]?(ال)?(حكم|حكمها|حكما|احكام|فتوي|فتاوي|فتواه|يفتي|افتي|راي\w{0,2}|يجوز|تجوز|جايز|جائز"
    r"|حلال|حرام|يحرم|تحرم|يجب|تجب|واجب\w?|مستحب\w?|مكروه\w?|يبطل|تبطل|يصح|تصح|نجس\w?|طاهر\w?|كفاره"
    r"|استفتاء\w*|تقليد)(?![ء-ي])"
)
CHECK_RULING = {
    "ar": "هذا بحسب الكتب المتوفرة في المكتبة، وللتأكد من الفتوى الحالية راجع الموقع الرسمي للمرجع.",
    "fa": "این پاسخ بر اساس کتاب‌های موجود در کتابخانه است؛ برای اطمینان از فتوای کنونی به وبگاه رسمی مرجع "
    "مراجعه کنید.",
    "en": "This is based on the books in the library. To confirm the current ruling, see the marja's "
    "official website.",
}


def asks_todays_ruling(question: str, asked: dict[str, list[Scholar]]) -> bool:
    """Whether the message asks for a ruling (or view) of a marja who gives rulings today."""
    if not any(s in MARJAS_TODAY for found in asked.values() for s in found):
        return False
    text = normalize(question)
    return bool(_RULING.search(text) or re.search(r"\b(ruling|fatwa|halal|haram|allowed)\b", text, re.I))


# Words in front of a name; the Persian ones have no «ال».
_TITLES = set(
    normalize(
        "الشيخ شيخ السيد سيد العلامة علامه المحقق محقق الميرزا ميرزا الحاج حاج الشهيد شهيد المولى "
        "الملا ملا آية آيت الله العظمى الفقيه المرحوم المرجع مرجع الأستاذ استاد الدكتور سماحة حجة "
        "الإسلام والمسلمين المحدث آقا آقاى آقای"
    ).split()
)
_IMAM = {normalize("الإمام"), normalize("امام")}


def _key(name: str) -> str:
    # Persian writes «طباطبایی», «خویی» for «الطباطبائي», «الخوئي»
    return normalize(name).replace("ئ", "ي")


def _names() -> dict[str, tuple[str, ...]]:
    names = {}
    for key, s in SCHOLARS.items():
        for name in (*s.spellings, *s.aliases):
            names.setdefault(_key(name), (key,))
    return names | {_key(name): keys for name, keys in SHARED.items()}


_NAMES = _names()


def meant(name: str) -> list[Scholar]:
    """The scholars people mean by `name`; [] when it is none of the well-known ones."""
    words = _key(name).split()
    imam = bool(words) and words[0] in _IMAM
    while words:
        joined = " ".join(words)
        # Persian leaves out the article: «شیخ مفید», «علامه طباطبایی»
        article = " ".join(w if w.startswith("ال") else f"ال{w}" for w in words)
        for form in (joined, article, " ".join([*words[:-1], article.split()[-1]])):
            if keys := _NAMES.get(form):
                return [SCHOLARS[k] for k in keys]
        # «الإمام العسكري», «الإمام المرتضى»: an Imam, unless listed with that title
        if imam or len(words) == 1 or words[0] not in _TITLES:
            return []
        words.pop(0)
    return []


def one_letter_off(a: str, b: str) -> bool:
    """Whether one letter added, dropped or changed, or two neighbours swapped, turns a into b."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1 or min(len(a), len(b)) < 4:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    x, y = a[i:], b[i:]
    return x[1:] == y[1:] or x[1:] == y or x == y[1:] or (x[:2] == y[:2][::-1] and x[2:] == y[2:])


def _like(name: str) -> tuple[str, list[Scholar]]:
    """(the word misspelled, the scholars whose name this is but for a letter of it)."""
    words = _key(name).split()
    while len(words) > 1 and any(w == words[0] or _slip(words[0], w) for w in _TITLES):
        words.pop(0)
    found: dict[str, list[str]] = {}
    for known, keys in _NAMES.items():
        other = known.split()
        if len(other) != len(words):
            continue
        wrong = [(w, o) for w, o in zip(words, other, strict=True) if w != o]
        if not wrong:  # only the title was misspelled
            return "", [SCHOLARS[k] for k in keys]
        if len(wrong) == 1 and len(wrong[0][0]) >= MIN_MISSPELLED and one_letter_off(*wrong[0]):
            found.setdefault(wrong[0][0], []).extend(keys)
    if len(found) != 1:
        return "", []
    word, keys = next(iter(found.items()))
    return word, [SCHOLARS[k] for k in dict.fromkeys(keys)]


def _slip(word: str, title: str) -> bool:
    return word.startswith("ال") and title.startswith("ال") and one_letter_off(word, title)


async def misspelled(session: AsyncSession, name: str) -> list[Scholar]:
    """The scholars meant by a name with one letter wrong («السستاني»). Not when an author of the
    library has that very name: «الطبري» is not «الطبرسي»."""
    word, found = _like(name)
    if not found or len(found) > 1:
        return []
    if word:
        sql = "SELECT 1 FROM authors WHERE ' ' || name_norm || ' ' LIKE :p LIMIT 1"
        for form in {word, normalize(word), word.removeprefix("ال")}:
            if (await session.execute(text(sql), {"p": f"% {form} %"})).first():
                return []
    return found


def note(asked: dict[str, list[Scholar]]) -> str:
    """What the answer model is told about the names in the message that needed the table."""
    lines = []
    for name, scholars in asked.items():
        if len(scholars) > 1:
            who = "، أو ".join(s.name for s in scholars)
            lines.append(
                f"الاسم «{name}» مشترك بين أكثر من عالم: {who}. لا تخلط بينهم: انسب كل رأي إلى صاحبه "
                "باسمه الكامل، ونبّه السائل في جملة إلى أن الاسم مشترك وأن له أن يحدّد من يقصد."
            )
        elif _key(name) not in {_key(s) for s in (scholars[0].name, *scholars[0].spellings)}:
            lines.append(f"المقصود بـ«{name}» هو {scholars[0].name}: سمّه باسمه هذا في أول الجواب.")
    if lines and any(s.lessons for scholars in asked.values() for s in scholars):
        lines.append("وكتب «تقرير بحث فلان» هي دروسه كما كتبها تلميذه، فالرأي فيها رأي الأستاذ ما لم يُذكر غيره.")
    return "ملاحظة: " + " ".join(lines) if lines else ""


def _pattern(scholar: Scholar, translations: bool) -> str:
    names = "|".join(re.escape(normalize(s)) for s in scholar.spellings)
    end = r" *($|\()" if translations else " *$"
    pattern = f"^({names}){end}"
    if scholar.lessons:
        lessons = re.escape(normalize(scholar.lessons))
        pattern += f"|^(تقرير بحث|محاضرات) (الشيخ |السيد )?{lessons}( |$)"
    return pattern


async def author_ids(
    session: AsyncSession, scholars: list[Scholar], translations: bool = False
) -> list[int]:
    """The library's authors that are these scholars, their lessons written down by students
    included (and the translations of their books)."""
    if not scholars:
        return []
    pattern = "|".join(_pattern(s, translations) for s in scholars)  # each side anchored
    sql = text("SELECT id FROM authors WHERE name_norm ~ :p ORDER BY id")
    return list((await session.scalars(sql, {"p": pattern})).all())
