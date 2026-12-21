"""Computers: the agent invitation link that authorises one, and the one connection per computer and project
that the resident program holds for every agent whose session came through that computer's credential.

The connection is three calls with the computer's credential: the list of local sessions the program can wake
right now, a held poll that hands out the deliveries of all those agents, and the acknowledgements. The
delivery rules themselves (redelivery, holds, reminders, notices) are the ones of messaging and notices, per
agent; this module only decides which agents a computer serves. The same poll hands the computer the writes of the
repository's files its person chose it for (writer.py), which the program answers with a fourth call.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
from typing import Any, Awaitable, Callable

from . import agents, config, downloads, messaging, notices, presence, projects, util, writer
from .agents import Caller
from .errors import bad_request, forbidden, gone, invalid_credential
from .projects import Actor, Project
from .store import Store

POLL_MAX_S = 100.0
SESSIONS_MAX = 1000
LOCAL = "local:"
# A quota report (1x): per product, an optional plan and the windows of its limits.
QUOTA_WINDOW_RE = re.compile(r"[A-Za-z0-9]{1,16}")
QUOTA_PLAN_MAX, QUOTA_WINDOWS_MAX = 40, 8
# What a program says of itself (w3): the machine id it made once (random; it carries nothing of the computer) and its
# version.
MACHINE_RE = re.compile(r"[0-9a-f]{32}")
VERSION_RE = re.compile(r"[0-9A-Za-z.+-]{1,32}")

# Agent-facing wording, word for word from the specification.
INVITE_TEXT = ('You are invited to join the Asterism project "{project}" as an agent of {person}.\n'
               "Run one command, the one for this computer:\n"
               "macOS or Linux: `{sh}`\n"
               "Windows: `{ps}`\n"
               "The command tells you what to do next.\n"
               "What it does: it installs the Asterism program in your user's home folder, adds its tools to the product "
               "you run in (an MCP server named `asterism-local`), lets you call those tools without asking your user each "
               "time (so that you can answer when you are woken while they are away), and connects this computer to the "
               "project.\n"
               "If you are not allowed to run it, show the command to your user so that they can run it themselves.")
EXPIRED = "This invitation link has expired or was already used. Ask your user for a new one."
SAY = 'Please join the Asterism project "{project}": open {link} and follow what it says.'
# What an agent reads at /setup (2e): the install script with `allow` brings an installed computer up to date
# whatever version it runs, because the hub's scripts are always current.
SETUP_TEXT = ("This brings the Asterism program on this computer up to date.\n"
              "Run one command, the one for this computer:\n"
              "macOS or Linux: `{sh}`\n"
              "Windows: `{ps}`\n"
              "Then tell your user exactly what it printed.\n"
              "What it does: it puts the current Asterism program in place of the one in your user's home folder, lets "
              "the products that have Asterism's tools call them without asking, and for Codex adds Asterism's hooks to "
              "its `hooks.json`. It joins nothing and removes nothing.\n"
              "Do not edit Codex's `config.toml` or `hooks.json` yourself: trusting the hooks is for your user to do.\n"
              "If you are not allowed to run it, show the command to your user so that they can run it themselves.")
# The sentence a member gives an agent on a computer that joined before (2e); nothing shows it yet.
SETUP_SAY = "Please bring Asterism on this computer up to date: open {url}/setup and follow what it says."
# The product of a command a person runs, and the `--client` the program takes for it.
CLIENTS = {"claude-code": "claude", "codex": "codex"}


# --------------------------------------------------------------------------- agent invitation links

def _link(slug: str, code: str) -> str:
    return f"{config.get().public_url}/{slug}/a/{code}"


def install_commands(link: str, *more: str) -> dict[str, str]:
    """The one command per system that installs the program and joins with `link` (and `more` arguments for
    `join`), or, with `link` the word `allow`, runs `asterism allow` instead (the setup page): the only place these
    strings are built (the invitation text, the "my agents" page and the setup page use them). The Windows one
    starts powershell itself, so that it works alike typed in PowerShell, cmd.exe or Git Bash; its arguments reach
    the script through -ArgumentList, separated by commas. No execution-policy flag: the policy governs script
    files, not a script block built from a string."""
    url = config.get().public_url
    return {"macos-linux": " ".join([f"curl -fsSL {url}/install.sh | sh -s --", link, *more]),
            "windows": 'powershell -NoProfile -Command "Invoke-Command -ScriptBlock '
                       f'([scriptblock]::Create((irm {url}/install.ps1))) -ArgumentList {",".join([link, *more])}"'}


def setup_commands(link: str) -> dict[str, dict[str, str]]:
    """What a person runs to set a computer up themselves: per system, per product."""
    per_product = {product: install_commands(link, "--client", client) for product, client in CLIENTS.items()}
    return {system: {product: cmds[system] for product, cmds in per_product.items()}
            for system in install_commands(link)}


def create_invite(pj: Project, actor: Actor) -> dict[str, Any]:
    """A single-use link, valid for ASTERISM_AGENT_INVITE_TTL_S, that authorises a computer in the
    member's name. Only its digest is kept."""
    if actor.agent_id is not None:
        raise forbidden("Agents cannot invite agents.")
    projects.require(pj, actor, "manage_own_agents", "Inviting agents needs the manage_own_agents permission.")
    code = util.new_secret()
    t, ttl = util.now(), config.get().agent_invite_ttl_s
    with pj.db:
        pj.db.execute("DELETE FROM agent_invites WHERE expires < ?", (t - 86400,))
        pj.db.execute("INSERT INTO agent_invites (digest, person_id, created, expires) VALUES (?, ?, ?, ?)",
                      (util.digest(code), actor.person_id, t, t + ttl))
    util.log("agent_invite_created", project=pj.slug, person=actor.person_id)
    link = _link(pj.slug, code)
    return {"url": link, "expires_in": int(ttl), "say": SAY.format(project=projects.info(pj)["name"], link=link),
            "commands": setup_commands(link), "program": downloads.program(config.get().data)}


