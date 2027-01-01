"""The path each question took through the chatbot, read from chat_requests, for the admin page
/admin/chat: every step it went through, how long it took, which models were asked, and for one
question what each step was given and gave back.

Who asked never leaves this module, and the text of a chat its user deleted is not shown.

`trace` is the map of app/services/chat_service.py (_ask): a step added there is added here.
Questions refused up front by the limits are not logged, so they are not counted.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import Counter, defaultdict
from statistics import median

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.chat import ChatRequest
from app.services import chat_backup, chat_limits, chat_service, plans
from app.services.chat_history import KEEP_PROMPTS_DAYS

RECENT = 30  # questions listed one by one

# the fields a path is made of; texts are read only for the questions listed (_asked) or one (run)
_ROWS = """
    SELECT id, created_at, feature, status, left(error, 200) AS error, model, attempts,
           embed_ms, search_ms, word_ms, llm_ms, total_ms, rewrite_ms,
           rewrite->>'type' AS type, rewrite->>'status' AS understood,
           rewrite->'attempts' AS asked, rewrite->>'model' AS rewrite_model,
           coalesce(rewrite ? 'reply', false) AS ready, coalesce(rewrite ? 'page', false) AS cited,
           (word_search->>'hits')::int AS hits,
           coalesce(word_search ? 'timedOut', false) AS words_cut,
           CASE WHEN jsonb_typeof(sources) = 'array' THEN jsonb_array_length(sources) ELSE 0 END
               AS sources,
           coalesce((usage->>'costUsd')::float8, 0)
               + coalesce((rewrite->'usage'->>'costUsd')::float8, 0) AS cost
    FROM chat_requests"""
_SINCE = " WHERE created_at > now() - make_interval(hours => :hours) ORDER BY id DESC"
# its user deleted the chat: an answered question always has one, until it is deleted
_DELETED = """(r.conversation_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM chat_conversations c WHERE c.id = r.conversation_id AND c.deleted_at IS NULL)
    AND (r.status IN ('ok', 'no_results') OR EXISTS (
        SELECT 1 FROM chat_conversations c WHERE c.id = r.conversation_id)))"""


def _reason(r: dict) -> str | None:
    """Why no answer came; None when one did."""
    if r["status"] == "ok":
        return None
    if r["status"] == "no_results":
        return "nothing"
    error = r["error"] or ""
    if r["status"] == "rate_limited":
        refused = any(a.get("status") == 429 for a in r["attempts"] or [])
        return "quota" if refused else "busy"
    if "embedder" in error or "qdrant" in error:
        return "search"
    return "timeout" if "imeout" in error or "timed out" in error else "other"


def _branch(r: dict) -> str:
    if r["feature"] == "explain" or r["cited"]:
        return "page"
    if r["ready"]:
        return "ready"
    return r["type"] if r["type"] in ("talk", "book") else "content"


def trace(r: dict) -> dict:
    """One question's path: {"branch", "steps": [{"node", "ms", ...}], "edges": ["a>b", ...]}."""
    steps, edges = [], []
    attempts, branch, reason = r["attempts"] or [], _branch(r), _reason(r)

    def go(node: str, *before: str, ms: int | None = None, **details) -> str:
        steps.append({"node": node, "ms": ms, **details})
        edges.extend(f"{b}>{node}" for b in before)
        return node

    last = [go("gate", go("ask"))]
    if r["asked"] or r["type"] or r["rewrite_ms"] is not None:
        models = r["asked"] or [{"model": r["rewrite_model"], "status": int(r["understood"] or 0)}]
        last = [go("understand", *last, ms=r["rewrite_ms"], models=models,
                   ok=r["type"] is not None)]  # fmt: skip
    searched = branch == "content" or (branch == "page" and r["embed_ms"] is not None)
    own = {"ms": r["search_ms"]} if branch == "book" else {}
    last = [go(branch, *last, **own, **({} if searched else {"sources": r["sources"]}))]
    if searched:
        ms = (r["embed_ms"] or 0) + (r["search_ms"] or 0) or None
        found = [go("meaning", *last, ms=ms, ok=r["search_ms"] is not None)]
        if r["word_ms"] is not None:
            found.append(go("words", *last, ms=r["word_ms"], hits=r["hits"] or 0,
                            ok=not r["words_cut"]))  # fmt: skip
        last = found if r["search_ms"] is not None else found[:1]
        if r["sources"]:
            last = [go("merge", *last, sources=r["sources"])]
    if attempts:
        last = [go("answer", *last, ms=r["llm_ms"], models=attempts, ok=reason is None)]
    go("failed" if reason else "reply", *last, **({"reason": reason} if reason else {}))
    return {
        "id": r["id"], "at": r["created_at"], "branch": branch, "reason": reason,
        "model": r["model"] if reason is None else None,
        "ms": r["total_ms"], "cost": r["cost"], "steps": steps, "edges": edges,
    }  # fmt: skip


