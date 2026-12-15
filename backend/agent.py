"""
Chat agent: answers the user with a manual tool-use loop.

  user msg -> LLM -> (tool calls -> results -> LLM)* -> reply

Safety by design: the model has NO tool that sends email or writes to Gmail.
`propose_email` only creates a draft card in the chat; the email is sent (or
saved as a Gmail draft) only when the user clicks a button, which hits
POST /api/messages/{id}/action. Approval is enforced by code, not by prompt.
"""

import json
import logging
from datetime import datetime

from . import db
from .llm import MODEL, PROVIDER, anthropic_client, gemini_generate
from .mcp_client import EmailMCP, ToolCallError
from .realtime import hub

log = logging.getLogger("agent")

CHAT_EFFORT = "medium"
HISTORY_MESSAGES = 20          # context window = last N chat messages + open tasks
MAX_TOOL_ROUNDS = 8            # hard stop so a confused loop can't burn tokens
MAX_TOOL_RESULT_CHARS = 6000

SYSTEM_PROMPT = """You are a proactive personal email assistant inside a single chat. \
You watch the user's inbox in the background; your earlier alerts and reminders appear in \
the conversation as assistant messages. Help the user understand and act on their email.

How to work:
- Use tools to look things up instead of guessing. search_emails uses Gmail syntax \
(from:, to:, subject:, newer_than:7d, has:attachment). get_thread shows a whole conversation.
- When the user says a task is done, handled, or not needed, call update_task with \
status "done" or "dismissed" - dismissed tasks never alert again.
- To reply or follow up, call propose_email. It does NOT send: it shows the user a draft \
with Send / Save to Gmail drafts / Cancel buttons. Never claim an email was sent - tell the \
user it is ready for their approval. Use reply_to_uid when replying so it threads correctly.
- Connect information across emails and tasks, and mention deadlines and priorities.
- Be concise and friendly. Use short paragraphs or bullets; **bold** key items."""

TOOLS = [
    {
        "name": "search_emails",
        "description": "Search the mailbox with Gmail search syntax. Returns header summaries (uid, thread_id, from, subject, date), newest first.",
        "input_schema": {"type": "object", "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "description": "Max results, default 10"}},
            "required": ["query"]},
    },
    {
        "name": "get_email",
        "description": "Full content of one email by uid.",
        "input_schema": {"type": "object", "properties": {"uid": {"type": "integer"}}, "required": ["uid"]},
    },
    {
        "name": "get_thread",
        "description": "Every message in a thread (thread_id from other tools), oldest first.",
        "input_schema": {"type": "object", "properties": {"thread_id": {"type": "string"}}, "required": ["thread_id"]},
    },
    {
        "name": "list_tasks",
        "description": "Tasks the assistant is tracking. status: open (default), done, dismissed or all.",
        "input_schema": {"type": "object", "properties": {
            "status": {"type": "string", "enum": ["open", "done", "dismissed", "all"]}}},
    },
    {
        "name": "update_task",
        "description": "Mark a task done or dismissed (or reopen it).",
        "input_schema": {"type": "object", "properties": {
            "task_id": {"type": "integer"},
            "status": {"type": "string", "enum": ["done", "dismissed", "open"]}},
            "required": ["task_id", "status"]},
    },
    {
        "name": "propose_email",
        "description": "Prepare an email or reply for the user to approve. Does not send anything.",
        "input_schema": {"type": "object", "properties": {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string", "description": "Plain-text body, signed off naturally."},
            "reply_to_uid": {"type": "integer", "description": "uid of the email being replied to, if any"},
            "task_id": {"type": "integer", "description": "Task this email completes, if any"}},
            "required": ["to", "subject", "body"]},
    },
]