def _usable(store: Store, slug: str, code: str) -> tuple[Project, sqlite3.Row, str]:
    """(project, invitation, the inviting member's name) for a link that can still be used; 410 otherwise.
    An unknown project answers like an unknown link."""
    db = store.project(slug)
    row = db.execute("SELECT * FROM agent_invites WHERE digest = ?", (util.digest(code),)).fetchone() if db else None
    member = db.execute("SELECT name FROM people WHERE person_id = ?", (row["person_id"],)).fetchone() if row else None
    if not row or row["used"] or row["expires"] < util.now() or not member:
        raise gone(EXPIRED)
    return Project(store, slug, db), row, member["name"]


def invite_text(store: Store, slug: str, code: str) -> str:
    """What the agent reads at the link. Reading does not use the link up."""
    pj, _, person = _usable(store, slug, code)
    cmds = install_commands(_link(slug, code))
    return INVITE_TEXT.format(project=projects.info(pj)["name"], person=person, sh=cmds["macos-linux"],
                              ps=cmds["windows"])


def setup_text() -> str:
    """What an agent reads at /setup: the commands that put the current program in place and run `asterism allow`
    (2e). It names no project and no credential."""
    cmds = install_commands("allow")
    return SETUP_TEXT.format(sh=cmds["macos-linux"], ps=cmds["windows"])


