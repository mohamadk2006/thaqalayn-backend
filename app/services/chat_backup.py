"""The chatbot's backup model: OpenAI's, paid, asked only when every free Gemini model refused
or failed (app/services/chat_service.py).

Off until OPENAI_API_KEY is set. Each call's price is kept in its usage in chat_requests
(`costUsd`); once a calendar month (UTC) has cost CHAT_BACKUP_MONTHLY_USD the backup is not
asked again until the next one, and a full free quota is told to the user as before. Plus users
have a budget of their own (CHAT_PLUS_MONTHLY_USD for each), which free users cannot use up.

Requests and answers are translated from and to the shape of Gemini's generateContent, so the
rest of the chat does not know which company answered.
"""

from __future__ import annotations

import datetime as dt
import json
import re

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.chat import ChatRequest
from app.services import plans

OPENAI_URL = "https://api.openai.com/v1/chat/completions"

# Without it this model's answers are half as long as Gemini's.
DETAIL = (
    "(اكتب جواباً مفصّلاً: استوفِ كل ما يتصل بالسؤال في المقاطع، واشرح كل قول ودليله أو مثاله في فقرة "
    "مستقلة، دون تكرار ولا إضافة ما ليس فيها. لا تختم الجواب بقائمة مصادر، ولا تشِر إلى «المواد "
    "المعروضة». أما إذا لم تجد الجواب فاكتفِ بجملة أو جملتين.)"
)

FINISH = {"stop": "STOP", "length": "MAX_TOKENS", "content_filter": "SAFETY"}


def on(settings: Settings) -> bool:
    return bool(settings.openai_api_key and settings.chat_backup_model)


def is_backup(settings: Settings, model: str) -> bool:
    return on(settings) and model == settings.chat_backup_model


def ready(settings: Settings, spent: float, plus_users: int = 0) -> bool:
    """May the backup be asked, with `spent` dollars gone this month? With `plus_users` (how
    many were on plus this month), from the plus budget."""
    budget = settings.chat_plus_monthly_usd * plus_users or settings.chat_backup_monthly_usd
    return on(settings) and spent < budget


def allow(settings: Settings, allowed: bool) -> Settings:
    """The settings of one question: without the backup's key when it may not be asked."""
    return settings if allowed else settings.model_copy(update={"openai_api_key": ""})


def month_start(now: dt.datetime) -> dt.datetime:
    return now.astimezone(dt.UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def spent(session: AsyncSession, now: dt.datetime, plus: bool = False) -> float:
    """Dollars the backup has cost since the month began (UTC), for the free users' questions
    or, with `plus`, for the plus users'."""
    usage, rewrite = ChatRequest.usage, ChatRequest.rewrite["usage"]
    cost = func.coalesce(usage["costUsd"].as_float(), 0) + func.coalesce(
        rewrite["costUsd"].as_float(), 0
    )
    asked = plans.asked_on_plus()
    total = await session.scalar(
        select(func.sum(cost)).where(
            ChatRequest.created_at >= month_start(now), asked if plus else ~asked
        )
    )
    return float(total or 0)


def headers(settings: Settings) -> dict:
    return {"authorization": f"Bearer {settings.openai_api_key}"}


def request(settings: Settings, body: dict, stream: bool = False) -> dict:
    """A generateContent request body as a chat completions one, answered without thinking."""
    config = body.get("generationConfig") or {}
    out = {
        "model": settings.chat_backup_model,
        "messages": [
            {"role": "system", "content": body["systemInstruction"]["parts"][0]["text"]},
            {"role": "user", "content": body["contents"][0]["parts"][0]["text"]},
        ],
        "max_completion_tokens": config.get("maxOutputTokens"),
        "reasoning_effort": "none",
        "store": False,
    }
    if config.get("responseMimeType") == "application/json":
        out["response_format"] = {"type": "json_object"}
    if stream:
        out |= {"stream": True, "stream_options": {"include_usage": True}}
    return out


def usage(settings: Settings, reported: dict | None, sent: dict, answer: str) -> dict:
    """OpenAI's token counts under Gemini's names, with the price of the call. Without counts
    (we stopped reading the answer), a high guess: a token for every two characters."""
    if reported:
        tokens_in, tokens_out = reported["prompt_tokens"], reported["completion_tokens"]
    else:
        tokens_in = sum(len(m["content"]) for m in sent["messages"]) // 2
        tokens_out = len(answer) // 2
    cost = (
        tokens_in * settings.chat_backup_input_usd + tokens_out * settings.chat_backup_output_usd
    ) / 1_000_000
    thoughts = ((reported or {}).get("completion_tokens_details") or {}).get("reasoning_tokens")
    return {
        "promptTokenCount": tokens_in,
        "candidatesTokenCount": tokens_out,
        "thoughtsTokenCount": thoughts or None,
        "totalTokenCount": tokens_in + tokens_out,
        "costUsd": round(cost, 7),
    }


def response(answer: str, finish: str | None, used: dict) -> dict:
    return {
        "candidates": [
            {"content": {"parts": [{"text": answer}]}, "finishReason": FINISH.get(finish, finish)}
        ],
        "usageMetadata": used,
    }


def hide_key(body) -> str:
    return re.sub(r"sk-[\w*.-]+", "sk-***", str(body))


def ask(post, settings: Settings, body: dict, timeout: float) -> tuple[int, dict | str]:
    """One call through `post` (chat_service._post): (HTTP status, a Gemini-shaped answer)."""
    sent = request(settings, body)
    status, got = post(OPENAI_URL, sent, headers(settings), timeout)
    if status != 200 or not isinstance(got, dict):
        return status, hide_key(got)
    choice = got["choices"][0]
    answer = choice["message"].get("content") or ""
    return 200, response(
        answer, choice.get("finish_reason"), usage(settings, got.get("usage"), sent, answer)
    )


def stream(lines, settings: Settings, body: dict, on_text, looped) -> dict:
    """The answer read piece by piece from `lines` (chat_service._stream_lines, which raises
    when OpenAI refuses); each piece goes to `on_text`. Stops when `looped(text)` says so."""
    sent = request(settings, body, stream=True)
    answer, finish, reported = "", None, None
    source = lines(OPENAI_URL, sent, headers(settings), settings.gemini_attempt_timeout)
    try:
        for line in source:
            if not line.startswith("data:"):
                continue
            try:
                chunk = json.loads(line[5:])
            except ValueError:  # "[DONE]"
                continue
            reported = chunk.get("usage") or reported
            for choice in chunk.get("choices") or []:
                finish = choice.get("finish_reason") or finish
                if piece := (choice.get("delta") or {}).get("content"):
                    answer += piece
                    on_text(piece)
            if answer and looped(answer):
                finish = "REPETITION"
                break
    finally:
        source.close()
    return response(answer, finish, usage(settings, reported, sent, answer))
