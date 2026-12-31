// Sends the library's book files from R2 (docs/book_files.md).
//
//   GET    /books/<id>/<version>.json   a book, as GET /api/books/<id>/download sends it
//   PUT    the same address             our server saves a file here (Bearer SECRET)
//   DELETE the same address             ... and removes one no longer used
//   GET    /up                          200 while the storage answers
//
// Bindings: BOOKS (the R2 bucket), SECRET (the same text as BOOK_FILES_SECRET in Coolify).
// The files are saved gzip-compressed. <version> changes with the file, so a copy is never old.

const PATH = /^\/books\/(\d{1,9})\/([0-9a-f]+-[0-9a-f]+)\.json$/;
const A_DAY = "public, max-age=86400";

const plain = (status, text) =>
  new Response(text, { status, headers: { "cache-control": "no-store", "access-control-allow-origin": "*" } });

async function allowed(request, secret) {
  if (!secret) return false;
  const digest = (s) => crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  const [a, b] = await Promise.all([
    digest(request.headers.get("authorization") ?? ""), digest(`Bearer ${secret}`),
  ]);
  const x = new Uint8Array(a), y = new Uint8Array(b);
  return x.reduce((d, v, i) => d | (v ^ y[i]), 0) === 0;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/up") {
      await env.BOOKS.head("up"); // an error here is a 5xx
      return plain(200, "ok");
    }
    const found = PATH.exec(url.pathname);
    if (!found) return plain(404, "not found");
    const [, id, version] = found, key = `books/${id}/${version}`;

    if (request.method === "PUT" || request.method === "DELETE") {
      if (!(await allowed(request, env.SECRET))) return plain(403, "refused");
      if (request.method === "DELETE") {
        await env.BOOKS.delete(key);
        return plain(200, "deleted");
      }
      const sha256 = request.headers.get("x-sha256");
      if (!sha256) return plain(400, "x-sha256 is missing");
      try {
        // R2 refuses the file when it is not exactly what our server sent
        await env.BOOKS.put(key, await request.arrayBuffer(), {
          sha256,
          customMetadata: {
            etag: request.headers.get("x-etag") ?? "",
            modified: request.headers.get("x-last-modified") ?? "",
          },
        });
      } catch (error) {
        return plain(422, "not saved");
      }
      return plain(200, "saved");
    }
    if (request.method !== "GET" && request.method !== "HEAD") return plain(405, "not allowed");

    // The copy near the reader is kept as plain bytes, so that nobody unpacks it on the way
    const near = new Request(url.origin + url.pathname);
    let copy = await caches.default.match(near);
    if (!copy) {
      const file = await env.BOOKS.get(key);
      if (!file) return plain(404, "not found");
      const { etag = "", modified = "" } = file.customMetadata ?? {};
      copy = new Response(file.body, {
        headers: {
          "content-type": "application/octet-stream", "content-length": String(file.size),
          "cache-control": A_DAY, "x-book-etag": etag, "x-book-modified": modified,
        },
      });
      ctx.waitUntil(caches.default.put(near, copy.clone()));
    }

    const headers = new Headers({
      "content-type": "application/json",
      "content-disposition": `attachment; filename="${id}.json"`,
      "cache-control": "no-transform", // the CDN must not compress it again
      vary: "Accept-Encoding",
      "access-control-allow-origin": "*",
      "access-control-expose-headers": "ETag",
    });
    if (copy.headers.get("x-book-etag")) headers.set("etag", copy.headers.get("x-book-etag"));
    if (copy.headers.get("x-book-modified")) headers.set("last-modified", copy.headers.get("x-book-modified"));

    // The edge rewrites Accept-Encoding; what the reader really asked for is in request.cf
    const accepts = request.cf?.clientAcceptEncoding ?? request.headers.get("accept-encoding") ?? "";
    const gzip = accepts.includes("gzip");
    if (gzip) headers.set("content-encoding", "gzip");
    if (request.method === "HEAD") return new Response(null, { headers, encodeBody: "manual" });
    // Through a stream the answer has no Content-Length, as from our server: an app may compare
    // it with sizeBytes, or with the bytes it unpacks to show progress.
    const body = copy.body.pipeThrough(gzip ? new TransformStream() : new DecompressionStream("gzip"));
    return new Response(body, { headers, encodeBody: gzip ? "manual" : "automatic" });
  },
};
