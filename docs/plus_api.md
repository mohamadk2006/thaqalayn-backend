# Thaqalayn Plus: what the apps need

Plus has one feature for now: **more questions to the AI assistant**. Nothing else is part of it.

| | Free | Plus |
|---|---|---|
| Questions a day | 10 (may become 3 when Plus is on sale) | 50 |
| "Service full" on busy days | possible | never |
| Price | 0 | 4.99 USD a month (the final price comes from the store) |

Plus belongs to the **account**, not to the phone: someone who has it sees it on every device where they
sign in, iPhone, Android or website.

## What is ready

| | State (31 December 2026) |
|---|---|
| Reading the plan and the questions left | live |
| Plus given by hand, for testing | live, but with **30** questions a day |
| 50 questions, the extra questions, `pageFeatures` | written, not live yet; no app update is needed when it is |
| Sending a purchase to the server, restoring, renewals, refunds | **not built yet** (see the end) |

## 1. Read the plan: GET /api/chat/quota

```http
GET https://api.thaqalaynlibrary.com/api/chat/quota
Authorization: Bearer <access token>
```

It costs nothing and is not counted. Call it when the chat opens, when the Plus page or the account page
opens, when the app comes back to the front, and after a 429.

```json
{
  "limit": 50, "remaining": 38, "resetAt": "2027-01-02T08:00:00+00:00",
  "maxChars": 500, "blocked": null,
  "plan": "plus", "planUntil": "2027-01-28T10:00:00+00:00",
  "pageFeatures": false, "explain": {"limit": 0, "remaining": 0}, "askInBook": false
}
```

| Field | |
|---|---|
| `plan` | `free` or `plus`. The only thing that decides whether the user has Plus |
| `planUntil` | when Plus ends, UTC; `null` on free. Show it in local time |
| `limit`, `remaining` | questions a day, and left today. `limit` 0 means no limit |
| `resetAt` | when the count starts again, UTC. Show it in local time |
| `blocked` | why a question would be refused now (the codes below), or `null` |
| `pageFeatures` | missing or `false`: show nothing for the next two |
| `explain`, `askInBook` | not part of Plus for now. **Ignore them**, even if `askInBook` is `true` |

Without a valid token: `401 {"code": "token_expired"}`, as everywhere: refresh the token, or ask the user to
sign in.

## 2. The question counter

Every answer carries the new numbers: `quota` in the body of `POST /api/chat`, and in the `done` event of
`POST /api/chat/stream`.

```json
"quota": {"limit": 50, "remaining": 37, "resetAt": "2027-01-02T08:00:00+00:00"}
```

- **Always show the server's numbers.** Never write 10, 30 or 50 in the app, and never count in the app.
- **`limit` can go up during the day.** A Plus user who reaches 50 and used less in the days before gets up to
  50 more. The answer to the 50th question then says `{"limit": 100, "remaining": 50}`.
- So do not lock the text field because the app thinks the questions are finished: only when `remaining` is 0
  and `limit` is not 0.
- Do not advertise the extra questions. The promise is "50 questions a day".

## 3. When a question is refused

HTTP 429, a plain JSON body, for the stream too (before it starts):

```json
{"code": "daily_limit", "detail": "…", "limit": 10, "remaining": 0, "resetAt": "2027-01-02T08:00:00+00:00"}
```

| `code` | Free user | Plus user |
|---|---|---|
| `daily_limit` | show the Plus page | show `detail` and `resetAt`; no offer to buy |
| `service_limit` | show `detail`; Plus may be offered | does not happen once the new version is live |
| `too_fast`, `in_progress` | show `detail` | show `detail` |
| no `code` | the AI service is busy: show `detail`, try again after `Retry-After` seconds | the same |

`detail` is Arabic text ready to show. An app in another language uses its own text for each `code`.
Keep the user's question in the text field after a refusal. Failed questions are not counted.

## 4. The Plus page

1. The user must be **signed in** before buying. If not, open sign-in first, then come back to this page.
2. Show: 50 questions a day, the price, that it renews every month until cancelled, "Restore purchases",
   and links to the terms and the privacy policy.
3. Read the **price from the store** (StoreKit / Play Billing). Do not write 4.99 in the app: it differs by country.
4. If `plan` is already `plus`: show "You have Plus until <planUntil>" and a link to manage the subscription
   in the store, not the Subscribe button.
5. Do not mention explaining a page, asking inside a book, or hadith sources as part of Plus.

The website shows the plan and the counter in the same way. It has no buying for now.

## 5. Test it now

1. The owner gives your test account Plus for some days on `/admin/plans` (the account must exist first).
2. `GET /api/chat/quota` now says `"plan": "plus"`. Today `limit` is 30; it becomes 50 when the new version is live.
3. Taken back on the same page, the next call says `"plan": "free"`: the app must follow, with no restart.

## 6. Buying: NOT READY on the server

The app sessions can build the page, load the product and test a purchase in the store's test mode. **Do not
release the Subscribe button**: today a buyer would pay and stay on free.

- Do not invent an endpoint, and never unlock Plus inside the app after a purchase: only `plan` decides.
- Keep the code that runs after a purchase in one place. It will send the store's proof of purchase (Apple's
  signed transaction, Google's purchase token) to the server, then read `GET /api/chat/quota` again.
- Finish (Apple) or acknowledge (Google) a purchase only after the server has accepted it.
- The address, the fields, the product ids and how a purchase is tied to the account will come in a new version of
  this file.

## Checklist

- [ ] The counter shows the server's numbers, also when `limit` changes from 50 to 100
- [ ] `daily_limit` opens the Plus page for a free user, and not for a Plus user
- [ ] Plus given or taken back by hand appears without reinstalling or signing in again
- [ ] Nothing about "explain this page" or "ask inside a book" is shown
- [ ] The price comes from the store
- [ ] The Subscribe button is hidden in the released app until section 6 is ready