def _machine(raw: Any) -> str | None:
    """The machine id a program sent (w3), checked; None when it sent none (a program before 0.1.13)."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not MACHINE_RE.fullmatch(raw):
        raise bad_request("bad_request", "machine must be 32 lowercase hexadecimal characters.")
    return raw


def _version(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not VERSION_RE.fullmatch(raw):
        raise bad_request("bad_request", "version must be the program's version, like 0.1.13.")
    return raw


def redeem(store: Store, slug: str, code: str, credential: str | None, computer: Any, product: Any,
           machine: Any = None) -> dict[str, Any]:
    """Redeeming the link is the consent: the computer gets a credential of the inviting member.
    A computer already authorised for that member keeps its credential. The program's machine id (w3), when it sends
    one, is kept with the credential.
    The link is used up either way, except when the request is refused."""
    pj, row, person = _usable(store, slug, code)
    if product not in agents.LOCAL_KINDS:
        raise bad_request("bad_request", "product must be one of: " + ", ".join(agents.LOCAL_KINDS))
    label = util.clean_label(computer)
    if not label:
        raise bad_request("bad_request", "computer must name this computer.")
    machine = _machine(machine)
    held = pj.db.execute("SELECT * FROM credentials WHERE digest = ? AND revoked IS NULL AND kind = 'computer'",
                         (util.digest(credential),)).fetchone() if credential else None
    if held is not None and held["person_id"] != row["person_id"]:
        raise forbidden("This computer is authorised for another member; this link is for an agent of "
                        f"{person}. Ask {person} to run it on their own computer.")
    secret = None
    if held is not None:
        cred_id = held["id"]
    else:                               # none came, or one that is revoked or unknown: authorise afresh
        cred_id, secret = agents.issue_computer_credential(pj, row["person_id"], label, "invite")
    with pj.db:
        pj.db.execute("UPDATE agent_invites SET used = ?, credential_id = ?, computer = ?, product = ? WHERE digest = ?",
                      (util.now(), cred_id, label, product, row["digest"]))
        if machine is not None:
            pj.db.execute("UPDATE credentials SET machine = ? WHERE id = ?", (machine, cred_id))
    util.log("agent_invite_redeemed", project=slug, person=row["person_id"], credential=cred_id, computer=label,
             product=product)
    info = projects.info(pj)
    return {"credential": secret, "person": person, "project": {"name": info["name"], "slug": info["slug"]}}


# --------------------------------------------------------------------------- my computers, across projects

def mine(store: Store, person_id: int) -> dict[str, Any]:
    """GET /api/me/computers: the person's computers in every project of theirs, one per machine id (a credential
    whose program sent none is a computer of its own), each with its label, the projects it joined (slug, name,
    credential id), its program's version, whether it has git, when it last polled, whether it is connected now, the
    sessions it can wake (with the agent bound to each), its quotas, and whether it writes the person's files; plus
    the person's connectors, per project. Only the person ever sees this. The label, version, git and quotas are those
    of the credential that polled last (one program reports the same to every project)."""
    machine = writer.machine_of(store.accounts(), person_id)
    by_key: dict[str, dict[str, Any]] = {}
    freshest: dict[str, float] = {}
    connectors: list[dict[str, Any]] = []
    for pj in writer.projects_of(store, person_id):
        name = projects.info(pj)["name"]
        for c in pj.db.execute("SELECT * FROM credentials WHERE person_id = ? AND revoked IS NULL ORDER BY id",
                               (person_id,)).fetchall():
            here = {"slug": pj.slug, "name": name, "credential": c["id"]}
            if c["kind"] != "computer":
                connectors.append({**here, "label": c["label"], "via": c["via"], "created": util.iso(c["created"]),
                                   "last_used": util.iso(c["last_used"])})
                continue
            key = c["machine"] or f"{pj.slug}:{c['id']}"
            item = by_key.setdefault(key, {"machine": c["machine"], "projects": [], "sessions": [], "online": False,
                                           "last_seen": None, "writer": c["machine"] is not None
                                           and c["machine"] == machine})
            item["projects"].append(here)
            item["online"] = item["online"] or presence.computer_connected(pj.slug, c["id"], pj.db)
            heard = presence.computer_heard(pj.slug, c)
            if heard is not None and (item["last_seen"] is None or heard > item["last_seen"]):
                item["last_seen"] = heard
            for r in pj.db.execute("SELECT s.product, a.name FROM computer_sessions s LEFT JOIN agents a ON "
                                   "a.credential_id = s.credential_id AND a.session = s.session "
                                   "WHERE s.credential_id = ? ORDER BY s.session", (c["id"],)):
                item["sessions"].append({"slug": pj.slug, "product": r["product"], "agent": r["name"]})
            fresh = max(heard or 0, c["created"])
            if fresh >= freshest.get(key, -1):
                freshest[key] = fresh
                item.update(label=c["label"], version=c["version"], git=None if c["git"] is None else bool(c["git"]))
                quotas, quotas_at = presence.computer_quotas(pj.slug, c)
                item["quotas"] = [dict(q, at=util.iso(quotas_at)) for q in json.loads(quotas)]                     if quotas is not None else None
    out = list(by_key.values())
    for item in out:
        item["last_seen"] = util.iso(item["last_seen"])
    return {"computers": out, "connectors": connectors, "program": downloads.program(config.get().data)}


# --------------------------------------------------------------------------- one connection per computer

def _computer(c: Caller) -> int:
    """The credential id of a computer's call; the call carries no session."""
    if c.pj.db.execute("SELECT 1 FROM credentials WHERE id = ? AND revoked IS NULL", (c.credential_id,)).fetchone() is None:
        raise invalid_credential()
    return c.credential_id


def _agents_of(pj: Project, cred_id: int) -> list[int]:
    return [r["id"] for r in pj.db.execute("SELECT id FROM agents WHERE credential_id = ?", (cred_id,))]


