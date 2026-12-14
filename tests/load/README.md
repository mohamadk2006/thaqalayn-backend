# API load tests (k6)

`api.js` sends the request mix measured from production logs. The measurement covered
13.6 hours on 2026-12-13/14, with requests per second as below:

| Measure | Requests per second |
|---|---|
| Average | 2.8 |
| Busiest minute | 30 |
| Busiest second | 104 |

`paths.json` holds 4,000 real page reads, 4,000 work lookups, 800 catalogue queries and 800
contents requests, all of which answered 200. Search uses 10 general terms, not users' searches.
The AI chat is not tested: each question is a paid Gemini call.

| Test | Command | What it answers |
|---|---|---|
| smoke | `k6 run -e TEST=smoke tests/load/api.js` | Does the test work? (1 min, 2 req/s) |
| load | `k6 run -e TEST=load tests/load/api.js` | Is 2× the busiest minute fine? (60 req/s, 15 min) |
| stress | `k6 run -e TEST=stress tests/load/api.js` | Where is the limit? (50 → 400 req/s) |
| spike | `k6 run -e TEST=spike tests/load/api.js` | Does a sudden rush pass, and does it recover? |
| soak | `k6 run -e TEST=soak tests/load/api.js` | Does it slowly degrade? (30 req/s, 2 h) |

- **Target:** production by default. Pass `-e BASE_URL=...` for another server.
- **Goal:** 95% of requests under 500 ms, and under 1% failing.
- **Automatic stop:** a run stops itself once more than 10% of requests fail.
- **Identifying the traffic:** the requests use the user agent `thaqalayn-loadtest/1.0`, so
  they can be told apart in the logs.

## Before a run against production

- **Timing:** run at night (Lebanon time).
- **Watching:** have someone watch Coolify → Metrics.
- **Stopping early:** Ctrl-C stops a run.
- **Alerts:** the watchdog (`tools/monitor`) may send alerts during stress and spike runs. They
  show what users would have felt.
