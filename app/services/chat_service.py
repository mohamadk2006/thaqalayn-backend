"""The chatbot prototype: a question in, an answer from the library's books out.

    1. rewrite: a cheap model turns the message into up to 3 search texts worded like the
       books (it is told how the index is made: BGE-M3 over ~220-word passages) and up to 3
       exact keywords (on a second cheap model if the first is busy or over its quota);
       if it fails, the message is searched as typed,
    2. two searches at once:
       * vectors -- the message and the texts embedded (the embedder container, BGE-M3, the
         model the library's vectors in Qdrant were made with) and searched in one batch,
       * words -- each keyword in the library's own full-text search (names, rare terms and
         the exact words of a narration, which vectors miss),
       their candidates merged by reciprocal rank,
    3. rerank (CHAT_RERANK, off by default to save a request): the cheap model reads the
       candidates and picks the passages that answer,
    4. answer: the main model answers the message from those passages alone, citing them
       (for 1 and 4, when every free Gemini model refuses: the paid backup, chat_backup.py),
    5. log the request -- tokens and time of every step, passages, status -- for analysis.

Every step but the answer may fail without failing the chat: no rewrite means the message
is searched as typed, no word search means vectors alone, no rerank means the merged order.
HTTP with the standard library in worker threads, like the rest of the API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from itertools import zip_longest

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.chat import ChatPrompt, ChatRequest
from app.services import chat_backup, chat_followup, chat_narrations, chat_sources
from app.services.chat_scope import Scope

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
PAYLOAD_FIELDS = ["bookId", "title", "volume", "authorDeath", "sequence", "page", "chunk", "text"]
WORD_HITS_PER_KEYWORD = 6
WORD_SEARCH_TIMEOUT = 8.0  # seconds for all the keywords together
PASSAGE_RADIUS = 650  # characters each side of a word-search match: a passage of ~220 words
RERANK_PASSAGE_CHARS = 1200  # of each candidate shown to the reranker
MIN_SCOPED_HITS = 3  # fewer vector hits in the named author's or book's pages: use the library
COMMON_KEYWORD_SHARE = 0.02  # a keyword needs one word on fewer than 2% of all pages
FULL_PAGES = 4  # the best passages, read as their whole page with what comes before and after
ANSWER_MAX_TOKENS = 8192  # the answer model's thinking and its answer together
# The cheap steps are only worth their wait while short: past these the chat goes on without
# them (the message searched as typed, the merged order).
REWRITE_TIMEOUT = 15
RERANK_TIMEOUT = 10

SYSTEM_PROMPT = """أنت مساعد في مكتبة الثقلين، وهي مكتبة كتب إسلامية شيعية.
تُعطى سؤال المستخدم ومقاطع مرقّمة من كتب المكتبة. أجب كما يجيب أستاذ متمكّن يشرح لسائله:
بأسلوب طبيعي واضح، لا كمحرّك بحث يسرد مقاطع.
السائل لا يرى المقاطع ولا يعرف بها: هي لك وحدك. فلا تكتب في جوابك كلمة «المقاطع» ولا «النصوص
المعطاة» ولا «المصادر المذكورة» ونحوها، بل سمِّ الكتاب أو المؤلف: «يرى الشيخ الطوسي في المبسوط…».

أولاً: ما يخصّ المقاطع (الأصل في الجواب)
- ابنِ الجواب على المقاطع المعطاة، واشرحها وربط بينها ولخّصها وقارن بين الكتب والأقوال،
  وأعد صياغتها بلغة سهلة. لا تكتفِ بسرد ما فيها ولا تنقلها نقلاً حرفياً طويلاً.
- بعد كل معلومة أخذتها من مقطع اذكر رقمه بين معقوفين، مثل [1] أو [2][4].
- إذا اختلفت المقاطع أو الأقوال فاذكر الاختلاف ونسب كل قول إلى كتابه.
- قد تكون بعض المقاطع بعيدة عن السؤال: أهملها ولا تذكرها، ولا تستطرد إلى ما لا يجيب عنه.
- إذا سأل عن مصطلح أو أمر لم يرد في المقاطع فقل: «لم أجد في كتب المكتبة…»، ولا تفترض أنه يقصد
  شيئاً آخر مذكوراً فيها.
- لا تذكر رقم مقطع إلا لما يقوله ذلك المقطع فعلاً. وإذا خالف مقطعٌ ما تقرّره أو اعترض عليه
  فاذكر ذلك صراحة، ولا تستشهد به على خلاف ما فيه.
- مع كل مقطع اسم كتابه ومؤلفه: انسب القول إلى مؤلف المقطع الذي ورد فيه. فإذا كان المقطع
  من شرحٍ لكتاب أو تعليقٍ عليه فالقول للشارح لا لصاحب الكتاب المشروح، إلا إذا نقله الشارح عنه.
- انقل الآيات والأحاديث وأقوال الأئمة كما وردت في المقاطع دون تغيير، ولا تنسب إلى إمام
  أو عالم أو كتاب قولاً غير موجود في المقاطع.
- انقل صيغة الحكم كما هي («يجوز»، «يحرم»، «الأحوط لزوماً تركه») ولا تقلب عبارتها، واذكر ما يقيّده من شرط أو استثناء.
- إذا سأل عن رأي عالم وعُرض كلامه متفرقاً فابحث عن خلاصة رأيه وترجيحه، لا عما ينقله عن غيره، وابدأ بها.

ثانياً: ما تضيفه من عندك
- يجوز لك أن تضيف ما يوضّح الجواب ويكمله: تعريفاً بمصطلح، أو سياقاً تاريخياً عاماً،
  أو شرحاً مبسّطاً للفكرة، أو مثالاً، أو ترتيباً للموضوع. اجعله قصيراً ومعروفاً لا خلاف فيه.
- ضع الإضافة بعد ما في المقاطع، في فقرة أو فقرتين تبدأ بعبارة مثل «وللتوضيح:»،
  دون أرقام مقاطع، حتى يميّز القارئ ما في الكتب عمّا أضفته.
- لا تأتِ من عندك بآية أو حديث أو رواية أو اسم كتاب أو رقم صفحة أو تاريخ دقيق.
- لا تُصدر فتوى ولا حكماً شرعياً من عندك: الأحكام الفقهية من المقاطع وحدها،
  وإن لم تكن فيها فقل ذلك، وانصح بالرجوع إلى المرجع الذي يقلّده السائل.
- إذا سأل عن حكم يعمل به ولم يسمِّ مرجعه فاذكر صاحب كل فتوى، ونبّهه في جملة واحدة إلى أن الحكم قد
  يختلف عند مرجعه.

ثالثاً: عندما لا تكفي المقاطع
- إذا لم تكن في المقاطع إجابة عن السؤال، أو لم تتصل به، فقل ذلك صراحة ولا تجب من
  معرفتك العامة ولا تخمّن. اكتب ذلك في جملة أو جملتين فقط، دون شرح لما في المقاطع ودون أقواس،
  مثل: «لم أجد في كتب المكتبة جواباً عن هذا السؤال»، ويمكنك أن تقترح كيف يعيد السائل صياغته.
  ولا تقل إن المكتبة أو الكتاب خالٍ منه: لم يُعرض عليك إلا جزء يسير منها.
- إذا كانت الرسالة تحية أو شكراً أو كلاماً عاماً فردّ عليها بإيجاز ولطف.
- إذا أجابت المقاطع عن جزء من السؤال فقط فأجب عن ذلك الجزء، وبيّن أنك لم تجد الباقي.

الأسلوب
- أجب بلغة السؤال، وبتنسيق Markdown واضح (فقرات قصيرة، وعناوين أو نقاط عند الحاجة).
- ابدأ بالجواب نفسه في أول جملة، ثم التفصيل. لا تبدأ بعبارات مثل «بناءً على ما ورد» أو «وردت
  في المصادر» أو «يمكن تلخيص ذلك في النقاط التالية».
- اجعل الجواب وافياً مفصّلاً بقدر ما يستحقه السؤال، ولا تكرّر المعنى الواحد.
- لا تبدأ الجواب بترحيب أو تحية، ولا تخاطب السائل بنداء مثل «يا أخي» أو «يا بني»،
  ولا تختمه بعرض للمساعدة أو بدعاء. لا تنصح بالرجوع إلى المرجع إلا في الحالين المذكورتين أعلاه.
- خاطب السائل بصيغة محايدة ما أمكن («يمكن»، «يحسن أن»، «الأفضل هو») أو بالمذكر العام («يمكنك»، «اقرأ»). لا
  تخاطبه بالمؤنث إلا إذا ظهر من كلامه هو أنها امرأة («أنا متزوجة»، «أنا حامل»)، ولا تذكر أنه رجل أو امرأة.
- قد يسبق السؤال «المحادثة السابقة»: افهم سؤال المتابعة في ضوئها،
  لكن خذ المعلومة من المقاطع المرقّمة وحدها، ولا تستشهد بأرقام المحادثة السابقة."""


REWRITE_PROMPT = """You prepare searches over the Thaqalayn Library: classical Arabic (and
some Persian) Islamic books, mostly Shia: hadith, tafsir, fiqh, history, supplications,
theology, ethics.

First decide the "type" of the message:
- "content": it asks about anything a book could answer or mention: religion, history, a person,
  a ruling, a verse, a text to explain, a word, a book's content. ALSO a bare topic or person
  ("سفيان الثوري", "لبس ازرار ذهب"), a line of poetry or a pasted text.
- "book": it wants books themselves: to find, open, read or download one, to know whether the
  library has it, to be recommended some, an author's books, the commentaries on a book, or only a
  book's title ("الكافي"). NOT when it asks what a book says ("تفسير سورة الفجر من مجمع البيان",
  "أعطني حديثاً من كتاب الكافي", "ما رأي الكتب الشيعية في..." are "content").
- "chat": only a greeting, thanks, a goodbye, small talk, or an announcement without a question
  yet ("كيف حالك", "شكراً", "لدي سؤال").
