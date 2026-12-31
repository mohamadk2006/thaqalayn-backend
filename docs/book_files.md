# Book downloads through Cloudflare

`GET /api/books/{id}/download` can answer with a redirect (302) to the same file at Cloudflare, so that the
server does not send it. The apps keep using the same address; they only have to follow redirects.

- `app/services/book_files.py`: a background job sends every published book's compressed file to Cloudflare
  (about two hours for the whole library), looks every 10 minutes for changed, new and withdrawn books, and
  decides which downloads are redirected.
- `tools/book-files/worker.js`: the Worker that keeps the files in R2 and sends them, with the same headers as
  the server.

**Always sent by the server, as before:** a book not at Cloudflare yet, one changed in the last minutes, a
request without gzip or for a part of the file, and everything while Cloudflare does not answer (checked every
minute; after 3 failures the server takes over, and gives back when it answers again).

A file's address holds its version, so a changed book is never answered with its old copy. A withdrawn book is
deleted at Cloudflare after an hour; copies kept near readers last up to a day more, but the API no longer
gives their address.

## Settings (Coolify)

| | |
|---|---|
| `BOOK_FILES_URL` | `https://files.thaqalaynlibrary.com` |
| `BOOK_FILES_SECRET` | the same text as the Worker's `SECRET` |
| `BOOK_FILES_TRY` | book ids always redirected, separated by commas: to try it with a few books |
| `BOOK_FILES_PERCENT` | downloads redirected, of a hundred. 0 or missing: none |

With the first two, files are sent. Nothing is redirected until one of the last two is set.
**To undo everything: `BOOK_FILES_PERCENT` = 0, empty `BOOK_FILES_TRY`, redeploy.**

## Setting it up

1. Cloudflare > R2 > Create bucket: `thaqalayn-books`, location automatic, no public access.
2. Publish the Worker from `tools/book-files`: `npx wrangler login`, then `npx wrangler deploy`. This also creates
   `files.thaqalaynlibrary.com`.
3. Make a secret without showing it: `openssl rand -hex 32 | pbcopy` in Terminal. Paste it in Cloudflare > Workers >
   `thaqalayn-book-files` > Settings > Variables and Secrets (type *Secret*, name `SECRET`), and in Coolify as
   `BOOK_FILES_SECRET`.
4. Add `BOOK_FILES_URL`, redeploy, and wait until the log says that all the books were sent.
5. `BOOK_FILES_TRY` with a few books: download them in the iPhone app, the Android app and on the website.
6. `BOOK_FILES_PERCENT` 5, then 25, then 100.

The statistics count a redirect as a download (copy the new `tools/monitor/traffic_stats.py` to the server); the
bytes sent by Cloudflare are not in them.

## Tests

`tests/test_book_files.py`; for the Worker, in a temporary folder: `npm i miniflare`, then
`node <repository>/tools/book-files/test.mjs`.
