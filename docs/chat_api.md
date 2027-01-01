# Chat API (prototype)

`POST https://api.thaqalaynlibrary.com/api/chat`

The app sends a question; the server finds the closest passages in the library (vector
search over all books), Gemini answers from those passages only, and the answer comes
back with its sources. No question rewriting and no reranking yet.

## Request

```http
POST /api/chat
Content-Type: application/json
Authorization: Bearer <access token>   (REQUIRED: the chat is for signed-in users)
X-Client-Id: 3f1c…            (optional: an install id kept in the log, max 64 chars)
X-App-Version: 1.4.0           (optional, max 32 chars)

{"message": "ما فضل الصبر؟"}
```

`message`: 1–2000 characters.

## Response 200

```json
{
  "id": 123,
  "status": "ok",
  "answer": "الصبر … [1][3].",
  "sources": [
    {"n": 1, "bookId": "4407", "title": "…", "volume": "1", "page": "48",
     "sequence": 52, "text": "…the passage…", "score": 0.7123}
  ],
  "model": "gemini-3.5-flash-lite",
  "usage": {"promptTokens": 2900, "outputTokens": 180, "thoughtsTokens": null, "totalTokens": 3080},
  "timings": {"embedMs": 195, "searchMs": 400, "llmMs": 2100, "totalMs": 2700}
}
```

- `answer` is Markdown; `[n]` refers to `sources[].n`.
- Open a source with `GET /api/books/{bookId}/pages/{sequence}` (`page` is only the printed label).
- `status: "no_results"`: nothing was found; `answer` is null.
- `status: "ok"` with `sources: []`: a greeting, a question about the app, or a message of distress,
  answered in a few lines without searching the books. Show the answer with no sources section. In
  the stream there is no `search` step: `rewrite`, then `answer` with `passages: 0` and one `token`.
- `sources[].kind`: `"passage"` (a page the answer quotes), or `"book"` when the user asked for books
  ("أريد كتاباً عن الموت", "كتاب التوحيد للصدوق"). A book source is a real book of the library that the
  answer recommends as `[n]`: `bookId` (the first volume, or the volume asked for) with `sequence` 1 opens
  its first page; `workId` is the whole title (`GET /api/works/{workId}` lists its volumes); `page` is
  null; `text` is a line about it (subject, volumes, the author's death); `foundBy` is `"catalog"`. An app
  that ignores `kind` still works. One that knows it can show the cited books as cards with an
  "open" button. Up to 15 come; show only those the answer cites.
- A message that names a book and a page ("كفاية الأصول ص 90 اشرحها") is answered from that very page:
  it is `sources[0]`, with `foundBy: "page"`, followed by the pages before and after it. When the
  library's edition has no such page the answer says so (`sources: []`).
- `id`: the server's log entry for this question (useful when reporting a bad answer).

## Errors

| HTTP | Meaning | Body |
|------|---------|------|
| 422 | empty or too long message | `{"detail": …}` |
| 429 | Gemini's free-tier limit reached; retry after `Retry-After` seconds | `{"detail": "الخدمة مشغولة الآن، حاول بعد دقيقة.", "id": …}` |
| 429 | A limit was reached; `code` says which, `Retry-After` is the seconds to wait | `{"code": "daily_limit", "detail": "…", "limit": 10, "remaining": 0, "resetAt": "2026-10-23T07:00:00+00:00"}` |
| 422 | Question longer than 500 characters | `{"code": "too_long", "detail": "…"}` |
| 502 | a step failed | `{"detail": "تعذّرت الإجابة الآن، حاول مرة أخرى.", "id": …}` |
| 503 | chat not enabled on the server | `{"detail": …}` |

A full answer takes a few seconds: show a waiting state. Every request, failed ones too,
is logged on the server with its tokens and timings (table `chat_requests`).


## Limits

The chat needs a signed-in user: `Authorization: Bearer <access token>` on `POST /api/chat`, `POST /api/chat/stream`
and `GET /api/chat/quota`. Without a valid token the answer is `401 {"code": "token_expired"}` (the same as the
account and sync endpoints): the app refreshes the token and retries, or asks the user to sign in. Limits are
counted per user, on any device.

| `code` | Meaning | Default |
|---|---|---|
| `daily_limit` | Questions per asker per day, reset at midnight Pacific time, as Google's quotas (08:00 UTC, 07:00 in summer) | 10 |
| `too_fast` | Questions per asker per minute | 3 |
| `in_progress` | The asker's previous question is still being answered | 1 at a time |
| `service_limit` | The free users' questions today (protects the free Gemini quota); 300 more while the paid backup model is on | 450 |

A 200 answer carries `quota: {limit, remaining, resetAt}` so the app can show the questions left. Failed questions do not count against the asker's daily quota. Settings: `CHAT_DAILY_LIMIT`, `CHAT_PER_MINUTE`, `CHAT_GLOBAL_DAILY_LIMIT`, `CHAT_MAX_CHARS` (0 = no limit).

## Search by meaning (no chatbot)

`GET /api/search/meaning?q=…&limit=20&bookId=4407&bookId=12` (limit 1-100) returns the passages of the library
closest in meaning to `q`, with no Gemini call and no daily quota:

```json
{"query": "…", "items": [{"bookId": "4407", "title": "…", "author": "…", "volume": "1",
  "page": "48", "sequence": 52, "text": "the ~220-word passage", "score": 0.71}]}
```

`bookId` (optional, repeatable, up to 50) limits the search to those books, e.g. "search this book
by meaning". Open the page with `GET /api/books/{bookId}/pages/{sequence}`. Also takes the same filters as `GET /api/search` (`subject`, `library`, `language`, `author`,
`authorName`, `work`), combined the same way; `bookId` narrows further. A filter that selects no
book returns `items: []`. 30 searches a minute per address (429 `too_fast`); the same search is answered from a 5-minute cache. One result per page (its best chunk).


