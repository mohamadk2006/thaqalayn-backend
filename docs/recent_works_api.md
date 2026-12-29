# Recently added books

```
GET /api/works/recent?page=1&limit=50&days=90
```

For a «أُضيف حديثًا» page. No sign-in. It does not depend on the new-books alert of
`/admin/announcements`: switching that off changes nothing here.

| Parameter | Default | |
|---|---|---|
| `page` | 1 | from 1 |
| `limit` | 50 | 1 to 200 |
| `days` | 90 | 1 to 365: works that gained a book in the last `days` |

A value outside these limits is a 422.

```json
{
  "page": 1, "limit": 50, "total": 31,
  "items": [
    {"workId": "89300", "title": "معاني النحو", "author": "فاضل صالح السامرائي", "language": "ar",
     "volumeCount": 4, "addedAt": "2026-12-28T09:15:00Z", "isNewWork": true}
  ]
}
```

- One item per work, newest first (`addedAt`, then the work id). `total` counts all pages; nothing
  recent, or a page after the last, is a 200 with empty `items`. If books are added while the user is
  paging, items move down: skip a `workId` already in the list.
- `addedAt` (UTC): when the work's newest published book was first seen by the server, up to 10
  minutes after it was published. A corrected or replaced book keeps its date. The library as it was
  when this began to be recorded is not listed.
- `isNewWork`: `false` when the work was already in the library and only gained a volume («مجلد جديد»).
  Volumes published within 24 hours of the work's first one belong to the new work: `true`.
- `volumeCount`: published volumes only. `author` is `""` when there is none; `language` may be `null`.
- `workId` opens with `GET /api/works/{workId}`.

The answer has an `ETag`: send it back in `If-None-Match` and an unchanged list is a 304 without a body.
