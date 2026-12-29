"""JSON answers with an ETag: a client that already has the same answer gets a 304."""

from __future__ import annotations

import hashlib
import json

from fastapi import Request
from fastapi.responses import JSONResponse, Response


def _etag(body: dict) -> str:
    digest = hashlib.sha1(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return f'W/"{digest[:20]}"'


def json_or_304(request: Request, body: dict) -> Response:
    etag = _etag(body)
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    sent = [t.strip() for t in request.headers.get("if-none-match", "").split(",")]
    if etag.removeprefix("W/") in [s.removeprefix("W/") for s in sent]:
        return Response(status_code=304, headers=headers)
    return JSONResponse(body, headers=headers)
