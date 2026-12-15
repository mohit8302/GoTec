"""
MCP client: keeps one long-lived connection to our email MCP server
(launched as a subprocess over stdio) and reconnects automatically if it dies.

Usage:
    email_mcp = EmailMCP()
    await email_mcp.start()
    result = await email_mcp.call("list_new_emails", {"since_uid": 0})
"""

import asyncio
import json
import logging
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

log = logging.getLogger("mcp_client")

SERVER_SCRIPT = Path(__file__).resolve().parent.parent / "mcp_server" / "server.py"


class ToolCallError(Exception):
    """The tool ran but reported an error (bad args, IMAP failure, ...)."""


class EmailMCP:
    def __init__(self) -> None:
        self._params = StdioServerParameters(command=sys.executable, args=[str(SERVER_SCRIPT)])
        self._client: Client | None = None
        self._ready = asyncio.Event()
        self._restart = asyncio.Event()
        self._stopping = False
        self._task: asyncio.Task | None = None

    @property
    def connected(self) -> bool:
        return self._ready.is_set()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="mcp-connection")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=20)
        except asyncio.TimeoutError:
            log.warning("MCP server not ready yet - will keep retrying in background")

    async def stop(self) -> None:
        self._stopping = True
        self._request_restart()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except Exception:
                self._task.cancel()

    def _request_restart(self) -> None:
        self._ready.clear()
        self._restart.set()

    async def _run(self) -> None:
        """Owns the connection. The MCP context must be opened and closed in the same task,
        so this task holds it and other code just uses self._client."""
        backoff = 1
        while not self._stopping:
            try:
                async with Client(self._params) as client:
                    self._client = client
                    self._ready.set()
                    backoff = 1
                    log.info("Connected to email MCP server")
                    await self._restart.wait()
            except Exception as e:
                log.warning("MCP connection error: %s", e)
            finally:
                self._client = None
                self._ready.clear()
                self._restart.clear()
            if not self._stopping:
                log.info("Reconnecting to MCP server in %ss", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def call(self, tool: str, args: dict | None = None,
                   timeout: float = 60, retries: int = 2):
        """Call a tool and return parsed JSON. Retries on connection problems,
        raises ToolCallError immediately on tool-reported errors."""
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=20)
                result = await asyncio.wait_for(self._client.call_tool(tool, args or {}), timeout)
            except Exception as e:  # timeout, broken pipe, server crashed...
                last_err = e
                log.warning("MCP call %s failed (attempt %d): %r", tool, attempt + 1, e)
                self._request_restart()
                await asyncio.sleep(1 + attempt)
                continue

            if result.is_error:
                msg = " ".join(getattr(c, "text", "") for c in result.content)
                raise ToolCallError(msg or f"{tool} failed")
            return _parse(result)

        raise ToolCallError(f"{tool} failed after {retries + 1} attempts: {last_err!r}")


def _parse(result):
    """MCP v2 returns dicts as JSON text and lists as structured_content={'result': [...]}."""
    sc = result.structured_content
    if sc is not None:
        return sc["result"] if set(sc.keys()) == {"result"} else sc
    texts = [c.text for c in result.content if getattr(c, "text", None) is not None]
    parsed = []
    for t in texts:
        try:
            parsed.append(json.loads(t))
        except json.JSONDecodeError:
            parsed.append(t)
    return parsed[0] if len(parsed) == 1 else parsed
