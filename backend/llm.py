"""
LLM layer. Step 1: email triage.

One small, structured LLM call per new email decides:
  - is there something the user must do?
  - does it belong to a task we already track (update / resolve it)?
The *code* (backend/triage.py) then decides what to write to the DB, so
duplicate alerts are prevented by rules, not by trusting the model.
"""

import json
import logging
import os
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

log = logging.getLogger("llm")

# Provider: "gemini" (free tier) or "anthropic". Defaults to gemini when GEMINI_API_KEY is set.
PROVIDER = (os.getenv("LLM_PROVIDER") or ("gemini" if os.getenv("GEMINI_API_KEY") else "anthropic")).lower()
MODEL = os.getenv("LLM_MODEL") or ("gemini-2.5-flash" if PROVIDER == "gemini" else "claude-opus-5-5")
# Gemini free tier is often overloaded (503) or rate limited (429): try these next, in order
GEMINI_FALLBACKS = [m.strip() for m in os.getenv(
    "GEMINI_FALLBACK_MODELS",
    "gemini-3.1-flash-lite,gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.5-flash").split(",") if m.strip()]
_RETRY_CODES = {404, 429, 500, 503, 504}
TRIAGE_EFFORT = os.getenv("TRIAGE_EFFORT", "low")   # Claude only: triage is simple, low effort = fast + cheap

MAX_THREAD_MSGS = 6      # only the latest messages of a thread go to the LLM
MAX_CHARS_PER_MSG = 1200
MAX_OPEN_TASKS = 20

_clients: dict = {}


def anthropic_client():
    """Reads ANTHROPIC_API_KEY from env/.env, or an `ant auth login` profile."""
    if "anthropic" not in _clients:
        import anthropic
        _clients["anthropic"] = anthropic.AsyncAnthropic()
    return _clients["anthropic"]


