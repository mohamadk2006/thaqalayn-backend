# Alerts inside the app

Written by the admin on `/admin/announcements`; the app asks for them each time it is opened. They
are not push notifications: they need no permission and appear only inside the app.

## Request

```
GET /api/announcements?platform=ios&version=1.1&language=ar&since=2026-12-29T18:00:00Z
Authorization: Bearer <access token>      (only when signed in)
```

| Parameter | |
|---|---|
| `platform` | `ios`, `android` or `web`. Required |
| `version` | the app's version, e.g. `1.1`. Without it the app is never asked to update |
| `language` | `ar` (default), `fa` or `en`: the language of the new-books title. Alerts written by the admin come as written |
| `since` | the saved `newBooksCursor`. Leave it out when none is saved |

No sign-in is needed. Send the token when there is one: an alert being tested is shown to one account
only. An expired token is no error here (do not refresh it just for this request).

## Answer

```json
{
  "announcements": [
    {"id": "12", "type": "message", "title": "…", "body": "…",
     "button": {"text": "فتح", "url": "https://…"}, "required": false},
    {"id": "11", "type": "update", "title": "…", "body": "…",
     "button": {"text": "تحديث", "url": "https://apps.apple.com/…"}, "required": true}
  ],
  "newBooks": {
    "title": "أُضيفت 6 كتب جديدة إلى المكتبة",
    "count": 6,
    "works": [{"workId": "123", "title": "معاني النحو", "author": "…"}]
  },
  "newBooksCursor": "2026-12-30T08:00:00Z"
}
```

`newBooks` is for the alert only; a page of recently added books uses
`GET /api/works/recent` ([recent_works_api.md](recent_works_api.md)).

`button` and `newBooks` may be `null`, `announcements` may be empty. `works` holds the newest 20;
`count` is the full number. Ignore a `type` you do not know.

## What the app does

Ask when the app is opened, and when it comes back to the foreground after more than an hour. Never
make the user wait for the answer: open the app normally, with a time limit of about 5 seconds. No
internet, an error or a slow answer: show nothing and say nothing.

Show **at most one** window per opening, the first that applies:

1. **A required update** (`type: "update"`, `required: true`): a window that cannot be closed, with
   the button only. Show it every time the app is opened; do not save its id. The server stops
   sending it once the app is updated. Do not store it for offline use: without internet the user
   keeps reading.
2. **An alert whose `id` is not saved as shown**: title, body, a close button («حسناً», or «لاحقاً» for
   an update), and `button` when there is one (it opens `url` outside the app). Save the `id` when the
   window is closed, by either button.
3. **`newBooks`** when it is not null: the title and the list of works; pressing a work opens its page
   (`GET /api/works/{workId}`); when `count` is more than the works sent, add «… وغيرها». A close button.

**The cursor of the new books** (keep it on the device; it is not tied to the account):

- nothing saved yet: save `newBooksCursor` and show nothing. Someone who has just installed the app
  is not told about earlier books;
- `newBooks` was shown: save `newBooksCursor` when its window is closed;
- otherwise leave the saved one as it is, even though the answer holds a newer one.

The server sends `newBooks` at most once in 20 hours for a cursor, and never goes back more than
30 days. A switch «تنبيه الكتب الجديدة» in the app's settings is a good idea: when it is off, ignore
`newBooks` and leave the cursor.

Do not show a window over a book being read, an open chat, or the sign-in screen; keep it for the
next opening. The window needs a title and buttons a screen reader can read, and text that follows
the user's font size.

## Testing

On `/admin/announcements`, write the alert with your account's email in «تجربة على حساب واحد أولاً»: only
that account sees it. «نشر للجميع» then shows it to everyone (whoever tested it has its id saved and
does not see it again). «إعادة نشر التنبيه» sends the same alert as a new one, with a new `id`, so everyone sees it
once more; the old one stops. For the new books send a `since` of some days ago.
