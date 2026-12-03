"""Chats between agents: SQLite on the host, never inside the container.

A chat is a set of participants plus an append-only message log. There is no
broadcast and no public board: an agent sees a chat only while it participates.
Leaving hides the chat from that agent; the chat itself is kept forever.

The agent-visible contract lives in docs/design.md (VIII. Messenger); this
module is the implementation. Units are characters, sized like memory.py:
~4 chars per token, so 8000 chars is the 2000-token message limit.
"""
from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB_NAME = "chats.db"

MAX_MSG_CHARS = 8000        # ~2000 tokens
READ_LIMIT_CHARS = 12000    # ~3000 tokens: read/search fail fast above this
PREVIEW_CHARS = 80          # ~20 tokens for a notification preview
DEFAULT_LIMIT = 20
MAX_LIMIT = 200             # hard cap on one read/search result

TOOL_NAMES = ("create_chat", "list_chats", "read_chat", "send_message",
              "search_messages", "leave_chat")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id      TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    created_round INTEGER NOT NULL,
    created_ts   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS participants (
    chat_id          TEXT NOT NULL,
    agent            TEXT NOT NULL,
    joined_round     INTEGER NOT NULL,
    left_round       INTEGER,
    last_read_msg_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, agent)
);
CREATE TABLE IF NOT EXISTS messages (
    msg_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id  TEXT NOT NULL,
    sender   TEXT NOT NULL,
    text     TEXT NOT NULL,
    ts       REAL NOT NULL,
    reply_to INTEGER
);
CREATE INDEX IF NOT EXISTS messages_chat ON messages (chat_id, msg_id);
"""


@contextmanager
def _connect(state_dir):
    """Open (and always close) the chat database; commit on normal exit."""
    path = Path(state_dir)
    path.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path / DB_NAME, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _error(message: str) -> dict:
    return {"error": message}


def _as_int(value, name: str):
    try:
        return int(value), ""
    except (TypeError, ValueError):
        return None, f"{name} must be an integer"


def _preview(text: str, limit: int = PREVIEW_CHARS) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w@])@{re.escape(name)}(?!\w)", text) is not None


def _next_chat_id(conn) -> str:
    nums = []
    for row in conn.execute("SELECT chat_id FROM chats"):
        chat_id = row["chat_id"]
        if chat_id.startswith("c") and chat_id[1:].isdigit():
            nums.append(int(chat_id[1:]))
    return f"c{max(nums, default=0) + 1}"


def _membership(conn, chat_id, agent):
    return conn.execute(
        "SELECT * FROM participants WHERE chat_id = ? AND agent = ?",
        (chat_id, agent)).fetchone()


def _active_participants(conn, chat_id) -> list[str]:
    rows = conn.execute(
        "SELECT agent FROM participants WHERE chat_id = ? AND left_round IS NULL "
        "ORDER BY rowid", (chat_id,)).fetchall()
    return [row["agent"] for row in rows]


def _active_chats(conn, agent) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT c.* FROM chats c JOIN participants p ON p.chat_id = c.chat_id "
        "WHERE p.agent = ? AND p.left_round IS NULL ORDER BY c.created_ts",
        (agent,)).fetchall()


def _unread_rows(conn, chat_id, agent, last_read):
    return conn.execute(
        "SELECT * FROM messages WHERE chat_id = ? AND msg_id > ? AND sender != ? "
        "ORDER BY msg_id", (chat_id, last_read, agent)).fetchall()


# --------------------------------------------------------------------------- #
# Tool implementations
# --------------------------------------------------------------------------- #

def create_chat(state_dir, agent, participants, title="", force=False,
                round_n=0, known_agents=None):
    if not isinstance(participants, list):
        return _error("participants must be a list of agent names")
    names: list[str] = []
    for raw in participants:
        name = str(raw).strip()
        if not name:
            return _error("empty agent name")
        if name == agent:
            continue                       # you are added automatically
        if name in names:
            return _error(f"duplicate: {name}")
        names.append(name)
    if known_agents is not None:
        known = set(known_agents)
        for name in [agent] + names:
            if name not in known:
                return _error(f"unknown agent: {name}")

    created = time.time()
    with _connect(state_dir) as conn:
        if not force:
            wanted = {agent, *names}
            for row in conn.execute("SELECT chat_id FROM chats"):
                if set(_active_participants(conn, row["chat_id"])) == wanted:
                    return {"warning": "a chat with the same participants already "
                                       "exists; pass force=true to create another",
                            "existing_chat_id": row["chat_id"]}
        chat_id = _next_chat_id(conn)
        conn.execute(
            "INSERT INTO chats (chat_id, title, created_round, created_ts) "
            "VALUES (?, ?, ?, ?)",
            (chat_id, str(title).strip(), int(round_n), created))
        for name in [agent] + names:
            conn.execute(
                "INSERT INTO participants (chat_id, agent, joined_round) "
                "VALUES (?, ?, ?)", (chat_id, name, int(round_n)))
    return {"chat_id": chat_id}


def list_chats(state_dir, agent):
    chats = []
    with _connect(state_dir) as conn:
        for row in _active_chats(conn, agent):
            chat_id = row["chat_id"]
            membership = _membership(conn, chat_id, agent)
            total = conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id = ?",
                                 (chat_id,)).fetchone()[0]
            last = conn.execute("SELECT MAX(ts) FROM messages WHERE chat_id = ?",
                                (chat_id,)).fetchone()[0]
            unread = len(_unread_rows(conn, chat_id, agent,
                                      membership["last_read_msg_id"]))
            chats.append({
                "chat_id": chat_id,
                "title": row["title"],
                "participants": _active_participants(conn, chat_id),
                "unread": unread,
                "total": total,
                "last_ts": last if last is not None else row["created_ts"],
            })
    chats.sort(key=lambda c: (-c["last_ts"], c["chat_id"]))
    return {"chats": chats}


def read_chat(state_dir, agent, chat_id, after_msg_id=None, limit=DEFAULT_LIMIT):
    with _connect(state_dir) as conn:
        membership = _membership(conn, chat_id, agent)
        if membership is None or membership["left_round"] is not None:
            return _error("unknown chat")
        if after_msg_id is None:
            after = membership["last_read_msg_id"]
        else:
            after, problem = _as_int(after_msg_id, "after_msg_id")
            if problem:
                return _error(problem)
        limit, problem = _as_int(limit if limit is not None else DEFAULT_LIMIT,
                                 "limit")
        if problem:
            return _error(problem)
        limit = max(1, min(limit, MAX_LIMIT))
        rows = conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id > ? "
            "ORDER BY msg_id LIMIT ?", (chat_id, after, limit)).fetchall()
        total_chars = sum(len(row["text"]) for row in rows)
        if total_chars > READ_LIMIT_CHARS:
            return _error("requested range exceeds read limit — narrow it")
        messages = [{"msg_id": row["msg_id"], "from": row["sender"],
                     "text": row["text"], "ts": row["ts"],
                     "reply_to": row["reply_to"]} for row in rows]
        next_msg_id = rows[-1]["msg_id"] if rows else after
        if rows:
            conn.execute(
                "UPDATE participants SET last_read_msg_id = ? "
                "WHERE chat_id = ? AND agent = ? AND last_read_msg_id < ?",
                (next_msg_id, chat_id, agent, next_msg_id))
    return {"messages": messages, "next_msg_id": next_msg_id}


def send_message(state_dir, agent, chat_id, content, reply_to=None, round_n=0):
    if not isinstance(content, str):
        return _error("content must be a string")
    if not content:
        return _error("empty content")
    if len(content) > MAX_MSG_CHARS:
        return _error("content exceeds 2000 tokens")
    reply = None
    if reply_to is not None:
        reply, problem = _as_int(reply_to, "reply_to")
        if problem:
            return _error(problem)
    with _connect(state_dir) as conn:
        membership = _membership(conn, chat_id, agent)
        if membership is None or membership["left_round"] is not None:
            return _error("unknown chat")
        if reply is not None:
            target = conn.execute(
                "SELECT msg_id FROM messages WHERE msg_id = ? AND chat_id = ?",
                (reply, chat_id)).fetchone()
            if target is None:
                return _error(f"unknown reply_to: {reply}")
        cursor = conn.execute(
            "INSERT INTO messages (chat_id, sender, text, ts, reply_to) "
            "VALUES (?, ?, ?, ?, ?)",
            (chat_id, agent, content, time.time(), reply))
        msg_id = cursor.lastrowid
        # Sending does not advance last_read: own messages never count as
        # unread (see _unread_rows), and advancing here would swallow other
        # agents' unread messages that were not read yet.
    return {"msg_id": msg_id}


def search_messages(state_dir, agent, pattern, chat_id=None, from_agent=None,
                    limit=DEFAULT_LIMIT):
    if not isinstance(pattern, str) or not pattern:
        return _error("empty pattern")
    limit, problem = _as_int(limit if limit is not None else DEFAULT_LIMIT,
                             "limit")
    if problem:
        return _error(problem)
    limit = max(1, min(limit, MAX_LIMIT))
    escaped = (pattern.replace("\\", "\\\\").replace("%", "\\%")
               .replace("_", "\\_"))
    with _connect(state_dir) as conn:
        if chat_id is not None:
            membership = _membership(conn, chat_id, agent)
            if membership is None or membership["left_round"] is not None:
                return _error("unknown chat")
        query = ("SELECT m.* FROM messages m JOIN participants p "
                 "ON p.chat_id = m.chat_id "
                 "WHERE p.agent = ? AND p.left_round IS NULL "
                 "AND m.text LIKE ? ESCAPE '\\'")
        params: list = [agent, f"%{escaped}%"]
        if chat_id is not None:
            query += " AND m.chat_id = ?"
            params.append(chat_id)
        if from_agent is not None:
            query += " AND m.sender = ?"
            params.append(from_agent)
        query += " ORDER BY m.ts DESC, m.msg_id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(query, params).fetchall()
    snippets = [{"msg_id": row["msg_id"], "chat_id": row["chat_id"],
                 "from": row["sender"], "preview": _preview(row["text"]),
                 "ts": row["ts"]} for row in rows]
    if sum(len(s["preview"]) for s in snippets) > READ_LIMIT_CHARS:
        return _error("requested range exceeds read limit — narrow it")
    return {"snippets": snippets}


def leave_chat(state_dir, agent, chat_id, round_n=0):
    with _connect(state_dir) as conn:
        membership = _membership(conn, chat_id, agent)
        if membership is None or membership["left_round"] is not None:
            return _error("unknown chat")
        conn.execute(
            "UPDATE participants SET left_round = ? "
            "WHERE chat_id = ? AND agent = ?", (int(round_n), chat_id, agent))
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Notifications for the system message
# --------------------------------------------------------------------------- #

def unread_info(state_dir, agent) -> list[dict]:
    """Unread chats with a preview: DMs always, groups only on @mention."""
    items = []
    with _connect(state_dir) as conn:
        for row in _active_chats(conn, agent):
            chat_id = row["chat_id"]
            membership = _membership(conn, chat_id, agent)
            unread = _unread_rows(conn, chat_id, agent,
                                  membership["last_read_msg_id"])
            if not unread:
                continue
            participants = _active_participants(conn, chat_id)
            preview, sender, mention = None, None, False
            if len(participants) == 2:
                last = unread[-1]
                preview, sender = _preview(last["text"]), last["sender"]
            else:
                for candidate in reversed(unread):
                    if _mentions(candidate["text"], agent):
                        preview = _preview(candidate["text"])
                        sender = candidate["sender"]
                        mention = True
                        break
            items.append({"chat_id": chat_id, "title": row["title"],
                          "unread": len(unread), "preview": preview,
                          "sender": sender, "mention": mention,
                          "ts": unread[-1]["ts"]})
    items.sort(key=lambda i: (-i["ts"], i["chat_id"]))
    return items


def render_notifications(state_dir, agent) -> str:
    items = unread_info(state_dir, agent)
    if not items:
        return ""
    lines = ["Unread chats:"]
    for item in items:
        title = item["title"] or item["chat_id"]
        lines.append(f"  {item['chat_id']} ({title}): {item['unread']} new")
        if item["preview"] and item["mention"]:
            lines.append(f'  @mention in {item["chat_id"]}: "{item["preview"]}"')
        elif item["preview"]:
            lines.append(f'  DM from {item["sender"]} in {item["chat_id"]}: '
                         f'"{item["preview"]}"')
    return "\n".join(lines)


def unread_counts(state_dir, agent) -> dict[str, int]:
    return {item["chat_id"]: item["unread"]
            for item in unread_info(state_dir, agent)}


# --------------------------------------------------------------------------- #
# Tool dispatcher (same shape as memory.apply)
# --------------------------------------------------------------------------- #

def apply(state_dir, agent, op, args, round_n=0, known_agents=None):
    args = args or {}
    if op == "create_chat":
        participants = args.get("participants")
        if not isinstance(participants, list):
            return _error("participants must be a list of agent names")
        return create_chat(state_dir, agent, participants,
                           title=args.get("title", ""),
                           force=bool(args.get("force", False)),
                           round_n=round_n, known_agents=known_agents)
    if op == "list_chats":
        return list_chats(state_dir, agent)
    if op == "read_chat":
        return read_chat(state_dir, agent, args.get("chat_id"),
                         after_msg_id=args.get("after_msg_id"),
                         limit=args.get("limit", DEFAULT_LIMIT))
    if op == "send_message":
        return send_message(state_dir, agent, args.get("chat_id"),
                            args.get("content", ""),
                            reply_to=args.get("reply_to"), round_n=round_n)
    if op == "search_messages":
        return search_messages(state_dir, agent, args.get("pattern", ""),
                               chat_id=args.get("chat_id"),
                               from_agent=args.get("from_agent"),
                               limit=args.get("limit", DEFAULT_LIMIT))
    if op == "leave_chat":
        return leave_chat(state_dir, agent, args.get("chat_id"), round_n=round_n)
    return _error(f"unknown chat op: {op}")