## Questions left: GET /api/chat/quota

Signed-in users only, like the chat. Costs nothing and is
not counted. Call it when the chat screen opens, and after a refusal:

```json
{"limit": 10, "remaining": 6, "resetAt": "2026-10-25T07:00:00+00:00", "maxChars": 500, "blocked": null}
```

`limit` 0 means no limit. `blocked` is why a question would be refused right now, the same `code` as
the 429 (`daily_limit`, `service_limit`, `too_fast`, `in_progress`), or null. `resetAt` is UTC: show it in
local time. `maxChars`: the longest question (0 = no limit).

The quota also tells the plan and what it allows:

```json
{"plan": "plus", "planUntil": "2027-01-28T10:00:00+00:00", "pageFeatures": false,
 "explain": {"limit": 0, "remaining": 0}, "askInBook": false}
```

`plan` is `free` or `plus` (`planUntil` null on free). `limit`/`remaining` above are the questions;
`explain` is counted apart. While `pageFeatures` is false, show neither "explain this page" nor "ask in this
book" (`explain` is then 0 and 0, which does not mean "no limit").

## Plans: explain a page, ask inside a book

Plus is 50 questions a day for now. A plus user who reaches 50 and left questions unused in the six days
before gets up to 50 more that day (`CHAT_PLUS_EXTRA`): `limit` then goes up (to 100 at most) and `remaining`
is no longer 0, in the answer's `quota` and in `GET /api/chat/quota`. The app must show the numbers the
server sends and never count by itself. What the apps need for plus: [plus_api.md](plus_api.md).

The two page features below are built but switched off for everyone
(`CHAT_PAGE_FEATURES`): a request with `bookId` gets `403 not_available`.

| | free | plus |
|---|---|---|
| questions a day | 10 | 50 |
| pages explained a day | 2 | 15 |
| questions inside one book | no | yes (counted as questions) |

Both are the same `POST /api/chat` and `/api/chat/stream`, with two optional fields:

