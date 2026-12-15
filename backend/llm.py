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

import anthropic
from pydantic import BaseModel, Field

log = logging.getLogger("llm")

MODEL = os.getenv("LLM_MODEL", "claude-opus-5-5")
TRIAGE_EFFORT = os.getenv("TRIAGE_EFFORT", "low")   # triage is simple: low effort = fast + cheap

MAX_THREAD_MSGS = 6      # only the latest messages of a thread go to the LLM
MAX_CHARS_PER_MSG = 1200
MAX_OPEN_TASKS = 20

# Reads ANTHROPIC_API_KEY from env/.env, or an `ant auth login` profile
_client = anthropic.AsyncAnthropic()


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


async def triage(email: dict, thread: list[dict], open_tasks: list[dict]) -> TriageResult:
    """Classify one email. Raises on API failure so the caller can mark the email as 'error'."""
    response = await _client.messages.parse(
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
