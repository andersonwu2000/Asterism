"""Who is online, and when somebody was last heard. Only the server process knows which polls are open, so that lives
in memory; so does what the server hears all the time, none of which is something that happened in the project (2g):
the start and end of every poll, an agent's latest tool call, what a computer's latest report said of its sessions'
last activity and of its quotas, the beat of an open page. The database is written when something changes, not at
every heartbeat. Each such value has one reader here that takes memory's when memory has one, else the stored one.

A restart does not flip anybody offline before their programs reconnect, by rules of their own: the clocks start with
the server (upkeep.server_started: who counted as connected has the usual time to come back), a computer says again
what it sees (its program reports again whenever it could not reach the server), and what somebody leaves behind is
written when they go (notices: a computer marked disconnected, an agent announced offline; agents.leave).

Online, the one definition every part of the server uses: the agent is bound to a session, it is not held
offline (`unanswered`: a handshake failed, until a tool call, an acknowledgement or a 2xx to an event), and
- a local agent (Claude Code, Codex): either its session has a presence poll of its own open, or had one
  less than ASTERISM_OFFLINE_AFTER_S ago (the per-session API); or the credential its session came
  through has a computer poll open, or had one less than ASTERISM_OFFLINE_AFTER_S ago, and the bound
  session is in the list of sessions that computer reported (the resident program);
- a connector agent (ChatGPT): it has a live event subscription.

A local agent's deliveries go out through one path only: the computer poll while via_computer() holds,
otherwise its own per-session poll. An agent held offline is still sent what it is given through the path it has
(reachable(), 1o): the next handshake that succeeds brings it back.

The background task (upkeep) is woken through kick() whenever something may have changed what is due.
"""
from __future__ import annotations

import asyncio
import sqlite3
from collections import defaultdict
from typing import Iterable

from . import config, util

HOLDS = ("unanswered",)

_open: dict[tuple[str, int, str], int] = defaultdict(int)
_wakers: dict[tuple[str, int], set[asyncio.Event]] = defaultdict(set)
# Computer polls: (project, credential id) -> how many are open, and the events that wake them.
_computers: dict[tuple[str, int], int] = defaultdict(int)
_computer_wakers: dict[tuple[str, int], set[asyncio.Event]] = defaultdict(set)
_kick: asyncio.Event | None = None

# What the server hears all the time (2g), in memory only; forget() lets go of it.
# An agent's own polls: (project, agent id) -> session -> the start or end of its latest one. Per session, because a
# poll that ends after its session was unbound must not count for the next binding (as `WHERE session = ?` did).
_heard: dict[tuple[str, int], dict[str, float]] = {}
# A computer's polls: (project, credential id) -> the start or end of its latest one.
_computer_heard: dict[tuple[str, int], float] = {}
# A computer's latest report: (project, credential id) -> session -> its last activity (None: not said); its latest
# quotas (JSON) with when they were reported.
_reports: dict[tuple[str, int], dict[str, float | None]] = {}
_quotas: dict[tuple[str, int], tuple[str, float]] = {}
# (project, agent id) -> its latest tool call; (project, person id) -> the latest beat of an open page of theirs.
_tools: dict[tuple[str, int], float] = {}
_beats: dict[tuple[str, int], float] = {}


def held(a: sqlite3.Row) -> bool:
    return a["offline_reason"] in HOLDS


def subscribed(db: sqlite3.Connection, agent_id: int) -> bool:
    return db.execute("SELECT 1 FROM subscriptions WHERE agent_id = ? AND expires > ?",
                      (agent_id, util.now())).fetchone() is not None


def polling(slug: str, a: sqlite3.Row) -> bool:
    return bool(a["session"]) and _open.get((slug, a["id"], a["session"]), 0) > 0


def computer_heard(slug: str, c: sqlite3.Row) -> float | None:
    """When the computer behind this credential (its row) was last heard: the start or end of its latest poll since
    the server started, else what was written when it went (credentials.last_poll, its "last seen")."""
    t = _computer_heard.get((slug, c["id"]))
    return t if t is not None else c["last_poll"]