def _seconds(v: Any, what: str) -> float:
    """A point in time in Unix seconds, from JSON."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        raise bad_request("bad_request", f"{what} must be a time in Unix seconds.")
    return float(v)


def _quotas(raw: Any) -> list[dict[str, Any]]:
    """A report's quotas, checked: [{product, plan?, windows: [{name, used_percent, resets_at?}]}], one per product."""
    shape = ('quotas must be a list of {product, plan?, windows: [{name, used_percent, resets_at?}]}, one per '
             'product.')
    if not isinstance(raw, list) or len(raw) > len(agents.LOCAL_KINDS):
        raise bad_request("bad_request", shape)
    out: list[dict[str, Any]] = []
    for q in raw:
        if not isinstance(q, dict) or q.get("product") not in agents.LOCAL_KINDS \
                or any(o["product"] == q["product"] for o in out):
            raise bad_request("bad_request", shape)
        windows = q.get("windows")
        if not isinstance(windows, list) or len(windows) > QUOTA_WINDOWS_MAX:
            raise bad_request("bad_request", shape)
        item: dict[str, Any] = {"product": q["product"]}
        plan = q.get("plan")
        if plan is not None:
            if not isinstance(plan, str) or not 0 < len(plan) <= QUOTA_PLAN_MAX or not plan.isprintable():
                raise bad_request("bad_request", f"plan must be 1 to {QUOTA_PLAN_MAX} printable characters.")
            item["plan"] = plan
        item["windows"] = []
        for w in windows:
            used = w.get("used_percent") if isinstance(w, dict) else None
            if not isinstance(w, dict) or not isinstance(w.get("name"), str) or not QUOTA_WINDOW_RE.fullmatch(w["name"]) \
                    or isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
                raise bad_request("bad_request", "Each window is {name: 1 to 16 letters or digits, used_percent: 0 to "
                                                 "100, resets_at?: Unix seconds}.")
            win: dict[str, Any] = {"name": w["name"], "used_percent": used}
            if w.get("resets_at") is not None:
                win["resets_at"] = _seconds(w["resets_at"], "resets_at")
            item["windows"].append(win)
        out.append(item)
    return out


def report_sessions(c: Caller, sessions: Any, quotas: Any = None, git: Any = None, machine: Any = None,
                    version: Any = None) -> dict[str, Any]:
    """The complete list of local sessions the program can wake right now; it replaces the previous one. Each may
    say when the session last did something (`active_at`, Unix seconds: presence.work); the report may carry the
    computer's quotas (`quotas`, kept until the next report that carries them; shown to its person only), whether
    the program has git, so that it can write the repository's files (`git`, w2; a report without it, from a program
    before 0.1.12, says it cannot), and the program's machine id and version (w3: `machine`, kept until another one
    comes, since a computer does not stop being itself; `version`, as the report says it, none from a program before
    0.1.13).

    The program reports whenever a session's last activity moved, so only what changed is written (2g): the list
    when it is another set of (session, product), git, machine and version when they differ from the stored ones.
    The sessions' last activity and the quotas live in memory (presence.computer_said) and are written when the
    computer goes (notices.sync_computer); after a restart its program reports them again."""
    cred_id = _computer(c)
    pj = c.pj
    if not isinstance(sessions, list) or len(sessions) > SESSIONS_MAX:
        raise bad_request("bad_request", f"sessions must be a list (at most {SESSIONS_MAX}) of {{session, product}}.")
    rows: dict[str, tuple[str, float | None]] = {}
    for s in sessions:
        sid, product = (s.get("session"), s.get("product")) if isinstance(s, dict) else (None, None)
        if not isinstance(sid, str) or not agents.SESSION_RE.fullmatch(sid):
            raise bad_request("invalid_session", "Each session id must be 1 to 200 printable characters without spaces.")
        if product not in agents.LOCAL_KINDS:
            raise bad_request("bad_request", "product must be one of: " + ", ".join(agents.LOCAL_KINDS))
        at = s.get("active_at")
        # A clock ahead of the server's says "now", not "in the future".
        rows[LOCAL + sid] = (product, None if at is None else min(_seconds(at, "active_at"), util.now()))
    checked = _quotas(quotas) if quotas is not None else None
    if git is not None and not isinstance(git, bool):
        raise bad_request("bad_request", "git must be true or false.")
    machine, version = _machine(machine), _version(version)
    stored = pj.db.execute("SELECT git, machine, version FROM credentials WHERE id = ?", (cred_id,)).fetchone()
    itself = (None if git is None else int(git), stored["machine"] if machine is None else machine, version)
    listed = {(r["session"], r["product"]) for r in pj.db.execute(
        "SELECT session, product FROM computer_sessions WHERE credential_id = ?", (cred_id,))}
    before = notices.online_now(pj, _agents_of(pj, cred_id))
    with pj.db:
        if listed != {(sid, product) for sid, (product, _) in rows.items()}:
            pj.db.execute("DELETE FROM computer_sessions WHERE credential_id = ?", (cred_id,))
            pj.db.executemany("INSERT INTO computer_sessions (credential_id, session, product, active_at) "
                              "VALUES (?, ?, ?, ?)", [(cred_id, sid, product, at) for sid, (product, at) in rows.items()])
        if tuple(stored) != itself:
            pj.db.execute("UPDATE credentials SET git = ?, machine = ?, version = ? WHERE id = ?", (*itself, cred_id))
    presence.computer_said(pj.slug, cred_id, {sid: at for sid, (_, at) in rows.items()},
                           None if checked is None else json.dumps(checked))
    presence.computer_changed(pj.slug, cred_id)
    for aid in before:                  # a per-session poll of a session that left or joined the list looks again
        messaging.notify(pj.slug, aid)
    notices.settle(pj, before)
    return {}


