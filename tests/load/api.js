// Load test of the public API, with the request mix measured from production logs
// (13.6 h on 2026-12-13/14: 70% page reads, 23% work details, 4.5% catalogue lists,
// 1.3% contents, 0.3% search). The AI chat is left out on purpose: every chat question is a
// paid Gemini call. Paths in paths.json are real requests that answered 200.
//
//   k6 run -e TEST=smoke tests/load/api.js            # 1 minute, 2 req/s: does the test work?
//   k6 run -e TEST=load  tests/load/api.js            # 2x the busiest minute seen, 15 min
//   k6 run -e TEST=stress tests/load/api.js           # climbs until it breaks (stops itself)
//   k6 run -e TEST=spike tests/load/api.js            # a sudden jump, then back down
//   k6 run -e TEST=soak  tests/load/api.js            # steady load for 2 hours
//   ... -e BASE_URL=https://staging.example.com       # another server (default: production)
//
// Rates are requests per second (an "open" model: new requests keep coming whether or not the
// server keeps up, as with real users), so the numbers compare directly with the logs:
// average 2.8 req/s, busiest minute 30 req/s, busiest second 104.

import http from "k6/http";
import { check } from "k6";
import { SharedArray } from "k6/data";

const BASE = __ENV.BASE_URL || "https://api.thaqalaynlibrary.com";
const TEST = __ENV.TEST || "smoke";

const data = new SharedArray("paths", () => [JSON.parse(open("./paths.json"))])[0];

// [share of requests, kind]
const MIX = [
  [0.700, "page"],
  [0.230, "work"],
  [0.045, "catalog"],
  [0.013, "toc"],
  [0.004, "search"],
  [0.008, "categories"],
];

const pick = (list) => list[Math.floor(Math.random() * list.length)];

function request(kind) {
  switch (kind) {
    case "page":
    case "work":
    case "toc":
    case "catalog":
      return pick(data[kind]);
    case "search": {
      const work = pick(data.search_work);
      const q = encodeURIComponent(pick(data.search_terms));
      return `/api/search?q=${q}&limit=20${work ? `&work=${work}` : ""}`;
    }
    default:
      return "/api/categories";
  }
}

function arrival(stages, startRate, maxVUs) {
  return {
    executor: "ramping-arrival-rate",
    startRate,
    timeUnit: "1s",
    preAllocatedVUs: Math.min(maxVUs, 50),
    maxVUs,
    stages,
  };
}

const SCENARIOS = {
  smoke: arrival([{ target: 2, duration: "1m" }], 2, 10),
  load: arrival(
    [
      { target: 60, duration: "3m" },   // ramp to 2x the busiest minute
      { target: 60, duration: "15m" },  // hold
      { target: 0, duration: "1m" },
    ],
    5, 300,
  ),
  stress: arrival(
    [
      { target: 50, duration: "2m" },
      { target: 50, duration: "3m" },
      { target: 100, duration: "2m" },
      { target: 100, duration: "3m" },
      { target: 200, duration: "2m" },
      { target: 200, duration: "3m" },
      { target: 400, duration: "2m" },
      { target: 400, duration: "3m" },
      { target: 0, duration: "1m" },
    ],
    5, 1500,
  ),
  spike: arrival(
    [
      { target: 5, duration: "1m" },
      { target: 200, duration: "10s" }, // sudden rush
      { target: 200, duration: "1m" },
      { target: 5, duration: "10s" },
      { target: 5, duration: "2m" },    // does it recover?
    ],
    5, 1000,
  ),
  soak: arrival(
    [
      { target: 30, duration: "2m" },
      { target: 30, duration: "2h" },
      { target: 0, duration: "1m" },
    ],
    5, 200,
  ),
};

if (!SCENARIOS[TEST]) throw new Error(`unknown TEST=${TEST}`);

export const options = {
  scenarios: { [TEST]: SCENARIOS[TEST] },
  // The goal (SLO): 95% of requests under 500 ms, fewer than 1% failing.
  // The kill switch: stop the run when more than 10% fail -- past the breaking point
  // there is nothing more to learn and real users are suffering.
  thresholds: {
    http_req_duration: ["p(95)<500", "p(99)<1500"],
    http_req_failed: [
      "rate<0.01",
      { threshold: "rate<0.10", abortOnFail: true, delayAbortEval: "30s" },
    ],
    "http_req_duration{kind:page}": ["p(95)<500"],
    "http_req_duration{kind:work}": ["p(95)<500"],
    "http_req_duration{kind:catalog}": ["p(95)<800"],
    "http_req_duration{kind:search}": ["p(95)<1500"],
  },
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "p(99)", "max"],
  userAgent: "thaqalayn-loadtest/1.0 (k6)",
  discardResponseBodies: true,
};

export default function () {
  let r = Math.random();
  let kind = MIX[MIX.length - 1][1];
  for (const [share, k] of MIX) {
    if (r < share) { kind = k; break; }
    r -= share;
  }
  const res = http.get(BASE + request(kind), { tags: { kind }, timeout: "30s" });
  check(res, { "status 200": (x) => x.status === 200 });
}
