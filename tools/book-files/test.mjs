// The Worker in Cloudflare's local simulator, nothing published:
//   npm i miniflare (in a temporary folder), then node test.mjs
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { request as http } from "node:http";
import { gunzipSync, gzipSync } from "node:zlib";
import { createRequire } from "node:module";

const { Miniflare } = createRequire(process.cwd() + "/")("miniflare");
const mf = new Miniflare({
  modules: [{ type: "ESModule", path: "worker.js", contents: readFileSync(new URL("worker.js", import.meta.url), "utf8") }],
  compatibilityDate: "2026-05-01", r2Buckets: ["BOOKS"], bindings: { SECRET: "s3" },
});
const base = await mf.ready;

// node:http and not fetch, to see the bytes as they are sent
const call = (method, path, headers = {}, body) =>
  new Promise((done, failed) => {
    const r = http(new URL(path, base), { method, headers, agent: false }, (res) => {
      const parts = [];
      res.on("data", (p) => parts.push(p));
      res.on("end", () => done({ status: res.statusCode, headers: res.headers, body: Buffer.concat(parts) }));
    });
    r.on("error", (e) => failed(new Error(`${method} ${path} ${body?.length}: ${e.message}`)));
    r.end(body);
  });

const text = Buffer.from(JSON.stringify({ pages: Array(20000).fill("بسم الله الرحمن الرحيم") }));
const packed = gzipSync(text), sum = createHash("sha256").update(packed).digest("hex");
const path = "/books/900001/18d5-ff.json", key = { authorization: "Bearer s3" };
const save = { ...key, "x-sha256": sum, "x-etag": '"abc"', "x-last-modified": "Thu, 31 Dec 2026 00:00:00 GMT" };

try {
  assert.equal((await call("GET", "/up")).status, 200);
  assert.equal((await call("GET", path)).status, 404);
  for (const wrong of [{}, { authorization: "Bearer x" }, { authorization: "s3" }]) {
    assert.equal((await call("PUT", path, { ...save, authorization: "", ...wrong }, packed)).status, 403);
    assert.equal((await call("DELETE", path, wrong)).status, 403);
  }
  assert.equal((await call("PUT", path, save, packed.subarray(5))).status, 422); // cut on the way
  assert.equal((await call("PUT", path, key, packed)).status, 400);
  assert.equal((await call("GET", path)).status, 404);
  assert.equal((await call("PUT", path, save, packed)).status, 200);

  for (let i = 0; i < 3; i++) { // from the storage, then from the copy near the reader
    const r = await call("GET", path, { "accept-encoding": "gzip" });
    assert.equal(r.status, 200);
    assert.ok(r.body.equals(packed)); // compressed once, not twice
    assert.equal(r.headers["content-encoding"], "gzip");
    assert.equal(r.headers["content-length"], undefined);
    assert.equal(r.headers["content-type"], "application/json");
    assert.equal(r.headers["content-disposition"], 'attachment; filename="900001.json"');
    assert.equal(r.headers.etag, '"abc"');
    assert.equal(r.headers["last-modified"], "Thu, 31 Dec 2026 00:00:00 GMT");
    assert.equal(r.headers["access-control-allow-origin"], "*");
    assert.ok(gunzipSync(r.body).equals(text));
    const bare = await call("GET", path, { "accept-encoding": "identity" });
    assert.equal(bare.headers["content-encoding"], undefined);
    assert.ok(bare.body.equals(text));
  }
  assert.equal((await call("HEAD", path, { "accept-encoding": "gzip" })).status, 200);
  assert.equal((await call("POST", path)).status, 405);
  for (const bad of ["/", "/books/1", "/books/../up2", "/books/x/1-2.json"])
    assert.equal((await call("GET", bad)).status, 404);
  assert.equal((await call("DELETE", path, key)).status, 200);
  assert.equal(await (await mf.getR2Bucket("BOOKS")).head("books/900001/18d5-ff"), null);
  console.log("worker: all good");
} finally {
  await mf.dispose();
}