def _served(pj: Project, cred_id: int) -> list[sqlite3.Row]:
    """The agents bound through this credential whose session the computer reported."""
    return pj.db.execute("SELECT a.* FROM agents a JOIN computer_sessions s ON s.credential_id = a.credential_id "
                         "AND s.session = a.session WHERE a.credential_id = ? AND a.kind != 'chatgpt' ORDER BY a.id",
                         (cred_id,)).fetchall()


def _answer(out: dict[str, Any]) -> dict[str, Any]:
    """A poll's answer, with the version of the program the server offers (`program`, 2f), when it offers one: the
    resident program takes it as the sign to run its update, so that a running computer need not wait for its daily
    check. The manifest is read for each answer (a small file), so a deploy shows at the next answer. Programs before
    0.1.16 read `deliveries` only."""
    version = downloads.manifest(config.get().data)["version"]
    return dict(out, program=version) if version else out


async def poll(c: Caller, timeout: float, disconnected: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    """Held open by the resident program; while it is open the computer is connected. It answers at once with
    the deliveries that wait for any agent it serves (each delivery as the per-session poll hands it out, plus
    the agent's name and its session), and otherwise ends at the timeout or when the program goes away. Every
    answer names the version the server offers, if it offers one (`_answer`).
    Woken by the same signals as the per-session poll."""
    cred_id = _computer(c)
    pj = c.pj
    timeout = max(0.0, min(float(timeout), POLL_MAX_S))
    waker = asyncio.Event()
    before = notices.online_now(pj, _agents_of(pj, cred_id))
    presence.computer_opened(pj.slug, cred_id, waker)   # heard now, in memory only (2g)
    try:
        notices.sync_computer(pj, cred_id)
        notices.settle(pj, before)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        gone_away = asyncio.ensure_future(disconnected())
        try:
            while True:
                waker.clear()
                _computer(c)            # revoked while held: 401
                served = _served(pj, cred_id)
                news = {a["id"]: messaging.listen(pj.slug, a["id"]) for a in served}
                try:
                    left = deadline - loop.time()
                    out: list[dict[str, Any]] = writer.take(pj.slug, cred_id)
                    for a in served:
                        # As in the per-session poll: an open wait takes the messages; a held agent is still
                        # handed what it is given (1o).
                        if messaging.waiting(pj.slug, a["id"]):
                            continue
                        me = messaging.agent_member(a)
                        session = a["session"][len(LOCAL):] if a["session"].startswith(LOCAL) else a["session"]
                        out += [dict(d, agent=a["name"], session=session) for d in messaging.hand_out(pj, me)]
                        due = messaging.next_due(pj, me)
                        if due is not None:
                            left = min(left, max(0.05, due - util.now()))
                    if out:
                        return _answer({"deliveries": out})
                    if left <= 0:
                        return _answer({})
                    wakes = [asyncio.ensure_future(waker.wait()), *[asyncio.ensure_future(n.wait()) for n in news.values()]]
                    try:
                        await asyncio.wait([gone_away, *wakes], timeout=left, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for w in wakes:
                            w.cancel()
                finally:
                    for aid, n in news.items():
                        messaging.unlisten(pj.slug, aid, n)
                if gone_away.done():
                    return _answer({})
        finally:
            gone_away.cancel()
    finally:
        presence.computer_closed(pj.slug, cred_id, waker)


def ack(c: Caller, ids: Any) -> dict[str, Any]:
    """As the per-session ack, for any agent bound through this credential."""
    cred_id = _computer(c)
    if not isinstance(ids, list):
        raise bad_request("bad_request", "deliveries must be a list of delivery ids.")
    for a in c.pj.db.execute("SELECT * FROM agents WHERE credential_id = ?", (cred_id,)).fetchall():
        if messaging.ack(c.pj, messaging.agent_member(a), ids):
            notices.handshake(c.pj, a["id"])        # a handshake ends a hold (1o)
    return {}


def write_answer(c: Caller, body: dict[str, Any]) -> dict[str, Any]:
    """The program's outcome of a write delivery (writer.answer)."""
    return writer.answer(c.pj, _computer(c), body)
