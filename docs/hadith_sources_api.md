# POST /api/hadith/sources — تخريج الحديث

Finds the books in the library that have a hadith, the early hadith collections first. Uses no language
model: every source was found on its page and checked in code
(`app/services/hadith_sources.py`). A request takes about 2–10 seconds.

Signing in is required (`Authorization: Bearer <access token>`; 401 `token_expired`).
At most 4 requests a minute per user (429 `rate_limited`, with `Retry-After`).

## Request

```json
{"text": "العلم مقرون إلى العمل فمن علم عمل ومن عمل علم", "sect": null}
```

- `text`: the hadith's text (10–2000 characters, at least 4 words; 422 `text_too_short`).
  A chain of narrators in front of it is taken off before searching (see `chain`).
- `sect`: `"shia"`, `"sunni"` or `null` (all books). Taken from the book's subjects in the
  catalogue; a book with no Shia or Sunni subject (history, literature…) has `sect: null`.

## Response

```json
{
  "chain": null,
  "searched": "العلم مقرون إلى العمل فمن علم عمل ومن عمل علم",
  "phrases": ["العلم مقرون الي العمل", "..."],
  "pagesChecked": 203,
  "complete": true,
  "groups": {"early": 12, "collection": 30, "commentary": 9, "quotation": 50, "footnote": 8},
  "sources": [
    {
      "title": "الكافي",
      "author": "الشيخ الكليني",
      "deathYear": 329,
      "deathLabel": "329 هـ",
      "role": "hadith",
      "group": "early",
      "sect": "shia",
      "match": "full",
      "score": 1.0,
      "editions": [{"workId": 12, "title": "الكافي"}, {"workId": 13, "title": "الكافي ( دار الحديث )"}],
      "placeCount": 3,
      "places": [
        {
          "bookId": "1918", "edition": "الكافي", "volume": 1, "page": "44", "sequence": 92,
          "score": 1.0, "inFootnote": false, "foundBy": ["meaning", "words"],
          "snippet": "… قال : العلم مقرون إلى العمل ، فمن علم عمل …",
          "matchStart": 19, "matchEnd": 41,
          "chain": "محمد بن يحيى ، عن أحمد بن محمد ، … عن أبي عبد الله عليه السلام قال :"
        }
      ]
    }
  ],
  "timings": {"phraseMs": 1024, "meaningMs": 2819, "totalMs": 3111}
}
```

- `chain` (top level): the chain taken off the user's text, or null; `searched`: the text searched.
- `chain` (in a place): the words before the hadith on that page, normally its chain (at most
  about 350 characters); null when none was recognised. Found by rules, so it can hold prose.
- For each phrase at most 500 pages are read, oldest authors first: later books can be missing
  for a very famous hadith, even with `complete: true`.
- `sources` come group by group, in this order (`group`; `groups` has the number in each).
  A long list is best shown with the first group open and the others collapsed:
  1. `early`: a hadith collection whose author died by 500 AH.
  2. `collection`: a later hadith collection, or one with no death date.
  3. `commentary`: a شرح / حاشية / تعليقة.
  4. `quotation`: any other book that quotes it (history, ethics, tafsir…).
  5. `footnote`: found only in the book's footnotes, so mostly quoted by its modern editor,
     not by its author. Show it as «في الهامش».
- In a group, sources are sorted by the author's death year (hijri); a death known only as a
  century («قرن 7») counts as its middle (650). No death year: last in the group.
- `inFootnote` (in a place): the hadith is in that page's footnotes. A book that also has it in
  its own text keeps its normal group, with those pages first.
- A source is one book in all its editions (`editions`); `places` are its pages, best first
  (up to 10 of `placeCount`). Open a page with `GET /api/books/{bookId}/pages/{sequence}`.
- `match`: `"full"` = بلفظه أو نحوه (60%+ of the text's wording on the page), `"partial"` =
  بعضه أو بمعناه (35–60%). `score` is that share, 0–1.
- `role`: `"hadith"` (a hadith collection), `"commentary"` (a شرح / حاشية / تعليقة), `"other"`
  (another book quoting it: history, ethics, tafsir…).
- `matchStart` / `matchEnd`: the first matched phrase's place in `snippet`, for highlighting
  (null when it could not be located).
- `complete: false`: a phrase search ran out of time (40 s); the list may be missing sources.
