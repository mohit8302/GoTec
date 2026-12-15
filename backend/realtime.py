"""
WebSocket hub: lets the *server* push to the chat page without the user asking.
This is what makes alerts proactive - triage and reminders call broadcast().
"""

import logging

from fastapi import WebSocket

from . import db

log = logging.getLogger("realtime")


class Hub:
    def __init__(self) -> None:
        self._sockets: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._sockets.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._sockets.discard(ws)

    async def broadcast(self, event: dict) -> None:
        dead = []
        for ws in list(self._sockets):
            try:
                await ws.send_json(event)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._sockets.discard(ws)

    # ---- helpers used across the backend

    async def post(self, role: str, content: str, kind: str = "text", meta: dict | None = None) -> dict:
        """Save a chat message and push it to every open page."""
        msg = db.add_chat_message(role, content, kind=kind, meta=meta)
        await self.broadcast({"type": "message", "message": msg})
        return msg

    async def push_update(self, msg: dict) -> None:
        await self.broadcast({"type": "message_update", "message": msg})

    async def push_tasks(self) -> None:
        await self.broadcast({"type": "tasks", "tasks": db.open_tasks()})

    async def typing(self, on: bool) -> None:
        await self.broadcast({"type": "typing", "on": on})


hub = Hub()