```json
{"bookId": "4541", "sequence": 90}
{"bookId": "4541", "sequence": 90, "message": "ما معنى العبارة الأولى؟"}
{"bookId": "4541", "message": "ما معنى التوحيد؟"}
```

- `bookId` + `sequence`: the page the reader has open is explained, or `message` about it is
  answered. `message` may be left out. `sources[0]` is the page (`foundBy: "page"`). A page with no text
  gives `status: "no_results"`. The stream has no `rewrite` step.
- `bookId` alone: the question is answered from that book only (all its volumes).
- To go on talking, send `conversationId` as usual; send `bookId`/`sequence` again only to stay in the
  book or on the page.

| HTTP | `code` | Meaning |
|------|--------|---------|
| 403 | `not_available` | the page features are switched off |
| 403 | `plus_required` | a question inside a book, on the free plan |
| 404 | `not_found` | no such book or page |
| 429 | `explain_limit` | today's pages are used up |

Plus users never get `service_limit`: their questions are not counted in the free users' daily total, and
the paid backup model has a budget of its own for them (`CHAT_PLUS_MONTHLY_USD`). Plus is given by hand in `/admin/plans`; the stores come later.

## Showing the steps: POST /api/chat/stream

Same request, headers, limits and errors as `POST /api/chat` (a refused request is a plain JSON
error with its status code, before any stream). When accepted the answer is a stream of
server-sent events (`Content-Type: text/event-stream`), so the app can show where the question is:

```
event: step
data: {"step":"rewrite","state":"start"}

event: step
data: {"step":"rewrite","state":"done","ok":true,"queries":["…"],"keywords":["…"],"authors":["الشيخ المفيد"],"works":[]}

event: step
data: {"step":"search","state":"start"}

event: step
data: {"step":"search","state":"done","candidates":20,"byWords":3}

event: step
data: {"step":"rerank","state":"start"}   …  {"step":"rerank","state":"done","chosen":8}

event: step
data: {"step":"answer","state":"start","passages":8}

event: token
data: {"text":"ورد في "}

event: token
data: {"text":"المقاطع [1] أن…"}

event: done
data: { …the same body as POST /api/chat… }
```

Steps, in order (a step can be missing: `rewrite` and `rerank` are skipped when switched off):

| step | meaning | text for the user |
|---|---|---|
| `rewrite` | the question is understood and turned into search texts; `authors`/`works` are the named authors and books the search is limited to | «أفهم سؤالك…» |
| `search` | meaning search and word search in the library; `candidates` = passages found | «أبحث في الكتب…» |
| `rerank` | the best passages are chosen; `chosen` = how many | «أختار أنسب المقاطع…» |
| `answer` | the answer is written from the passages (the longest step, 5-60 s) | «أكتب الإجابة…» |

`token` events carry the answer as the model writes it: append each `text` to the answer view (that is
the typing effect; the pieces are sentence-sized, so animating them in smoothly looks best). The first
one comes after the model's thinking, a few seconds into the `answer` step. The `done` event then carries
the complete answer: replace the typed text with `answer` from it (they are the same text, trimmed).
If the stream breaks after tokens arrived, the last event is `error`: discard the partial text.
Citations like `[1]` appear inside the text as it streams; link them to `sources` when `done` arrives.
`POST /api/chat` (no stream) is unchanged.

