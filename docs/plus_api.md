# Thaqalayn Plus: what the apps need

State of 31 December 2026. **[LIVE]** = the server sends it now. **[COMING]** = not live yet.

Plus is one thing for now: **50 questions a day to the AI assistant**, for 4.99 USD a month. Free is 10 (may become 3 when Plus is on sale). Plus belongs to the **account**: it shows on every device after sign-in.

| Part | State |
|---|---|
| Plan and questions left | [LIVE] |
| Plus given by hand, for testing | [LIVE], with **30** questions a day |
| 50 questions, extra questions, `pageFeatures` | [COMING], code written |
| `planSource`, `willRenew`, `planStatus`; purchases, restore, refunds (section 6) | [COMING], code written; tested with pretend stores only |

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
| `planUntil` | [LIVE] | end of the paid period as the store says it, or of the days given; UTC; `null` on free. Show the date only, local time. **It can be some hours in the past** while a renewal is on its way: never compare it with the clock, `plan` decides | |
| `limit`, `remaining` | [LIVE] | questions a day, left today | |
| `resetAt` | [LIVE] | when the count restarts, UTC. Show local time | |
| `maxChars` | [LIVE] | longest question; 0 = no limit | |
| `blocked` | [LIVE] | why a question would be refused now (section 3), or `null` | |
| `explain`, `askInBook` | [LIVE] | not part of Plus. **Ignore**, even if `true` | |
| `pageFeatures` | [COMING] | `false`: hide page features | hide them |
| `planSource` | [COMING] | `apple`, `google`, `manual`; `null` on free, except with `billing_problem`: then the store to send the user to | no manage button |
| `willRenew` | [COMING] | `true`, `false`, or `null` = not known / by hand | "Plus until <date>" |
| `planStatus` | [COMING] | `active`; `grace` (payment failed, Plus goes on); `billing_problem` (payment failed, Plus stopped); `null` on free | trust `plan` alone |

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

**Deleting the account does not cancel a store subscription.** Warn first: "Cancel it in the store too, or you will keep being charged", with the manage link (`planSource` missing: no link; days given by hand alone: no warning).

## 5. Test now [LIVE]

1. The owner gives your account Plus on `/admin/plans`.
2. The quota says `plus`, `limit` 30 (later 50), "Plus until <date>", no manage button.
3. Taken back: the next call says `free`, and the app follows without a restart.

## 6. Buying [COMING]

The code is written, not live. Build against it now, but **do not release Subscribe** until the owner says that a real test purchase worked from end to end: before that, a buyer would pay and stay free.

**Never unlock Plus in the app: only `plan` decides.**

### Product

| Store | Product ID | |
|---|---|---|
| Apple | `thaqalayn_plus_monthly` | renews monthly, 4.99 USD, no free trial, no Family Sharing |
| Google | `thaqalayn_plus_monthly`, base plan `monthly` | the same, no offers |

### 1. Before buying: whose purchase is it?

Give the store `accountToken` (from `GET /api/plus/purchases`; the same as `id` in `GET /api/account`):

- iOS: `product.purchase(options: [.appAccountToken(accountToken)])`
- Android: `BillingFlowParams.Builder.setObfuscatedAccountId(accountToken)`

### 2. Send the purchase: POST /api/plus/purchases

With `Authorization: Bearer <access token>` and a JSON body:

| Field | iOS | Android |
|---|---|---|
| `store` | `"apple"` | `"google"` |
| `signedTransaction` | `VerificationResult.jwsRepresentation` | |
| `purchaseToken` | | `Purchase.purchaseToken` |

```json
{"store": "apple", "signedTransaction": "eyJ…"}
```

Sending the same purchase again is safe. Send it:

- after buying, and when the store reports a purchase by itself (`Transaction.updates`, `onPurchasesUpdated`);
- at every app start with a signed-in user, and after sign-in (`Transaction.unfinished`, `queryPurchasesAsync` for SUBS): this is the retry for a purchase the server never received;
- on "Restore purchases" (`Transaction.currentEntitlements`, `queryPurchasesAsync` for SUBS).

### 3. The answer