def _model_rows(paths: list[dict], node: str, order: list[str]) -> list[dict]:
    """How often each model was asked at this step and what it said, in the order asked."""
    said, times = defaultdict(Counter), defaultdict(list)
    for p in paths:
        for a in next((s["models"] for s in p["steps"] if s["node"] == node), []):
            status = a.get("status")
            word = {200: "ok", 429: "quota", 0: "timeout"}.get(status, "busy")
            said[a["model"]][word] += 1
            if status == 200 and a.get("ms"):
                times[a["model"]].append(a["ms"])
    names = [*order, *(m for m in said if m not in order)]  # a model no longer used comes last
    return [
        {"model": m, "asked": said[m].total(), "ok": said[m]["ok"], "quota": said[m]["quota"],
         "busy": said[m]["busy"], "timeout": said[m]["timeout"],
         "ms": round(median(times[m])) if times[m] else None}
        for m in names
    ]  # fmt: skip


def _used(*names: str) -> list[str]:
    return list(dict.fromkeys(n.strip() for name in names for n in name.split(",") if n.strip()))


async def _today(session: AsyncSession, settings: Settings) -> dict:
    """The limits as the next free question meets them."""
    now = dt.datetime.now(dt.UTC)
    c = await chat_limits.counts(session, "c:", now)  # nobody's: only the shared numbers
    full = 0
    if settings.chat_daily_limit:
        people = (
            select(ChatRequest.who)
            .where(
                ChatRequest.created_at >= chat_limits.day_start(now),
                ChatRequest.status.in_(("ok", "no_results")),
                ChatRequest.feature != "explain",
                ~plans.asked_on_plus(),
            )
            .group_by(ChatRequest.who)
            .having(func.count() >= settings.chat_daily_limit)
        )
        full = await session.scalar(select(func.count()).select_from(people.subquery()))
    ready = chat_backup.ready(settings, c.backup_spent)
    return {
        "asked": c.everyone, "limit": chat_limits.for_everyone(c, settings, ready) or None,
        "each": settings.chat_daily_limit or None, "full": full,
        "resetAt": chat_limits.day_start(now, days=1),
        "backup": {"on": chat_backup.on(settings), "ready": ready, "spent": c.backup_spent,
                   "budget": settings.chat_backup_monthly_usd},
    }  # fmt: skip


async def _asked(session: AsyncSession, paths: list[dict]) -> None:
    """Adds the start of each question listed; None for one of a deleted chat."""
    rows = await session.execute(
        text(f"SELECT id, CASE WHEN {_DELETED} THEN NULL ELSE left(message, 160) END"
             " FROM chat_requests r WHERE id = ANY(:ids)"),
        {"ids": [p["id"] for p in paths]},
    )  # fmt: skip
    asked = dict(rows.all())
    for p in paths:
        p["question"] = asked.get(p["id"])


async def run(session: AsyncSession, request_id: int) -> dict | None:
    """One question with its texts: asked, understood, searched, found, sent and answered.
    None when there is no such question."""
    row = (await session.execute(text(_ROWS + " WHERE id = :id"), {"id": request_id})).mappings()
    if not (row := row.one_or_none()):
        return None
    more = dict((await session.execute(text(f"""
        SELECT {_DELETED} AS deleted, r.message AS question, r.answer, r.status,
               r.error AS full_error, r.rewrite, r.word_search, r.finish_reason, r.prompt_tokens,
               r.output_tokens, r.embed_ms, r.search_ms, r.sources AS used,
               (SELECT m.sources FROM chat_messages m WHERE m.conversation_id = r.conversation_id
                AND m.request_id = r.id LIMIT 1) AS shown,
               r.conversation_id AS chat,
               (SELECT count(*) FROM chat_requests o WHERE o.conversation_id = r.conversation_id)
                   AS chat_questions,
               (SELECT p.prompts FROM chat_prompts p WHERE p.request_id = r.id) AS prompts
        FROM chat_requests r WHERE r.id = :id"""), {"id": request_id})).mappings().one())
    out = {**trace(dict(row)), "deleted": more["deleted"]}
    if more["deleted"]:
        return out
    understood = more["rewrite"] or {}
    words = more["word_search"] or {}
    fields = ("bookId", "title", "author", "volume", "page", "score", "foundBy", "text")
    return {
        **out,
        "chat": more["chat"], "chatQuestions": more["chat_questions"],
        "question": more["question"], "answer": more["answer"], "error": more["full_error"],
        "finish": more["finish_reason"],
        "tokens": {"in": more["prompt_tokens"], "out": more["output_tokens"]},
        "embedMs": more["embed_ms"], "searchMs": more["search_ms"],
        "understood": {k: v for k, v in understood.items()
                       if k not in ("attempts", "usage", "ms", "status", "model")},
        "words": {k: words.get(k) for k in ("keywords", "timedOut", "dropped") if words.get(k)},
        "sources": [{k: s.get(k) for k in fields} for s in more["shown"] or more["used"] or []],
        "prompts": more["prompts"] or {}, "promptsDays": KEEP_PROMPTS_DAYS,
    }  # fmt: skip