def computer_connected(slug: str, cred_id: int | None, db: sqlite3.Connection) -> bool:
    """The computer behind this credential has its connection open, or had it less than
    ASTERISM_OFFLINE_AFTER_S ago; a revoked credential is never connected."""
    if not cred_id:
        return False
    r = db.execute("SELECT id, last_poll FROM credentials WHERE id = ? AND revoked IS NULL", (cred_id,)).fetchone()
    if r is None:
        return False
    if _computers.get((slug, cred_id), 0) > 0:
        return True
    t = computer_heard(slug, r)
    return bool(t) and util.now() - t < config.get().offline_after_s


def computer_quotas(slug: str, c: sqlite3.Row) -> tuple[str | None, float | None]:
    """(The quotas as JSON, when they were reported) of the computer behind this credential (its row): its latest
    report's since the server started, else what was written when it went. (None, None): none reported."""
    q = _quotas.get((slug, c["id"]))
    return q if q is not None else (c["quotas"], c["quotas_at"])


def reported(db: sqlite3.Connection, cred_id: int | None, session: str | None) -> bool:
    """The computer behind this credential said it can wake this session. The list itself is in the database: it is
    written whenever it changes."""
    return bool(cred_id and session) and db.execute(
        "SELECT 1 FROM computer_sessions WHERE credential_id = ? AND session = ?", (cred_id, session)).fetchone() is not None


def session_active(slug: str, db: sqlite3.Connection, cred_id: int | None, session: str | None) -> float | None:
    """The session's last activity as its computer's program said it: in its latest report since the server started,
    else what was written (computer_sessions.active_at: when the list changed, and when the computer went). None: not
    said, or the session is not in the list."""
    if not (cred_id and session):
        return None
    said = _reports.get((slug, cred_id))
    if said is not None:
        return said.get(session)
    r = db.execute("SELECT active_at FROM computer_sessions WHERE credential_id = ? AND session = ?",
                   (cred_id, session)).fetchone()
    return r["active_at"] if r is not None else None


def via_computer(slug: str, a: sqlite3.Row, db: sqlite3.Connection) -> bool:
    """The agent's deliveries go out through its computer's connection rather than its own poll."""
    return a["kind"] != "chatgpt" and computer_connected(slug, a["credential_id"], db) \
        and reported(db, a["credential_id"], a["session"])


OFFLINE_BECAUSE = ("not_bound", "no_computer", "session_closed", "no_subscription", "unanswered")


def offline_because(slug: str, a: sqlite3.Row, db: sqlite3.Connection) -> str | None:
    """Why the agent is offline (one of OFFLINE_BECAUSE), or None when it is online."""
    if not a["session"]:
        return "not_bound"
    if held(a):
        return a["offline_reason"]
    return _no_path(slug, a, db)


def reachable(slug: str, a: sqlite3.Row, db: sqlite3.Connection) -> bool:
    """There is a path to hand the agent its deliveries now: it is online, or held offline (a failed handshake)
    while its poll or subscription is there. What it is given is sent through that path (1o)."""
    return bool(a["session"]) and _no_path(slug, a, db) is None


def _no_path(slug: str, a: sqlite3.Row, db: sqlite3.Connection) -> str | None:
    """Why there is no path to a bound agent (one of OFFLINE_BECAUSE), or None when there is one."""
    if a["kind"] == "chatgpt":
        return None if subscribed(db, a["id"]) else "no_subscription"
    heard = agent_heard(slug, a)
    if polling(slug, a) or (heard and util.now() - heard < config.get().offline_after_s):
        return None
    if computer_connected(slug, a["credential_id"], db):
        return None if reported(db, a["credential_id"], a["session"]) else "session_closed"
    return "no_computer"


def is_online(slug: str, a: sqlite3.Row, db: sqlite3.Connection) -> bool:
    return offline_because(slug, a, db) is None