The last event is `done` (the answer, as `POST /api/chat` returns it) or `error`
(`{"detail": "…", "id": …}`, the same bodies as that endpoint's 429 and 502). Lines starting with
`:` are keep-alive comments: ignore them. A stream that ends with neither is a failure.

Swift sketch (iOS 15+):

```swift
var req = URLRequest(url: URL(string: "https://api.thaqalaynlibrary.com/api/chat/stream")!)
req.httpMethod = "POST"
req.setValue("application/json", forHTTPHeaderField: "Content-Type")
req.httpBody = try JSONEncoder().encode(["message": question])
req.timeoutInterval = 180
let (bytes, response) = try await URLSession.shared.bytes(for: req)
guard (response as? HTTPURLResponse)?.statusCode == 200 else { /* plain JSON error: limits, 503… */ }
var event = ""
for try await line in bytes.lines {
    if line.hasPrefix("event: ") { event = String(line.dropFirst(7)) }
    else if line.hasPrefix("data: ") {
        let data = Data(line.dropFirst(6).utf8)
        switch event {
        case "step": /* decode {step, state, …}: update the progress text */ break
        case "done": /* decode ChatOut: show the answer and sources */ break
        case "error": /* decode {detail, id}: show detail */ break
        default: break
        }
    }
}
```

Scholars' short names ("العراقي", "صاحب الجواهر", "امام خمینی") are understood
(`app/services/scholars.py`); a name several scholars share ("السيد الصدر") searches each one's
books and the answer says whose view is whose. A question about a ruling of a marja who gives
rulings today ends with a line from the server: check the current ruling on his official website.
Nothing changes for the apps.

Named authors and books: when the question names one ("ماذا قال الشيخ المفيد عن…"), the search is
limited to his books (if that finds too little, the whole library is searched). The names matched
arrive in the `rewrite` step's `authors` and `works`, and `searchQueries` in the final body is
unchanged.


## Chats (continuing a conversation, several chats)

A chat is stored on the server per user, so it follows the account on any device. Each question and
answer is added to a chat, and the model sees the chat's last 6 messages when it answers a follow-up
(the search step reads them too, so «وماذا عن الإمام الصادق؟» is searched as a complete question).

A message about the chat itself («اختصر», «ترجمه إلى الإنجليزية», «أيهم أفضل؟», «ما الفرق بينهما؟») is answered
from the earlier answers and their sources, without a search: the stream then has no `search` step, as
for a greeting, and `sources` are the ones those answers named, numbered anew. «المزيد» and «غيرها» are
searched, and leave out the pages and books already shown.

**Asking.** `POST /api/chat` and `/api/chat/stream` take an optional `conversationId`:

```json
{"message": "وماذا عن الإمام الصادق؟", "conversationId": "6f1c1f0e-5d1e-4b6a-9d58-0a1f3a3b9c11"}
```

- Without it a new chat starts. Its id comes back as `conversationId` in the answer (and, in the stream, as
  the first event: `event: conversation` / `data: {"id": "…", "new": true}`), and the app sends it with the
  next question. The chat is created by its first answer: a question that fails (`error`) is not stored, so
  retry it without an id (or with the same one).
- The answer (`done` / `ChatOut`) also carries `messageId`, the answer's id in the chat.
- Every question still counts as one question of the daily quota.
- Errors (JSON, before any stream), with a `code` and an Arabic `detail`:
  `404 conversation_not_found` (not the user's, deleted, or unknown), `409 conversation_full`
  (40 messages: start a new chat), `409 too_many_conversations` (100 chats: delete some).

**Chats.** All signed in (`401 token_expired` otherwise); another user's chat is a 404.

| Call | Does |
|---|---|
| `GET /api/chat/conversations?limit=30&before=<nextBefore>` | `{"items": [{id, title, createdAt, updatedAt}], "nextBefore": "…"|null}`, most recently used first; pass `nextBefore` as `before` for the next page |
| `GET /api/chat/conversations/{id}` | the chat with `messages`, oldest first: `{id, role: user|assistant, text, status, sources, createdAt}`. An assistant message with `status: "no_results"` has an empty `text`: show «لم أجد ما يخص سؤالك في الكتب». `sources` are as in the answer. |
| `PATCH /api/chat/conversations/{id}` | `{"title": "…"}` renames (the title starts as the first question, shortened) |
| `DELETE /api/chat/conversations/{id}` | 204; the chat disappears at once and is removed for good after 30 days, together with the text of its questions in the server's analysis log |
