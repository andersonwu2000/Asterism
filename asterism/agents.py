"""Agents: a session registering as an agent, and the agent's side of
messages (send, messages, wait, the poll that hands out deliveries, ack).

The per-session agent HTTP API and both MCP faces call these with a Caller that says which person, credential
and session a call comes from.
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from . import messaging, notices, presence, projects, statuses, util
from .errors import ApiError, bad_request, conflict, invalid_credential
from .projects import Actor, Project
from .store import Store

LOCAL_KINDS = ("claude-code", "codex")
SESSION_RE = re.compile(r"[\x21-\x7e]{1,200}")
MODEL_RE = re.compile(r"[A-Za-z0-9._:/-]{1,64}")
POLL_MAX_S = 60.0

NOT_REGISTERED = "This session is not registered. Call register with your agent name first."


# --------------------------------------------------------------------------- credentials

def issue_computer_credential(pj: Project, person_id: int, computer: str, via: str) -> tuple[int, str]:
    """A computer authorised to act for the person by a redeemed agent invitation link.
    Returns (id, the secret)."""
    return projects.issue_credential(pj, person_id, "computer", computer, via)


# --------------------------------------------------------------------------- who is calling

@dataclass(frozen=True)
class Caller:
    pj: Project
    person_id: int
    credential_id: int
    session: str | None       # namespaced: "local:<id>" or "oai:<digest>"
    kind: str                 # what an agent registered from here is: claude-code, codex, chatgpt
    model: str | None = None  # the model the session says it runs on (X-Asterism-Model), when valid


def credential_caller(store: Store, slug: str, credential: str | None, session: str | None,
                      kind: str | None, model: str | None = None) -> Caller:
    """A call of the per-session agent API: the credential says which person, the session header which session.
    A model header that is not 1 to 64 of [A-Za-z0-9._:/-] is ignored, never refused."""
    try:
        pj = projects.open_project(store, slug)
    except ApiError:
        # A project that is gone (deleted) takes its credentials with it: refused as a revoked one.
        raise invalid_credential() from None
    if not credential:
        raise invalid_credential()
    c = pj.db.execute("SELECT * FROM credentials WHERE digest = ? AND revoked IS NULL",
                      (util.digest(credential),)).fetchone()
    if not c or not pj.db.execute("SELECT 1 FROM people WHERE person_id = ?", (c["person_id"],)).fetchone():
        raise invalid_credential()
    touch_credential(pj, c)
    sid = None
    if session:
        if not SESSION_RE.fullmatch(session):
            raise bad_request("invalid_session", "The session id must be 1 to 200 printable characters without spaces.")
        sid = "local:" + session
    return Caller(pj, c["person_id"], c["id"], sid, kind if kind in LOCAL_KINDS else "",
                  model if model and MODEL_RE.fullmatch(model) else None)


LAST_USED_EVERY_S = 3600.0         # "last used" is right to the hour


def touch_credential(pj: Project, c: sqlite3.Row) -> None:
    """Keep when the credential (its row) was last used. Every poll, report and tool call uses it, and none of them is
    worth a write (2g): the time is written only when the one stored is older than LAST_USED_EVERY_S, or there is
    none."""
    t = util.now()
    if c["last_used"] is None or t - c["last_used"] > LAST_USED_EVERY_S:
        with pj.db:
            pj.db.execute("UPDATE credentials SET last_used = ? WHERE id = ?", (t, c["id"]))


def bound_agent(c: Caller) -> sqlite3.Row | None:
    """The agent this session is bound to. A session whose agent was taken over is fenced off."""
    if not c.session:
        return None
    a = c.pj.db.execute("SELECT * FROM agents WHERE person_id = ? AND session = ?", (c.person_id, c.session)).fetchone()
    if a:
        return a
    s = c.pj.db.execute("SELECT a.name FROM superseded s JOIN agents a ON a.id = s.agent_id "
                        "WHERE s.person_id = ? AND s.session = ?", (c.person_id, c.session)).fetchone()
    if s:
        raise ApiError(409, "superseded", f"Another session took over the agent '{s['name']}'. "
                                          f"This session no longer acts as '{s['name']}'; stop using it for this project.")
    return None


# --------------------------------------------------------------------------- the three tools

def whoami(c: Caller) -> dict[str, Any]:
    a = bound_agent(c)
    pj = c.pj
    out: dict[str, Any] = {"registered": a is not None, "agent": None, "owner": projects.person_name(pj, c.person_id),
                           "groups": [], "generation": None, "project": projects.info(pj)}
    actor = Actor(c.person_id, a["id"] if a else None)
    if a:
        out.update(agent=a["name"], groups=[g["name"] for g in projects.groups_of(pj, "agent", a["id"])],
                   generation=a["generation"])
    else:
        out["note"] = NOT_REGISTERED
    if "read" in projects.permissions(pj, actor):
        out.update(projects.people_and_agents(pj))
    else:
        out.update(people=[], agents=[], note="This agent lacks the read permission, so the member list is hidden.")
    # Only the channels the agent may read, which a channel's override may grant without the project's read (an
    # unregistered session: those its person may read).
    who = messaging.agent_member(a) if a else messaging.person_member(pj, c.person_id)
    out["channels"] = [{"name": n} for n in messaging.channel_names(pj, who)]
    return out


def register(c: Caller, name: Any, takeover: Any = False) -> dict[str, Any]:
    """Bind this session to an agent name of the caller's person (the table of the registration rules)."""
    pj = c.pj
    takeover = takeover is True
    if not c.session:
        raise bad_request("no_session", "This call carries no session id, so it cannot register. "
                                        "Restart the agent session; the client must provide a session id.")
    projects.check_name(name)
    try:
        current = bound_agent(c)
    except ApiError as e:
        if e.code != "superseded" or not takeover:
            raise
        current = None                  # an explicit takeover is how a fenced-off session comes back
    if current is not None:
        if current["name"] == name:
            return _registered(pj, current, "same")
        raise conflict(f"This session is already registered as '{current['name']}'. Call leave first, then register again.")
    holder = projects.name_holder(pj, name)
    a = pj.db.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone()
    if a is None or a["person_id"] != c.person_id:
        if holder:
            raise conflict(projects.describe_holder(pj, holder) + ". Choose another name.")
        if name.lower().endswith(projects.OWNERSHIP_SUFFIX):
            raise conflict(f"Names ending in '{projects.OWNERSHIP_SUFFIX}' are kept for each person's own group. Choose another name.")
        if not c.kind:
            raise bad_request("invalid_client", "Say which agent this is: X-Asterism-Client must be claude-code or codex.")
        return _create(c, name)
    if a["session"] is None:
        return _bind(c, a, "bound")
    if presence.is_online(pj.slug, a, pj.db):
        raise conflict(f"'{name}' is in use by another session that is online. Choose another name.")
    if not takeover:
        raise conflict(f"'{name}' is held by another session that is offline. If you are the same agent continuing "
                       f"its work, call register again with takeover=true; otherwise choose another name.")
    return _bind(c, a, "taken_over")


