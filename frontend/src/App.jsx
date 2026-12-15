import { useEffect, useRef, useState } from "react";

const SUGGESTIONS = [
  "What needs my attention?",
  "Summarize my emails from today",
  "Which tasks are due soonest?",
];

// Tiny formatter: **bold** and line breaks, no HTML injection
function Text({ text }) {
  return (text || "").split("\n").map((line, i) => (
    <p key={i}>
      {line.split(/(\*\*[^*]+\*\*)/g).map((part, j) =>
        part.startsWith("**") && part.endsWith("**") ? <strong key={j}>{part.slice(2, -2)}</strong> : part
      )}
    </p>
  ));
}

async function api(path, body) {
  const res = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts.replace(" ", "T") + (ts.includes("Z") || ts.includes("+") ? "" : "Z"));
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function fmtDeadline(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  return d.toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

const KIND_LABEL = { alert: "New action", reminder: "Reminder", update: "Update", draft: "Draft for approval" };

function TaskButtons({ taskId, openIds, onStatus }) {
  if (!taskId || !openIds.has(taskId)) return null;
  return (
    <div className="actions">
      <button className="btn primary" onClick={() => onStatus(taskId, "done")}>✓ Done</button>
      <button className="btn ghost" onClick={() => onStatus(taskId, "dismissed")}>Dismiss</button>
    </div>
  );
}

function DraftCard({ msg, onAction, busy }) {
  const d = msg.meta.draft || {};
  const state = msg.meta.state;
  return (
    <div className="draft">
      <div className="draft-head">
        <div><span className="muted">To</span> {d.to}</div>
        <div><span className="muted">Subject</span> {d.subject}</div>
      </div>
      <div className="draft-body">{d.body}</div>
      {state === "pending" ? (
        <div className="actions">
          <button className="btn primary" disabled={busy} onClick={() => onAction(msg.id, "send")}>Send</button>
          <button className="btn" disabled={busy} onClick={() => onAction(msg.id, "save_draft")}>Save to Gmail drafts</button>
          <button className="btn ghost" disabled={busy} onClick={() => onAction(msg.id, "cancel")}>Cancel</button>
        </div>
      ) : (
        <div className={`state state-${state}`}>
          {{ sent: "✓ Sent", saved: "✓ Saved to Gmail drafts", cancelled: "Cancelled" }[state] || state}
        </div>
      )}
    </div>
  );
}

function Message({ msg, openIds, onStatus, onAction, busy }) {
  const mine = msg.role === "user";
  const kind = msg.kind || "text";
  return (
    <div className={`row ${mine ? "mine" : ""}`}>
      {!mine && <div className="avatar">G</div>}
      <div className={`bubble kind-${kind}`}>
        {KIND_LABEL[kind] && <div className="tag">{KIND_LABEL[kind]}</div>}
        {kind === "draft" ? <DraftCard msg={msg} onAction={onAction} busy={busy} /> : <Text text={msg.content} />}
        {(kind === "alert" || kind === "reminder") && (
          <TaskButtons taskId={msg.meta?.task_id} openIds={openIds} onStatus={onStatus} />
        )}
        <div className="time">{fmtTime(msg.created_at)}</div>
      </div>
    </div>
  );
}

export default function App() {
  const [messages, setMessages] = useState([]);
  const [tasks, setTasks] = useState([]);
  const [input, setInput] = useState("");
  const [typing, setTyping] = useState(false);
  const [connected, setConnected] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [showTasks, setShowTasks] = useState(false);
  const bottom = useRef(null);

  // Initial history + live WebSocket with auto-reconnect
  useEffect(() => {
    api("/api/messages").then(setMessages).catch(() => setError("Can't reach the backend - is it running?"));
    let ws, retry, stopped = false, delay = 1000;
    const connect = () => {
      ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
      ws.onopen = () => {
        setConnected(true); setError(""); delay = 1000;
        api("/api/messages").then(setMessages).catch(() => {});
      };
      ws.onclose = () => {
        setConnected(false);
        if (!stopped) retry = setTimeout(connect, (delay = Math.min(delay * 2, 15000)));
      };
      ws.onmessage = (e) => {
        const ev = JSON.parse(e.data);
        if (ev.type === "message")
          setMessages((m) => (m.some((x) => x.id === ev.message.id) ? m : [...m, ev.message]));
        else if (ev.type === "message_update")
          setMessages((m) => m.map((x) => (x.id === ev.message.id ? ev.message : x)));
        else if (ev.type === "tasks") setTasks(ev.tasks);
        else if (ev.type === "typing") setTyping(ev.on);
      };
    };
    connect();
    return () => { stopped = true; clearTimeout(retry); ws && ws.close(); };
  }, []);

  useEffect(() => { bottom.current?.scrollIntoView({ behavior: "smooth" }); }, [messages, typing]);

  const send = async (text) => {
    const t = (text ?? input).trim();
    if (!t || busy) return;
    setInput(""); setBusy(true); setError("");
    try { await api("/api/chat", { text: t }); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  };
  const onStatus = (id, status) => api(`/api/tasks/${id}/status`, { status }).catch((e) => setError(e.message));
  const onAction = async (id, decision) => {
    setBusy(true);
    try { await api(`/api/messages/${id}/action`, { decision }); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  };

  const openIds = new Set(tasks.map((t) => t.id));

  return (
    <div className="app">
      <header>
        <div className="brand">
          <div className="logo">G</div>
          <div>
            <h1>GoTec Assistant</h1>
            <span className={`status ${connected ? "on" : ""}`}>{connected ? "Watching your inbox" : "Reconnecting…"}</span>
          </div>
        </div>
        <button className="tasks-toggle" onClick={() => setShowTasks((s) => !s)}>
          Tasks <span className="count">{tasks.length}</span>
        </button>
      </header>

      <div className="body">
        <main>
          <div className="messages">
            {messages.map((m) => (
              <Message key={m.id} msg={m} openIds={openIds} onStatus={onStatus} onAction={onAction} busy={busy} />
            ))}
            {typing && (
              <div className="row"><div className="avatar">G</div>
                <div className="bubble typing"><span /><span /><span /></div></div>
            )}
            <div ref={bottom} />
          </div>

          {error && <div className="error">{error}</div>}

          <div className="composer">
            {messages.filter((m) => m.role === "user").length === 0 && (
              <div className="chips">
                {SUGGESTIONS.map((s) => <button key={s} className="chip" onClick={() => send(s)}>{s}</button>)}
              </div>
            )}
            <form onSubmit={(e) => { e.preventDefault(); send(); }}>
              <input value={input} onChange={(e) => setInput(e.target.value)}
                     placeholder="Ask about your email, or tell me what to do…" />
              <button className="btn primary send" disabled={busy || !input.trim()}>Send</button>
            </form>
          </div>
        </main>

        <aside className={showTasks ? "open" : ""}>
          <h2>Open tasks</h2>
          {tasks.length === 0 && <p className="muted small">Nothing pending. I'll add tasks as emails arrive.</p>}
          {tasks.map((t) => (
            <div key={t.id} className={`task p-${t.priority}`}>
              <div className="task-title">{t.title}</div>
              {t.deadline && <div className="small muted">⏰ {fmtDeadline(t.deadline)}</div>}
              <div className="task-actions">
                <button onClick={() => onStatus(t.id, "done")}>Done</button>
                <button onClick={() => onStatus(t.id, "dismissed")}>Dismiss</button>
              </div>
            </div>
          ))}
        </aside>
      </div>
    </div>
  );
}