def agent_heard(slug: str, a: sqlite3.Row) -> float | None:
    """When the agent's own poll was last heard for the session bound now (the start or end of its latest one since
    the server started), else agents.last_poll (set to NULL whenever the binding changes)."""
    t = _heard.get((slug, a["id"]), {}).get(a["session"])
    return t if t is not None else a["last_poll"]


def last_tool(slug: str, a: sqlite3.Row) -> float | None:
    """The agent's latest tool call (agents.active, what the reminder rule counts) since the server started, else
    agents.last_tool (no longer written: a tool call made before a restart does not count after it)."""
    t = _tools.get((slug, a["id"]))
    return t if t is not None else a["last_tool"]


def last_activity(slug: str, a: sqlite3.Row, db: sqlite3.Connection) -> float | None:
    """When the agent last did something, the one meaning of it in people's and agents' lists: the last activity of
    its session as its computer's program reported it (the session record's modification time), else its latest tool
    call (a connector agent, a program that does not report it), else what it left behind (agents.last_active: written
    when it registered, left or was announced offline). None: never known."""
    t = session_active(slug, db, a["credential_id"], a["session"])
    if t is not None:
        return t
    t = _tools.get((slug, a["id"]))
    return t if t is not None else a["last_active"]


def activity_held(slug: str, a: sqlite3.Row) -> float | None:
    """The agent's last activity as memory holds it (last_activity without what was written), to be written when it
    goes. None: memory holds none (since a restart, or it left)."""
    said = _reports.get((slug, a["credential_id"])) if a["credential_id"] and a["session"] else None
    t = said.get(a["session"]) if said is not None else None
    return t if t is not None else _tools.get((slug, a["id"]))


def work(slug: str, a: sqlite3.Row, db: sqlite3.Connection, online: bool | None = None) -> dict[str, object]:
    """What the agent is doing, for people (1x; agents never read it): `work` active (it did something within
    ASTERISM_ACTIVE_S), idle (online, not active) or offline; `last_active` (ISO or None)."""
    s = config.get()
    if online is None:
        online = is_online(slug, a, db)
    t = last_activity(slug, a, db)
    ago = util.now() - t if t is not None else None
    state = "offline" if not online else "active" if ago is not None and ago < s.active_s else "idle"
    return {"work": state, "last_active": util.iso(t)}


def opened(slug: str, agent_id: int, session: str, waker: asyncio.Event) -> None:
    """An agent's own poll starts: it is heard now."""
    _open[(slug, agent_id, session)] += 1
    _wakers[(slug, agent_id)].add(waker)
    _heard.setdefault((slug, agent_id), {})[session] = util.now()


def closed(slug: str, agent_id: int, session: str, waker: asyncio.Event) -> None:
    """An agent's own poll ends: it was heard until now, and has ASTERISM_OFFLINE_AFTER_S to poll again."""
    key = (slug, agent_id, session)
    _open[key] -= 1
    if _open[key] <= 0:
        del _open[key]
    _wakers[(slug, agent_id)].discard(waker)
    if not _wakers[(slug, agent_id)]:
        del _wakers[(slug, agent_id)]
    _heard.setdefault((slug, agent_id), {})[session] = util.now()
    kick()


def computer_opened(slug: str, cred_id: int, waker: asyncio.Event) -> None:
    """A computer's poll starts: it is heard now."""
    _computers[(slug, cred_id)] += 1
    _computer_wakers[(slug, cred_id)].add(waker)
    _computer_heard[(slug, cred_id)] = util.now()


def computer_closed(slug: str, cred_id: int, waker: asyncio.Event) -> None:
    """A computer's poll ends: it was heard until now, and has ASTERISM_OFFLINE_AFTER_S to poll again."""
    key = (slug, cred_id)
    _computers[key] -= 1
    if _computers[key] <= 0:
        del _computers[key]
    _computer_wakers[key].discard(waker)
    if not _computer_wakers[key]:
        del _computer_wakers[key]
    _computer_heard[key] = util.now()
    kick()