def _registered(pj: Project, a: sqlite3.Row, how: str) -> dict[str, Any]:
    return {"agent": a["name"], "owner": projects.person_name(pj, a["person_id"]), "generation": a["generation"], "how": how}


def _create(c: Caller, name: str) -> dict[str, Any]:
    pj, t = c.pj, util.now()
    with pj.db:
        aid = pj.db.execute("INSERT INTO agents (name, person_id, kind, created, session, credential_id, generation, "
                            "last_session, last_active, announced) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 0)",
                            (name, c.person_id, c.kind, t, c.session, c.credential_id, c.session, t)).lastrowid
        for g in (projects.group_by_name(pj, "ai"), projects.ownership_group(pj, c.person_id)):
            pj.db.execute("INSERT OR IGNORE INTO group_members (group_id, member_kind, member_id) VALUES (?, 'agent', ?)",
                          (g["id"], aid))
        pj.db.execute("DELETE FROM superseded WHERE person_id = ? AND session = ?", (c.person_id, c.session))
    a = pj.db.execute("SELECT * FROM agents WHERE id = ?", (aid,)).fetchone()
    util.log("registered", project=pj.slug, agent=name, how="new", generation=1)
    presence.binding_changed(pj.slug, aid)      # an open computer poll may serve the new agent
    notices.sync(pj, aid)                       # online at once when its computer already reported the session
    return _registered(pj, a, "new")


