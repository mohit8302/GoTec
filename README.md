# GoTec Proactive Email Assistant

A personal AI assistant that watches your inbox in the background, works out which emails need action, and **starts the conversation itself**. It sends alerts, deadline reminders and follow-up drafts into a single chat page, without waiting for a prompt.

- **Frontend:** React (Vite), a single chat page, live over WebSocket
- **Backend:** FastAPI (Python, asyncio)
- **Email:** a custom **MCP server** (Gmail over IMAP/SMTP), used by the backend as an MCP client over stdio
- **LLM:** pluggable: **Google Gemini** (`gemini-2.5-flash`, free tier, `google-genai` SDK) or **Claude** (`claude-opus-5-5`, `anthropic` SDK), chosen in `.env`
- **Storage:** SQLite

---

## 1. Demo flow (what the video shows)

1. Start the app. The chat shows *"Watching your inbox"*.
2. **With no prompt**, send the test account an email from another address, for example:
   > *"Hi, can you send me the signed contract and your comments by tomorrow 3pm? Legal is waiting. – Rahul"*
3. Within one poll (30 s) a **"New action"** card appears in the chat, giving the title, summary, deadline, priority and suggested next step. The task also appears in the *Open tasks* panel.
4. Reply in the same Gmail thread from Rahul's side: *"Update: legal moved it up, I need it by 11am."* The assistant recognises the **same task**, updates the deadline and posts a *"Deadline changed"* update. It does not create a duplicate.
5. Follow-up conversation in the chat:
   - *"What's the context on Rahul's request?"* The agent reads the thread through MCP and summarises it.
   - *"Draft a reply saying I'll send it by 10:30."* A **draft card** appears with **Send / Save to Gmail drafts / Cancel**. Nothing is sent until you click.
   - Click **Send**. The email goes out through MCP and the task is marked **done** automatically.
6. Dismissed task: click **Dismiss** on another alert, then send another email on that thread. The assistant stays quiet.
7. Reminder: any open task due within 24 h gets a single **Reminder** card.

---

## 2. Setup