`GET /api/plus/purchases` gives the same answer without sending anything.

```json
{
  "plan": "plus", "planUntil": "2027-01-31T10:00:00+00:00",
  "planSource": "apple", "willRenew": true, "planStatus": "active",
  "accountToken": "8d0c…",
  "purchases": [
    {"store": "apple", "productId": "thaqalayn_plus_monthly", "status": "active",
     "expiresAt": "2027-01-31T10:00:00+00:00", "autoRenew": true}
  ]
}
```

The first five fields are those of the quota (section 1). Read the quota again after a purchase, for the new `limit`.
`purchases[].status`: `active`, `grace`, `hold` (payment failed, Plus stopped), `paused`, `pending`, `expired`, `revoked` (refunded).

| HTTP | `code` | The app | iOS `finish()`? |
|---|---|---|---|
| 200 | | shows the plan. It can be `free`: an old subscription that is over | yes |
| 202 | `purchase_pending` | shows `detail`. Plus starts by itself once the payment goes through | no |
| 401 | `token_expired` | refreshes the token, sends again | no |
| 403 | `test_purchase` | shows `detail`: a test purchase on an account not made for tests | yes |
| 409 | `purchase_on_other_account` | says: sign in with the account you bought with. The server never tells which | yes |
| 422 | `purchase_invalid` | shows `detail` | no |
| 422 | none | the request is written wrongly: a bug in the app | no |
| 429 | `rate_limited` | waits `Retry-After` seconds (about 10 a minute are allowed) | no |
| 503 | `store_unavailable` | as no connection: "Payment received, activating Plus". Tries again after `Retry-After` and at every start. **Never Subscribe again** | no |

### 4. Finish or acknowledge

- **iOS:** `transaction.finish()` only where the table says yes.
- **Android: the app never acknowledges.** The server does it as soon as the purchase is saved, and tries again every hour if Google does not answer. Do not call `acknowledgePurchase` or `consumeAsync`. The app's part is to send the token: a purchase not acknowledged within **three days** is refunded and revoked by Google ([Google](https://developer.android.com/google/play/billing/lifecycle/subscriptions)).

### 5. Later, without the app

The stores tell the server; the next quota call shows it.

| In the store | `plan` | `planStatus` | `willRenew` |
|---|---|---|---|
| renewed | `plus` | `active` | `true` |
| cancelled | `plus` until the paid period ends, then `free` | `active`, then `null` | `false`, then `null` |
| payment failed, grace period | `plus` | `grace` | `true` |
| payment still failing | `free` | `billing_problem` (`planSource` stays) | `null` |
| refunded | `free` | `null` | `null` |

With several at once (a subscription and days given by hand), the one that goes on charging is shown, else the one that lasts longest.

### 6. One purchase, one account

- It belongs to the account named in it. Without one (bought from the App Store page) it goes to the first signed-in account that sends it.
- It cannot be moved to another account from the app. When it is over and bought again from another account, that account gets it.
- Account deletion removes Plus at once, but the store goes on charging. Warn when any `purchases[].autoRenew` is `true`, also when `planSource` is `manual`. While it is still paid, a new account can restore it.

### 7. Testing

- Test purchases (sandbox, TestFlight, license testers) give Plus only to the review account and to the test accounts named by the owner. Others get 403.
- Purchases from Xcode's own StoreKit file are not signed by Apple: 422.
- When a test subscription ends without having been cancelled, `plan` can stay `plus` for up to 3 hours more: the server waits for late renewals. `planUntil` does not include these hours.

## Checklist

- [ ] Works with [COMING] fields missing, `null` and filled
- [ ] `limit` 50 to 100 is followed; `limit: 0` never locks the chat
- [ ] `daily_limit` opens the Plus page only for free users
- [ ] Manage opens the store of `planSource`
- [ ] Account deletion warns about the subscription
- [ ] The purchase carries `accountToken`, and is sent again at every start until the server answers
- [ ] Android never acknowledges; iOS finishes only where the table says yes
- [ ] Restore works on a second phone with the same account; another account sees the 409 message
- [ ] Subscribe hidden until the owner says buying is live and a terms page exists
