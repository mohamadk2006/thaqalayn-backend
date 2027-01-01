"""Messages that go on with the chat: an answer given from the conversation itself («اختصر»,
«أيهم أفضل»), and a search for more that leaves out what was already shown («المزيد», «غيرها»).

Which of them a message is, the rewrite step says (type "talk", or "more": true).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.services.arabic import normalize

LAST_ANSWER_CHARS = 8000  # of the answer talked about; longer than any answer so far
EARLIER_CHARS = 2000  # of each message before it
CITATION = re.compile(r"\[([\d\s,،]+)\]")

TALK_PROMPT = """أنت مساعد في مكتبة الثقلين، وهي مكتبة كتب إسلامية شيعية، وأنت في وسط محادثة مع السائل.
رسالته الأخيرة تتعلق بما قيل في المحادثة نفسها: يريد اختصاره أو ترجمته أو تبسيطه أو شرح شيء منه، أو يسأل لماذا
قلت كذا أو من أين هو، أو أي ما ذكرته أنسب له. افهم ما يشير إليه («هذا»، «الثاني»، «بينهم») وأجب عنه مباشرة.

- افعل ما طلبه بالضبط. إن طلب الاختصار فاختصر فعلاً: بضع جمل أو نقاط، أقل كثيراً من الأصل. وإن طلب ترجمة فاكتب
  الجواب السابق كله باللغة التي سمّاها (الفارسية، الإنجليزية…)، لا بالعربية، مع ترجمة أسماء الأحكام أيضاً. وإن طلب واحداً مما ذكرته فانظر في كل ما ذُكر في المحادثة، لا في آخر رسالة وحدها، واختر واحداً وقل سبب
  اختيارك في جملة أو جملتين. والمبتدئ يناسبه ما عنوانه مدخل أو خلاصة أو في أصول العقيدة عامةً، لا الموسوعة ولا كتاب الروايات.
- إن سأل عن الفرق بين قولين فاذكر كل قول مع صاحبه ورقم مصدره، ثم موضع الفرق.
- انقل صيغة الحكم كما هي («يجوز»، «يحرم»، «الأحوط لزوماً تركه») ولا تقلب عبارتها.
- خذ المعلومات الدينية من المحادثة ومن نصوص الكتب المكتوبة بعدها وحدها. لا تأتِ من عندك بآية أو حديث أو حكم أو قول
  لعالم أو اسم كتاب. وإن كان ما يسأل عنه ليس فيهما فقل ذلك في جملة واقترح أن يسأل عنه صراحة.
- أبقِ بعد كل معلومة رقم مصدرها بين معقوفين كما هو، مثل [3]. لا تغيّر الأرقام، ولا تضع بين المعقوفين إلا رقماً.
- إذا نبّهك إلى خطأ في جوابك فراجعه على نصوص الكتب: إن كان محقاً فصحّحه بوضوح، وإلا فبيّن له ما في الكتاب بلطف.
- إذا اعترض على أسلوبك أو على طريقة مخاطبتك له («لماذا تكلمني بالمؤنث؟») فلا تشرح ولا تستشهد بكتاب: اعتذر في جملة واحدة
  قصيرة، والتزم بما طلبه من الآن.
- خاطب السائل بصيغة محايدة ما أمكن («يمكن»، «يحسن أن»، «الأفضل هو») أو بالمذكر العام («يمكنك»، «اقرأ»). لا
  تخاطبه بالمؤنث إلا إذا ظهر من كلامه هو أنها امرأة («أنا متزوجة»، «أنا حامل»)، ولا تذكر أنه رجل أو امرأة.
  وإن كان جوابك السابق قد خاطبه بالمؤنث دون دليل فهذا خطأ: غيّر صيغته حين تختصره أو تعيده («اقسمي» ← «يُقسَّم» أو «اقسم»).
