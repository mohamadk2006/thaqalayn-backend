# Near results, «نتائج قريبة»

```
GET /api/search/near?q=الصبر البلاء&limit=20&distance=10
```

The pages `GET /api/search` leaves out: they do not hold the exact phrase, but

- the words come with attached letters: «الصبر» also finds «والصبر», «بالصبر», «للصبر»;
- two or more words are near each other, in any order: «الصبر البلاء» finds «البلاء والصبر».

No sign-in. `GET /api/search` has not changed.

| Parameter | Default | |
|---|---|---|
| `q` | | the text typed, the same as for `/api/search`; 1 to 300 characters |
| `limit` | 20 | 1 to 50. There is no second page and no total |
| `distance` | 10 | `3`, `10` or `20`; any other value is a 422. How far apart the words may be: for two words the second is at most that many words after the first (1 = next to it); each further word typed allows one more. Ignored for one word |
| `subject`, `library`, `language`, `author`, `authorName`, `work` | | the same as for `/api/search`, combined the same way; send the same ones |

```json
{
  "status": "ok",
  "items": [
    {
      "bookId": "1234", "workId": "567", "workTitle": "…", "title": "…", "author": "…",
      "volume": 2, "subjects": [], "libraries": [], "sectionTitle": "…",
      "page": "227", "pageSequence": 231,
      "snippet": "إنّ الصبرَ والبلاءَ يستبقان إلى المؤمن",
      "matches": [{"start": 4, "end": 10}, {"start": 11, "end": 19}]
    }
  ]
}
```

The items are in the order of `/api/search` (oldest author first). Their fields are those of a search
hit, without `matchStart`, `matchEnd` and `score`, and with `matches`. A passage found again in
another book, and tables of contents, are left out, and a book gives three results at the most (its
first ones).

## What to do for each `status`

These all arrive with HTTP 200, `timeout` and `busy` too; only 422 and 429, below, are other codes.
**The simple rule: show the group when `items` is not empty, otherwise hide it.** Never show an error
for this request. Where the user chose «قريب» and both lists are empty, show the usual «no results».

| `status` | `items` | Meaning | The app |
|---|---|---|---|
| `ok` | some | finished | shows the group |
| `partial` | some | time ran out; there may be more, and a few may be missing between these | shows the group |
| `none` | empty | finished, nothing near (also: more than 10 words) | hides it |
| `too_common` | empty | every word is on more than a tenth of all pages | hides it |
| `timeout` | empty | nothing found within 4 seconds | hides it |
| `busy` | empty | the server is doing other near searches | hides it; may ask once more after 2 seconds |
| `off` | empty | switched off on the server | hides it |

Treat a status you do not know like this too. Two other answers are possible: 422 for a value outside
the limits above, and 429 (`{"code": "too_fast"}`, `Retry-After: 60`) after very many searches from
one address in a minute. Hide the group for these, and for any network error.

## The mode «قريب»

`GET /api/search` alone is «مطابق», the default. In «قريب» the app calls **both addresses at the same
time**, with the same text and filters, and shows the exact results first and the near ones under
them. The near answer never holds an exact match, so nothing appears twice and nothing is lost by
showing both.

1. Send `/api/search` and `/api/search/near` together. Show each answer when it comes, each in its own
   place: do not hold one back for the other. Near takes from a tenth of a second to about 4 seconds
   (give it a timeout of 6); the exact search of a few phrases takes 30.
2. Exact results come first. They can be very many: show the first ones with a «show all» button, so
   that the near group can be reached. There is no second page of near results.
3. **When the user types again, leaves the screen, or changes a filter or the distance, cancel the
   request** (close the connection: `task.cancel()`, `AbortController`). The server then stops
   searching at once. Without it the old search takes one of the two places there are, and the new
   one may be answered `busy`.
4. Not while the user is typing letter by letter: wait for the search button, or for a pause.
5. Changing the distance changes only the near group: ask `/api/search/near` again, not
   `/api/search`. With one word typed, hide the choice of distance (the answer is the same for all
   three) and keep what the user had chosen.

## Highlighting

`matches` are the words to colour, in reading order, each `start` included and `end` not included.
They count characters inside `snippet`, not inside the page, in the same way as `matchStart` and
`matchEnd` of `/api/search` today: in Unicode code points, each tashkeel mark being one. Use the same conversion as there (Swift:
`snippet.unicodeScalars`; JavaScript: `Array.from(snippet)`; Kotlin: `offsetByCodePoints`). Colour
each range by itself, not everything from the first to the last. A word typed once may be marked
twice when it stands twice in the passage.

Each range covers **the whole word as it is written, attached letters and tashkeel included**: for
«الصبر» the range is all of «وَالصَّبْرِ», not only the part typed. There is nothing to add or trim.

Opening a result: `GET /api/books/{bookId}/pages/{pageSequence}`, as from `/api/search`.

## Caching

`partial`, `timeout`, `busy`, `off` and 429 carry `Cache-Control: no-store`: do not keep them. `ok`,
`none` and `too_common` may be kept for a few minutes.

## On the server

`NEAR_SEARCH=true` switches it on (off by default; takes a restart). At most two near searches run at
once over all the worker processes together (PostgreSQL advisory locks), each for 4 seconds at the
most. `app/services/near_search.py`.
