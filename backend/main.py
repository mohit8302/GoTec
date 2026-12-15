"""
FastAPI app. Run from the project root:

    python -m backend.main

(Don't use `uvicorn --reload` on Windows - the reloader can break subprocess
support, which the MCP stdio connection needs.)
"""

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import uvicorn
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")   # before modules that read env

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from . import db  # noqa: E402
from .agent import ChatAgent, safe_reply  # noqa: E402
from .mcp_client import EmailMCP, ToolCallError  # noqa: E402
from .realtime import hub  # noqa: E402
from .reminders import run_reminders  # noqa: E402
from .triage import process_email  # noqa: E402
from .watcher import run_watcher  # noqa: E402

for _s in (sys.stdout, sys.stderr):   # Windows consoles default to cp1252, which can't print emoji
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("main")

email_mcp = EmailMCP()
agent = ChatAgent(email_mcp)
_chat_lock = asyncio.Lock()   # one agent run at a time - it's a single chat session


async def handle_new_email(email: dict) -> None:
    log.info("📬 NEW EMAIL  uid=%s  from=%s  subject=%r", email["uid"], email["from"], email["subject"])
    await process_email(email_mcp, email)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    await email_mcp.start()
    if not db.recent_chat(1):
        db.add_chat_message("assistant", "👋 Hi! I'm watching your inbox. I'll tell you when something "
                            "needs your attention - or ask me anything about your email.")
    tasks = [asyncio.create_task(run_watcher(email_mcp, handle_new_email)),
             asyncio.create_task(run_reminders())]
    yield
    for t in tasks:
        t.cancel()
    await email_mcp.stop()


app = FastAPI(title="GoTec Proactive Assistant", lifespan=lifespan)


# ---------- REST

@app.get("/api/health")
async def health():
    return {"mcp_connected": email_mcp.connected, "last_uid": db.get_kv("last_uid"),
            "open_tasks": len(db.open_tasks())}


@app.get("/api/messages")
async def messages():
    return db.recent_chat(100)


@app.get("/api/tasks")
async def tasks():
    return db.open_tasks()


class ChatIn(BaseModel):
    text: str


@app.post("/api/chat")
async def chat(body: ChatIn):
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Empty message")
    await hub.post("user", text)
    async with _chat_lock:
        await hub.typing(True)
        try:
            answer = await safe_reply(agent)
        finally:
            await hub.typing(False)
    await hub.post("assistant", answer)
    return {"ok": True}


class TaskStatusIn(BaseModel):
    status: Literal["done", "dismissed", "open"]


@app.post("/api/tasks/{task_id}/status")
async def task_status(task_id: int, body: TaskStatusIn):
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(404, "No such task")
    db.set_task_status(task_id, body.status)
    label = {"done": "✅ Marked done", "dismissed": "🙈 Dismissed - I won't alert on this again",
             "open": "↩️ Reopened"}[body.status]
    await hub.post("assistant", f"{label}: **{task['title']}**", kind="update", meta={"task_id": task_id})
    await hub.push_tasks()
    return {"ok": True}


class ActionIn(BaseModel):
    decision: Literal["send", "save_draft", "cancel"]


@app.post("/api/messages/{msg_id}/action")
async def draft_action(msg_id: int, body: ActionIn):
    """The ONLY path that sends email or writes to Gmail - triggered by the user's click."""
    msg = db.get_chat_message(msg_id)
    if not msg or msg["kind"] != "draft":
        raise HTTPException(404, "No such draft")
    meta = msg["meta"]
    if meta.get("state") != "pending":
        raise HTTPException(409, f"Draft already {meta.get('state')}")   # no double-send
    draft = meta["draft"]

    if body.decision == "cancel":
        meta["state"] = "cancelled"
        await hub.push_update(db.update_chat_meta(msg_id, meta))
        return {"ok": True}

    tool = "send_email" if body.decision == "send" else "create_draft"
    args = {k: draft[k] for k in ("to", "subject", "body")}
    if draft.get("reply_to_uid"):
        args["reply_to_uid"] = draft["reply_to_uid"]
    try:
        await email_mcp.call(tool, args)
    except ToolCallError as e:
        await hub.post("assistant", f"⚠️ Couldn't {'send' if tool == 'send_email' else 'save'} the email: {e}. "
                       "The draft is still here - try again.", kind="update")
        raise HTTPException(502, str(e))

    meta["state"] = "sent" if body.decision == "send" else "saved"
    await hub.push_update(db.update_chat_meta(msg_id, meta))

    if body.decision == "send" and draft.get("task_id") and db.get_task(draft["task_id"]):
        db.set_task_status(draft["task_id"], "done")
        await hub.post("assistant", f"📤 Sent to {draft['to']} and marked "
                       f"**{db.get_task(draft['task_id'])['title']}** done.", kind="update")
        await hub.push_tasks()
    return {"ok": True}


# ---------- WebSocket: server -> page push

@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await hub.connect(websocket)
    try:
        await websocket.send_json({"type": "tasks", "tasks": db.open_tasks()})
        while True:
            await websocket.receive_text()   # keepalive; the page sends via REST
    except WebSocketDisconnect:
        pass
    finally:
        hub.disconnect(websocket)


# Serve the built React app (frontend/dist) if present - one process for the demo
DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if DIST.exists():
    app.mount("/", StaticFiles(directory=DIST, html=True), name="frontend")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
