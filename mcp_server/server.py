"""
Email MCP server (Gmail over IMAP/SMTP with an app password).

Tools:
  list_new_emails  - poll for messages newer than a UID (used by the background watcher)
  get_email        - full content of one message
  search_emails    - Gmail search syntax (from:, subject:, newer_than:, ...)
  get_thread       - every message in a Gmail thread, oldest first
  create_draft     - save a draft into Gmail's Drafts folder
  send_email       - send via SMTP (the backend only calls this after user approval)

All tools work on Gmail's "All Mail" folder so UIDs are consistent across
inbox, sent and archived mail.

Test:  python scripts/test_mcp.py
"""

import email
import imaplib
import os
import re
import smtplib
import time
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

ADDRESS = os.environ["EMAIL_ADDRESS"]
PASSWORD = os.environ["EMAIL_APP_PASSWORD"]
IMAP_HOST = os.getenv("IMAP_HOST", "imap.gmail.com")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))

MAX_BODY_CHARS = 4000        # cap per email to keep LLM token usage down
MAX_THREAD_BODY_CHARS = 1500  # smaller cap per message when returning a thread

mcp = MCPServer("email")

_folder_cache: dict[str, str] = {}


# ---------------------------------------------------------------- helpers

def _connect() -> imaplib.IMAP4_SSL:
    """Open an IMAP connection with retry + backoff. Never logs credentials."""
    last_err = None
    for attempt in range(3):
        try:
            conn = imaplib.IMAP4_SSL(IMAP_HOST, timeout=20)
            conn.login(ADDRESS, PASSWORD)
            return conn
        except imaplib.IMAP4.error as e:
            # Auth errors won't fix themselves by retrying
            raise ToolError("IMAP login failed - check EMAIL_ADDRESS / EMAIL_APP_PASSWORD") from e
        except OSError as e:
            last_err = e
            time.sleep(2 ** attempt)
    raise ToolError(f"Could not reach mail server after 3 attempts: {last_err}")


def _special_folder(conn, flag: str) -> str:
    """Find Gmail folders by flag (\\All, \\Drafts) so it works in any UI language."""
    if flag in _folder_cache:
        return _folder_cache[flag]
    _, data = conn.list()
    for raw in data:
        line = raw.decode(errors="replace")
        if flag in line:
            m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
            _folder_cache[flag] = m.group(1)
            return _folder_cache[flag]
    raise ToolError(f"Mailbox with flag {flag} not found")


def _open_all_mail(conn, readonly: bool = True):
    conn.select(f'"{_special_folder(conn, chr(92) + "All")}"', readonly=readonly)


