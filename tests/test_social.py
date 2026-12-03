"""Offline behavioural checks for scripts/social.py: the agents' chat messenger.

Everything runs against throw-away SQLite state under the repository (never the
real state/), needs no network, Docker or LLM, and mirrors the plain-script
style of tests/test_setup_flows.py.

The assertions encode the contract from docs/design.md (VIII. Messenger), not
the implementation: where the two disagree, the test says what the contract
requires.

    python tests/test_social.py
"""
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import social  # noqa: E402  (after sys.path insertion on purpose)

# A work directory inside the repository, not in %TEMP%: mkdtemp creates a
# directory whose DACL only lists the user, and the sandbox token is denied,
# which makes sqlite fail with "unable to open database file".
WORK = ROOT / f".test_tmp_social_{os.getpid()}"
WORK.mkdir(exist_ok=True)

_seq = 0


def case() -> Path:
    """A fresh, empty state directory for one test case."""
    global _seq
    _seq += 1
    path = WORK / f"case{_seq}"
    path.mkdir()
    return path


checks = 0
failures = []


def check(name, condition, detail=""):
    global checks
    checks += 1
    print(f"[{'ok  ' if condition else 'FAIL'}] {name}"
          f"{(' - ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


# --- small result readers (never raise, so a broken result just fails) ------

def _err(result, message=None):
    if not isinstance(result, dict) or not isinstance(result.get("error"), str):
        return False
    return message is None or result["error"] == message


def msg_ids(result):
    if not isinstance(result, dict) or "messages" not in result:
        return None
    return [m["msg_id"] for m in result["messages"]]


def snippet_ids(result):
    if not isinstance(result, dict) or "snippets" not in result:
        return None
    return {s["msg_id"] for s in result["snippets"]}


def chat(result, chat_id):
    if not isinstance(result, dict):
        return None
    for item in result.get("chats", []):
        if item["chat_id"] == chat_id:
            return item
    return None


def case_dir(parent, name):
    path = parent / name
    path.mkdir()
    return path


# ===========================================================================
# 1. create_chat
# ===========================================================================
print("\n-- create_chat --")

d = case()
r = social.create_chat(d, "Alice", ["Bob"], title="parser work")
check("create: first chat id is c1", r == {"chat_id": "c1"}, r)
r = social.create_chat(d, "Alice", ["Carol"], title="plan")
check("create: second chat id is c2", r == {"chat_id": "c2"}, r)

r = social.create_chat(d, "Alice", ["Bob", "Bob"])
check("create: duplicate participant -> duplicate error",
      r == {"error": "duplicate: Bob"}, r)

r = social.create_chat(d, "Alice", ["Ghost"], known_agents=["Alice", "Bob"])
check("create: unknown participant with known_agents -> unknown agent error",
      r == {"error": "unknown agent: Ghost"}, r)

r = social.create_chat(d, "Mallory", ["Bob"], known_agents=["Alice", "Bob"])
check("create: unknown acting agent with known_agents -> unknown agent error",
      r == {"error": "unknown agent: Mallory"}, r)

r = social.create_chat(d, "Alice", "Bob")
check("create: participants not a list -> error", _err(r), r)

r = social.create_chat(d, "Alice", ["Dave"], known_agents=["Alice", "Dave"])
check("create: known_agents list accepts valid participants",
      r == {"chat_id": "c3"}, r)

# The agent is always a participant; passing itself explicitly is silently
# skipped, not inserted twice.
d = case()
r = social.create_chat(d, "Alice", ["Bob"])
check("create: agent is added automatically", r == {"chat_id": "c1"}, r)
view = chat(social.list_chats(d, "Alice"), "c1") or {}
check("create: automatic participant set is {agent, participants}",
      sorted(view.get("participants", [])) == ["Alice", "Bob"], view)
r = social.create_chat(d, "Alice", ["Alice", "Bob"], force=True)
check("create: explicit agent still accepted", r == {"chat_id": "c2"}, r)
view = chat(social.list_chats(d, "Alice"), "c2") or {}
check("create: explicit agent is not duplicated",
      view.get("participants", []).count("Alice") == 1
      and sorted(view.get("participants", [])) == ["Alice", "Bob"], view)

# Duplicate set: warning + existing id, no chat created, no id consumed.
d = case()
base = social.create_chat(d, "Alice", ["Bob"], title="same")
check("create: baseline chat is c1", base == {"chat_id": "c1"}, base)
warn = social.create_chat(d, "Alice", ["Bob"])
check("create: same active participant set -> warning with existing id",
      isinstance(warn, dict) and isinstance(warn.get("warning"), str)
      and warn.get("existing_chat_id") == "c1" and "chat_id" not in warn, warn)
check("create: duplicate warning creates no chat",
      len(social.list_chats(d, "Alice")["chats"]) == 1)
other = social.create_chat(d, "Alice", ["Carol"])
check("create: duplicate warning does not consume a chat id",
      other == {"chat_id": "c2"}, other)
# Participant order and an explicitly repeated agent do not change the set.
reordered = social.create_chat(d, "Alice", ["Carol", "Alice"])
check("create: duplicate set ignores order and the explicit agent",
      reordered.get("existing_chat_id") == "c2" and "chat_id" not in reordered,
      reordered)
forced = social.create_chat(d, "Alice", ["Bob"], force=True)
check("create: force=True creates a new chat", forced == {"chat_id": "c3"}, forced)
check("create: forced duplicate is a separate visible chat",
      len(social.list_chats(d, "Alice")["chats"]) == 3)

# Titles are stored verbatim and an empty title is legal.
d = case()
social.create_chat(d, "Alice", ["Bob"], title="parser work")
social.create_chat(d, "Alice", ["Carol"], title="")
titled = chat(social.list_chats(d, "Alice"), "c1") or {}
untitled = chat(social.list_chats(d, "Alice"), "c2") or {}
check("create: title is stored and returned by list_chats",
      titled.get("title") == "parser work", titled)
check("create: empty title is allowed", untitled.get("title") == "", untitled)

# ===========================================================================
# 2. list_chats
# ===========================================================================
print("\n-- list_chats --")

d = case()
c1 = social.create_chat(d, "Alice", ["Bob"], title="work")["chat_id"]
c2 = social.create_chat(d, "Alice", ["Carol"], title="plan")["chat_id"]
listed = social.list_chats(d, "Alice")
check("list: sees exactly the acting agent's chats",
      {c["chat_id"] for c in listed["chats"]} == {c1, c2}, listed)
check("list: foreign agent sees no chats",
      social.list_chats(d, "Dave") == {"chats": []})
c1_view = chat(social.list_chats(d, "Alice"), c1) or {}
check("list: participants are the active participant names",
      set(c1_view.get("participants", [])) == {"Alice", "Bob"}, c1_view)
check("list: empty chat has total 0", c1_view.get("total") == 0, c1_view)
check("list: empty chat's last_ts is the creation ts (a number)",
      isinstance(c1_view.get("last_ts"), (int, float))
      and c1_view["last_ts"] > 0, c1_view)

m_b1 = social.send_message(d, "Bob", c1, "bob one")["msg_id"]
m_b2 = social.send_message(d, "Bob", c1, "bob two")["msg_id"]
m_a1 = social.send_message(d, "Alice", c1, "alice own")["msg_id"]
alice_view = chat(social.list_chats(d, "Alice"), c1) or {}
bob_view = chat(social.list_chats(d, "Bob"), c1) or {}
check("list: total counts every message in the chat",
      alice_view.get("total") == 3, alice_view)
check("list: own messages never count as unread (Alice unread=2, Bob unread=1)",
      alice_view.get("unread") == 2 and bob_view.get("unread") == 1,
      (alice_view.get("unread"), bob_view.get("unread")))

social.read_chat(d, "Alice", c1, limit=1)
check("list: a partial read lowers unread by the read range",
      (chat(social.list_chats(d, "Alice"), c1) or {}).get("unread") == 1,
      chat(social.list_chats(d, "Alice"), c1))
social.read_chat(d, "Alice", c1)
check("list: reading the rest clears unread",
      (chat(social.list_chats(d, "Alice"), c1) or {}).get("unread") == 0)

all_msgs = social.read_chat(d, "Alice", c1, after_msg_id=0)["messages"]
c1_view = chat(social.list_chats(d, "Alice"), c1) or {}
check("list: last_ts is the newest message ts",
      c1_view.get("last_ts") == max(m["ts"] for m in all_msgs), c1_view)

# Sorting is by last_ts, newest chat first.
d = case()
first = social.create_chat(d, "Alice", ["Bob"], title="first")["chat_id"]
social.send_message(d, "Bob", first, "first message")
time.sleep(0.05)
second = social.create_chat(d, "Alice", ["Carol"], title="second")["chat_id"]
social.send_message(d, "Carol", second, "second message")
ordered = social.list_chats(d, "Alice")["chats"]
check("list: sorted by last_ts descending (newest chat first)",
      [c["chat_id"] for c in ordered] == [second, first],
      [(c["chat_id"], c["last_ts"]) for c in ordered])
check("list: descending last_ts values",
      len(ordered) == 2 and ordered[0]["last_ts"] > ordered[1]["last_ts"],
      [(c["chat_id"], c["last_ts"]) for c in ordered])

# ===========================================================================
# 3. read_chat
# ===========================================================================
print("\n-- read_chat --")

d = case()
c1 = social.create_chat(d, "Alice", ["Bob"], title="chat")["chat_id"]
m1 = social.send_message(d, "Bob", c1, "one")["msg_id"]
m2 = social.send_message(d, "Bob", c1, "two")["msg_id"]
first_read = social.read_chat(d, "Alice", c1)
check("read: default after_msg_id=0 returns everything",
      msg_ids(first_read) == [m1, m2], first_read)
check("read: message dict has the contract fields",
      first_read["messages"]
      and set(first_read["messages"][0]) == {"msg_id", "from", "text", "ts",
                                             "reply_to"},
      first_read["messages"][:1])
check("read: message carries the sender", first_read["messages"][0]["from"] == "Bob")
check("read: next_msg_id is the last returned message id",
      first_read.get("next_msg_id") == m2, first_read)
check("read: reading marks the returned range as read",
      (chat(social.list_chats(d, "Alice"), c1) or {}).get("unread") == 0)
second_read = social.read_chat(d, "Alice", c1)
check("read: second default read returns only newer messages",
      msg_ids(second_read) == [], second_read)

m3 = social.send_message(d, "Bob", c1, "three")["msg_id"]
third_read = social.read_chat(d, "Alice", c1)
check("read: a newer message shows up on the next default read",
      msg_ids(third_read) == [m3], third_read)
explicit = social.read_chat(d, "Alice", c1, after_msg_id=m1)
check("read: explicit after_msg_id filters older messages",
      msg_ids(explicit) == [m2, m3], explicit)

# Limit handling: clamped to [1, 200]; non-integers are rejected.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
ids = [social.send_message(d, "Bob", c1, f"m{i}")["msg_id"] for i in range(5)]
zero = social.read_chat(d, "Alice", c1, after_msg_id=0, limit=0)
check("read: limit=0 is clamped up to 1 message", msg_ids(zero) == [ids[0]], zero)
check("read: non-integer limit -> error",
      _err(social.read_chat(d, "Alice", c1, after_msg_id=0, limit="many")))
check("read: non-integer after_msg_id -> error",
      _err(social.read_chat(d, "Alice", c1, after_msg_id="many")))
check("read: foreign agent -> unknown chat",
      social.read_chat(d, "Dave", c1) == {"error": "unknown chat"})
check("read: nonexistent chat -> unknown chat",
      social.read_chat(d, "Alice", "c999") == {"error": "unknown chat"})

# A chat created by other agents is invisible, too.
d = case()
foreign = social.create_chat(d, "Bob", ["Carol"])["chat_id"]
social.send_message(d, "Carol", foreign, "secret")
check("read: never-member foreign chat -> unknown chat",
      social.read_chat(d, "Alice", foreign) == {"error": "unknown chat"})

# Leaving hides the chat from the leaver.
d = case()
left = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
social.send_message(d, "Bob", left, "x")
social.leave_chat(d, "Alice", left)
check("read: chat left by the agent -> unknown chat",
      social.read_chat(d, "Alice", left) == {"error": "unknown chat"})

# A range over 12000 chars must fail fast and mark nothing read.
d = case()
big = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
m_first = social.send_message(d, "Bob", big, "a" * 7000)["msg_id"]
m_second = social.send_message(d, "Bob", big, "b" * 7000)["msg_id"]
wide = social.read_chat(d, "Alice", big)
check("read: text over 12000 chars -> exact fail-fast error",
      wide == {"error": "requested range exceeds read limit — narrow it"}, wide)
check("read: fail-fast left unread untouched",
      (chat(social.list_chats(d, "Alice"), big) or {}).get("unread") == 2)
narrow = social.read_chat(d, "Alice", big, limit=1)
check("read: narrow read after fail-fast still returns the first message "
      "(read pointer not advanced)", msg_ids(narrow) == [m_first],
      msg_ids(narrow))
narrow2 = social.read_chat(d, "Alice", big, limit=1)
check("read: narrow read then returns the second message",
      msg_ids(narrow2) == [m_second], msg_ids(narrow2))

# ===========================================================================
# 4. send_message
# ===========================================================================
print("\n-- send_message --")

d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
c2 = social.create_chat(d, "Alice", ["Carol"])["chat_id"]
i1 = social.send_message(d, "Bob", c1, "x1")["msg_id"]
i2 = social.send_message(d, "Carol", c2, "x2")["msg_id"]
i3 = social.send_message(d, "Bob", c1, "x3")["msg_id"]
check("send: message ids are integers", all(isinstance(i, int) for i in (i1, i2, i3)),
      (i1, i2, i3))
check("send: message ids are globally monotonic across chats",
      i1 < i2 < i3, (i1, i2, i3))
check("send: foreign chat -> unknown chat",
      social.send_message(d, "Dave", c1, "hi") == {"error": "unknown chat"})
check("send: nonexistent chat -> unknown chat",
      social.send_message(d, "Alice", "c999", "hi") == {"error": "unknown chat"})

# Reply pointer: valid in the same chat, echoed by read_chat; invalid and
# cross-chat targets are rejected.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
c2 = social.create_chat(d, "Alice", ["Carol"])["chat_id"]
question = social.send_message(d, "Bob", c1, "question")["msg_id"]
answer = social.send_message(d, "Alice", c1, "answer", reply_to=question)
check("send: valid reply_to is accepted", "msg_id" in answer, answer)
read_back = social.read_chat(d, "Bob", c1, after_msg_id=0)["messages"]
by_id = {m["msg_id"]: m for m in read_back}
check("send: reply_to is echoed by read_chat",
      by_id.get(answer.get("msg_id"), {}).get("reply_to") == question, read_back)
check("send: a plain message has reply_to None",
      by_id.get(question, {}).get("reply_to") is None, read_back)
check("send: unknown reply_to -> error",
      social.send_message(d, "Alice", c1, "x", reply_to=99999)
      == {"error": "unknown reply_to: 99999"})
other_chat_msg = social.send_message(d, "Carol", c2, "other chat")["msg_id"]
check("send: reply_to from another chat -> error",
      social.send_message(d, "Alice", c1, "x", reply_to=other_chat_msg)
      == {"error": f"unknown reply_to: {other_chat_msg}"})

# Content validation.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
check("send: empty content -> empty error",
      social.send_message(d, "Alice", c1, "") == {"error": "empty content"})
check("send: non-string content -> error",
      _err(social.send_message(d, "Alice", c1, 123)))
check("send: content over 8000 chars -> token-limit error",
      social.send_message(d, "Alice", c1, "x" * 8001)
      == {"error": "content exceeds 2000 tokens"})
check("send: exactly 8000 chars is accepted",
      "msg_id" in social.send_message(d, "Alice", c1, "y" * 8000))

# Sending does not advance the sender's read pointer: the other agent's
# earlier unread messages are not swallowed.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
from_bob = social.send_message(d, "Bob", c1, "unread from Bob")["msg_id"]
mine = social.send_message(d, "Alice", c1, "mine")["msg_id"]
view = chat(social.list_chats(d, "Alice"), c1) or {}
check("send: sending does not advance the read pointer (unread stays 1)",
      view.get("unread") == 1 and view.get("total") == 2, view)
seen = social.read_chat(d, "Alice", c1)
check("send: the other agent's unread is still readable after own send",
      msg_ids(seen) == [from_bob, mine], seen)

# ===========================================================================
# 5. search_messages
# ===========================================================================
print("\n-- search_messages --")

d = case()
c1 = social.create_chat(d, "Alice", ["Bob"], title="own one")["chat_id"]
m_hello = social.send_message(d, "Bob", c1, "Hello World")["msg_id"]
m_pct = social.send_message(d, "Bob", c1, "100% done")["msg_id"]
m_under = social.send_message(d, "Bob", c1, "snake_case_name")["msg_id"]
m_slash = social.send_message(d, "Alice", c1, "back\\slash")["msg_id"]
m_multi = social.send_message(d, "Bob", c1, "line one\nline two")["msg_id"]
m_needle = social.send_message(d, "Bob", c1, "needle " + "z" * 200)["msg_id"]
m_bob = social.send_message(d, "Bob", c1, "filter target bob")["msg_id"]
m_alice = social.send_message(d, "Alice", c1, "filter target alice")["msg_id"]
c2 = social.create_chat(d, "Alice", ["Carol"], title="own two")["chat_id"]
m_hello2 = social.send_message(d, "Carol", c2, "hello again")["msg_id"]
c3 = social.create_chat(d, "Bob", ["Carol"], title="foreign")["chat_id"]
m_secret = social.send_message(d, "Carol", c3, "secret hello")["msg_id"]

found = social.search_messages(d, "Alice", "hello")
check("search: finds messages in the agent's own chats",
      snippet_ids(found) == {m_hello, m_hello2}, found)
check("search: foreign chat never leaks",
      m_secret not in (snippet_ids(found) or set())
      and all(s["chat_id"] != c3 for s in found.get("snippets", [])), found)
upper = social.search_messages(d, "Alice", "HELLO")
check("search: ASCII case-insensitive matching",
      snippet_ids(upper) == snippet_ids(found), upper)

filtered = social.search_messages(d, "Alice", "hello", chat_id=c1)
check("search: chat_id filter restricts to one chat",
      snippet_ids(filtered) == {m_hello}, filtered)
filtered2 = social.search_messages(d, "Alice", "hello", chat_id=c2)
check("search: chat_id filter on another own chat",
      snippet_ids(filtered2) == {m_hello2}, filtered2)
none_here = social.search_messages(d, "Alice", "snake", chat_id=c2)
check("search: no match in a filtered chat -> empty snippets",
      none_here == {"snippets": []}, none_here)
check("search: chat_id filter on a foreign chat -> unknown chat",
      social.search_messages(d, "Alice", "hello", chat_id=c3)
      == {"error": "unknown chat"})

from_bob = social.search_messages(d, "Alice", "filter target", from_agent="Bob")
from_alice = social.search_messages(d, "Alice", "filter target", from_agent="Alice")
check("search: from_agent filter picks only that sender",
      snippet_ids(from_bob) == {m_bob} and snippet_ids(from_alice) == {m_alice},
      (from_bob, from_alice))
check("search: from_agent with no match -> empty snippets",
      social.search_messages(d, "Alice", "filter target", from_agent="Ghost")
      == {"snippets": []})

pct = social.search_messages(d, "Alice", "%")
check("search: % is a literal character, not a wildcard",
      snippet_ids(pct) == {m_pct}, pct)
under = social.search_messages(d, "Alice", "_")
check("search: _ is a literal character, not a wildcard",
      snippet_ids(under) == {m_under}, under)
backslash = social.search_messages(d, "Alice", "\\")
check("search: backslash is a literal character",
      snippet_ids(backslash) == {m_slash}, backslash)
check("search: literal '100%' matches",
      snippet_ids(social.search_messages(d, "Alice", "100%")) == {m_pct})

flat = social.search_messages(d, "Alice", "line one")
flat_snippets = flat.get("snippets", [])
check("search: preview flattens whitespace and newlines to single spaces",
      len(flat_snippets) == 1
      and flat_snippets[0]["preview"] == "line one line two", flat)
trunc = social.search_messages(d, "Alice", "needle")
trunc_snippets = trunc.get("snippets", [])
check("search: preview truncates to 80 chars with a trailing ellipsis",
      len(trunc_snippets) == 1
      and len(trunc_snippets[0]["preview"]) == 80
      and trunc_snippets[0]["preview"] == "needle " + "z" * 72 + "…",
      trunc_snippets[:1])
check("search: snippet dict has the contract fields",
      trunc_snippets
      and set(trunc_snippets[0]) == {"msg_id", "chat_id", "from", "preview", "ts"},
      trunc_snippets[:1])
check("search: snippet carries the sender",
      trunc_snippets and trunc_snippets[0]["from"] == "Bob", trunc_snippets[:1])
check("search: searching foreign text as a non-member finds nothing",
      social.search_messages(d, "Dave", "secret") == {"snippets": []})
check("search: empty pattern -> error",
      social.search_messages(d, "Alice", "") == {"error": "empty pattern"})
check("search: non-string pattern -> error",
      _err(social.search_messages(d, "Alice", 123)))
check("search: non-integer limit -> error",
      _err(social.search_messages(d, "Alice", "hello", limit="many")))

# Limit defaults and clamping need more matches than the cap.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
for i in range(205):
    social.send_message(d, "Bob", c1, f"needle {i:03d}")
default_limit = social.search_messages(d, "Alice", "needle")
check("search: default limit is 20",
      len(default_limit.get("snippets", [])) == 20,
      len(default_limit.get("snippets", [])))
clamped = social.search_messages(d, "Alice", "needle", limit=1000)
check("search: limit=1000 is clamped to 200",
      len(clamped.get("snippets", [])) == 200,
      len(clamped.get("snippets", [])))
zero_limit = social.search_messages(d, "Alice", "needle", limit=0)
check("search: limit=0 is clamped up to 1",
      len(zero_limit.get("snippets", [])) == 1,
      len(zero_limit.get("snippets", [])))

# read_chat shares the same hard cap on one result.
read_clamped = social.read_chat(d, "Alice", c1, after_msg_id=0, limit=1000)
check("read: limit=1000 is clamped to 200 messages",
      len(read_clamped.get("messages", [])) == 200,
      len(read_clamped.get("messages", [])))

# ===========================================================================
# 6. leave_chat
# ===========================================================================
print("\n-- leave_chat --")

d = case()
c1 = social.create_chat(d, "Alice", ["Bob"], title="to leave")["chat_id"]
m1 = social.send_message(d, "Bob", c1, "before leave")["msg_id"]
left = social.leave_chat(d, "Alice", c1)
check("leave: returns ok", left == {"ok": True}, left)
check("leave: chat disappears from the leaver's list_chats",
      social.list_chats(d, "Alice") == {"chats": []})
check("leave: the leaver can no longer read it",
      social.read_chat(d, "Alice", c1) == {"error": "unknown chat"})
check("leave: the leaver can no longer search it",
      social.search_messages(d, "Alice", "before") == {"snippets": []})
check("leave: the leaver can no longer send to it",
      social.send_message(d, "Alice", c1, "still here")
      == {"error": "unknown chat"})
check("leave: leaving twice -> unknown chat",
      social.leave_chat(d, "Alice", c1) == {"error": "unknown chat"})
check("leave: never a member -> unknown chat",
      social.leave_chat(d, "Dave", c1) == {"error": "unknown chat"})

bob_list = social.list_chats(d, "Bob")
check("leave: other participants still see the chat",
      [c["chat_id"] for c in bob_list["chats"]] == [c1], bob_list)
bob_view = chat(bob_list, c1) or {}
check("leave: participants now lists only the remaining active names",
      bob_view.get("participants") == ["Bob"], bob_view)
bob_read = social.read_chat(d, "Bob", c1)
check("leave: messages sent before leaving still exist for others",
      msg_ids(bob_read) == [m1], bob_read)
check("leave: other participants can still send",
      "msg_id" in social.send_message(d, "Bob", c1, "after leave"))
check("leave: the chat is not deleted for others",
      social.read_chat(d, "Bob", c1, after_msg_id=0) is not None)

# A chat whose active set no longer matches must not block recreating the set.
recreated = social.create_chat(d, "Alice", ["Bob"])
check("leave: the left chat does not warn for the same participant set",
      recreated == {"chat_id": "c2"}, recreated)

# ===========================================================================
# 7. Notifications
# ===========================================================================
print("\n-- notifications --")

# DM: always preview the latest unread message.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"], title="dm work")["chat_id"]
m_old = social.send_message(d, "Bob", c1, "old message")["msg_id"]
m_new = social.send_message(d, "Bob", c1, "Hi Alice\nthere")["msg_id"]
info = social.unread_info(d, "Alice")
check("notify: unread_info has one item for the unread DM", len(info) == 1, info)
item = info[0] if info else {}
check("notify: unread_info item has the contract fields",
      set(item) == {"chat_id", "title", "unread", "preview", "sender",
                    "mention", "ts"}, item)
check("notify: DM unread count", item.get("unread") == 2, item)
check("notify: DM preview is the latest unread message",
      item.get("preview") == "Hi Alice there", item)
check("notify: DM sender is the latest unread sender",
      item.get("sender") == "Bob", item)
check("notify: DM is not a mention", item.get("mention") is False, item)
check("notify: unread ts is a number", isinstance(item.get("ts"), (int, float)),
      item)
expected_dm = ('Unread chats:\n'
               '  c1 (dm work): 2 new\n'
               '  DM from Bob in c1: "Hi Alice there"')
rendered = social.render_notifications(d, "Alice")
check("notify: render_notifications DM format", rendered == expected_dm,
      repr(rendered))
check("notify: render_notifications is idempotent",
      social.render_notifications(d, "Alice") == rendered)
check("notify: repeated render does not change unread counts",
      social.unread_counts(d, "Alice") == {"c1": 2},
      social.unread_counts(d, "Alice"))
after_render = social.read_chat(d, "Alice", c1)
check("notify: rendering does not advance the read pointer",
      msg_ids(after_render) == [m_old, m_new], after_render)
check("notify: empty string once everything is read",
      social.render_notifications(d, "Alice") == "")
check("notify: unread_counts is empty once everything is read",
      social.unread_counts(d, "Alice") == {})

# Group chat: only an @mention produces a preview.
d = case()
g = social.create_chat(d, "Alice", ["Bob", "Carol"], title="grp")["chat_id"]
social.send_message(d, "Bob", g, "@Alice please review")
social.send_message(d, "Carol", g, "hello all")
info = social.unread_info(d, "Alice")
item = info[0] if info else {}
check("notify: group unread count", item.get("unread") == 2, info)
check("notify: group mention detected", item.get("mention") is True, item)
check("notify: group mention preview is the mentioning message",
      item.get("preview") == "@Alice please review", item)
expected_mention = ('Unread chats:\n'
                    '  c1 (grp): 2 new\n'
                    '  @mention in c1: "@Alice please review"')
check("notify: render_notifications group @mention format",
      social.render_notifications(d, "Alice") == expected_mention,
      repr(social.render_notifications(d, "Alice")))

# Group chat without a mention: count only, no preview line; empty title
# falls back to the chat id.
d = case()
g = social.create_chat(d, "Alice", ["Bob", "Carol"], title="")["chat_id"]
social.send_message(d, "Bob", g, "hello all")
social.send_message(d, "Carol", g, "just chatting")
rendered = social.render_notifications(d, "Alice")
check("notify: group without mention has no preview line",
      "@mention" not in rendered and "DM from" not in rendered, repr(rendered))
check("notify: empty title falls back to the chat id",
      rendered == "Unread chats:\n  c1 (c1): 2 new", repr(rendered))
check("notify: group without mention has no preview in unread_info",
      social.unread_info(d, "Alice")[0].get("preview") is None,
      social.unread_info(d, "Alice"))

# Standalone-token matching: @Alice yes, @Alice2 no, @alice no (case-sensitive).
d = case()
g = social.create_chat(d, "Alice", ["Bob", "Carol"], title="tokens")["chat_id"]
social.send_message(d, "Bob", g, "@Alice2 not me")
item = social.unread_info(d, "Alice")[0]
check("notify: @Alice2 is not a standalone mention",
      item.get("mention") is False and item.get("preview") is None, item)
social.send_message(d, "Bob", g, "@alice lower case")
item = social.unread_info(d, "Alice")[0]
check("notify: mention matching is case-sensitive",
      item.get("mention") is False and item.get("preview") is None, item)
social.send_message(d, "Bob", g, "@Alice, yes")
item = social.unread_info(d, "Alice")[0]
check("notify: trailing comma still counts as a standalone mention",
      item.get("mention") is True and item.get("preview") == "@Alice, yes",
      item)

# Mention preview is used even when a later unread message has no mention.
d = case()
g = social.create_chat(d, "Alice", ["Bob", "Carol"], title="late")["chat_id"]
social.send_message(d, "Bob", g, "@Alice earlier mention")
social.send_message(d, "Carol", g, "later plain message")
item = social.unread_info(d, "Alice")[0]
check("notify: group preview prefers an unread mentioning message",
      item.get("preview") == "@Alice earlier mention" and item.get("mention"),
      item)

# unread_info is sorted by ts descending and skips fully-read chats.
d = case()
one = social.create_chat(d, "Alice", ["Bob"], title="one")["chat_id"]
social.send_message(d, "Bob", one, "first")
time.sleep(0.05)
two = social.create_chat(d, "Alice", ["Carol"], title="two")["chat_id"]
social.send_message(d, "Carol", two, "second")
items = social.unread_info(d, "Alice")
check("notify: unread_info is sorted by ts descending",
      [i["chat_id"] for i in items] == [two, one], items)
check("notify: unread_info only includes chats with unread",
      len(items) == 2, items)
social.read_chat(d, "Alice", two)
check("notify: a fully read chat drops out of unread_info",
      [i["chat_id"] for i in social.unread_info(d, "Alice")] == [one])
check("notify: unread_counts reports only unread chats",
      social.unread_counts(d, "Alice") == {"c1": 1},
      social.unread_counts(d, "Alice"))

# ===========================================================================
# 8. apply() dispatcher
# ===========================================================================
print("\n-- apply --")

d = case()
r = social.apply(d, "Alice", "create_chat", {"participants": ["Bob"], "title": "t"})
check("apply: create_chat dispatch", r == {"chat_id": "c1"}, r)
r = social.apply(d, "Alice", "list_chats", {})
check("apply: list_chats dispatch",
      [c["chat_id"] for c in r.get("chats", [])] == ["c1"], r)
r = social.apply(d, "Alice", "send_message", {"chat_id": "c1", "content": "hi"})
check("apply: send_message dispatch", r == {"msg_id": 1}, r)
r = social.apply(d, "Alice", "read_chat", {"chat_id": "c1", "after_msg_id": 0})
check("apply: read_chat dispatch",
      msg_ids(r) == [1] and r.get("next_msg_id") == 1, r)
r = social.apply(d, "Alice", "search_messages", {"pattern": "hi"})
check("apply: search_messages dispatch", snippet_ids(r) == {1}, r)
r = social.apply(d, "Bob", "leave_chat", {"chat_id": "c1"})
check("apply: leave_chat dispatch", r == {"ok": True}, r)
r = social.apply(d, "Alice", "broadcast", {})
check("apply: unknown op -> exact unknown-chat-op error",
      r == {"error": "unknown chat op: broadcast"}, r)
check("apply: unknown op with empty args",
      social.apply(d, "Alice", "memory_add", None)
      == {"error": "unknown chat op: memory_add"},
      social.apply(d, "Alice", "memory_add", None))

# known_agents and force are forwarded through apply.
d = case()
r = social.apply(d, "Alice", "create_chat", {"participants": ["Ghost"]},
                 known_agents=["Alice", "Bob"])
check("apply: known_agents is forwarded", r == {"error": "unknown agent: Ghost"}, r)
social.apply(d, "Alice", "create_chat", {"participants": ["Bob"]})
warn = social.apply(d, "Alice", "create_chat", {"participants": ["Bob"]})
check("apply: duplicate warning is returned unchanged",
      warn.get("existing_chat_id") == "c1" and "chat_id" not in warn, warn)
forced = social.apply(d, "Alice", "create_chat",
                      {"participants": ["Bob"], "force": True})
check("apply: force is forwarded", forced == {"chat_id": "c2"}, forced)

# ===========================================================================
# 9. Persistence and id reuse
# ===========================================================================
print("\n-- persistence and ids --")

d = case()
c1 = social.create_chat(d, "Alice", ["Bob"], title="persist")["chat_id"]
m1 = social.send_message(d, "Bob", c1, "persist me")["msg_id"]
# Every API call reopens the database, so a new call sequence must see the
# same state.
listed = social.list_chats(d, "Alice")
again = chat(listed, c1) or {}
check("persistence: chat survives across independent calls",
      again.get("title") == "persist"
      and set(again.get("participants", [])) == {"Alice", "Bob"}, again)
reread = social.read_chat(d, "Alice", c1, after_msg_id=0)
check("persistence: messages survive across independent calls",
      [(m["msg_id"], m["text"]) for m in reread.get("messages", [])]
      == [(m1, "persist me")], reread)
check("persistence: the database is chats.db under state_dir",
      (d / "chats.db").exists(), d)
social.read_chat(d, "Alice", c1)
check("persistence: the read pointer survives across calls",
      (chat(social.list_chats(d, "Alice"), c1) or {}).get("unread") == 0)
check("persistence: a fresh read after marking read returns nothing",
      msg_ids(social.read_chat(d, "Alice", c1)) == [])

# Chat ids are monotonic and never reused after leaving.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
c2 = social.create_chat(d, "Alice", ["Carol"])["chat_id"]
social.leave_chat(d, "Alice", c1)
social.leave_chat(d, "Alice", c2)
c3 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
check("ids: chat ids stay monotonic and are never reused",
      [c1, c2, c3] == ["c1", "c2", "c3"], [c1, c2, c3])

# Message ids keep counting after a chat is left; they are never reused.
d = case()
c1 = social.create_chat(d, "Alice", ["Bob"])["chat_id"]
m1 = social.send_message(d, "Bob", c1, "one")["msg_id"]
social.leave_chat(d, "Alice", c1)
c2 = social.create_chat(d, "Alice", ["Carol"])["chat_id"]
m2 = social.send_message(d, "Carol", c2, "two")["msg_id"]
check("ids: message ids continue after leaving a chat",
      isinstance(m1, int) and isinstance(m2, int) and m2 > m1, (m1, m2))
check("ids: leaving does not delete the chat's messages",
      msg_ids(social.read_chat(d, "Bob", c1)) == [m1])

# ===========================================================================
# 10. Privacy: non-participants
# ===========================================================================
print("\n-- privacy --")

d = case()
foreign = social.create_chat(d, "Bob", ["Carol"], title="private")["chat_id"]
secret = social.send_message(d, "Carol", foreign, "secret plan")["msg_id"]
own = social.create_chat(d, "Alice", ["Bob"], title="alice-bob")["chat_id"]
social.send_message(d, "Bob", own, "for alice")

alice_list = social.list_chats(d, "Alice")
check("privacy: a foreign chat is absent from list_chats",
      all(c["chat_id"] != foreign for c in alice_list.get("chats", [])), alice_list)
check("privacy: non-participant cannot read a foreign chat",
      social.read_chat(d, "Alice", foreign) == {"error": "unknown chat"})
check("privacy: non-participant cannot send to a foreign chat",
      social.send_message(d, "Alice", foreign, "hi") == {"error": "unknown chat"})
check("privacy: non-participant cannot leave a foreign chat",
      social.leave_chat(d, "Alice", foreign) == {"error": "unknown chat"})
check("privacy: foreign chat filtered out of text search",
      social.search_messages(d, "Alice", "secret") == {"snippets": []})
check("privacy: foreign chat id in the search filter -> unknown chat",
      social.search_messages(d, "Alice", "secret", chat_id=foreign)
      == {"error": "unknown chat"})
check("privacy: from_agent cannot be used to probe a foreign chat",
      social.search_messages(d, "Alice", "plan", from_agent="Carol")
      == {"snippets": []})

# The mirror case: Carol is not in Alice+Bob's chat.
carol_list = social.list_chats(d, "Carol")
check("privacy: other agents' chat is absent from list_chats",
      all(c["chat_id"] != own for c in carol_list.get("chats", [])), carol_list)
check("privacy: non-participant cannot read another agent's chat",
      social.read_chat(d, "Carol", own) == {"error": "unknown chat"})
check("privacy: non-participant cannot send to another agent's chat",
      social.send_message(d, "Carol", own, "hi") == {"error": "unknown chat"})
check("privacy: non-participant cannot search another agent's chat text",
      social.search_messages(d, "Carol", "for alice") == {"snippets": []})
check("privacy: non-participant's chat_id filter -> unknown chat",
      social.search_messages(d, "Carol", "for", chat_id=own)
      == {"error": "unknown chat"})
check("privacy: non-participant cannot leave another agent's chat",
      social.leave_chat(d, "Carol", own) == {"error": "unknown chat"})
check("privacy: the secret message still exists for its participant",
      snippet_ids(social.search_messages(d, "Carol", "secret")) == {secret},
      social.search_messages(d, "Carol", "secret"))

# ===========================================================================
# Storage layout
# ===========================================================================
print("\n-- storage --")

parent = case()
nested = parent / "nested" / "state"
check("storage: a missing state dir is created on demand",
      social.list_chats(nested, "Alice") == {"chats": []},
      social.list_chats(nested, "Alice"))
check("storage: chats.db is created under the state dir",
      (nested / "chats.db").exists(), nested)
check("storage: state_dir accepts a str path",
      social.list_chats(str(nested), "Alice") == {"chats": []})

# ===========================================================================
# Tally
# ===========================================================================
print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    shutil.rmtree(WORK, ignore_errors=True)
    sys.exit(1)
print(f"all social checks passed ({checks} checks)")
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(0)
