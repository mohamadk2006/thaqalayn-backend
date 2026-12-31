# Thaqalayn Plus: setting up the stores

For the owner. Keys go **only** into Coolify (the API app > Environment Variables), never into a chat, an email
or this repository. A store works once all of its values are there and the API was redeployed; until then its
purchases are answered "store unavailable" and nothing else changes.

Order: the server, the store products and keys, a test purchase, and only then the app release.

## Apple (App Store Connect)

1. **Business**: accept the *Paid Apps* agreement and fill in the bank account and the tax forms.
2. **Apps > our app > Subscriptions**: create the group "Thaqalayn Plus", and in it the subscription:
   - Product ID: `thaqalayn_plus_monthly` (it can never be changed)
   - Duration: 1 month. Price: 4.99 USD
   - **Family Sharing: off** (once turned on it cannot be turned off)
   - **No introductory offer** (no free trial)
   - Name, description, and a screenshot of the Plus page for the review
3. On the same page: **Billing Grace Period > Set Up**, 3 days.
4. **Users and Access > Integrations > In-App Purchase**: create a key. Download the `.p8` file (possible only
   once) and note the *Key ID* and the *Issuer ID*. This is not the push notification key.
5. **App Information**: note the *Apple ID* (a number) and the *Bundle ID*.
6. **App Information > App Store Server Notifications**: put this address in the Production **and** the Sandbox
   field, version 2:
   `https://api.thaqalaynlibrary.com/api/store/apple/notifications`

| In Coolify | |
|---|---|
| `APPLE_IAP_KEY` | the whole text of the `.p8` file |
| `APPLE_IAP_KEY_ID` | the Key ID |
| `APPLE_IAP_ISSUER_ID` | the Issuer ID |
| `APPLE_BUNDLE_ID` | the Bundle ID |
| `APPLE_APP_ID` | the number |

## Google (Play Console and Google Cloud)

1. **Play Console**: create the payments profile, with the bank account.
2. **Monetize with Play > Products > Subscriptions**: create the subscription. (Google may first ask for a build
   with the billing library, uploaded to a testing track.)
   - Product ID: `thaqalayn_plus_monthly`
   - Base plan ID: `monthly`, auto-renewing, 1 month, 4.99 USD, grace period 3 days; then **Activate**
   - **No offers** (no free trial)
3. **Google Cloud Console** (one project): enable *Google Play Android Developer API* and *Cloud Pub/Sub API*.
4. **IAM > Service Accounts**: create two.
   - `play-purchases`: create a JSON key and download it.
   - `play-push`: no key.
5. **Play Console > Users and permissions**: invite the email of `play-purchases`, for our app only, with *View
   financial data* and *Manage orders and subscriptions*. It can take a day until Google accepts the key.
6. **Pub/Sub > Topics**: create `play-notifications`. In its permissions, add
   `google-play-developer-notifications@system.gserviceaccount.com` with the role *Pub/Sub Publisher*.
7. On the topic, create a **subscription**:
   - Delivery type: *Push*, to `https://api.thaqalaynlibrary.com/api/store/google/notifications`
   - *Enable authentication*, service account `play-push`, audience: the same address
   - Expiration: *Never expire*. Retry: *exponential backoff*, 10 to 600 seconds
   - If Google asks to let Pub/Sub create tokens for this account, accept
8. **Play Console > our app > Monetize with Play > Monetization setup**: enable real-time notifications, write the
   topic's full name, and choose *Subscriptions and voided purchases only* (refunds need it).
9. **Play Console > Settings > License testing**: add the Google accounts of the testers.

| In Coolify | |
|---|---|
| `GOOGLE_PLAY_PACKAGE` | the Android package name |
| `GOOGLE_PLAY_SERVICE_ACCOUNT` | the whole text of the JSON key of `play-purchases` |
| `GOOGLE_PUSH_AUDIENCE` | `https://api.thaqalaynlibrary.com/api/store/google/notifications` |
| `GOOGLE_PUSH_ACCOUNT` | the email of `play-push` |

After the redeploy, press *Send test notification* on the page of step 8.

## Both

- `STORE_TEST_EMAILS` in Coolify: the emails of our own test accounts in the app, separated by commas. The review
  account (`REVIEW_EMAIL`) is already allowed.
- Terms of use and a privacy policy that mention the subscription, linked from the Plus page and the store pages.
- The new `tools/monitor/watchdog.sh` must be copied to the server: it sends the phone alert when the talk with a
  store fails 3 times in a row.
- The API is not behind Cloudflare's proxy today. If it is ever put behind it: add a rule that skips bot
  protection, challenges and rate limits for `/api/store/*`.

## Test before the release

1. Sign in to the app with an account named in `STORE_TEST_EMAILS`.
2. Subscribe with a sandbox Apple account (or TestFlight), and on Android with a license tester.
3. The Plus page shows Plus, and the chat counter shows 50.
4. Wait for a renewal (minutes in test mode): Plus is still there.
5. Cancel in the store: when the period ends, Plus is gone.
6. Android: in Play Console > Order management, refund and revoke a test order: Plus is gone.
7. With another account, "Restore purchases" says that the subscription belongs to another account.