def computer_said(slug: str, cred_id: int, sessions: dict[str, float | None], quotas: str | None) -> None:
    """A computer's report: each session's last activity (the whole list: a session not in it has none), and its
    quotas (JSON) when the report carries them (kept until the next report that does)."""
    _reports[(slug, cred_id)] = sessions
    if quotas is not None:
        _quotas[(slug, cred_id)] = (quotas, util.now())


def computer_held(slug: str, cred_id: int) -> tuple[float | None, tuple[str, float] | None,
                                                    dict[str, float | None] | None]:
    """What memory holds of a computer, to be written when it goes (notices.sync_computer): when it was last heard,
    its quotas with their time, each session's last activity. None for what memory does not hold (since a restart)."""
    key = (slug, cred_id)
    return _computer_heard.get(key), _quotas.get(key), _reports.get(key)


def tool_called(slug: str, agent_id: int) -> None:
    _tools[(slug, agent_id)] = util.now()


def beat(slug: str, person_id: int) -> None:
    """An open page of the project said it is still open."""
    _beats[(slug, person_id)] = util.now()


def last_beat(slug: str, row: sqlite3.Row) -> float | None:
    """The latest beat of an open page of the person (their row in people) since the server started, else
    people.last_beat (no longer written: after a restart the next beat, 20 s at most, brings them back)."""
    t = _beats.get((slug, row["person_id"]))
    return t if t is not None else row["last_beat"]


def started(slug: str, t: float, computers: Iterable[int] = (), agents: Iterable[sqlite3.Row] = ()) -> None:
    """The server started (upkeep.server_started): these computers, and these agents' own polls for their bound
    session, count as heard at t."""
    for cid in computers:
        _computer_heard[(slug, cid)] = t
    for a in agents:
        _heard.setdefault((slug, a["id"]), {})[a["session"]] = t


def forget(slug: str, credential: int | None = None, agent: int | None = None, person: int | None = None) -> None:
    """Let go of what memory holds of a computer that went (written down by then) or whose credential was revoked, an
    agent that left or was removed, a person who was removed, or, none of them named, of a whole project that was
    deleted. Memory then holds no more than what is live, and a later one with the same id inherits nothing."""
    if credential is None and agent is None and person is None:
        for d in (_heard, _computer_heard, _reports, _quotas, _tools, _beats):
            for key in [k for k in d if k[0] == slug]:
                del d[key]
        return
    if credential is not None:
        for c in (_computer_heard, _reports, _quotas):
            c.pop((slug, credential), None)
    if agent is not None:
        _heard.pop((slug, agent), None)
        _tools.pop((slug, agent), None)
    if person is not None:
        _beats.pop((slug, person), None)


def computer_open(slug: str, cred_id: int) -> bool:
    return _computers.get((slug, cred_id), 0) > 0


def computer_changed(slug: str, cred_id: int) -> None:
    """Make the open computer polls of this credential look again (its session list changed, it was revoked)."""
    for w in list(_computer_wakers.get((slug, cred_id), ())):
        w.set()
    kick()


def binding_changed(slug: str, agent_id: int) -> None:
    """End the open polls of an agent whose session was unbound, replaced or removed; the computer polls of
    the project look again at which agents they serve. What its own polls were heard counts for no binding after
    this one (agents.last_poll is set to NULL with it)."""
    _heard.pop((slug, agent_id), None)
    for w in list(_wakers.get((slug, agent_id), ())):
        w.set()
    for (s, _), ws in list(_computer_wakers.items()):
        if s == slug:
            for w in list(ws):
                w.set()
    kick()


def kicker() -> asyncio.Event:
    """The event the background task waits on (created inside the running loop)."""
    global _kick
    _kick = asyncio.Event()
    return _kick


def kick() -> None:
    if _kick is not None:
        _kick.set()
