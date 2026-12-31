# Thaqalayn Plus: what the apps need

State of 31 December 2026. **[LIVE]** = the server sends it now. **[COMING]** = not live yet.

Plus is one thing for now: **50 questions a day to the AI assistant**, for 4.99 USD a month. Free is 10 (may become 3 when Plus is on sale). Plus belongs to the **account**: it shows on every device after sign-in.

| Part | State |
|---|---|
| Plan and questions left | [LIVE] |
| Plus given by hand, for testing | [LIVE], with **30** questions a day |
| 50 questions, extra questions, `pageFeatures` | [COMING], code written |
| `planSource`, `willRenew`, `planStatus`; purchases, restore, refunds | [COMING], not built |

**A [COMING] field can be missing or `null`. Treat both as "not known": no error, no guess.**

## 1. The plan: GET /api/chat/quota [LIVE]

On `https://api.thaqalaynlibrary.com`, with `Authorization: Bearer <access token>`. Not counted as a question. Call it when the chat, Plus or account page opens, when the app returns to the front, and after a 429. `401 {"code": "token_expired"}`: refresh the token or ask for sign-in.

Final form (`pageFeatures` and the last line are [COMING]):

```json
{
  "limit": 50, "remaining": 38, "resetAt": "2027-01-02T08:00:00+00:00",
  "maxChars": 500, "blocked": null,
  "plan": "plus", "planUntil": "2027-01-28T10:00:00+00:00",
  "explain": {"limit": 0, "remaining": 0}, "askInBook": false,
  "pageFeatures": false,
  "planSource": "apple", "willRenew": true, "planStatus": "active"
}
```

| Field | State | Meaning | While missing |
|---|---|---|---|
| `plan` | [LIVE] | `free` or `plus`. Only this decides who has Plus | |
| `planUntil` | [LIVE] | end of the paid period, UTC; `null` on free. Show the date only, local time | |
| `limit`, `remaining` | [LIVE] | questions a day, left today | |
| `resetAt` | [LIVE] | when the count restarts, UTC. Show local time | |
| `maxChars` | [LIVE] | longest question; 0 = no limit | |
| `blocked` | [LIVE] | why a question would be refused now (section 3), or `null` | |
| `explain`, `askInBook` | [LIVE] | not part of Plus. **Ignore**, even if `true` | |
| `pageFeatures` | [COMING] | `false`: hide page features | hide them |
| `planSource` | [COMING] | `apple`, `google`, `manual`; `null` on free (one exception: `billing_problem`) | no manage button |
| `willRenew` | [COMING] | `true`, `false`, or `null` = not known / by hand | "Plus until <date>" |
| `planStatus` | [COMING] | `active`, `grace`, `billing_problem`, or `null` | trust `plan` alone |

**Warning, 0 has two meanings.** `limit: 0` = **no limit**: hide the counter, ignore `remaining`, never lock the chat. `explain.limit: 0` = **switched off**.

## 2. The question counter [LIVE]

`quota` comes in the body of `POST /api/chat` and in the `done` event of `POST /api/chat/stream`:

```json
"quota": {"limit": 50, "remaining": 37, "resetAt": "2027-01-02T08:00:00+00:00"}
```

- Show the server's numbers. Never write 10, 30 or 50, or count, in the app.
- [COMING] `limit` can rise during the day: the 50th answer may say `{"limit": 100, "remaining": 50}`. Do not advertise this.
- Lock the text field only when `remaining` is 0 **and** `limit` is not 0.

## 3. Refused questions [LIVE]

HTTP 429 with JSON, for the stream too:

```json
{"code": "daily_limit", "detail": "…", "limit": 10, "remaining": 0, "resetAt": "2027-01-02T08:00:00+00:00"}
```

| `code` | Free | Plus |
|---|---|---|
| `daily_limit` | open the Plus page | show `detail` and `resetAt`, no offer |
| `service_limit` (shared daily limit) | show `detail` | show `detail`. Can happen today; [COMING] this limit will not block Plus |
| `too_fast`, `in_progress` | show `detail` | same |
| no `code` | AI busy: show `detail`, retry after `Retry-After` seconds | same |

**Never promise "always available" or "never full".** Plus can still fail when the service itself has a fault (502, 503, stream `error`): show "try again". Failed questions are not counted; keep the text in the field. `detail` is Arabic; in other languages use your own text per `code`.

## 4. The Plus page

1. Sign-in comes before buying.
2. Show: 50 questions a day, the **store's** price (never a written 4.99), "renews monthly until cancelled", Restore purchases, terms and privacy links.
3. Privacy: `https://thaqalaynlibrary.com/privacy` (English `/privacy/en`). **Terms of use: no public page exists yet** (checked 31 December). Needed before release; do not invent an address.
4. Do not mention page features or hadith sources. The website has no buying for now.

| Server says | Page shows |
|---|---|
| `free`, no `billing_problem` | the offer (Subscribe hidden until section 6 is ready) |
| `plus`, `willRenew` missing or `null` | "Plus until <date>" |
| `plus`, `active`, `willRenew: true` | "Renews on <date>" |
| `plus`, `active`, `willRenew: false` | "Ends on <date>" |
| `plus`, `grace` | Plus still works. "Payment failed: update your payment method", no date |
| `free`, `billing_problem` | Plus has stopped. The same message, **not** a second Subscribe |

"Manage subscription" follows `planSource`, **not the phone in hand**:

- `apple`: `https://apps.apple.com/account/subscriptions`
- `google`: `https://play.google.com/store/account/subscriptions`
- `manual`, `null` or missing: hide it.

Example: bought on iPhone, opens Android: show "Bought through Apple" and the Apple link, not Google Play.

**Deleting the account does not cancel a store subscription.** Warn first: "Cancel it in the store too, or you will keep being charged", with the manage link (`planSource` missing: no link; `manual`: no warning).

## 5. Test now [LIVE]

1. The owner gives your account Plus on `/admin/plans`.
2. The quota says `plus`, `limit` 30 (later 50), "Plus until <date>", no manage button.
3. Taken back: the next call says `free`, and the app follows without a restart.

## 6. Buying [COMING]: NOT READY

Build and test in the store's test mode, but **do not release Subscribe**: a buyer would pay and stay free. Addresses, fields and product ids will be added here; do not invent them.

- Never unlock Plus in the app: only `plan` decides.
- After a purchase, in one place in the code: send the proof (Apple's signed transaction, Google's purchase token), then read the quota again.
- **Server unreachable? Keep the purchase and keep retrying**, also at every app start, until it answers. Show "Payment received, activating Plus", not Subscribe.
- Apple: finish the transaction only after the server accepts it.
- Google: a new subscription not acknowledged within **three days** is refunded and revoked automatically ([Google](https://developer.android.com/google/play/billing/lifecycle/subscriptions)). Planned: the **server** acknowledges it, not the Android app.

## Checklist

- [ ] Works with [COMING] fields missing, `null` and filled
- [ ] `limit` 50 to 100 is followed; `limit: 0` never locks the chat
- [ ] `daily_limit` opens the Plus page only for free users
- [ ] Manage opens the store of `planSource`
- [ ] Account deletion warns about the subscription
- [ ] Subscribe hidden until section 6 is ready and a terms page exists