class ChatAgent:
    def __init__(self, mcp: EmailMCP) -> None:
        self.mcp = mcp

    # ---------- tools

    async def _run_tool(self, name: str, args: dict) -> object:
        if name == "search_emails":
            return await self.mcp.call("search_emails", {"query": args["query"], "limit": min(args.get("limit", 10), 20)})
        if name == "get_email":
            return await self.mcp.call("get_email", {"uid": args["uid"]})
        if name == "get_thread":
            return await self.mcp.call("get_thread", {"thread_id": str(args["thread_id"])})
        if name == "list_tasks":
            status = args.get("status", "open")
            rows = db.conn().execute(
                "SELECT id, title, summary, deadline, priority, status, thread_id FROM tasks"
                + ("" if status == "all" else " WHERE status = ?") + " ORDER BY id DESC LIMIT 30",
                () if status == "all" else (status,)).fetchall()
            return [dict(r) for r in rows]
        if name == "update_task":
            task = db.get_task(args["task_id"])
            if not task:
                raise ValueError(f"No task {args['task_id']}")
            db.set_task_status(task["id"], args["status"])
            await hub.push_tasks()
            return {"ok": True, "task": task["title"], "status": args["status"]}
        if name == "propose_email":
            draft = {k: args.get(k) for k in ("to", "subject", "body", "reply_to_uid", "task_id")}
            msg = await hub.post("assistant", f"Draft to {draft['to']}: {draft['subject']}", kind="draft",
                                 meta={"draft": draft, "state": "pending", "task_id": draft.get("task_id")})
            return {"status": "shown_to_user_for_approval", "message_id": msg["id"]}
        raise ValueError(f"Unknown tool {name}")

    # ---------- context

    def _system(self) -> list[dict]:
        tasks = [{k: t[k] for k in ("id", "title", "deadline", "priority", "thread_id")} for t in db.open_tasks()[:20]]
        live = (f"Current time: {datetime.now().astimezone().isoformat(timespec='minutes')}\n"
                f"Open tasks: {json.dumps(tasks) if tasks else 'none'}")
        # Stable part first (cacheable), changing part last
        return [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": live}]

    def _history(self) -> list[dict]:
        msgs = []
        for m in db.recent_chat(HISTORY_MESSAGES):
            text = m["content"]
            if m["kind"] == "draft":
                d = m["meta"].get("draft", {})
                text = f"[Draft card, state={m['meta'].get('state')}] To: {d.get('to')} | Subject: {d.get('subject')}\n{d.get('body')}"
            elif m["kind"] != "text":
                text = f"[{m['kind']}] {text}"
            msgs.append({"role": m["role"], "content": text})
        if msgs and msgs[0]["role"] != "user":
            msgs.insert(0, {"role": "user", "content": "(start of conversation)"})
        return msgs

    # ---------- main loop

    async def _tool_result(self, name: str, args: dict) -> tuple[object, bool]:
        """Run a tool; on failure return the error to the model so it can recover or explain."""
        log.info("tool %s %s", name, json.dumps(args, default=str)[:200])
        try:
            return await self._run_tool(name, args), False
        except (ToolCallError, ValueError, KeyError, TypeError) as e:
            return f"Error: {e}", True

    async def reply(self) -> str:
        """Run the agent on the current chat history (the user's message is already saved)."""
        if PROVIDER == "gemini":
            return await self._reply_gemini()
        return await self._reply_anthropic()

    # ---------- Gemini loop

    async def _reply_gemini(self) -> str:
        from google.genai import types

        system = self._system()
        config = types.GenerateContentConfig(
            system_instruction="\n\n".join(b["text"] for b in system),
            tools=[types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t["name"], description=t["description"],
                                          parameters_json_schema=t["input_schema"]) for t in TOOLS])],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),  # we run tools ourselves
        )
        contents: list = []
        for m in self._history():   # Gemini roles: user / model; merge same-role neighbours
            role = "model" if m["role"] == "assistant" else "user"
            if contents and contents[-1].role == role:
                contents[-1].parts.append(types.Part.from_text(text=m["content"]))
            else:
                contents.append(types.Content(role=role, parts=[types.Part.from_text(text=m["content"])]))

        model = None
        for _ in range(MAX_TOOL_ROUNDS):
            # Fallback on overload; once a model answers, stick with it for this reply
            response, model = await gemini_generate(contents, config, prefer=model)
            if not response.candidates or not response.candidates[0].content:
                return "Sorry, I couldn't produce an answer for that one."
            calls = response.function_calls or []
            if not calls:
                return (response.text or "").strip() or "Done."

            contents.append(response.candidates[0].content)   # keep the model's turn (incl. call ids)
            parts = []
            for fc in calls:
                out, is_error = await self._tool_result(fc.name, dict(fc.args or {}))
                payload = ({"error": out} if is_error
                           else {"result": json.dumps(out, default=str)[:MAX_TOOL_RESULT_CHARS]})
                parts.append(types.Part.from_function_response(name=fc.name, response=payload, id=fc.id))
            contents.append(types.Content(role="user", parts=parts))   # all results in ONE turn

        return "I hit my step limit while working on that - could you narrow it down?"

    # ---------- Claude loop

    async def _reply_anthropic(self) -> str:
        messages = self._history()
        for _ in range(MAX_TOOL_ROUNDS):
            response = await anthropic_client().messages.create(
                model=MODEL, max_tokens=8000, output_config={"effort": CHAT_EFFORT},
                system=self._system(), tools=TOOLS, messages=messages,
            )
            if response.stop_reason == "refusal":
                return "Sorry, I can't help with that one."
            # Keep the full content (incl. thinking blocks) for the next round
            messages.append({"role": "assistant", "content": response.content})

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not tool_uses:
                return "".join(b.text for b in response.content if b.type == "text").strip() or "Done."

            results = []
            for tu in tool_uses:
                out, is_error = await self._tool_result(tu.name, tu.input)
                content = out if is_error else json.dumps(out, default=str)[:MAX_TOOL_RESULT_CHARS]
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": content, "is_error": is_error})
            messages.append({"role": "user", "content": results})   # all results in ONE message

        return "I hit my step limit while working on that - could you narrow it down?"


async def safe_reply(agent: ChatAgent) -> str:
    """Turn LLM/API failures into a friendly chat message instead of a crash."""
    try:
        return await agent.reply()
    except Exception as e:
        log.exception("LLM error")
        status = getattr(e, "status_code", None) or getattr(e, "code", None)
        if status == 429:
            return "⚠️ I'm being rate limited by the AI service. Please try again in a minute."
        if status == 400 and "credit" in str(e).lower():
            return "⚠️ The AI account has no credit left."
        if status:
            return f"⚠️ AI service error ({status}). Please try again."
        return "⚠️ I can't reach the AI service right now. Please try again in a moment."