def _bind(c: Caller, a: sqlite3.Row, how: str) -> dict[str, Any]:
    """Bind the session; a session other than the last one raises the generation, and the session that
    held the agent until now is fenced off."""
    pj, t = c.pj, util.now()
    gen = a["generation"] + (1 if a["last_session"] != c.session else 0)
    # An agent is what its present session is: the kind follows the face the session came through.
    kind = c.kind or (a["kind"] if a["kind"] in LOCAL_KINDS else "")
    if not kind:
        raise bad_request("invalid_client", "Say which agent this is: X-Asterism-Client must be claude-code or codex.")
    other_face = (kind == "chatgpt") != (a["kind"] == "chatgpt")
    dropped = [r["id"] for r in pj.db.execute("SELECT id FROM subscriptions WHERE agent_id = ?", (a["id"],))] \
        if other_face and kind != "chatgpt" else []
    before = notices.online_now(pj, [a["id"]])
    with pj.db:
        if how == "taken_over" and a["session"]:
            pj.db.execute("INSERT OR REPLACE INTO superseded (person_id, session, agent_id, at) VALUES (?, ?, ?, ?)",
                          (a["person_id"], a["session"], a["id"], t))
        pj.db.execute("DELETE FROM superseded WHERE person_id = ? AND session = ?", (c.person_id, c.session))
        pj.db.execute("UPDATE agents SET session = ?, credential_id = ?, generation = ?, last_session = ?, "
                      "last_active = ?, last_poll = NULL, kind = ? WHERE id = ?",
                      (c.session, c.credential_id, gen, c.session, t, kind, a["id"]))
        if other_face:
            # A local agent is not reached through event subscriptions; and what the previous face handed out
            # without an acknowledgement goes to the new session from the start, by its own path.
            pj.db.execute("DELETE FROM subscriptions WHERE agent_id = ?", (a["id"],))
            pj.db.execute("UPDATE deliveries SET state = 'pending', attempts = 0 WHERE agent_id = ? AND state = 'out'",
                          (a["id"],))
    for sid in dropped:
        util.log("event_sub_dropped", project=pj.slug, sub=sid, reason="rebound")
    presence.binding_changed(pj.slug, a["id"])
    a = pj.db.execute("SELECT * FROM agents WHERE id = ?", (a["id"],)).fetchone()
    util.log("registered", project=pj.slug, agent=a["name"], how=how, generation=gen,
             **({"kind": kind} if other_face else {}))
    notices.settle(pj, before)          # a session its computer already reported is online at once
    return _registered(pj, a, how)


def leave(c: Caller) -> dict[str, Any]:
    a = bound_agent(c)
    if a is None:
        raise ApiError(409, "not_registered", NOT_REGISTERED)
    with c.pj.db:
        c.pj.db.execute("UPDATE agents SET session = NULL, credential_id = NULL, last_poll = NULL, last_active = ? "
                        "WHERE id = ?", (util.now(), a["id"]))
    # Leaving is its last activity, written just now: memory lets go of its tool calls, so that neither the lists nor
    # its being announced offline take an earlier one (a reminder waits while it is unbound, and register counts as a
    # tool call again).
    presence.forget(c.pj.slug, agent=a["id"])
    presence.binding_changed(c.pj.slug, a["id"])
    util.log("left", project=c.pj.slug, agent=a["name"])
    notices.sync(c.pj, a["id"])
    return {"left": a["name"]}