async def overview(session: AsyncSession, settings: Settings, hours: int) -> dict:
    rows = (await session.execute(text(_ROWS + _SINCE), {"hours": hours})).mappings()
    paths = [trace(dict(r)) for r in rows]
    nodes, times, edges = Counter(), defaultdict(list), Counter()
    for p in paths:
        edges.update(p["edges"])
        for s in p["steps"]:
            nodes[s["node"]] += 1
            if s["ms"] is not None:
                times[s["node"]].append(s["ms"])
    recent, problems = paths[:RECENT], [p for p in paths if p["reason"]][:RECENT]
    await _asked(session, recent + problems)
    answered = [p["ms"] for p in paths if p["reason"] is None and p["ms"] is not None]
    backup = settings.chat_backup_model if chat_backup.on(settings) else ""
    return {
        "total": len(paths),
        "ms": round(median(answered)) if answered else None,
        "cost": sum(p["cost"] for p in paths),
        "today": await _today(session, settings),
        "nodes": {k: {"n": n, "ms": round(median(times[k])) if times[k] else None}
                  for k, n in nodes.items()},
        "edges": edges,
        "reasons": Counter(p["reason"] for p in paths if p["reason"]),
        "models": {
            "understand": _model_rows(paths, "understand", _used(
                settings.gemini_rewrite_model, settings.gemini_rewrite_fallback_models, backup)),
            "answer": _model_rows(paths, "answer", chat_service.chat_models(settings)),
        },
        "recent": recent, "problems": problems,
    }  # fmt: skip


CHATS = 50  # chats listed, the newest first


async def chats(session: AsyncSession, hours: int) -> list[dict]:
    """The chats of several questions that were active in the last `hours`: how each began, how
    many questions it holds and how many of them got no answer. Deleted chats are left out."""
    rows = await session.execute(text(f"""
        SELECT r.conversation_id AS id, count(*) AS questions, max(r.created_at) AS at,
               count(*) FILTER (WHERE r.status <> 'ok') AS problems,
               left((array_agg(r.message ORDER BY r.id))[1], 160) AS first
        FROM chat_requests r
        WHERE r.conversation_id IN (
            SELECT conversation_id FROM chat_requests
            WHERE created_at > now() - make_interval(hours => :hours))
        GROUP BY r.conversation_id
        HAVING count(*) > 1 AND NOT bool_or({_DELETED})
        ORDER BY max(r.id) DESC LIMIT :limit"""), {"hours": hours, "limit": CHATS})  # fmt: skip
    return [dict(r) for r in rows.mappings()]


async def chat(session: AsyncSession, conversation_id: uuid.UUID) -> list[dict] | None:
    """A chat's questions in order, each with its path, how it was understood in the light of the
    ones before, and its answer. None when there is no such chat or its user deleted it."""
    of = {"chat": conversation_id}
    rows = (await session.execute(
        text(_ROWS + " WHERE conversation_id = :chat ORDER BY id"), of)).mappings()  # fmt: skip
    turns = [trace(dict(r)) for r in rows]
    texts = {r["id"]: r for r in (await session.execute(text(f"""
        SELECT r.id, {_DELETED} AS deleted, r.message AS question, r.answer,
               r.rewrite->>'type' AS type, coalesce((r.rewrite->>'more')::boolean, false) AS more,
               coalesce(r.rewrite->'searched', r.rewrite->'queries') AS searched
        FROM chat_requests r WHERE r.conversation_id = :chat"""), of)).mappings()}  # fmt: skip
    if not turns or any(t["deleted"] for t in texts.values()):
        return None
    for turn in turns:
        told = texts[turn["id"]]
        turn |= {k: told[k] for k in ("question", "answer", "type", "more")}
        turn["searched"] = told["searched"] or []
    return turns