def gemini_client():
    """Reads GEMINI_API_KEY from env/.env (free key: https://aistudio.google.com/apikey)."""
    if "gemini" not in _clients:
        from google import genai
        from google.genai import types
        _clients["gemini"] = genai.Client(
            api_key=os.getenv("GEMINI_API_KEY"),
            # Fail fast (1 try, 30s timeout) - gemini_generate does the retrying by switching models
            http_options=types.HttpOptions(
                timeout=30_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
    return _clients["gemini"]


class TriageResult(BaseModel):
    actionable: bool = Field(description="True if the user personally needs to do, reply, decide or attend something.")
    title: str = Field(description="Short imperative task title, e.g. 'Send Q3 report to Priya'. Empty if not actionable.")
    summary: str = Field(description="1-2 sentences: what is asked, by whom, and any context from the thread.")
    deadline: str | None = Field(description="ISO 8601 datetime if a deadline is stated or clearly implied, else null.")
    priority: Literal["high", "medium", "low"]
    suggested_action: str = Field(description="The concrete next step the assistant could help with, e.g. 'Draft a reply confirming Friday'.")
    existing_task_id: int | None = Field(description="ID of an open task (from the list given) that this email is about, else null.")
    resolves_task: bool = Field(description="True if this email means existing_task_id is done or no longer needed.")


SYSTEM_PROMPT = """You triage incoming email for a busy professional. Your output feeds a task list \
and proactive alerts, so precision matters: a false alert is annoying, a missed deadline is worse.

Actionable means the user must personally do something: reply with information, send a file, \
make a decision, approve something, attend or schedule a meeting, pay, or meet a deadline. \
FYI messages, receipts, marketing, and simple thank-you notes are not actionable.

Use the whole thread to understand the request. If the email is about one of the user's open \
tasks (same request, a follow-up, a changed deadline, or a reminder), set existing_task_id to that \
task's id instead of treating it as new. If it says the matter is handled or cancelled, also set \
resolves_task to true.

Priority: high = deadline within 48 hours, or sender is clearly waiting/blocked; medium = has a \
deadline or a direct request; low = nice to do. Resolve relative dates ("Friday", "EOD tomorrow") \
against the current time given. Never invent a deadline that is not stated or clearly implied."""


def _fmt_msg(m: dict) -> str:
    body = (m.get("body") or "").strip()[:MAX_CHARS_PER_MSG]
    return f"From: {m.get('from')}\nDate: {m.get('date')}\nSubject: {m.get('subject')}\n\n{body}"


def _build_prompt(email: dict, thread: list[dict], open_tasks: list[dict]) -> str:
    # Earlier messages in the thread (excluding the new one), newest last, capped
    earlier = [m for m in thread if m.get("uid") != email.get("uid")][-(MAX_THREAD_MSGS - 1):]

    tasks = [
        {"id": t["id"], "title": t["title"], "deadline": t["deadline"], "thread_id": t["thread_id"]}
        for t in open_tasks[:MAX_OPEN_TASKS]
    ]

    parts = [f"Current time: {datetime.now().astimezone().isoformat(timespec='minutes')}"]
    parts.append("User's open tasks:\n" + (json.dumps(tasks, indent=1) if tasks else "(none)"))
    if earlier:
        parts.append("Earlier messages in this thread:\n\n" + "\n\n---\n\n".join(_fmt_msg(m) for m in earlier))
    parts.append(f"NEW EMAIL (thread_id {email.get('thread_id')}) - triage this one:\n\n{_fmt_msg(email)}")
    return "\n\n=====\n\n".join(parts)


async def gemini_generate(contents, config, prefer: str | None = None):
    """Call Gemini, falling back to the next model on overload / rate limit / missing model.
    Returns (response, model_used) so a multi-step agent loop can stick to one model."""
    from google.genai import errors

    import asyncio
    import httpx

    models = list(dict.fromkeys([prefer or MODEL, MODEL, *GEMINI_FALLBACKS]))
    last: Exception | None = None
    for attempt in range(2):                      # two passes over the whole chain
        for m in models:
            try:
                resp = await gemini_client().aio.models.generate_content(model=m, contents=contents, config=config)
                return resp, m
            except errors.APIError as e:
                if e.code not in _RETRY_CODES:
                    raise
                log.warning("Gemini %s unavailable (%s) - trying next model", m, e.code)
                last = e
            except (httpx.TimeoutException, httpx.TransportError) as e:
                log.warning("Gemini %s timed out / network error - trying next model", m)
                last = e
        if attempt == 0:
            await asyncio.sleep(3)
    raise last


async def triage(email: dict, thread: list[dict], open_tasks: list[dict]) -> TriageResult:
    """Classify one email. Raises on API failure so the caller can mark the email as 'error'."""
    if PROVIDER == "gemini":
        return await _triage_gemini(email, thread, open_tasks)
    return await _triage_anthropic(email, thread, open_tasks)


async def _triage_gemini(email: dict, thread: list[dict], open_tasks: list[dict]) -> TriageResult:
    from google.genai import types

    response, used = await gemini_generate(
        _build_prompt(email, thread, open_tasks),
        types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=TriageResult,     # JSON mode constrained to our schema
            temperature=0.1,
        ),
    )
    u = response.usage_metadata
    if u:
        log.info("Triage uid=%s  model=%s tokens in=%s out=%s", email.get("uid"), used,
                 u.prompt_token_count, u.candidates_token_count)
    if isinstance(response.parsed, TriageResult):
        return response.parsed
    if not response.text:
        raise RuntimeError(f"Triage got no output for uid {email.get('uid')} ({response.prompt_feedback})")
    return TriageResult.model_validate_json(response.text)   # validate ourselves as a fallback


async def _triage_anthropic(email: dict, thread: list[dict], open_tasks: list[dict]) -> TriageResult:
    response = await anthropic_client().messages.parse(
        model=MODEL,
        max_tokens=4000,
        output_config={"effort": TRIAGE_EFFORT},
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": _build_prompt(email, thread, open_tasks)}],
        output_format=TriageResult,
    )
    if response.stop_reason == "refusal":
        raise RuntimeError(f"Triage refused for uid {email.get('uid')}")

    u = response.usage
    log.info("Triage uid=%s  tokens in=%s out=%s", email.get("uid"), u.input_tokens, u.output_tokens)
    return response.parsed_output
