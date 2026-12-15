"""
Background watcher: polls the mailbox through MCP and hands each new,
relevant email to a callback. No LLM calls happen here - if nothing is new,
a poll costs one cheap IMAP header fetch and zero tokens.
"""

import asyncio
import logging
import os
import re
from typing import Awaitable, Callable

from . import db
from .mcp_client import EmailMCP

log = logging.getLogger("watcher")

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "30"))

# Cheap rule-based filter before any LLM sees an email
SKIP_SENDER = re.compile(r"no-?reply|newsletter|notifications?@|mailer-daemon|digest@", re.I)

OnNewEmail = Callable[[dict], Awaitable[None]]


def should_skip(email: dict) -> str | None:
    if email.get("is_from_me"):
        return "sent by me"
    if SKIP_SENDER.search(email.get("from", "")):
        return "automated sender"
    return None


async def _baseline(mcp: EmailMCP) -> None:
    """First ever run: remember where the mailbox is now, so we don't alert on old mail."""
    res = await mcp.call("list_new_emails", {"since_uid": 0, "limit": 1})
    db.set_kv("last_uid", res["last_uid"])
    log.info("Baseline set at uid %s - watching for new mail", res["last_uid"])


async def poll_once(mcp: EmailMCP, on_new_email: OnNewEmail) -> int:
    if db.get_kv("last_uid") is None:
        await _baseline(mcp)
        return 0

    since = int(db.get_kv("last_uid"))
    res = await mcp.call("list_new_emails", {"since_uid": since, "limit": 25})

    for email in res["emails"]:
        db.save_email(email)
        reason = should_skip(email)
        if reason:
            db.set_email_status(email["uid"], "skipped")
            log.info("Skipped uid %s (%s): %s", email["uid"], reason, email["subject"])
            continue
        try:
            await on_new_email(email)
            db.set_email_status(email["uid"], "triaged")
        except Exception:
            db.set_email_status(email["uid"], "error")
            log.exception("Handler failed for uid %s", email["uid"])

    db.set_kv("last_uid", res["last_uid"])
    return len(res["emails"])


async def run_watcher(mcp: EmailMCP, on_new_email: OnNewEmail) -> None:
    log.info("Watcher started (every %ss)", POLL_SECONDS)
    while True:
        try:
            n = await poll_once(mcp, on_new_email)
            if n:
                log.info("Processed %d new email(s)", n)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Never let one failed poll kill the loop
            log.warning("Poll failed: %s", e)
        await asyncio.sleep(POLL_SECONDS)