def _dec(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return str(value).strip()


def _iso_date(value) -> str:
    try:
        return parsedate_to_datetime(value).isoformat()
    except Exception:
        return value or ""


def _clean_body(msg, limit: int) -> str:
    """Plain-text body, quoted replies removed, truncated."""
    plain, html = None, None
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_maintype() == "multipart":
            continue
        if "attachment" in (part.get("Content-Disposition") or "").lower():
            continue
        try:
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            continue
        if part.get_content_type() == "text/plain" and plain is None:
            plain = text
        elif part.get_content_type() == "text/html" and html is None:
            html = text

    if plain is None and html:
        plain = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        plain = re.sub(r"<br\s*/?>|</p>", "\n", plain, flags=re.I)
        plain = re.sub(r"<[^>]+>", " ", plain)

    text = (plain or "").replace("\r\n", "\n")
    # Drop quoted history - related messages are fetched separately via get_thread
    text = re.split(r"\nOn [^\n]{0,200}(?:\n[^\n]{0,200})?wrote:\s*\n", text)[0]
    text = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(">"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:limit] + (" …[truncated]" if len(text) > limit else "")


def _meta(item_header: bytes) -> dict:
    meta = item_header.decode(errors="replace")
    uid = re.search(r"UID (\d+)", meta)
    thr = re.search(r"X-GM-THRID (\d+)", meta)
    return {"uid": int(uid.group(1)) if uid else None,
            "thread_id": thr.group(1) if thr else None}


def _summary(item) -> dict:
    hdr = email.message_from_bytes(item[1])
    sender = _dec(hdr["From"])
    return {
        **_meta(item[0]),
        "from": sender,
        "to": _dec(hdr["To"]),
        "subject": _dec(hdr["Subject"]),
        "date": _iso_date(hdr["Date"]),
        "message_id": (hdr.get("Message-ID") or "").strip(),
        "is_from_me": parseaddr(sender)[1].lower() == ADDRESS.lower(),
    }


def _fetch_summaries(conn, uids: list[str]) -> list[dict]:
    if not uids:
        return []
    _, data = conn.uid(
        "FETCH", ",".join(uids),
        "(UID X-GM-THRID BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])",
    )
    return [_summary(i) for i in data if isinstance(i, tuple)]


def _fetch_full(conn, uids: list[str], limit: int) -> list[dict]:
    if not uids:
        return []
    _, data = conn.uid("FETCH", ",".join(uids), "(UID X-GM-THRID BODY.PEEK[])")
    out = []
    for item in data:
        if not isinstance(item, tuple):
            continue
        msg = email.message_from_bytes(item[1])
        sender = _dec(msg["From"])
        out.append({
            **_meta(item[0]),
            "from": sender,
            "to": _dec(msg["To"]),
            "cc": _dec(msg["Cc"]),
            "subject": _dec(msg["Subject"]),
            "date": _iso_date(msg["Date"]),
            "message_id": (msg.get("Message-ID") or "").strip(),
            "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
            "references": (msg.get("References") or "").strip(),
            "is_from_me": parseaddr(sender)[1].lower() == ADDRESS.lower(),
            "body": _clean_body(msg, limit),
        })
    return out


def _build_message(to: str, subject: str, body: str, reply_to_uid: int | None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = ADDRESS
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()

    if reply_to_uid:
        conn = _connect()
        try:
            _open_all_mail(conn)
            orig = _fetch_full(conn, [str(reply_to_uid)], 100)
        finally:
            conn.logout()
        if orig:
            o = orig[0]
            if not subject:
                subject = o["subject"]
            if not subject.lower().startswith("re:"):
                subject = "Re: " + subject
            msg["In-Reply-To"] = o["message_id"]
            msg["References"] = f'{o["references"]} {o["message_id"]}'.strip()

    msg["Subject"] = subject
    msg.set_content(body)
    return msg


# ---------------------------------------------------------------- tools

@mcp.tool()
def list_new_emails(since_uid: int = 0, limit: int = 20) -> dict:
    """List emails newer than `since_uid` (headers only, cheap).
    Pass since_uid=0 to get the latest `limit` emails and a starting UID.
    Returns {"emails": [...oldest first], "last_uid": int}."""
    conn = _connect()
    try:
        _open_all_mail(conn)
        _, data = conn.uid("SEARCH", None, f"UID {since_uid + 1}:*")
        uids = [u for u in data[0].decode().split() if int(u) > since_uid]  # "N:*" quirk
        uids = uids[-limit:]
        emails = sorted(_fetch_summaries(conn, uids), key=lambda e: e["uid"] or 0)
        last_uid = max([e["uid"] for e in emails] + [since_uid])
        return {"emails": emails, "last_uid": last_uid}
    finally:
        conn.logout()


@mcp.tool()
def get_email(uid: int) -> dict:
    """Get one email's full content (body is plain text, quoted history removed)."""
    conn = _connect()
    try:
        _open_all_mail(conn)
        result = _fetch_full(conn, [str(uid)], MAX_BODY_CHARS)
        if not result:
            raise ToolError(f"No email with uid {uid}")
        return result[0]
    finally:
        conn.logout()


@mcp.tool()
def search_emails(query: str, limit: int = 10) -> list[dict]:
    """Search mail with Gmail syntax, e.g. 'from:alice subject:invoice newer_than:30d'.
    Returns header summaries, newest first."""
    conn = _connect()
    try:
        _open_all_mail(conn)
        q = query.replace("\\", "").replace('"', "")
        _, data = conn.uid("SEARCH", "X-GM-RAW", f'"{q}"')
        uids = data[0].decode().split()[-limit:]
        return sorted(_fetch_summaries(conn, uids), key=lambda e: e["uid"] or 0, reverse=True)
    finally:
        conn.logout()


@mcp.tool()
def get_thread(thread_id: str) -> list[dict]:
    """Get every message in a Gmail thread (thread_id from other tools), oldest first."""
    if not thread_id.isdigit():
        raise ToolError("thread_id must be numeric")
    conn = _connect()
    try:
        _open_all_mail(conn)
        _, data = conn.uid("SEARCH", "X-GM-THRID", thread_id)
        uids = data[0].decode().split()[-15:]
        return sorted(_fetch_full(conn, uids, MAX_THREAD_BODY_CHARS), key=lambda e: e["uid"] or 0)
    finally:
        conn.logout()


@mcp.tool()
def create_draft(to: str, subject: str, body: str, reply_to_uid: int | None = None) -> dict:
    """Save a draft in Gmail's Drafts folder. Does NOT send anything.
    Set reply_to_uid to thread it as a reply to that email."""
    msg = _build_message(to, subject, body, reply_to_uid)
    conn = _connect()
    try:
        drafts = _special_folder(conn, "\\Drafts")
        typ, _ = conn.append(f'"{drafts}"', "\\Draft",
                             imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        if typ != "OK":
            raise ToolError("Failed to save draft")
        return {"saved": True, "to": msg["To"], "subject": msg["Subject"],
                "message_id": msg["Message-ID"]}
    finally:
        conn.logout()


@mcp.tool()
def send_email(to: str, subject: str, body: str, reply_to_uid: int | None = None) -> dict:
    """Send an email. The host app must only call this after explicit user approval."""
    msg = _build_message(to, subject, body, reply_to_uid)
    last_err = None
    for attempt in range(3):
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as s:
                s.login(ADDRESS, PASSWORD)
                s.send_message(msg)
            return {"sent": True, "to": msg["To"], "subject": msg["Subject"],
                    "message_id": msg["Message-ID"]}
        except smtplib.SMTPAuthenticationError as e:
            raise ToolError("SMTP login failed - check app password") from e
        except (smtplib.SMTPException, OSError) as e:
            last_err = e
            time.sleep(2 ** attempt)
    raise ToolError(f"Send failed after 3 attempts: {last_err}")


if __name__ == "__main__":
    mcp.run()