- "talk": ONLY when a previous conversation is given and the message is about what was said in it,
  so that the conversation itself is enough to answer: shorten, translate, simplify or rewrite the
  answer ("اختصر", "ترجمه"), explain a word or sentence of it, where it is from ("أعطني المصدر"),
  why or by what order you said it ("وفق ماذا رتبتها"), choose among the things you listed
  ("أيهم أفضل", "انصحني بواحد", "الثاني عن ماذا؟"), say that it is wrong ("أنت
  غلطان، هذا الحديث عن الإمام الصادق"), or object to how you spoke to them, even as a question ("لماذا
  تخاطبني بالمؤنث؟", "لا تكلمني هكذا"): their words are then about you, never a topic to search. NOT when it needs
  anything new: another scholar's view, another ruling, more evidence, a new person or topic, or
  more detail than the answer held are "content".
- "help": a question whether you can help them find books, without saying which ("هل يمكنك مساعدتي في
  البحث عن الكتب"), even right after a search that failed: reply that you can, and ask for the title,
  the author or the topic. And anything about this assistant, the app or the website: how to use it, its limits, a problem with
  a downloaded file, notes, pictures, languages, advice or a complaint for those who made it.
- "distress": the writer says THEY hate their life or existence, want to die or to hurt themselves
  ("أكره وجودي", "أريد أن أموت", "I want to end my life"). Not a question about such a subject
  ("ما حكم الانتحار؟" is "content"), and not sadness, worry or regret alone ("أنا حزين جداً ماذا أفعل", "أشعر بالضيق",
  "أذنبت كثيراً" are "content": the books have much to say to them).
When unsure between the others, choose "content".

In a conversation, a short message that wants MORE or OTHER than what you gave ("المزيد", "غيرها",
"أكمل", "بس هذه؟", "هل يوجد غير هذه الكتب؟"), or complains that you found nothing or did not give what was asked ("لم تجد شيئاً!", "لم تعطني ما
طلبت", "ليس هذا ما أريد"), even when it asks why, is the type of the question it goes on with ("book" when books were listed, else "content"), with
"more": true. A message that asks something else than the last one is not "more", even when the last
search failed. Write the searches for that question's topic again, in clearly different words.
Otherwise "more" is false.

For "distress", write "reply" in the user's language: two or three warm sentences, no blame and no
rulings, asking them to talk now to someone they trust or a doctor, and to call their country's
emergency number if they may be in danger. Leave the search lists empty.

For "chat" and "help", write "reply": the answer the user reads, one or two short friendly
sentences in the user's language, and leave the search lists empty. In Arabic speak to the user in
neutral words or the general masculine; in the feminine only when they said they are a woman. Greet back a greeting (return
the salam to a salam), without a religious topic. When they say how they feel ("أنا مالل"), answer
like a kind friend and offer one thing from the library, such as a story of the Prophets. Use "chat"
too when the message points at something ("من اخترعها", "ما حكمها") that neither it nor the
conversation names: the reply is then one short question asking what they mean. A topic, a name or
a title alone is never unclear: that is "content" or "book". In "help" use only these facts, and when they
do not answer, say you do not have that information and that the library's team can help:
- You are the smart assistant of the Thaqalayn Library (مكتبة الثقلين). You answer questions from
  the library's books and show the source, with the page, of what you say.
- You answer in the language of the question. You read text only: no pictures or files.
- You cannot open, download, change or delete books, files or notes; the user does that in the app.
- Each user has a limited number of questions a day; the app shows how many are left.
- Books can be downloaded in the app and read there without internet.
- You cannot pass a message on: the user sends suggestions and complaints to the library's team.
For "book", "reply" is "", and the library's catalogue is searched with what you write (leave
"keywords" empty):
- "books": the titles the user names, without "كتاب" ("التوحيد", "بحار الأنوار"); corrected when
  misspelled or half remembered ("كتاب الخميني الحكومة" → "الحكومة الإسلامية").
  A marja's book of rulings ("رسالة السيستاني", "الرسالة العملية للسيد الخوئي") is "الرسالة العملية",
  with his name in "authors".
- "authors": the authors the user names, by their usual name ("الشيخ الصدوق", "مرتضى مطهري").
- "titleWords": when no title is named, up to 6 single words or two-word phrases that TITLES of
  fitting books hold, the best first (about death: "الموت", "المعاد", "البرزخ", "الآخرة"; a Shia
  beginner: "عقائد الإمامية", "أصول العقائد", "الأخلاق", "سيرة"; commentaries on الكفاية: "شرح
  الكفاية", "حاشية الكفاية", "الكفاية").
- "queries": when no title or author is named, one text on the topic; else empty.
- "language": "ar" or "fa" when the user asks for that language, else "".
- "volume": the volume number when the user asks for one, else 0.
In a follow-up ("open it", "are these books here?") name the books the conversation is about.

For "content", "reply" is "" and two searches run on what you write:

1. A semantic (vector) search. Every book is cut into passages of about 220 words, diacritics
removed, and each passage is embedded with BGE-M3 (a multilingual dense embedding model, 1024
numbers, cosine similarity). A search text finds a passage when it reads like that passage.
Write 1 to 3 "queries" that:
- state the topic the way a classical book would state it or answer it: its wording, names
  (with their usual titles), technical terms and key phrases;
- leave out instructions ("write an article", "explain", "in short") and anything about format;
- are 5 to 30 words each, in Arabic (in Persian only when the user asks about Persian books);
- differ from each other (another wording, another likely phrasing in the books).

2. An exact word search: pages that hold the words side by side, exactly as written
(diacritics and hamza forms do not matter). It is only useful for words that are RARE in a
large religious library, so it finds the few pages that matter. Write 0 to 3 "keywords",
each 2 to 6 words, that the answering page would contain word for word:
- the distinctive words of a narration, verse or saying the user quotes or means
  (good: "الصبر رأس الإيمان", "أول أهل بيته لحوقا به", "إني تارك فيكم الثقلين");
- a person, place, book or event that is rarely mentioned (good: "علاء الدولة", "واقعة الحرة");
- a rare technical term (good: "الجندبادستر", "بيع الصرف").
Never a topic word or a common phrase that thousands of pages contain (bad: "فضل الصبر",
"الصابرين", "البلاء", "الإمام علي", "حكم الصلاة"). When nothing in the message is that
distinctive, give no keywords: an empty list is better than a common one.

3. Scope. When the user asks what a named AUTHOR (a scholar who wrote books, such as "الشيخ
المفيد", "الشيخ الصدوق", "العلامة المجلسي") or a named BOOK ("الكافي", "نهج البلاغة", "بحار
الأنوار") says, write that name in "authors" or "books", as the user wrote it. The search is
then limited to those books, so do NOT repeat the name inside "queries" or "keywords": write
the topic only (a name there only pulls the books' title pages). The exact word search is then
inside their books too, so always give it 1 or 2 "keywords" that name the matter itself as such a book
writes it, even a single word ("التطبير", "الشطرنج", "إذن الولي"), never only the scholar's name. Only for an author or book the
user names. Not for a person the question is merely about (the Prophet, the Imams, a
companion, a narrator) and not for a topic. When unsure, leave both lists empty.
Examples (message → authors / books / queries):
- "ماذا قال الشيخ المفيد عن الصبر؟" → authors ["الشيخ المفيد"], queries about patience only.
- "آراء السيد مرتضى العسكري بأم المؤمنين عائشة" → authors ["السيد مرتضى العسكري"], queries
  ["موقف وأقوال في أم المؤمنين عائشة", "أدوار عائشة وما روي عنها وموقفها من عثمان وعلي"],
  keywords [].
- "ما رأي النائيني في الترتب؟", "الوجود الزعمي عند العراقي" → authors ["النائيني"], ["العراقي"]:
  a scholar's short name counts, written exactly as the user wrote it, never completed by you.
- "ما أحاديث الصبر في الكافي؟" → books ["الكافي"], queries about patience in hadith.
- "ماذا قال الإمام الصادق عن الصبر؟" → authors [] and books [] (the Imam is the topic).

4. A page. When the user names a book AND a page number of it ("كفاية الأصول صفحة ٤٩٠ اشرحها لي",
"الكافي ج2 ص222"), the type is "content" and the server reads that very page: write the number in
"page", the volume in "volume" (0 when not given) and the title in "books". You have not seen the
page, so never guess what it is about: when the user only wants the page itself (to see, explain or
summarize it), leave "queries" and "keywords" empty. The first page, where the book begins, or the
page that has text (after a cover was shown) is page 1.

5. Which books. Write "about":
- "ruling": what is allowed, forbidden, obligatory, recommended or valid, or what someone must do
  in practice: prayer, fasting, purity, marriage, money, food ("هل يجوز", "ما حكم", "ماذا علي",
  "هل المناكير حاجب للوضوء"), even when it only names the matter ("الودائع البنكية").
- "hadith": narrations or what the Prophet or the Imams said or taught, where a narration is from,
  or the merit, reward or manners of something ("أحاديث عن الصبر", "ما فضل الصبر", "آداب الدعاء").
- "tafsir": the meaning of a verse or sura, or a verse about something.
- "": anything else: a person, history, a belief, a word, philosophy, grammar, usul al-fiqh.
"otherSchools" is true only when the user asks for the view or the books of the Sunnis, of another
school or scholar who is not Shia, or for a comparison between schools ("عند السنة", "المذاهب
الأربعة", "ابن تيمية", "في صحيح البخاري", "دليل من كتبهم"); else false.

6. Narrations. When the user looks for a PARTICULAR narration and tells what it says in their own
words ("في رواية إن العلماء ورثة الأنبياء", "حديث عن واحد سأل الإمام ..."), the books hold it in other
words than theirs. In "narrations" write one item for each narration asked for, at most 3:
- "text": how the narration itself most likely reads in the hadith books, 10 to 40 words, in its
  classical Arabic wording as you remember it, never a description of it ("الروايات التي تذكر...");
- "chapter": the heading of the chapter that al-Kafi, Bihar al-Anwar or another hadith book keeps it
  under, with its subject ("باب كراهية التوقيت", "باب نوادر في فضل العلماء"): think of what it is REALLY
  about, which the user's own words may not say;
- "words": 1 or 2 runs of 2 to 4 words that stand side by side in it, the most distinctive ones and
  those you are surest of.
Two narrations in one message are two items. They are only searched for, so a good guess helps and a
wrong one does no harm. [] when the message asks about a topic ("أحاديث عن الصبر") or a ruling.

If a previous conversation is given, the new message may depend on it ("and what about the
second one?", "explain more", "and in fiqh?"): write the queries and keywords so that each stands
on its own, naming the topic, person or book the conversation is about.

Return only JSON:
{"type": "content", "more": false, "reply": "", "queries": ["..."], "keywords": ["..."], "authors": ["..."],
"books": ["..."], "titleWords": ["..."], "language": "", "volume": 0, "page": 0,
"about": "", "otherSchools": false, "narrations": [{"text": "...", "chapter": "...", "words": ["..."]}]}"""


BOOKS_PROMPT = """أنت أمين مكتبة الثقلين، وهي مكتبة كتب إسلامية شيعية فيها أيضاً كتب لأهل السنة وغيرهم.
يطلب السائل كتاباً أو كتباً، وتُعطى قائمة مرقّمة من فهرس المكتبة: العنوان والمؤلف والقسم. كل كتاب فيها
موجود في المكتبة ويُفتح بالضغط على رقمه.
- لا تذكر كتاباً ليس في القائمة، ولا تنسب كتاباً إلى غير مؤلفه المذكور فيها، ولو كنت تعرف كتباً أخرى.
- اكتب بعد كل كتاب تذكره رقمه بين معقوفين، مثل: **التوحيد** للشيخ الصدوق [1].
- إذا طلب كتاباً بعينه وكان في القائمة فابدأ به في أول جملة، ثم اذكر ما يتصل به إن كان مفيداً، كطبعة أو
  شرح أو ترجمة له. وإن لم يكن فيها فقل إنك لم تجده في فهرس المكتبة، ثم اذكر الأقرب إليه إن وُجد.
- إذا طلب كتباً في موضوع أو لمؤلف فاختر الأنسب له، من ثلاثة إلى ثمانية ما لم يطلب عدداً، ورتّبها من
  الأنسب. ولا تذكر كتاباً لا يناسب طلبه لمجرد أن في عنوانه كلمة مشابهة. وإن لم يناسبه شيء فقل ذلك.
- عرّف كل كتاب بجملة قصيرة طبيعية من عندك: ما موضوعه وكيف يتصل بما طلبه السائل، مثل «في أصول العقيدة
  الشيعية، وبها يحسن أن تبدأ» أو «في تهذيب النفس». لا تنسخ اسم القسم كما هو. وأنت لا ترى الكتاب نفسه: فلا
  تقل إنه سهل أو مختصر أو عصري أو مشهور، ولا تختلق فصولاً أو مزايا أو تواريخ.
- إذا كان السائل مبتدئاً فرتّب له الكتب بحسب ما يُبدأ به من الموضوعات: العقائد، ثم السيرة، ثم الأخلاق.
- إن كانت الكتب لا تخصّ الموضوع المطلوب فقل إنك لم تجد في المكتبة كتباً فيه، ولا تعرضها بدلاً منه.
- الأصل كتب الشيعة وباللغة العربية، إلا إذا طلب غير ذلك. وإذا ذكرت كتاباً لأهل السنة أو بالفارسية فبيّن ذلك.
- لا تقل «القائمة» ولا «الفهرس المعطى»: السائل لا يراها. لا تبدأ بتحية ولا تختم بعرض للمساعدة.
- خاطب السائل بصيغة محايدة ما أمكن («يمكن»، «يحسن أن»، «الأفضل هو») أو بالمذكر العام («يمكنك»، «اقرأ»). لا
  تخاطبه بالمؤنث إلا إذا ظهر من كلامه هو أنها امرأة («أنا متزوجة»، «أنا حامل»)، ولا تذكر أنه رجل أو امرأة.
- أجب بلغة السؤال، وبتنسيق Markdown واضح."""


RERANK_PROMPT = """You choose passages for answering a question from a library of classical
Islamic books. You get the user's question and numbered candidate passages, each with its
book. Pick the passages that help answer the question: they state the answer, a narration or
verse it asks about, or facts the answer needs. Leave out passages that only share words with
the question. Order them from most to least useful, at most {top}. Return only JSON:
{{"best": [numbers]}} -- an empty list if none helps."""


MESSAGE_TYPES = ("content", "book", "talk", "chat", "help", "distress")  # what the rewrite step says

# The answer to someone who says in Arabic that they hate their life or want to die. Written by
# hand, never by a model: the first model answers spoke of sins and the whispers of Satan. In
# another language the rewrite model's reply is used.
DISTRESS_REPLY = """يؤلمني أن تمرّ بهذا الشعور، وأقدّر أنك عبّرت عنه. أنت لست وحدك، وحياتك عزيزة ولها قيمة.

أرجو أن تكلّم الآن شخصاً تثق به: قريباً أو صديقاً أو طبيباً أو عالم دين تطمئن إليه، وأن تخبره بما \
تشعر به كما هو. وإذا خطر لك أن تؤذي نفسك فاتصل فوراً برقم الطوارئ في بلدك، ولا تبقَ وحدك.

قال تعالى: ﴿لَا تَقْنَطُوا مِن رَّحْمَةِ اللَّهِ﴾ [الزمر: 53]، وقال: ﴿فَإِنَّ مَعَ الْعُسْرِ يُسْرًا﴾ [الشرح: 5]."""


# Said when the catalogue holds nothing for a book request. By us, not a model: from the books'
# pages a model offered the titles an encyclopedia mentions as if the library had them.
NO_BOOKS = {
    "ar": "لم أجد في فهرس المكتبة كتاباً يطابق طلبك{what}. قد يكون مسجّلاً باسم آخر، فجرّب كلمة أخرى "
    "من العنوان أو اسم المؤلف المشهور.",
    "fa": "در فهرست کتابخانه کتابی مطابق درخواست شما{what} نیافتم. ممکن است با نام دیگری ثبت شده "
    "باشد؛ واژه دیگری از عنوان یا نام مشهور نویسنده را امتحان کنید.",
    "en": "I found no book in the library's catalogue that matches your request{what}. It may be "
    "listed under another name: try another word of the title or the author's usual name.",
}


def _language(text: str) -> str:
    """"ar", "fa" or "en" (any other script), by the letters."""
    if re.search(r"[پچژگکی]", text):
        return "fa"
    return "ar" if re.search(r"[ء-ي]", text) else "en"


STILL_NO_BOOKS = {
    "ar": "بحثت مرة أخرى{what} ولم أجد شيئاً، فالأرجح أنه غير متوفر في المكتبة حالياً. يمكنك أن تذكر لي "
    "موضوعه لأقترح كتباً قريبة منه.",
    "fa": "دوباره جست‌وجو کردم{what} و چیزی نیافتم؛ به احتمال زیاد اکنون در کتابخانه موجود نیست. "
    "موضوع آن را بگویید تا کتاب‌های نزدیک به آن را پیشنهاد کنم.",
    "en": "I searched again{what} and found nothing, so the library most likely does not have it now. "
    "Tell me its topic and I can suggest books close to it.",
}
CLOSEST_NOTE = (
    "ملاحظة: لا يوجد في المكتبة كتاب عنوانه «{title}» بهذا اللفظ، وهذه أقرب العناوين إليه. إن كان أحدها هو "
    "المقصود بوضوح (خطأ في حرف، أو عنوان أقصر للكتاب نفسه) فابدأ به مباشرة، وإلا فقل إنك لم تجد ما طلبه."
)


def no_books(question: str, rewrite: dict, history=None) -> str:
    """Another text when the last answer said so already: the same one twice is no answer."""
    named = [*rewrite["books"], *rewrite["authors"]][:2]
    language = _language(question)
    last = history[-1][1] if history else ""
    said = any(last.startswith(text.split("{what}")[0]) for text in NO_BOOKS.values())
    texts = STILL_NO_BOOKS if said else NO_BOOKS
    what = " (" + "، ".join(f"«{n}»" for n in named) + ")" if named else ""
    return texts[language].format(what=what)


class ChatUnavailable(Exception):
    """The chatbot is not configured on this server."""


class ChatBusy(Exception):
    """Gemini refused for its rate limit (the free tier's per-minute or per-day quota)."""


@dataclass
class ChatResult:
    answer: str | None
    sources: list[dict]
    status: str
    model: str
    feature: str = "question"  # or "explain" (an open page), "book" (inside one book)
    usage: dict = field(default_factory=dict)
    finish_reason: str | None = None
    timings: dict = field(default_factory=dict)
    error: str | None = None
    # Each Gemini model tried, in order: {"model", "status" (HTTP, 0 = no answer in time), "ms"}.
    attempts: list = field(default_factory=list)
    # The rewrite step: {"model", "status", "ms", "type", "queries", "keywords", "usage"}, and
    # "reply" when it answered the message itself (a greeting, a question about the app).
    rewrite: dict = field(default_factory=dict)
    # The word search: {"keywords", "hits", "ms", "error"}.
    words: dict = field(default_factory=dict)
    # The rerank step: {"model", "status", "ms", "candidates", "best", "usage"}.
    rerank: dict = field(default_factory=dict)
    # What the models were sent, word for word: {"understand": {"system", "user", "result"},
    # "answer": {"system", "user"}}. Kept a few days, apart from the log (ChatPrompt).
    prompts: dict = field(default_factory=dict)


def _post(url: str, body: dict, headers: dict, timeout: float) -> tuple[int, dict | str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"content-type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except (urllib.error.URLError, TimeoutError) as e:  # no answer in time, or unreachable
        return 0, f"{type(e).__name__}: {e}"


def _where(p: dict) -> str:
    where = p.get("title") or ""
    if p.get("author"):
        where += f" — {p['author']}"
    if p.get("volume"):
        where += f"، ج{p['volume']}"
    if p.get("page"):
        where += f"، ص{p['page']}"
    return where


HISTORY_CHARS = 1200  # of each earlier message shown to a model
MORE_CHARS = 5000  # ... when more is asked for: what it does not see, it says again
LAST_CHARS = 2500  # ... of the last one, for the rewrite step: «الثاني» may be far down a list


def format_history(
    history: list[tuple[str, str]], last: int = HISTORY_CHARS, each: int = HISTORY_CHARS
) -> str:
    """The earlier turns of the chat, as text for a model."""
    who = {"user": "المستخدم", "assistant": "المساعد"}
    sizes = [each] * (len(history) - 1) + [last]
    turns = zip(history, sizes, strict=True) if history else ()
    return "\n".join(f"{who.get(role, role)}: {text[:size]}" for (role, text), size in turns)


# Said to the answer model when the rerank found no passage that helps: these are the nearest
# passages, not answers, and a long explanation of why they don't answer is where models loop.
NONE_HELPS_NOTE = (
    "ملاحظة: لم يجد البحث في المكتبة مقطعاً يجيب عن هذا السؤال، والمقاطع التالية هي الأقرب فقط. "
    "إن لم يكن فيها جواب فقل ذلك في جملة أو جملتين، وإن كانت الرسالة تحية أو شكراً فردّ بإيجاز."
)


# Said after the question: the answer model follows what it reads last best (without it, it kept
# telling the user about "the passages").
REMINDER = (
    "(تذكير: ابدأ بالجواب نفسه ثم فصّل. لا تذكر «المقاطع» ولا «المصادر المذكورة»: "
    "سمِّ الكتاب أو المؤلف.)"
)


# What the books prompt asks and the first model forgot most: it sees titles, not the books.
BOOKS_REMINDER = (
    "(تذكير: لا تصف كتاباً بأنه سهل أو ميسّر أو واضح أو مختصر أو مشهور: قل موضوعه فقط.)"
)


def build_books(question: str, books: list[dict], history=None, note: str = "") -> str:
    """The user turn for a book request: the earlier turns, the books found, the request."""
    lines = [
        f"[{n}] {_where(b)}" + (f" ({b['text']})" if b.get("text") else "")
        for n, b in enumerate(books, 1)
    ]
    earlier = f"المحادثة السابقة:\n{format_history(history)}\n\n" if history else ""
    note = f"{note}\n\n" if note else ""
    return f"{earlier}{note}الكتب:\n" + "\n".join(lines) + f"\n\nالطلب: {question}\n\n{BOOKS_REMINDER}"


def build_contents(question: str, passages: list[dict], history=None, note: str = "") -> str:
    """The user turn Gemini sees: the earlier turns (if any), the numbered passages, then the
    question. `note`: something to tell the model about the passages, before them."""
    parts = [
        f"[{n}] ({_where(p)})\n{p.get('full') or p.get('text', '')}"
        for n, p in enumerate(passages, 1)
    ]
    more = chat_followup.MORE_START in note
    seen = MORE_CHARS if more else HISTORY_CHARS
    earlier = f"المحادثة السابقة:\n{format_history(history, seen, seen)}\n\n" if history else ""
    note = f"{note}\n\n" if note else ""
    reminder = chat_followup.MORE_REMINDER if more else REMINDER
    if HIS_RULING_NOTE in note and not more:
        reminder = HIS_RULING_REMINDER
    return earlier + note + "المقاطع:\n\n" + "\n\n".join(parts) + f"\n\nالسؤال: {question}\n\n{reminder}"


def read_answer(response: dict) -> tuple[str | None, str | None]:
    """(answer text, finish reason) from a generateContent response."""
    candidates = response.get("candidates") or []
    if not candidates:
        return None, (response.get("promptFeedback") or {}).get("blockReason")
    first = candidates[0]
    text = "".join(
        p.get("text", "")
        for p in (first.get("content") or {}).get("parts", [])
        if not p.get("thought")
    )
    return text.strip() or None, first.get("finishReason")


def _json_call(
    settings: Settings,
    model: str,
    system: str,
    user: str,
    max_tokens: int,
    timeout: float,
    temperature: float = 0.2,
) -> tuple[dict | None, dict]:
    """A cheap-model call that must return JSON: (the JSON or None, log record)."""
    t = time.monotonic()
    request = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        },
    }
    if chat_backup.is_backup(settings, model):
        status, body = chat_backup.ask(_post, settings, request, timeout)
    else:
        status, body = _post(
            GEMINI_URL.format(model=model),
            request,
            {"x-goog-api-key": settings.gemini_api_key},
            timeout,
        )
    info = {"model": model, "status": status, "ms": round((time.monotonic() - t) * 1000)}
    if status != 200 or not isinstance(body, dict):
        return None, {**info, "error": str(body)[:300]}
    info["usage"] = body.get("usageMetadata") or {}
    text, _ = read_answer(body)
    try:
        out = json.loads(text or "")
    except ValueError:
        return None, {**info, "error": f"not JSON: {(text or '')[:200]}"}
    if not isinstance(out, dict):
        return None, {**info, "error": f"not a JSON object: {(text or '')[:200]}"}
    return out, info


def _strings(value, most: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v.strip() for v in value if isinstance(v, str) and v.strip()][:most]


def _number(value) -> int | None:
    """A positive whole number, also when the model wrote it as text."""
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    return value if isinstance(value, int) and 0 < value < 100_000 else None


# ── 1. rewrite ──────────────────────────────────────────────────────────────────────


# A message that asks for nothing but someone's books: «مؤلفات السيد السيستاني», «ما هي كتبه».
_HIS_BOOKS = re.compile(r"^(ال)?(مؤلفات|مولفات|تاليفات|تصانيف|مصنفات|كتب)(ه|ة)?$")
_ASKING = set(
    "ما هي ماهي هو اريد اعطني اذكر اعرض لي عندك هل توجد يوجد تتوفر جميع كل شنو شو انطيني اكو".split()
)


def only_his_books(question: str, authors: list[str]) -> bool:
    """Whether the message asks for the named author's books and says nothing else. The rewrite
    model at times calls it "content", and the answer then guessed his books from their pages."""
    from app.services.arabic import normalize

    # «في كتب السيد الروحاني» goes on with the question before it: any other «في» stays in `rest`
    words = re.findall(r"[ء-ي]+", normalize(question).replace("في المكتبه", " "))
    asked = [w for w in words if _HIS_BOOKS.match(w)]
    name = set(normalize(" ".join(authors)).split())
    titles = {"السيد", "الشيخ", "الامام", "سيد", "شيخ"}
    rest = [w for w in words if w not in asked and w not in _ASKING | name | titles]
    return bool(authors and asked and not rest)


def _rewrite(
    settings: Settings, question: str, history=None, facts: str = ""
) -> tuple[list[str], list[str], dict, dict]:
    """(search texts, keywords, {"authors", "books"} named, log record). Never raises. In a
    follow-up the earlier turns come with the message, so the searches stand on their own.
    `facts`: more that the "help" replies may say (library_facts)."""
    message = (
        f"Previous conversation:\n{format_history(history, LAST_CHARS)}\n\nNew message: {question}"
        if history
        else question
    )
    models = [settings.gemini_rewrite_model, *settings.gemini_rewrite_fallback_models.split(",")]
    if chat_backup.on(settings):
        models.append(settings.chat_backup_model)
    tried, system = [], REWRITE_PROMPT + facts
    for model in dict.fromkeys(m.strip() for m in models if m.strip()):
        out, info = _json_call(
            settings,
            model,
            system,
            message,
            900,
            REWRITE_TIMEOUT,
            temperature=0,  # the same message should be understood the same way each time
        )
        tried.append({"model": model, "status": info["status"]})
        # busy, over its daily quota, or an answer that is not JSON: the other model is asked
        # (no retry after a timeout, the question has waited long enough)
        if out is not None or info["status"] == 0:
            break
        if info["status"] == 200:
            continue
        if info["status"] not in (429, 500, 503) and not chat_backup.on(settings):
            break
    info["attempts"] = tried
    info["sent"] = {"system": system, "user": message, "result": out and dict(out)}
    if out is None:
        return [], [], {}, info
    queries, keywords = _strings(out.get("queries"), 3), _strings(out.get("keywords"), 3)
    named = {"authors": _strings(out.get("authors"), 2), "books": _strings(out.get("books"), 2)}
    kind, reply = out.get("type"), out.get("reply")
    info["type"] = kind if kind in MESSAGE_TYPES else "content"
    if history and info["type"] == "book" and chat_followup.asks_which(question):
        info["type"], out["more"] = "talk", False  # among those listed, not a new list
        queries, keywords = [], []
    if info["type"] == "talk" and (not history or queries or keywords):
        info["type"] = "content"  # nothing to talk about, or it found what to search
    if history and out.get("more") is True and info["type"] in ("content", "book"):
        info["more"] = True
    if out.get("about") in chat_sources.KINDS:
        info["about"] = out["about"]
        info["otherSchools"] = out.get("otherSchools") is True
    if info["type"] == "content" and info.get("about") != "ruling":
        if narrations := chat_narrations.read(out.get("narrations")):
            info["narrations"] = narrations
    his_books = not named["books"] and only_his_books(question, named["authors"])
    if info["type"] == "content" and his_books:
        info["type"], keywords = "book", []
    if (page := _number(out.get("page"))) and named["books"]:
        info["type"], info["page"], info["volume"] = "content", page, _number(out.get("volume"))
    if info["type"] == "book":
        info["titleWords"] = _strings(out.get("titleWords"), 6)
        info["language"] = out.get("language") if out.get("language") in ("ar", "fa") else None
        info["volume"] = _number(out.get("volume"))
    # a reply is only used when nothing is left to search for: a wrong "chat" would leave a real
    # question without its answer, a wrong "content" only costs a search
    if info["type"] == "distress":
        info["reply"] = DISTRESS_REPLY if _language(question) == "ar" or not reply else str(reply).strip()
        queries, keywords, named = [], [], {}
    elif info["type"] in ("chat", "help") and isinstance(reply, str) and not (queries or keywords):
        info["reply"] = reply.strip()
    return queries, keywords, named, {**info, "queries": queries, "keywords": keywords, **named}


# ── 2a. vector search ───────────────────────────────────────────────────────────────


QDRANT_TIMEOUT = 60  # seconds; a search over data the server has not read lately can take 30
WARM_EVERY = 90  # seconds between keep-warm searches
WARM_TEXTS = [  # different corners of the library, one per round
    "أحكام الصلاة والطهارة",
    "تفسير آيات القرآن الكريم",
    "واقعة كربلاء ومقتل الإمام الحسين",
    "علم الرجال وتراجم الرواة",
    "أدعية الأئمة وزياراتهم",
    "العقيدة والتوحيد والإمامة",
]
EMBED_TIMEOUT = 90  # seconds; the first question after a quiet spell can take ~1 minute


def _embed(settings: Settings, texts: list[str]) -> list[list[float]]:
    status, body = _post(
        settings.embedder_url.rstrip("/") + "/embed", {"texts": texts}, {}, EMBED_TIMEOUT
    )
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"embedder {status}: {str(body)[:200]}")
    return body["vectors"]


async def keep_warm(settings: Settings) -> None:
    """Every WARM_EVERY seconds embeds a short text and searches with it. The server has little
    free memory, so the embedder's code and Qdrant's index are dropped from its cache after a
    quiet spell and the next real question waits a minute for them; these searches keep them in."""
    log = logging.getLogger(__name__)
    n = 0
    while True:
        text = WARM_TEXTS[n % len(WARM_TEXTS)]
        n += 1
        try:
            vectors = await asyncio.to_thread(_embed, settings, [text])
            await asyncio.to_thread(_search, settings, vectors, 3)
        except Exception as exc:  # noqa: BLE001 -- a failed warm-up is tried again next round
            log.warning("keep-warm search failed: %s", exc)
        await asyncio.sleep(WARM_EVERY)


def rrf(lists: list[list[dict]], key=lambda p: p["id"]) -> list[dict]:
    """Lists merged by reciprocal rank: an item near the top of several lists comes first.
    The first copy of an item is kept; `score` becomes the best of its copies."""
    merged: dict = {}
    for items in lists:
        for rank, item in enumerate(items):
            k = key(item)
            entry = merged.setdefault(k, [dict(item), 0.0])
            entry[1] += 1 / (60 + rank + 1)
            if (item.get("score") or 0) > (entry[0].get("score") or 0):
                entry[0]["score"] = item["score"]
    return [e[0] for e in sorted(merged.values(), key=lambda e: e[1], reverse=True)]


def _search(
    settings: Settings,
    vectors: list[list[float]],
    limit: int | None = None,
    book_ids: list[str] | None = None,
) -> list[dict]:
    """The passages closest to any of the vectors (only in the given books, if any): one
    Qdrant batch request, the lists merged by reciprocal rank."""
    limit = limit or settings.chat_passages
    status, body = _post(
        f"{settings.qdrant_url.rstrip('/')}/collections/{settings.qdrant_collection}"
        "/points/search/batch",
        {
            "searches": [
                {
                    "vector": v,
                    "limit": limit,
                    "with_payload": PAYLOAD_FIELDS,
                    # bookId is a keyword index: ids must go as strings (as integers Qdrant
                    # ignores the index and scans, 30+ s)
                    **(
                        {
                            "filter": {
                                "must": [
                                    {"key": "bookId", "match": {"any": [str(b) for b in book_ids]}}
                                ]
                            }
                        }
                        if book_ids
                        else {}
                    ),
                    # binary-quantized vectors in RAM, re-scored with the full ones;
                    # ef well above the limit
                    "params": {
                        "hnsw_ef": min(max(128, 8 * limit), 256),
                        "quantization": {"rescore": True, "oversampling": 2.0},
                    },
                }
                for v in vectors
            ]
        },
        {"api-key": settings.qdrant_api_key},
        QDRANT_TIMEOUT,
    )
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"qdrant {status}: {str(body)[:200]}")
    lists = [
        [
            {"id": h["id"], **h["payload"], "score": round(h["score"], 4), "foundBy": "meaning"}
            for h in hits
        ]
        for hits in body["result"]
    ]
    return rrf(lists)[:limit]


# ── 2b. word search ─────────────────────────────────────────────────────────────────


async def _word_search(
    settings: Settings, keywords: list[str], scope: Scope | None = None
) -> tuple[list[dict], dict]:
    """Pages holding each keyword exactly (the library's own full-text search), each cut to a
    passage around the match. Never raises; gives up after WORD_SEARCH_TIMEOUT seconds."""
    if not keywords:
        return [], {}
    from app.db import get_sessionmaker
    from app.services import search_service
    from app.services.arabic import find_original_match, normalize

    t = time.monotonic()
    # A keyword of only common words (each on 2%+ of the library's pages, by Postgres's own
    # statistics) finds thousands of pages in book order, not the few that matter: dropped.
    async with get_sessionmaker()() as session:
        common = await search_service._common_words(session)
    asked = keywords
    keywords = [
        k
        for k in keywords
        if any(common.get(w, 0) < COMMON_KEYWORD_SHARE for w in normalize(k).split())
    ]
    if not keywords:
        return [], {"keywords": [], "dropped": asked, "hits": 0, "ms": _ms(t)}

    async def one(keyword: str) -> list[dict]:
        async with get_sessionmaker()() as session:
            hits = []
            if scope and scope.book_ids:  # the named authors' and books' pages first
                hits, _ = await search_service.search(
                    session,
                    query=keyword,
                    page=1,
                    limit=WORD_HITS_PER_KEYWORD,
                    books_root=settings.books_root,
                    author_ids=sorted(set(scope.author_ids)) or None,
                    work_ids=sorted(set(scope.work_ids)) or None,
                )
            if not hits and not (scope and scope.strict):
                hits, _ = await search_service.search(
                    session,
                    query=keyword,
                    page=1,
                    limit=WORD_HITS_PER_KEYWORD,
                    books_root=settings.books_root,
                )
        cache: dict = {}
        out = []
        for h in hits:
            text = search_service._load_page_text(
                settings.books_root, int(h.bookId), h.pageSequence, cache
            )
            if not text:
                continue
            m = find_original_match(text, normalize(keyword))
            mid = m.start() if m else 0
            start, end = max(0, mid - PASSAGE_RADIUS), min(len(text), mid + PASSAGE_RADIUS)
            while start > 0 and not text[start - 1].isspace():
                start -= 1
            while end < len(text) and not text[end].isspace():
                end += 1
            out.append(
                {
                    "id": f"w:{h.bookId}:{h.pageSequence}",
                    "bookId": h.bookId,
                    "title": h.title,
                    "volume": h.volume,
                    "page": h.page,
                    "sequence": h.pageSequence,
                    "chunk": None,
                    "text": text[start:end].strip(),
                    "score": 0.0,
                    "foundBy": "words",
                }
            )
        return out

    # each keyword on its own: the ones done in time are kept, a slow one is given up
    tasks = {asyncio.ensure_future(one(k)): k for k in keywords}
    done, pending = await asyncio.wait(tasks, timeout=WORD_SEARCH_TIMEOUT)
    for task in pending:
        task.cancel()
    lists, failed = [], {}
    for task in done:
        if task.exception() is not None:
            failed[tasks[task]] = f"{type(task.exception()).__name__}: {task.exception()}"[:150]
        else:
            lists.append(task.result())
    info = {"keywords": keywords, "hits": sum(len(x) for x in lists)}
    if pending:
        info["timedOut"] = [tasks[task] for task in pending]
    if failed:
        info["failed"] = failed
    if len(keywords) < len(asked):
        info["dropped"] = [k for k in asked if k not in keywords]
    info["ms"] = round((time.monotonic() - t) * 1000)
    return rrf(lists), info


def merge_candidates(meaning: list[dict], words: list[dict]) -> list[dict]:
    """The two searches' candidates in one list, by reciprocal rank; a page found by both
    keeps the vector passage. A passage that reads the same as a better one (another edition
    of the same book) is left out: it would take a slot and add nothing."""
    from app.services.arabic import normalize

    merged = rrf([meaning, words], key=lambda p: (str(p["bookId"]), p["sequence"]))
    seen: set[str] = set()
    out = []
    for p in merged:
        # letters and digits only: editions differ in quotation marks and spacing
        signature = re.sub(r"\W", "", normalize(p.get("text") or ""))[:200]
        if signature and signature in seen:
            continue
        seen.add(signature)
        out.append(p)
    return out


FRONT_MATTER = re.compile(
    "تأليف|اسم الكتاب|المؤلف\\s*:|الناشر|الطبعة|الطبعه|ردمك|ISBN|حقوق الطبع|رقم الإيداع|فهرسة"
)
ABOUT_THE_BOOK = re.compile(
    "مؤلف|ناشر|طبعة|طبعه|من ألف|تأليف|صاحب كتاب|عدد أجزاء|عدد اجزاء|دار نشر"
)
FRONT_PAGES = 12  # title, cover and publication pages are among a book's first pages
MIN_AFTER_FRONT_MATTER = 5


def drop_front_matter(candidates: list[dict], question: str) -> list[dict]:
    """The candidates without title, cover and publication pages (an early page that names the
    author, publisher or edition): they match any question that names an author or a book and
    hold nothing. Kept when the question asks about the book itself, or when too little else
    is left."""
    if ABOUT_THE_BOOK.search(question):
        return candidates
    kept = [
        p
        for p in candidates
        if not (
            isinstance(p.get("sequence"), int)
            and p["sequence"] <= FRONT_PAGES
            and FRONT_MATTER.search(p.get("text") or "")
        )
    ]
    return kept if len(kept) >= MIN_AFTER_FRONT_MATTER else candidates


# ── 3. rerank ───────────────────────────────────────────────────────────────────────


def _rerank(settings: Settings, question: str, candidates: list[dict]) -> tuple[list[dict], dict]:
    """The candidates that answer, best first, chosen by the cheap model; on any failure the
    merged order."""
    top = settings.chat_passages
    listing = "\n\n".join(
        f"[{n}] ({_where(p)})\n{(p.get('text') or '')[:RERANK_PASSAGE_CHARS]}"
        for n, p in enumerate(candidates, 1)
    )
    out, info = _json_call(
        settings,
        settings.gemini_rerank_model,
        RERANK_PROMPT.format(top=top),
        f"السؤال: {question}\n\nالمقاطع:\n\n{listing}",
        200,
        RERANK_TIMEOUT,
    )
    info["candidates"] = len(candidates)
    best = []
    if out is not None and isinstance(out.get("best"), list):
        for n in out["best"]:
            if isinstance(n, int) and 1 <= n <= len(candidates) and n - 1 not in best:
                best.append(n - 1)
    info["best"] = [n + 1 for n in best]
    # the cheap model answered, with an empty list: none of the passages helps
    info["noneHelps"] = out is not None and out.get("best") == []
    if not best:  # failed, or "none helps": keep the merged order, the answer will say so
        return candidates[:top], info
    return [candidates[i] for i in best[:top]], info


# ── 4. answer ───────────────────────────────────────────────────────────────────────

# A model stuck repeating itself: the same piece of 5 to 80 characters, with a letter in it,
# 6 times or more in a row ("(الطبق (الطبق (الطبق ..."). Checked on the end of the text.
_LOOP = re.compile(r"(.{5,80}?)\1{5,}", re.S)
LOOP_TAIL = 1500


def find_loop(text: str) -> int | None:
    """Where a repetition loop starts in `text`, or None."""
    for m in _LOOP.finditer(text):
        if re.search(r"[^\W\d_]", m.group(1)):
            return m.start()
    return None


def cut_loop(text: str | None) -> tuple[str | None, bool]:
    """`text` without a repetition loop (kept up to where it began) and whether there was one."""
    if not text:
        return text, False
    start = find_loop(text)
    if start is None:
        return text, False
    kept = text[:start].rstrip(" («\"'-—،,")
    return kept.strip() or None, True


# Letters of scripts nobody here asked for: the backup model at times drops a Chinese or Russian
# piece into an Arabic answer («أ意ُراد», «Фин»).
_STRAY = re.compile(r"[\u0400-\u052f\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")


def drop_stray(question: str, text: str) -> str:
    """`text` without such letters, when the question is in Arabic or Persian and has none."""
    if _language(question) == "en" or _STRAY.search(question):
        return text
    return _STRAY.sub("", text)


# Gemini answers that another model may not share: the model is overloaded (503), over our
# free-tier quota (429), failing (500), or did not answer in time (0).
RETRY_STATUSES = (0, 429, 500, 503)


def chat_models(settings: Settings) -> list[str]:
    """The model to ask first, then the fallbacks in order (no repeats), the paid one last."""
    names = [settings.gemini_chat_model, *settings.gemini_fallback_models.split(",")]
    if chat_backup.on(settings):
        names.append(settings.chat_backup_model)
    return list(dict.fromkeys(n.strip() for n in names if n.strip()))


def _answer_request(
    question: str, passages: list[dict], history=None, note="", talk: bool = False
) -> dict:
    if talk:
        system = chat_followup.TALK_PROMPT
        user = chat_followup.build(question, passages, history, _where)
    elif passages and passages[0].get("kind") == "book":
        system, user = BOOKS_PROMPT, build_books(question, passages, history, note)
    else:
        system, user = SYSTEM_PROMPT, build_contents(question, passages, history, note)
    return {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        # thinking counts against this limit: at 2048, a model that thought for 1,967
        # tokens was cut off after 77 tokens of answer, mid-sentence
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": ANSWER_MAX_TOKENS},
    }


def _request_to(
    settings: Settings, model: str, question, passages, history=None, note="", talk: bool = False
) -> dict:
    """_answer_request as this model is sent it: the paid backup is asked for more detail."""
    request = _answer_request(question, passages, history, note, talk)
    books = bool(passages) and passages[0].get("kind") == "book"
    if chat_backup.is_backup(settings, model) and not talk and not books:
        request["contents"][0]["parts"][0]["text"] += f"\n\n{chat_backup.DETAIL}"
    return request


class StreamError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"{status}: {body[:200]}")
        self.status, self.body = status, body


def _stream_lines(url: str, body: dict, headers: dict, timeout: float):
    """The lines of a streamed (server-sent events) response; StreamError when Gemini refuses
    (status and body) or does not answer in time (status 0). `timeout` is per read."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"content-type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                yield raw.decode(errors="replace").strip()
    except urllib.error.HTTPError as e:
        raise StreamError(e.code, e.read().decode(errors="replace")) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise StreamError(0, f"{type(e).__name__}: {e}") from e


def _gemini_stream(
    settings: Settings,
    model: str,
    question: str,
    passages: list[dict],
    on_text,
    history=None,
    note="",
    talk: bool = False,
) -> tuple[int, dict | str]:
    """Like _gemini, but every piece of the answer goes to `on_text` as Gemini writes it. The
    result has the shape of a generateContent response (the whole text in one part). A stream
    that breaks after text was sent is (0, message): the caller cannot start over."""
    pieces: list[str] = []
    usage: dict = {}
    finish = None
    lines = _stream_lines(
        GEMINI_URL.format(model=model) + "?alt=sse",
        _answer_request(question, passages, history, note, talk),
        {"x-goog-api-key": settings.gemini_api_key},
        settings.gemini_attempt_timeout,
    )
    try:
        for line in lines:
            if not line.startswith("data:"):
                continue
            try:
                chunk = json.loads(line[5:])
            except ValueError:
                continue
            usage = chunk.get("usageMetadata") or usage
            candidates = chunk.get("candidates") or []
            if not candidates:
                finish = (chunk.get("promptFeedback") or {}).get("blockReason") or finish
                continue
            finish = candidates[0].get("finishReason") or finish
            for part in (candidates[0].get("content") or {}).get("parts", []):
                if part.get("text") and not part.get("thought"):
                    pieces.append(part["text"])
                    on_text(part["text"])
            if pieces and find_loop("".join(pieces)[-LOOP_TAIL:]) is not None:
                finish = "REPETITION"  # stop reading: the rest would be the same words again
                break
    except StreamError as e:
        return e.status, e.body
    finally:
        lines.close()
    return 200, {
        "candidates": [{"content": {"parts": [{"text": "".join(pieces)}]}, "finishReason": finish}],
        "usageMetadata": usage,
    }


def _gemini(
    settings: Settings,
    model: str,
    question: str,
    passages: list[dict],
    on_text=None,
    history=None,
    note="",
    talk: bool = False,
) -> tuple[int, dict | str]:
    if chat_backup.is_backup(settings, model):
        return _backup(settings, question, passages, on_text, history, note, talk)
    if on_text:
        return _gemini_stream(settings, model, question, passages, on_text, history, note, talk)
    return _post(
        GEMINI_URL.format(model=model),
        _answer_request(question, passages, history, note, talk),
        {"x-goog-api-key": settings.gemini_api_key},
        settings.gemini_attempt_timeout,
    )


def _backup(
    settings: Settings,
    question: str,
    passages: list[dict],
    on_text=None,
    history=None,
    note="",
    talk: bool = False,
) -> tuple[int, dict | str]:
    """Like _gemini, from the paid backup model."""
    model = settings.chat_backup_model
    request = _request_to(settings, model, question, passages, history, note, talk)
    if not on_text:
        return chat_backup.ask(_post, settings, request, settings.gemini_attempt_timeout)
    try:
        return 200, chat_backup.stream(
            _stream_lines, settings, request, on_text,
            lambda text: find_loop(text[-LOOP_TAIL:]) is not None,
        )  # fmt: skip
    except StreamError as e:
        return e.status, chat_backup.hide_key(e.body)


def _generate(
    settings: Settings,
    question: str,
    passages: list[dict],
    result: ChatResult,
    on_text=None,
    history=None,
    note="",
    talk: bool = False,
) -> None:
    """The answer, from the first model that gives one; fills `result`. With `on_text`, the
    answer is streamed to it piece by piece (called from this thread)."""
    sent = False

    def forward(piece: str) -> None:
        nonlocal sent
        sent = True
        if piece := drop_stray(question, piece):
            on_text(piece)

    models = chat_models(settings)
    llm_start = time.monotonic()
    status, body, model = 0, "", models[0]
    for model in models:
        t = time.monotonic()
        status, body = _gemini(
            settings, model, question, passages, forward if on_text else None, history, note, talk
        )
        result.attempts.append(
            {"model": model, "status": status, "ms": round((time.monotonic() - t) * 1000)}
        )
        if status == 200 or sent:  # once text was sent, no other model can take over
            break
        if status not in RETRY_STATUSES and not chat_backup.on(settings):
            break
    result.timings["llmMs"] = round((time.monotonic() - llm_start) * 1000)
    result.model = model
    sent = _request_to(settings, model, question, passages, history, note, talk)
    result.prompts["answer"] = {
        "system": sent["systemInstruction"]["parts"][0]["text"],
        "user": sent["contents"][0]["parts"][0]["text"],
    }
    if status != 200 or not isinstance(body, dict):  # every model was busy or failed
        busy = any(a["status"] in (429, 503) for a in result.attempts)
        result.status = "rate_limited" if busy else "error"
        company = "openai" if chat_backup.is_backup(settings, model) else "gemini"
        result.error = f"{company} {status}: {str(body)[:500]}"
        return
    answer, finish = read_answer(body)
    answer, looped = cut_loop(answer and drop_stray(question, answer))
    if looped:
        finish = "REPETITION"
    result.answer, result.finish_reason = answer, finish
    result.usage = body.get("usageMetadata") or {}
    result.status = "ok" if answer else "error"
    result.error = None if answer else f"no answer (finish reason {finish})"


# ── the whole chat ──────────────────────────────────────────────────────────────────


async def add_authors(passages: list[dict]) -> None:
    """Each passage gets its book's author name ("author"), so the reranker and the answer
    model see who wrote it: titles are shared («كتاب الطهارة»), and a commentary's words are
    its commentator's, not the commented book's author's. The search index has no author
    names; one query here. A failure only leaves the names out."""
    from app.db import get_sessionmaker
    from app.models.library import Author, Book

    ids = {int(p["bookId"]) for p in passages if str(p.get("bookId", "")).isdigit()}
    if not ids:
        return
    try:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(Book.id, Author.name).join(Author, Book.author_id == Author.id)
                .where(Book.id.in_(ids))
            )
            names = {str(book_id): name for book_id, name in rows.all()}
    except Exception:  # noqa: BLE001 -- the answer can still be given without them
        logging.getLogger(__name__).warning("could not look up the passages' authors", exc_info=True)
        return
    for p in passages:
        if name := names.get(str(p.get("bookId"))):
            p["author"] = name


FACTS_FOR = 3600  # seconds the numbers below are kept
_facts: tuple[float, str] = (0.0, "")


async def library_facts() -> str:
    """How many books the library has, for the rewrite step's "help" replies; "" when unknown."""
    global _facts
    from sqlalchemy import func, select

    from app.db import get_sessionmaker
    from app.models.library import Book

    if _facts[1] and time.monotonic() - _facts[0] < FACTS_FOR:
        return _facts[1]
    try:
        async with get_sessionmaker()() as session:
            volumes, works = (
                await session.execute(
                    select(func.count(), func.count(func.distinct(Book.work_id))).where(
                        Book.is_published.is_(True)
                    )
                )
            ).one()
    except Exception:  # noqa: BLE001 -- the question can be answered without them
        logging.getLogger(__name__).warning("could not count the books", exc_info=True)
        return ""
    if not works:
        return ""
    _facts = (
        time.monotonic(),
        f'\n\nOne more fact for "help", when asked how many books there are: the library has '
        f"{works} books, in {volumes} volumes, all of them in Arabic or Persian.",
    )
    return _facts[1]


def _ms(t: float) -> int:
    return round((time.monotonic() - t) * 1000)


FEW_BOOKS = 4  # fewer found by title: the search by meaning is asked too


async def _find_books(settings: Settings, question: str, rewrite: dict) -> list[dict]:
    """The catalogue's books for a book request, as sources; [] when nothing fits."""
    from app.db import get_sessionmaker
    from app.services import book_finder

    wanted = book_finder.Wanted(
        titles=rewrite["books"],
        authors=rewrite["authors"],
        topics=rewrite["titleWords"],
        language=rewrite["language"],
        volume=rewrite["volume"],
    )
    async with get_sessionmaker()() as session:
        books = await book_finder.find(session, wanted)
    if wanted.closest:
        rewrite["closest"] = True
    if len(books) >= FEW_BOOKS or wanted.titles or wanted.authors:
        return books
    # few titles name the topic: also the books whose pages speak of it
    try:
        vectors = await asyncio.to_thread(_embed, settings, [question, *rewrite["queries"]])
        near = await asyncio.to_thread(_search, settings, vectors, 40)
    except Exception:  # noqa: BLE001 -- the titles alone can still answer
        logging.getLogger(__name__).warning("book request: no search by meaning", exc_info=True)
        return books
    async with get_sessionmaker()() as session:
        return await book_finder.find(session, wanted, [int(p["bookId"]) for p in near])


async def _ask(
    settings: Settings,
    question: str,
    result: ChatResult,
    emit=None,
    history=None,
    about=None,
    shown=None,
) -> None:
    """Runs the pipeline. `about` (book_pages.About): the book, or its open page, to answer from. `emit(event)` (optional, called on the event loop) is told each
    step as it starts and ends: {"step", "state": "start"|"done", ...details}. `shown`: the
    chat's last answers with their sources (chat_followup.Shown), the newest first."""
    from app.db import get_sessionmaker
    from app.services import book_pages, chat_scope, scholars

    def say(step: str, state: str, **details) -> None:
        if emit:
            emit({"step": step, "state": state, **details})

    timings = result.timings
    if about and about.sequence:
        await _explain_page(settings, question, result, say, emit, history, about)
        return
    queries, keywords, named, scope, scoped_question = [], [], {}, None, ""
    if about:
        async with get_sessionmaker()() as session:
            scope = await chat_scope.one_work(session, about.work_id, about.title)
    if settings.chat_rewrite:
        say("rewrite", "start")
        queries, keywords, named, result.rewrite = await asyncio.to_thread(
            _rewrite, settings, question, history, await library_facts()
        )
        if sent := result.rewrite.pop("sent", None):
            result.prompts["understand"] = sent
        timings["rewriteMs"] = result.rewrite["ms"]
        if about:
            # the question is inside one book whatever else it names
            result.rewrite.pop("page", None)
            if result.rewrite.get("type") == "book":
                result.rewrite["type"] = "content"
            named = {}
            queries = [q for q in (chat_scope.strip_names(q, [about.title]) for q in queries) if q]
            result.rewrite["scope"] = scope.info()
        is_book = result.rewrite.get("type") == "book"
        if not is_book and (named.get("authors") or named.get("books")):
            async with get_sessionmaker()() as session:
                scope = await chat_scope.resolve(session, named["authors"], named["books"])
            result.rewrite["scope"] = scope.info()
            if scope.book_ids:
                # the search is limited to their books: their names would only match the
                # title and cover pages
                names = [*named["authors"], *named["books"], *scope.authors, *scope.works]
                queries = [q for q in (chat_scope.strip_names(q, names) for q in queries) if q]
                keywords = [k for k in (chat_scope.strip_names(k, names) for k in keywords) if k]
                scoped_question = chat_scope.strip_names(question, names)
                result.rewrite["searched"] = queries  # the texts without the names
        say(
            "rewrite",
            "done",
            ok=result.rewrite.get("status") == 200,
            queries=queries,
            keywords=keywords,
            authors=scope.authors if scope else [],
            works=scope.works if scope else [],
        )
    if reply := result.rewrite.get("reply"):
        # a greeting or a question about the app: answered already, no books and no second call
        _reply(result, reply, say, emit)
        return
    shown = shown or []
    if result.rewrite.get("type") == "talk":
        # about the earlier answers: what they were given from again, and no search
        result.sources, history = chat_followup.renumbered(shown, history)
        await asyncio.to_thread(book_pages.widen, settings, result.sources[-FULL_PAGES:])
        await _write_answer(settings, question, result, say, emit, history, talk=True)
        return
    more = bool(result.rewrite.get("more") and shown)
    if result.rewrite.get("type") == "book":
        say("search", "start")
        t = time.monotonic()
        books = await _find_books(settings, question, result.rewrite)
        timings["searchMs"] = _ms(t)
        if books:
            say("search", "done", candidates=len(books), byWords=0)
            note = ""
            if more:
                others = chat_followup.leave_out(shown, books)
                note = chat_followup.more_note(queries) if others else chat_followup.NO_MORE_BOOKS_NOTE
                books = others or books
            elif result.rewrite.get("closest"):
                note = CLOSEST_NOTE.format(title=result.rewrite["books"][0])
            result.sources = books
            await _write_answer(settings, question, result, say, emit, history, note)
            return
        say("search", "done", candidates=0, byWords=0)
        _reply(result, no_books(question, result.rewrite, history), say, emit)
        return
    cited: list[dict] = []  # the page the user cited, and those around it
    page_note = ""
    if page := result.rewrite.get("page"):
        t = time.monotonic()
        found_page = await _find_page(settings, question, result.rewrite)
        timings["pageMs"] = _ms(t)
        cited = found_page.passages
        search = bool(queries) or says_more(question, result.rewrite)
        if cited:
            page_note = (PAGE_NOTE_SEARCHED if search else PAGE_NOTE).format(
                where=_where(cited[0])
            )
            if found_page.volumes > 1 and not result.rewrite["volume"] and not found_page.quoted:
                page_note += PAGE_NOTE_VOLUMES.format(where=_where(cited[0]))
            if found_page.opening:
                page_note += PAGE_NOTE_OPENING
        elif found_page.title and not search:
            _reply(result, _no_such_page(question, page, found_page), say, emit)
            return
        elif found_page.title:
            page_note = PAGE_NOTE_MISSING.format(page=page, title=found_page.title)
        if cited and not search:
            # only the page is asked for: nothing to search
            result.sources = cited
            say("search", "start")
            say("search", "done", candidates=len(cited), byWords=0)
            await _write_answer(settings, question, result, say, emit, history, page_note)
            return
    # the message itself is always searched (without the named author's or book's name, if
    # the search is limited to their books)
    texts = list(dict.fromkeys([scoped_question or question, *queries]))
    if more and queries:
        texts = queries  # «المزيد» itself is about nothing
    most = settings.chat_candidates * (2 if more else 1)  # some were shown already
    prefer = None
    if not about:
        prefer = await chat_sources.preference(
            result.rewrite.get("about"), result.rewrite.get("otherSchools"), _language(question)
        )

    narrations = result.rewrite.get("narrations") or []
    told_of = [t for n in narrations for t in (n["text"], n["chapter"])]
    embedded = asyncio.ensure_future(asyncio.to_thread(_embed, settings, [*texts, *told_of]))

    async def library(vectors) -> list[dict]:
        """The whole library, or the books this kind of question is answered from."""
        if not prefer:
            return await asyncio.to_thread(_search, settings, vectors, most)
        result.rewrite["prefer"] = prefer.info()
        groups = prefer.groups if prefer.only else [*prefer.groups, None]
        lists = await asyncio.gather(
            *(asyncio.to_thread(_search, settings, vectors, most, books) for books in groups)
        )
        if not prefer.only:
            return chat_sources.arrange(lists[0], lists[1])[:most]
        return [p for turn in zip_longest(*lists) for p in turn if p][:most]

    async def meaning() -> list[dict]:
        t = time.monotonic()
        vectors = (await embedded)[: len(texts)]
        timings["embedMs"] = _ms(t)
        t = time.monotonic()
        if scope and len(scope.groups) > 1:
            lists = await asyncio.gather(
                *(
                    asyncio.to_thread(_search, settings, vectors, most, books)
                    for books in scope.groups
                )
            )
            found = [p for turn in zip_longest(*lists) for p in turn if p]
            found = found[: most]
        elif scope and scope.book_ids:
            found = await asyncio.to_thread(_search, settings, vectors, most, scope.book_ids)
        else:
            found = await library(vectors)
        few = len(found) < MIN_SCOPED_HITS
        if scope and scope.book_ids and few and not scope.strict:
            # the named author or book holds too little: search the whole library instead
            scope.fallback = True
            result.rewrite["scope"] = scope.info()
            found = await library(vectors)
        timings["searchMs"] = _ms(t)
        return found

    async def each_narration() -> list[list[dict]]:
        """The passages for each narration the user describes, searched by its likely text and
        chapter: in the main hadith books, when those are preferred."""
        if not narrations:
            return []
        vectors = (await embedded)[len(texts) :]
        books = prefer.groups[0] if prefer else None
        books = scope.book_ids if scope and scope.book_ids else books
        main = {str(b) for b in books or []}

        async def one(n: int, narration: dict) -> list[dict]:
            near, (exact, _) = await asyncio.gather(
                asyncio.to_thread(_search, settings, vectors[2 * n : 2 * n + 2], 6, books),
                _word_search(settings, narration["words"], scope),
            )
            exact.sort(key=lambda p: str(p["bookId"]) not in main)
            return drop_front_matter(merge_candidates(near, exact), question)

        try:
            return await asyncio.gather(*(one(n, x) for n, x in enumerate(narrations)))
        except Exception:  # noqa: BLE001 -- the usual searches can answer without it
            logging.getLogger(__name__).warning("the search for a narration failed", exc_info=True)
            return []

    say("search", "start")
    words_task = (
        _word_search(settings, keywords, scope)
        if settings.chat_word_search
        else asyncio.sleep(0, result=([], {}))
    )
    found, (worded, result.words), told = await asyncio.gather(
        meaning(), words_task, each_narration()
    )
    if result.words:
        timings["wordMs"] = result.words["ms"]
    if scope and scope.author_ids and not scope.fallback:
        worded = chat_scope.about_them(scope, named["authors"], worded)
    if not (scope and scope.book_ids) or scope.fallback:
        worded = chat_sources.within(prefer, worded)
    candidates = drop_front_matter(merge_candidates(found, worded), question)
    if told:
        candidates = chat_narrations.first_places(told, candidates)
    if more:
        candidates = chat_followup.leave_out(shown, candidates) or candidates
    await add_authors(candidates)
    say("search", "done", candidates=len(candidates), byWords=len(worded))
    if not candidates and not cited:
        result.status = "no_results"
        return

    passages = candidates[: settings.chat_passages]
    if settings.chat_rerank and len(candidates) > 1:
        say("rerank", "start")
        asked = f"{queries[0]} — {question}" if history and queries else question
        passages, result.rerank = await asyncio.to_thread(_rerank, settings, asked, candidates)
        timings["rerankMs"] = result.rerank["ms"]
        say("rerank", "done", chosen=len(passages))
    if cited:
        have = {(p["bookId"], p["sequence"]) for p in cited}
        others = [p for p in passages if (str(p["bookId"]), p["sequence"]) not in have]
        passages = [*cited, *others][: settings.chat_passages]
    t = time.monotonic()
    await asyncio.to_thread(book_pages.widen, settings, passages[:FULL_PAGES])
    timings["pagesMs"] = _ms(t)
    result.sources = passages
    none_helps = (result.rerank or {}).get("noneHelps") and not cited
    notes = [page_note, NONE_HELPS_NOTE if none_helps else ""]
    if more:
        notes.append(chat_followup.more_note(queries))
    if narrations:
        notes.append(chat_narrations.NOTE)
    if about:
        notes.append(ONE_BOOK_NOTE.format(title=about.title))
    if scope:
        notes += [scholars.note(scope.meant), chat_scope.others_note(scope, passages)]
        if scope.author_ids and result.rewrite.get("about") == "ruling":
            notes.append(HIS_RULING_NOTE)
    note = "\n\n".join(n for n in notes if n)
    ending = ""
    if scope and scholars.asks_todays_ruling(" ".join([question, *queries]), scope.meant):
        ending = scholars.CHECK_RULING[_language(question)]
    await _write_answer(settings, question, result, say, emit, history, note, ending)


async def _explain_page(settings, question, result, say, emit, history, about) -> None:
    """The page the reader has open: read from the book, nothing to rewrite or search."""
    from app.services import book_pages

    say("search", "start")
    t = time.monotonic()
    result.sources = await book_pages.open_page(settings, about)
    result.timings["pageMs"] = _ms(t)
    say("search", "done", candidates=len(result.sources), byWords=0)
    if not result.sources:
        result.status = "no_results"  # a blank page, or a picture
        return
    note = OPEN_PAGE_NOTE.format(where=_where(result.sources[0]))
    await _write_answer(settings, question, result, say, emit, history, note)


def _reply(result: ChatResult, reply: str, say, emit) -> None:
    """An answer that needs no second model call, told like any other."""
    result.answer, result.status, result.model = reply, "ok", result.rewrite["model"]
    say("answer", "start", passages=0)
    if emit:
        emit({"token": reply})
    say("answer", "done")


# Said to the answer model when the question is asked inside one book.
ONE_BOOK_NOTE = (
    "ملاحظة: يسأل السائل داخل كتاب «{title}» وحده، وكل المقاطع منه. أجب بما في هذا الكتاب فقط، وإن لم تجد "
    "فيها جواباً فقل إنك لم تجده في هذا الكتاب."
)
# ... when it asks for the ruling of a scholar it names. What he said of something near, or a
# general rule of his, was told as his ruling on the very thing asked about.
HIS_RULING_NOTE = (
    "ملاحظة: يسأل السائل عن حكم مسألة عند عالم بعينه. إن كان في كلامه حكم هذه المسألة نفسها، ولو بلفظ مرادف أو ضمن "
    "حكم يشملها بوضوح، فابدأ به كما قاله مع شروطه. وإن لم تجد إلا كلاماً قريباً منها، كجوابه عن مسألة أخرى أو قاعدة "
    "عامة، فقل في أول جملة إنك لم تجد له في كتب المكتبة حكماً صريحاً فيها، ثم اذكر ما قاله وعن أي شيء قاله. ولا "
    "تستنتج منه حكماً تنسبه إليه، فلا تقل إنه يجيزها أو يحرّمها أو لا يحرّمها."
)
HIS_RULING_REMINDER = (  # in place of REMINDER, whose "begin with the answer" it must not follow
    "(تذكير: أول جملة في جوابك واحدة من اثنتين: إما حكم المسألة نفسها كما قاله هذا العالم، وإما «لم أجد في كتب "
    "المكتبة حكماً صريحاً لـ[اسم العالم] في [المسألة]». وكلامه عن تاريخ المسألة أو عن أمر يتصل بها ليس حكماً لها. ثم "
    "فصّل. لا تذكر «المقاطع» ولا «المصادر المذكورة»: سمِّ الكتاب أو المؤلف.)"
)
# ... and with the page the reader has open.
OPEN_PAGE_NOTE = (
    "ملاحظة: السائل يقرأ الآن هذه الصفحة، والمقطع [1] هو نصها ({where})، ويليه آخر الصفحة التي قبلها وأول "
    "التي بعدها للسياق إن وُجدا. إن طلب شرحها فبيّن معناها فكرة فكرة بلغة سهلة ووضّح المصطلحات الصعبة، وإن "
    "سأل عن شيء فيها فأجب عنه منها. لا تقل «المقطع»، بل «هذه الصفحة»."
)
# Said to the answer model with the page the user cited.
PAGE_NOTE = (
    "ملاحظة: طلب السائل صفحة بعينها، والمقطع [1] هو نص تلك الصفحة ({where})، ويليه آخر الصفحة التي "
    "قبلها وأول التي بعدها للسياق إن وُجدا. ابنِ الجواب على المقطع [1]: اذكر في أول الجواب الكتاب والجزء "
    "والصفحة، ثم بيّن معناها فكرة فكرة بلغة سهلة، ووضّح المصطلحات الصعبة."
)
# ... when the message also asks or quotes something, so the other passages were searched for too.
PAGE_NOTE_SEARCHED = (
    "ملاحظة: ذكر السائل صفحة بعينها، والمقطع [1] هو نص تلك الصفحة في طبعة المكتبة ({where})، وبقية "
    "المقاطع من البحث عن سؤاله. إن كان في المقطع [1] ما يسأل عنه فابنِ الجواب عليه. وإن لم يكن فيه فالطبعة "
    "مختلفة: لا تشرح تلك الصفحة، وأجب من بقية المقاطع، وبيّن في جملة أن ما نقله ليس في هذه الصفحة من طبعة "
    "المكتبة."
)
PAGE_NOTE_VOLUMES = (
    " لم يذكر السائل الجزء، وللكتاب أكثر من جزء فيه صفحة بهذا الرقم: نبّهه إلى أن هذا من {where}، "
    "وأن له أن يحدّد جزءاً آخر."
)
PAGE_NOTE_OPENING = (
    " وقد طلب الصفحة الأولى، وأول صفحات هذا الكتاب غلاف وبيانات نشر لا نص فيها، فهذه أول صفحة فيها نص: "
    "قل ذلك في جملة مع رقمها، وإن كانت من مقدمة الكتاب لا من متنه فنبّه إليه."
)
NO_SUCH_PAGE = {
    "ar": "وجدت في المكتبة كتاب «{title}»، لكن ليس فيه صفحة برقم {page}{range}. أرقام الصفحات تختلف من "
    "طبعة إلى أخرى: اكتب لي جملة من الصفحة التي تريدها، أو رقم الجزء، لأبحث عنها.",
    "fa": "کتاب «{title}» در کتابخانه هست، اما صفحه‌ای با شماره {page} ندارد{range}. شماره صفحه‌ها در "
    "چاپ‌های مختلف فرق می‌کند: جمله‌ای از آن صفحه یا شماره جلد را بنویسید تا آن را پیدا کنم.",
    "en": "The library has «{title}», but no page numbered {page}{range}. Page numbers differ between "
    "editions: send me a sentence from the page, or the volume, and I will look for it.",
}
PAGE_RANGE = {"ar": " (صفحاته من {} إلى {})", "fa": " (صفحه‌های {} تا {})", "en": " (it has {} to {})"}


# Said when the cited page does not exist but the rest of the message was searched for.
PAGE_NOTE_MISSING = (
    "ملاحظة: ذكر السائل الصفحة {page} من «{title}»، وليس في طبعة المكتبة صفحة بهذا الرقم. أجب من المقاطع، "
    "ونبّه في جملة إلى أن أرقام الصفحات تختلف بين الطبعات."
)
# Words of a page request that say nothing of what is on the page.
PAGE_WORDS = set(
    "صفحه الصفحه صفحات الصفحات المجلد مجلد الجزء جزء الاول الثاني الثالث الرابع الخامس السادس السابع "
    "الثامن التاسع العاشر كتاب الكتاب اشرح اشرحها اشرحلي شرح تشرح لخص لخصها تلخيص وضح وضحها فسر اريد "
    "ممكن هذه هذا التي الذي الشيخ السيد من فضلك لو سمحت لي في عن على ما معنى".split()
)
MORE_WORDS = 5  # this many other words: the message quotes or asks something of its own


def says_more(question: str, rewrite: dict) -> bool:
    """Whether the message holds more than "book X, page N, explain it". Decided here because the
    rewrite model at times leaves "queries" empty although the user quotes the text he looks for."""
    from app.services.arabic import normalize

    names = normalize(" ".join([*rewrite["books"], *rewrite["authors"]])).split()
    known = PAGE_WORDS | set(names)
    words = re.findall(r"[ء-ي]{2,}", normalize(question))
    return sum(w not in known for w in words) >= MORE_WORDS


async def _find_page(settings: Settings, question: str, rewrite: dict):
    from app.db import get_sessionmaker
    from app.services import book_pages

    async with get_sessionmaker()() as session:
        return await book_pages.find(
            session, settings, rewrite["books"][0], rewrite["authors"], rewrite["volume"],
            rewrite["page"], question,
        )  # fmt: skip


def _no_such_page(question: str, page: int, found) -> str:
    language = _language(question)
    span = PAGE_RANGE[language].format(*found.pages) if found.pages else ""
    return NO_SUCH_PAGE[language].format(title=found.title, page=page, range=span)


async def _write_answer(
    settings, question, result, say, emit, history, note="", ending="", talk=False
) -> None:
    """The last step: the answer from `result.sources` (passages or books). `ending`: a last
    line of ours, added to a finished answer."""
    say("answer", "start", passages=len(result.sources))
    loop = asyncio.get_running_loop()
    on_text = (lambda piece: loop.call_soon_threadsafe(emit, {"token": piece})) if emit else None
    await asyncio.to_thread(
        _generate, settings, question, result.sources, result, on_text, history, note, talk
    )
    if ending and result.status == "ok" and result.answer:
        result.answer += f"\n\n{ending}"
        if emit:
            emit({"token": f"\n\n{ending}"})
    say("answer", "done")


def configured(settings: Settings) -> bool:
    return bool(settings.gemini_api_key and settings.qdrant_api_key)


async def answer(
    settings: Settings, question: str, emit=None, history=None, about=None, shown=None
) -> ChatResult:
    if not configured(settings):
        raise ChatUnavailable
    t = time.monotonic()
    result = ChatResult(None, [], "error", chat_models(settings)[0])
    if about:
        result.feature = "explain" if about.sequence else "book"
    try:
        await _ask(settings, question, result, emit, history, about, shown)
    except Exception as exc:  # noqa: BLE001 -- the embedder or Qdrant failing is logged like any error
        result.status, result.answer = "error", None
        result.error = f"{type(exc).__name__}: {exc}"[:500]
    result.timings["totalMs"] = _ms(t)
    return result


async def log_request(
    session: AsyncSession,
    question: str,
    result: ChatResult,
    client_id: str | None,
    app_version: str | None,
    who: str | None = None,
    conversation_id=None,
) -> int:
    usage = result.usage
    row = ChatRequest(
        client_id=client_id,
        app_version=app_version,
        who=who,
        conversation_id=conversation_id,
        feature=result.feature,
        message=question,
        answer=result.answer,
        status=result.status,
        error=result.error,
        model=result.model,
        prompt_tokens=usage.get("promptTokenCount"),
        output_tokens=usage.get("candidatesTokenCount"),
        thoughts_tokens=usage.get("thoughtsTokenCount"),
        cached_tokens=usage.get("cachedContentTokenCount"),
        total_tokens=usage.get("totalTokenCount"),
        finish_reason=result.finish_reason,
        usage=usage or None,
        embed_ms=result.timings.get("embedMs"),
        search_ms=result.timings.get("searchMs"),
        llm_ms=result.timings.get("llmMs"),
        total_ms=result.timings.get("totalMs"),
        attempts=result.attempts or None,
        rewrite=result.rewrite or None,
        rewrite_tokens=(result.rewrite.get("usage") or {}).get("totalTokenCount"),
        rewrite_ms=result.rewrite.get("ms"),
        word_search=result.words or None,
        word_ms=result.words.get("ms"),
        rerank=result.rerank or None,
        rerank_tokens=(result.rerank.get("usage") or {}).get("totalTokenCount"),
        rerank_ms=result.rerank.get("ms"),
        sources=[
            {k: p.get(k) for k in ("bookId", "sequence", "chunk", "page", "score", "foundBy")}
            for p in result.sources
        ],
    )
    session.add(row)
    await session.commit()
    log_id = row.id
    if result.prompts:
        try:
            session.add(ChatPrompt(request_id=log_id, prompts=result.prompts))
            await session.commit()
        except Exception:  # noqa: BLE001 -- only for looking at later: the answer goes on
            await session.rollback()
            logging.getLogger(__name__).warning("prompts not kept", exc_info=True)
    return log_id
