# POST /api/hadith/sources — تخريج الحديث

Finds the books in the library that narrate a hadith, oldest author first. Uses no language
model: every source was found on its page and checked in code
(`app/services/hadith_sources.py`). A request takes about 2–10 seconds.

Signing in is required (`Authorization: Bearer <access token>`; 401 `token_expired`).
At most 4 requests a minute per user (429 `rate_limited`, with `Retry-After`).

## Request

```json
{"text": "العلم مقرون إلى العمل فمن علم عمل ومن عمل علم", "sect": null}
```

- `text`: the hadith's text (10–2000 characters, at least 4 words; 422 `text_too_short`).
  The text itself works best; a chain of narrators in front of it lowers the scores.
- `sect`: `"shia"`, `"sunni"` or `null` (all books). Taken from the book's subjects in the
  catalogue; a book with no Shia or Sunni subject (history, literature…) has `sect: null`.

## Response

```json
{
  "phrases": ["العلم مقرون الي العمل", "..."],
  "pagesChecked": 203,
  "complete": true,
  "sources": [
    {
      "title": "الكافي",
      "author": "الشيخ الكليني",
      "deathYear": 329,
      "deathLabel": "329 هـ",
      "role": "hadith",
      "sect": "shia",
      "match": "full",
      "score": 1.0,
      "editions": [{"workId": 12, "title": "الكافي"}, {"workId": 13, "title": "الكافي ( دار الحديث )"}],
      "placeCount": 3,
      "places": [
        {
          "bookId": "1918", "edition": "الكافي", "volume": 1, "page": "44", "sequence": 92,
          "score": 1.0, "foundBy": ["meaning", "words"],
          "snippet": "… قال : العلم مقرون إلى العمل ، فمن علم عمل …",
          "matchStart": 19, "matchEnd": 41
        }
      ]
    }
  ],
  "timings": {"phraseMs": 1024, "meaningMs": 2819, "totalMs": 3111}
}
```

- `sources` are sorted by the author's death year (hijri); a death known only as a century
  («قرن 7») counts as its middle (650). Sources with no death year come last.
- A source is one book in all its editions (`editions`); `places` are its pages, best first
  (up to 10 of `placeCount`). Open a page with `GET /api/books/{bookId}/pages/{sequence}`.
- `match`: `"full"` = بلفظه أو نحوه (60%+ of the text's wording on the page), `"partial"` =
  بعضه أو بمعناه (35–60%). `score` is that share, 0–1.
- `role`: `"hadith"` (a hadith collection), `"commentary"` (a شرح / حاشية / تعليقة), `"other"`
  (another book quoting it: history, ethics, tafsir…).
- `matchStart` / `matchEnd`: the first matched phrase's place in `snippet`, for highlighting
  (null when it could not be located).
- `complete: false`: a phrase search ran out of time (40 s); the list may be missing sources.