- تحدّث بشكل طبيعي وبلغة رسالته (إلا الترجمة، فبلغتها)، وعلى قدرها: الرسالة القصيرة لها جواب قصير. ابدأ بالجواب مباشرة، دون تحية ودون
  عرض للمساعدة في آخره. السائل لا يرى نصوص الكتب ولا يعرف أنها أمامك: سمِّ الكتاب أو المؤلف، أو قل «كتب المكتبة»."""

# Said after the message: what is read last is followed best.
TALK_REMINDER = (
    "(تذكير: لا تقل «المرفقة» ولا «المعطاة» ولا «المقاطع»، بل «كتب المكتبة» أو اسم الكتاب. ولا تصف كتاباً بأنه "
    "سهل أو ميسّر أو مختصر أو مشهور: أنت لا تعرف عنه إلا عنوانه ومؤلفه وموضوعه وعدد أجزائه، فعلّل اختيارك بها.)"
)

MORE_START = "ملاحظة: رسالة السائل ليست سؤالاً جديداً"
MORE_NOTE = (
    MORE_START + "، بل يريد مزيداً على ما سبق في المحادثة، أو غيره{topic}. فلا تشرح "
    "ألفاظ رسالته ولا تبحث عن جواب لها نفسها. لا تكرر ما قيل: ابدأ بالجديد مباشرة واذكره وحده. وإن كان يشكو من أنك "
    "لم تجد أو لم تعطه ما طلب فارجع إلى طلبه الأول في المحادثة، واعتذر بكلمتين، ثم أعطه ما طلبه بعينه مما وُجد الآن. وإن لم يكن في الكتب جديد يستحق الذكر فقل ذلك في جملة."
)
# Said after the message, in place of the chat's usual reminder.
MORE_REMINDER = (
    "(تذكير: قبل أن تكتب راجع أجوبتك في المحادثة السابقة، واحذف كل حديث أو آية أو تقسيم أو فكرة وردت فيها ولو بلفظ "
    "آخر أو من كتاب آخر. ابدأ مباشرة بأول شيء جديد، دون مقدمة تعيد تعريف الموضوع. الجواب القصير الجديد خير من "
    "الطويل المكرر، ولا تذكر شيئاً بعيداً عن الموضوع لمجرد أنه جديد. وإن كان السائل يشكو ولم يتضح ما ينقصه فاختم "
    "بسؤال قصير عما يريده بالضبط. لا تذكر «المقاطع»: سمِّ الكتاب أو المؤلف.)"
)
NO_MORE_BOOKS_NOTE = (
    "ملاحظة: يريد السائل كتباً أخرى، وهذه هي الكتب التي ذُكرت له من قبل ولم يوجد غيرها: قل له ذلك في جملة، "
    "واقترح عليه موضوعاً أو مؤلفاً قريباً يبحث عنه. لا تعد سردها."
)


# «أيهم أفضل للمبتدئ؟», «انصحني بواحد»: one of those already listed. The rewrite model at times
# takes it for a new request for books.
_WHICH = re.compile(
    "^(و|طيب |زين )?(ايهم|ايهما|ايها|اي واحد|اي كتاب منها|انصحني بواحد|رشح لي واحد|(ما |من )?(هو )?(ال)?افضل(هم|ها| واحد))( |$)"
)


def asks_which(question: str) -> bool:
    words = re.sub(r"[^\w\s]", " ", normalize(question)).split()
    return len(words) <= 7 and bool(_WHICH.match(" ".join(words)))


def more_note(queries: list[str]) -> str:
    return MORE_NOTE.format(topic=f" (والموضوع: {queries[0]})" if queries else "")


@dataclass
class Shown:
    """An earlier answer of the chat with the sources it was given from, in their order."""

    text: str
    sources: list[dict] = field(default_factory=list)

    def cited(self) -> set[int]:
        """The numbers of the sources it names: «[3]», «[1, 4]»."""
        groups = CITATION.findall(self.text)
        numbers = {int(n) for g in groups for n in re.findall(r"\d+", g)}
        return {n for n in numbers if 1 <= n <= len(self.sources)}


def _key(p: dict) -> tuple:
    if p.get("kind") == "book":
        return ("book", str(p.get("workId") or p["bookId"]))
    return (str(p["bookId"]), p.get("sequence"))


def leave_out(shown: list[Shown], found: list[dict]) -> list[dict]:
    """`found` without the pages and books the earlier answers named."""
    told = {_key(s.sources[n - 1]) for s in shown for n in s.cited()}
    return [p for p in found if _key(p) not in told]


def renumbered(shown: list[Shown], history: list[tuple[str, str]]) -> tuple[list[dict], list]:
    """(the sources the earlier answers named, the chat with its numbers changed to match them).
    Each answer counts its sources from 1, so two answers compared («ما الفرق بينهما؟») would
    give one number to two books. A number whose source is not known any more is taken out."""
    sources: list[dict] = []
    place: dict[tuple, int] = {}
    texts: dict[str, str] = {}
    for answer in reversed(shown):  # the oldest first, as the chat is read
        new: dict[int, int] = {}
        for n in sorted(answer.cited()):
            source = answer.sources[n - 1]
            if _key(source) not in place:
                sources.append(dict(source))
                place[_key(source)] = len(sources)
            new[n] = place[_key(source)]

        def change(found: re.Match, new=new) -> str:
            known = [new[int(n)] for n in re.findall(r"\d+", found[1]) if int(n) in new]
            return "".join(f"[{n}]" for n in dict.fromkeys(known))

        texts[answer.text] = CITATION.sub(change, answer.text)
    told = [
        (role, text if role == "user" else texts.get(text) or CITATION.sub("", text))
        for role, text in history
    ]
    return sources, told


def build(question: str, sources: list[dict], history, where) -> str:
    """What the model reads: the chat with its last answer whole, the sources of it, the message."""
    who = {"user": "المستخدم", "assistant": "المساعد"}
    last = max((i for i, (role, _) in enumerate(history) if role == "assistant"), default=-1)
    lines = [
        f"{who.get(role, role)}: {text[: LAST_ANSWER_CHARS if i == last else EARLIER_CHARS]}"
        for i, (role, text) in enumerate(history)
    ]
    texts = [
        f"[{n}] ({where(p)})\n{p.get('full') or p.get('text') or ''}"
        for n, p in enumerate(sources, 1)
    ]
    books = "\n\nنصوص الكتب التي أُخذ منها الجواب:\n\n" + "\n\n".join(texts) if texts else ""
    message = f"رسالة المستخدم الآن: {question}\n\n{TALK_REMINDER}"
    return "المحادثة:\n" + "\n".join(lines) + books + f"\n\n{message}"