### Prerequisites
- Python 3.11+ and Node 18+
- A **test** Gmail account with 2-Step Verification and an [App Password](https://myaccount.google.com/apppasswords) (IMAP is on by default in Gmail)
- An LLM key: a free **Gemini** key from [aistudio.google.com/apikey](https://aistudio.google.com/apikey) (`GEMINI_API_KEY`), **or** a Claude key from [console.anthropic.com](https://console.anthropic.com) (`ANTHROPIC_API_KEY`)

### Install
```bash
git clone https://github.com/mohit8302/GoTec.git
cd GoTec

python -m venv .venv
source .venv/Scripts/activate      # Windows Git Bash  (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt

cp .env.example .env               # then fill in EMAIL_ADDRESS, EMAIL_APP_PASSWORD and GEMINI_API_KEY (or ANTHROPIC_API_KEY)

cd frontend && npm install && npm run build && cd ..
```

### Run
```bash
python -m backend.main
```
Open **http://127.0.0.1:8000**. FastAPI serves the built React app, the API and the WebSocket from one process.

For frontend development with hot reload, run `npm run dev` in `frontend/` and open http://localhost:5173. It proxies `/api` and `/ws` to port 8000.

### Checks
```bash
python scripts/test_mcp.py      # MCP server can read your Gmail
python scripts/test_triage.py   # triage LLM on 4 sample emails (no Gmail/DB needed)
```

On first start the watcher records the newest existing email as a **baseline**, so old mail is never alerted. Only mail that arrives after startup triggers alerts. To start fresh, delete `data/assistant.db`.

---

## 3. Architecture

```
                ┌──────────────────────── FastAPI process (asyncio) ────────────────────────┐
                │                                                                             │
 Gmail ◄─IMAP/SMTP─► MCP server ◄─stdio─► MCP client ──► Watcher (poll 30s, no LLM)          │
                │   mcp_server/server.py    mcp_client.py      │ new email                    │
                │   (6 tools)               (reconnect, retry) ▼                              │
                │                                     rule filter (no-reply, own mail)        │
                │                                              ▼                              │
                │                          Triage: thread + open tasks → Claude (1 call,      │
                │                          structured JSON) → rules → task in SQLite ─┐       │
                │                                                                      │       │
                │   Reminder loop (60s, no LLM): deadlines within 24h ────────────────┤       │
                │                                                                      ▼       │
 React page ◄──── WebSocket push (alerts, updates, tasks, typing) ◄──── Hub ◄──── chat_messages│
     │                                                                                        │
     └── REST: /api/chat ──► Chat agent: Claude + tool loop ──► MCP tools / DB tasks          │
         /api/tasks/{id}/status (Done / Dismiss)                                              │
         /api/messages/{id}/action (Send / Save draft / Cancel)  ◄── the ONLY send path       │
                └─────────────────────────────────────────────────────────────────────────────┘
```

### Components

| File | Role |
|---|---|
| `mcp_server/server.py` | **MCP server** (official `mcp` SDK). Tools: `list_new_emails`, `get_email`, `search_emails` (Gmail syntax), `get_thread`, `create_draft`, `send_email`. Works on Gmail's *All Mail* so UIDs and thread IDs are stable. |
| `backend/mcp_client.py` | Long-lived MCP client over stdio. Auto-reconnects with backoff, retries transient failures, and raises a clean `ToolCallError` for tool-reported errors. |
| `backend/watcher.py` | Background poller. Asks MCP only for UIDs above the last seen one, so an idle poll costs one header fetch and **zero tokens**. A rule filter drops no-reply senders, newsletters and your own sent mail before any LLM call. |
| `backend/llm.py` | **Triage** + provider switch. One structured-output LLM call per relevant email, constrained to a Pydantic schema (Gemini JSON mode / Claude `messages.parse`): actionable?, title, summary, deadline, priority, suggested action, *which existing task this belongs to*, *does it resolve it*. |
| `backend/triage.py` | **Decision rules** that turn the triage result into DB changes and alerts (see §4). |
| `backend/agent.py` | **Chat agent.** A manual tool-use loop (one implementation per provider, same tools and rules) with 6 tools: search/read email, read threads, list/update tasks, `propose_email`. |
| `backend/reminders.py` | Deadline reminders, sent once per task per deadline. No LLM. |
| `backend/realtime.py` | WebSocket hub. Every assistant message is saved *and* pushed to open pages, which is what makes it proactive. |
| `backend/db.py` | SQLite: `emails` (processing state), `tasks` (open/done/dismissed), `chat_messages` (the single session), `kv` (watermark, reminder flags). |
| `backend/main.py` | FastAPI app, REST + WebSocket, starts the background loops, serves the React build. |
| `frontend/src/App.jsx` | One chat page: message bubbles, colour-coded alert/reminder/update cards with Done/Dismiss, draft cards with Send/Save/Cancel, open-tasks panel, typing indicator, auto-reconnecting WebSocket. |

---

## 4. Key design decisions

**1. Two separate LLM roles.**
*Triage* is a small, cheap classification that runs automatically. The *chat agent* is a tool-using conversation that only runs when the user writes. Keeping them apart means the background loop is predictable and cheap, and the agent can be more capable.

**2. "The LLM suggests, the code decides."** Triage returns structured fields, and plain rules in `triage.py` decide what happens:

| Situation | Result |
|---|---|
| LLM links the email to a task ID | Accepted **only if it's one of the open task IDs we sent it**, so a hallucinated ID is ignored |
| Same Gmail thread as an open task | Linked to it even if the LLM missed the connection |
| Linked + "resolved" ("never mind, sorted") | Task marked **done**, short update posted |
| Linked, not resolved (follow-up, new deadline) | **Existing task updated**, *no duplicate* |
| Thread's task already done/dismissed by the user | **No alert** |
| New and actionable | New task and alert |

**3. Approval is enforced by code, not by prompt.**
The chat agent has **no tool that sends email or writes to Gmail**. `propose_email` only creates a draft card. Sending happens only in `POST /api/messages/{id}/action`, which is triggered by the user's click. Each draft can be acted on once: a second click gets `409`, so there's no double-send.

**4. Context management.**
- *Across emails:* triage sees the email's thread (the last 6 messages) plus all open tasks, so it can connect follow-ups, reminders and changed deadlines to existing work.
- *Conversation:* the agent gets the last 20 chat messages, including its own earlier alerts, so "what's that about?" works. It also gets a live list of open tasks and the current time in the system prompt, and can fetch anything else on demand with tools instead of stuffing the prompt.
- *State:* tasks have a lifecycle (`open → done | dismissed`), so completed and dismissed items are remembered across restarts.

**5. Proactivity = background loops + server push.**
The watcher and reminder loops run inside the FastAPI process, and a WebSocket pushes their messages to the page the moment they're created. History is in SQLite, so a reload shows everything.

**6. Provider-agnostic LLM layer.** Prompts, the triage schema, the tools and all the rules are shared; only the API call differs. `LLM_PROVIDER=gemini|anthropic` switches between them, so the free Gemini tier can be used for development and demos.

**7. MCP as the only email boundary.**
The backend never talks IMAP/SMTP directly. Everything goes through MCP tools, so the email provider could be swapped by replacing the MCP server.

---

## 5. Reliability, security and efficiency

**Tool failures**
- The MCP client reconnects with exponential backoff, has per-call timeouts and retries, and tells transient errors apart from tool errors.
- The MCP server retries IMAP connects and SMTP sends, and returns readable `ToolError`s, for example *"IMAP login failed – check app password"*.
- One failed poll never stops the watcher. A failed triage marks only that email `error`.
- If fetching a thread fails, triage still runs on the single email.
- Inside the agent loop, a failed tool is returned to Claude as an error `tool_result`, so it can explain or try something else instead of crashing. API outages and rate limits produce a friendly chat message.
- Send failures keep the draft pending so the user can retry.

**Credentials**
- All secrets live in `.env`, which is git-ignored; `.env.example` is the template. Gmail uses an app password, never the account password.
- The MCP server process is the only component that holds the mail credentials.
- The LLM never sees credentials and can't send mail.

**Tokens, latency and unnecessary calls**
- **Zero LLM calls** when nothing is new: the watcher compares UIDs, and reminders are pure SQL.
- A rule filter skips automated senders and your own mail before the LLM.
- Triage uses **one** call per email (`effort: low` on Claude, low temperature on Gemini), a fixed JSON schema (no retries for bad JSON), and capped input: 6 thread messages, 1,200 chars each, 20 tasks.
- Email bodies are capped at the MCP server (4,000 chars, or 1,500 per message in threads).
- The chat agent uses bounded history (20 messages), tool results truncated to 6,000 chars, and a hard cap of 8 tool rounds. The stable part of the system prompt is marked for prompt caching, with the changing part (time, tasks) placed after it.
- Token usage is logged per triage call.

---

## 6. Known limitations

- **Polling, not push.** New mail is noticed within `POLL_SECONDS` (default 30 s). Gmail push via Pub/Sub would be instant but needs a public endpoint.
- **Gmail only, single user.** It relies on Gmail IMAP extensions (`X-GM-THRID` threads, `X-GM-RAW` search). There's no authentication on the web UI: it's meant to run locally for one person.
- **No attachments.** Attachments are neither read nor sent.
- **Deadline parsing comes from the LLM.** Ambiguous dates ("next Friday") are resolved against the current time and can occasionally be wrong. The deadline is shown so the user can catch it.
- **Plain-text rendering.** Chat rendering supports only bold text and line breaks, by design: no HTML is injected.
- **SQLite with one chat session**, per the brief. It isn't designed for concurrent users.
- **Gemini free tier** has per-minute request limits (the chat shows a friendly message on HTTP 429), and Google may use free-tier prompts to improve its models, so use a test inbox.
- **Chat history is bounded.** The agent sees the last 20 messages; older context is available through tasks and email search, not through the raw chat.

---

## 7. Project structure

```
mcp_server/server.py     MCP email server (IMAP/SMTP)
backend/
  main.py                FastAPI app, REST + WebSocket, background tasks
  mcp_client.py          MCP stdio client with reconnect/retry
  watcher.py             inbox poller + rule filter
  llm.py                 triage prompt + structured output
  triage.py              decision rules → tasks + alerts
  agent.py               chat agent (tool loop, approval-gated email)
  reminders.py           deadline reminders
  realtime.py            WebSocket hub
  db.py                  SQLite schema + helpers
frontend/                React (Vite) single-page chat
scripts/test_mcp.py      check the MCP server against Gmail
scripts/test_triage.py   check triage on sample emails
```
