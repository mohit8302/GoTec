"""
Step 1: turn a new email into a task + a proactive chat alert.

Flow:  new email -> fetch thread (related emails) -> LLM triage -> rules -> DB + alert

The LLM only *suggests*. These rules decide, so we never create duplicate
tasks or re-alert on something the user already dismissed.
"""

import logging

from . import db
from .llm import triage
from .mcp_client import EmailMCP, ToolCallError
from .realtime import hub

log = logging.getLogger("triage")


async def _get_thread(mcp: EmailMCP, email: dict) -> list[dict]:
    """Related emails for context. If this fails we still triage the single email."""
    try:
        if email.get("thread_id"):
            return await mcp.call("get_thread", {"thread_id": email["thread_id"]})
        return [await mcp.call("get_email", {"uid": email["uid"]})]
    except ToolCallError as e:
        log.warning("Could not fetch thread for uid %s: %s", email["uid"], e)
        return []


async def _alert(text: str, task_id: int, kind: str = "alert") -> dict:
    """Save an assistant message and push it live to the chat page, unprompted."""
    log.info("🔔 %s", text.splitlines()[0])
    msg = await hub.post("assistant", text, kind=kind, meta={"task_id": task_id})
    await hub.push_tasks()
    return msg


def _fmt_task(title, summary, deadline, priority, action) -> str:
    lines = [f"**{title}**", summary]
    if deadline:
        lines.append(f"⏰ Due: {deadline}")
    lines.append(f"Priority: {priority}")
    if action:
        lines.append(f"💡 I can help: {action}")
    return "\n".join(lines)


async def process_email(mcp: EmailMCP, email: dict) -> None:
    thread = await _get_thread(mcp, email)
    # The new email's full body comes from the thread; fall back to header-only info
    full = next((m for m in thread if m.get("uid") == email["uid"]), email)

    # Tasks the LLM may link this email to: all open ones, plus any task on this
    # same thread (even done/dismissed, so a reply on a dismissed thread stays quiet)
    open_tasks = db.open_tasks()
    thread_tasks = db.tasks_for_thread(email["thread_id"]) if email.get("thread_id") else []

    result = await triage(full, thread, open_tasks)
    log.info("uid=%s actionable=%s existing=%s resolves=%s",
             email["uid"], result.actionable, result.existing_task_id, result.resolves_task)

    # ---- Rule 1: never trust an ID the LLM made up - it must be one we showed it
    existing = None
    if result.existing_task_id is not None:
        existing = next((t for t in open_tasks if t["id"] == result.existing_task_id), None)
    # Same thread as an open task? Treat it as that task even if the LLM missed the link.
    if existing is None:
        existing = next((t for t in thread_tasks if t["status"] == "open"), None)

    # ---- Rule 2: email closes an open task
    if existing and result.resolves_task:
        db.set_task_status(existing["id"], "done")
        await _alert(f"✅ Looks like **{existing['title']}** is taken care of - "
               f"{result.summary}\nI've marked it done.", existing["id"], kind="update")
        return

    # ---- Rule 3: follow-up on an open task -> update it, don't create a duplicate
    if existing:
        db.update_task(existing["id"], summary=result.summary, deadline=result.deadline,
                       priority=result.priority, suggested_action=result.suggested_action,
                       add_uid=email["uid"])
        changed = result.deadline and result.deadline != existing["deadline"]
        head = "📅 Deadline changed" if changed else "🔁 Follow-up"
        await _alert(f"{head} on **{existing['title']}**\n{result.summary}"
               + (f"\n⏰ Now due: {result.deadline}" if changed else ""), existing["id"], kind="update")
        return

    # ---- Rule 4: user already closed/dismissed this thread's task -> stay quiet
    if any(t["status"] in ("done", "dismissed") for t in thread_tasks):
        log.info("uid=%s is on a thread the user already closed - no alert", email["uid"])
        return

    # ---- Rule 5: brand-new actionable request
    if result.actionable:
        task_id = db.create_task(email.get("thread_id"), [email["uid"]], result.title,
                                 result.summary, result.deadline, result.priority,
                                 result.suggested_action)
        await _alert("📬 New action needed\n" + _fmt_task(result.title, result.summary, result.deadline,
                                                   result.priority, result.suggested_action), task_id)
        return

    log.info("uid=%s not actionable - no alert", email["uid"])