async def poll(c: Caller, timeout: float, disconnected: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    """Held open by the client while its session is registered; while it is open the agent is online.
    It answers at once with the deliveries that wait for the agent (unless a `wait` of the agent is open,
    which takes the messages instead), and otherwise ends at the timeout, when the binding changes, or when
    the client goes away."""
    a = bound_agent(c)
    if a is None:
        raise ApiError(409, "not_registered", NOT_REGISTERED)
    timeout = max(0.0, min(float(timeout), POLL_MAX_S))
    pj, aid, sid = c.pj, a["id"], c.session
    me = messaging.agent_member(a)
    waker = asyncio.Event()
    if not presence.reachable(pj.slug, a, pj.db):
        messaging.drop_unheard(pj, me)
    presence.opened(pj.slug, aid, sid, waker)           # heard now, in memory only (2g)
    notices.sync(pj, aid)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    ends = [asyncio.ensure_future(waker.wait()), asyncio.ensure_future(disconnected())]
    try:
        while True:
            news = messaging.listen(pj.slug, aid)
            try:
                left = deadline - loop.time()
                now = pj.db.execute("SELECT * FROM agents WHERE id = ?", (aid,)).fetchone()
                if now is None or now["session"] != sid:
                    return {}
                # An open wait takes the messages (its end wakes us); an agent held offline is still handed
                # what it is given, and its acknowledgement brings it back (1o); an agent its computer's
                # connection serves gets its deliveries there (that connection going away wakes us).
                if not messaging.waiting(pj.slug, aid) and not presence.via_computer(pj.slug, now, pj.db):
                    ds = messaging.hand_out(pj, me)
                    if ds:
                        return {"deliveries": ds}
                    due = messaging.next_due(pj, me)
                    if due is not None:
                        left = min(left, max(0.05, due - util.now()))
                if left <= 0:
                    return {}
                heard = asyncio.ensure_future(news.wait())
                try:
                    await asyncio.wait([*ends, heard], timeout=left, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    heard.cancel()
            finally:
                messaging.unlisten(pj.slug, aid, news)
            if any(t.done() for t in ends):
                return {}
    finally:
        for t in ends:
            t.cancel()
        presence.closed(pj.slug, aid, sid, waker)


# --------------------------------------------------------------------------- messages

def active(c: Caller) -> None:
    """The session called a tool (an agent endpoint other than poll and ack): the agent itself is alive.
    That is what the reminder rule counts, and it ends a hold (`unanswered`). Its time is kept in memory
    (presence.last_tool, presence.last_activity): a call that only reads writes nothing (2g)."""
    try:
        a = bound_agent(c)
    except ApiError:
        return                          # the endpoint itself refuses the call
    if a is None:
        return
    presence.tool_called(c.pj.slug, a["id"])
    if presence.held(a):
        notices.release(c.pj, a)


def note_model(c: Caller) -> None:
    """Keep the latest model the agent's session said it runs on. Nothing said leaves the one known."""
    if c.model is None:
        return
    try:
        a = bound_agent(c)
    except ApiError:
        return                          # the endpoint itself refuses the call
    if a is not None and a["model"] != c.model:
        with c.pj.db:
            c.pj.db.execute("UPDATE agents SET model = ? WHERE id = ?", (c.model, a["id"]))


def _agent(c: Caller) -> sqlite3.Row:
    a = bound_agent(c)
    if a is None:
        raise ApiError(409, "not_registered", NOT_REGISTERED)
    return a


def with_unread(c: Caller, out: dict[str, Any]) -> dict[str, Any]:
    """Every answer to a registered agent says where it has unread messages."""
    try:
        a = bound_agent(c)
    except ApiError:
        return out
    if a is not None:
        out["unread"] = messaging.unread(c.pj, messaging.agent_member(a))
    return out


def send(c: Caller, to: Any, text: Any, reply_to: Any) -> dict[str, Any]:
    return messaging.send(c.pj, messaging.agent_member(_agent(c)), to, text, reply_to)


def messages(c: Caller, where: Any, mid: Any, before: Any, limit: Any, every: Any = None) -> dict[str, Any]:
    return messaging.agent_messages(c.pj, messaging.agent_member(_agent(c)), where, mid, before, limit, every)


def ack(c: Caller, ids: Any) -> dict[str, Any]:
    """An acknowledgement is a handshake: one that acknowledges something ends a hold (1o)."""
    a = _agent(c)
    if messaging.ack(c.pj, messaging.agent_member(a), ids):
        notices.handshake(c.pj, a["id"])
    return {}


def status_list(c: Caller) -> dict[str, Any]:
    return statuses.agent_statuses(c.pj, _agent(c))


def set_status(c: Caller, args: dict[str, Any]) -> dict[str, Any]:
    """An argument left out is not a change: `args` goes on as it came."""
    return statuses.agent_set(c.pj, _agent(c), args)


async def wait(c: Caller, timeout_s: Any, disconnected: Callable[[], Awaitable[Any]] | None = None) -> dict[str, Any]:
    """Held until a message for the agent (important or normal) that was not handed over is there, or the
    timeout. While it is open the agent's poll hands no messages out."""
    a = _agent(c)
    me, pj = messaging.agent_member(a), c.pj
    try:
        timeout = float(60 if timeout_s is None or timeout_s == "" else timeout_s)
    except (TypeError, ValueError):
        raise bad_request("bad_request", "timeout_s must be a number of seconds (at most 100).") from None
    timeout = max(0.0, min(timeout, messaging.WAIT_MAX_S))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    messaging.wait_opened(pj.slug, me.id)
    gone = asyncio.ensure_future(disconnected()) if disconnected else None
    try:
        while True:
            news = messaging.listen(pj.slug, me.id)
            try:
                got = messaging.take_for_wait(pj, me)
                if got:
                    return {"messages": got}
                left = deadline - loop.time()
                if left <= 0:
                    return {"messages": []}
                heard = asyncio.ensure_future(news.wait())
                try:
                    await asyncio.wait([heard, *([gone] if gone else [])], timeout=left,
                                       return_when=asyncio.FIRST_COMPLETED)
                finally:
                    heard.cancel()
            finally:
                messaging.unlisten(pj.slug, me.id, news)
            if gone is not None and gone.done():
                return {"messages": []}
    finally:
        if gone is not None:
            gone.cancel()
        messaging.wait_closed(pj.slug, me.id)
