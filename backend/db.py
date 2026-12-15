"""
SQLite storage. One file: data/assistant.db (git-ignored).

Tables
  kv             small app state, e.g. last_uid seen by the watcher
  emails         every email the watcher has seen (headers only)
  tasks          actionable items found in email; status = open | done | dismissed
  chat_messages  the single chat session
"""

import json
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "assistant.db"

_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS emails (
    uid         INTEGER PRIMARY KEY,
    thread_id   TEXT,
    message_id  TEXT,
    sender      TEXT,
    subject     TEXT,
    date        TEXT,
    is_from_me  INTEGER,
    status      TEXT DEFAULT 'new',   -- new | skipped | triaged | error
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_emails_thread ON emails(thread_id);
CREATE TABLE IF NOT EXISTS tasks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id         TEXT,
    source_uids       TEXT,           -- JSON list
    title             TEXT,
    summary           TEXT,
    deadline          TEXT,           -- ISO datetime or NULL
    priority          TEXT,           -- high | medium | low
    suggested_action  TEXT,
    status            TEXT DEFAULT 'open',  -- open | done | dismissed
    created_at        TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at        TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_tasks_thread ON tasks(thread_id);
CREATE TABLE IF NOT EXISTS chat_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    role        TEXT,                 -- user | assistant
    kind        TEXT DEFAULT 'text',  -- text | alert | draft | reminder
    content     TEXT,
    meta        TEXT,                 -- JSON
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


def init() -> None:
    global _conn
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.executescript(SCHEMA)
    _conn.commit()


def conn() -> sqlite3.Connection:
    if _conn is None:
        init()
    return _conn


# ---------- kv

def get_kv(key: str, default=None):
    row = conn().execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_kv(key: str, value) -> None:
    conn().execute(
        "INSERT INTO kv(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn().commit()


# ---------- emails

def save_email(e: dict) -> None:
    conn().execute(
        "INSERT OR IGNORE INTO emails(uid, thread_id, message_id, sender, subject, date, is_from_me) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (e["uid"], e.get("thread_id"), e.get("message_id"), e.get("from"),
         e.get("subject"), e.get("date"), int(bool(e.get("is_from_me")))),
    )
    conn().commit()


def set_email_status(uid: int, status: str) -> None:
    conn().execute("UPDATE emails SET status = ? WHERE uid = ?", (status, uid))
    conn().commit()


# ---------- tasks

def tasks_for_thread(thread_id: str) -> list[dict]:
    rows = conn().execute("SELECT * FROM tasks WHERE thread_id = ?", (thread_id,)).fetchall()
    return [dict(r) for r in rows]


def open_tasks() -> list[dict]:
    rows = conn().execute(
        "SELECT * FROM tasks WHERE status = 'open' "
        "ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, deadline"
    ).fetchall()
    return [dict(r) for r in rows]


def create_task(thread_id, source_uids, title, summary, deadline, priority, suggested_action) -> int:
    cur = conn().execute(
        "INSERT INTO tasks(thread_id, source_uids, title, summary, deadline, priority, suggested_action) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (thread_id, json.dumps(source_uids), title, summary, deadline, priority, suggested_action),
    )
    conn().commit()
    return cur.lastrowid


def get_task(task_id: int) -> dict | None:
    row = conn().execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return dict(row) if row else None


def update_task(task_id: int, *, summary=None, deadline=None, priority=None,
                suggested_action=None, add_uid: int | None = None) -> None:
    """Merge new info into an existing task. None = keep the current value."""
    t = get_task(task_id)
    if not t:
        return
    uids = json.loads(t["source_uids"] or "[]")
    if add_uid is not None and add_uid not in uids:
        uids.append(add_uid)
    conn().execute(
        "UPDATE tasks SET summary = ?, deadline = ?, priority = ?, suggested_action = ?, "
        "source_uids = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (summary or t["summary"], deadline or t["deadline"], priority or t["priority"],
         suggested_action or t["suggested_action"], json.dumps(uids), task_id),
    )
    conn().commit()


def set_task_status(task_id: int, status: str) -> None:
    conn().execute(
        "UPDATE tasks SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (status, task_id),
    )
    conn().commit()


# ---------- chat

def add_chat_message(role: str, content: str, kind: str = "text", meta: dict | None = None) -> dict:
    cur = conn().execute(
        "INSERT INTO chat_messages(role, kind, content, meta) VALUES(?, ?, ?, ?)",
        (role, kind, content, json.dumps(meta or {})),
    )
    conn().commit()
    row = conn().execute("SELECT * FROM chat_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _chat_row(row)


def get_chat_message(msg_id: int) -> dict | None:
    row = conn().execute("SELECT * FROM chat_messages WHERE id = ?", (msg_id,)).fetchone()
    return _chat_row(row) if row else None


def update_chat_meta(msg_id: int, meta: dict) -> dict | None:
    conn().execute("UPDATE chat_messages SET meta = ? WHERE id = ?", (json.dumps(meta), msg_id))
    conn().commit()
    return get_chat_message(msg_id)


def recent_chat(limit: int = 30) -> list[dict]:
    rows = conn().execute(
        "SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [_chat_row(r) for r in reversed(rows)]


def _chat_row(r) -> dict:
    d = dict(r)
    d["meta"] = json.loads(d["meta"] or "{}")
    return d
