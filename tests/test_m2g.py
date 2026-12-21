"""Slice 2g: what the server sees right now lives in the server.

Seen on the live server on 2026-12-21: 17 write transactions a minute on the project's database with nothing being
said. Every poll, every report, every beat of an open page and every tool call wrote the time it happened. None of
that is something that happened in the project, and a restart is carried by rules of its own: the clocks start with
the server, a computer says again what it sees, and what somebody leaves behind is written when they go.

The measure is the one used there: SQLite raises the file change counter (bytes 24 to 27 of the database's header)
once for every write transaction that changed the file.

    python -m pytest tests/test_m2g.py -x -q
"""
from __future__ import annotations

import struct
import time

import pytest

from test_m1b import ENV, SLUG, Agent, build_world, until
from test_m1j import Computer, redeem
from test_m1x import new_link

OFFLINE_S, GRACE_S = 3, 3
ENVG = dict(ENV, ASTERISM_OFFLINE_AFTER_S=str(OFFLINE_S), ASTERISM_NOTICE_GRACE_S=str(GRACE_S), ASTERISM_ACTIVE_S="60",
            ASTERISM_PERSON_OFFLINE_AFTER_S="6")
QUOTAS = [{"product": "claude-code", "windows": [{"name": "5h", "used_percent": 23.5}, {"name": "7d", "used_percent": 41}]}]
WATCH_S = 7                 # longer than three polls of the test clients (2 s each) and than OFFLINE_S


def writes(w) -> int:
    """How often the project's database was written so far."""
    with open(w.srv.data / "projects" / f"{SLUG}.db", "rb") as f:
        f.seek(24)
        return struct.unpack(">I", f.read(4))[0]


def settle(w, quiet=2.5, limit=30) -> int:
    """Wait until nothing was written for `quiet` seconds; the count then."""
    end = time.time() + limit
    n, since = writes(w), time.time()
    while time.time() < end:
        time.sleep(0.25)
        m = writes(w)
        if m != n:
            n, since = m, time.time()
        elif time.time() - since >= quiet:
            return n
    raise AssertionError("the database is written all the time, with nothing going on")


def agent(w, name) -> dict:
    return next(a for a in w.alice.members()["agents"] if a["name"] == name)


def mine(w, computer) -> dict:
    """alice's credential of that computer, as her own page gets it."""
    return next(c for c in w.alice.c.get(f"/{SLUG}/api/my").json()["credentials"] if c.get("label") == computer)


@pytest.fixture(scope="module")
def g(tmp_path_factory):
    w = build_world(tmp_path_factory.mktemp("datag"), ENVG)
    try:
        for a in (w.a1, w.a2, w.b1):                        # the world's agents stop polling: each test brings its own
            a._stop.set()
        assert until(lambda: not any(w.alice.is_online(n) for n in ("a1", "a2", "b1")), OFFLINE_S + 8)
        settle(w)                                           # and with nobody doing anything, nothing is written
        yield w
    finally:
        w.srv.stop()


def test_an_open_page_writes_nothing(g):
    def online(name):
        return next(p for p in g.alice.c.get(f"/{SLUG}/api/members").json()["people"] if p["name"] == name)["online"]
    assert g.carol.c.post(f"/{SLUG}/api/presence", json={}).status_code == 200
    before = settle(g)
    for _ in range(WATCH_S):
        assert g.carol.c.post(f"/{SLUG}/api/presence", json={}).status_code == 200
        time.sleep(1)
    assert online("carol") is True, "the page's person is online to the others"
    assert writes(g) == before, f"{writes(g) - before} writes for {WATCH_S} beats of one open page"


def test_a_tool_call_that_only_reads_writes_nothing(g):
    cred = redeem(new_link(g.alice), computer="pc-g1").json()["credential"]
    reader = Agent(g.srv, cred, "s-g1", client="claude-code").register("gwen")
    assert reader.c.get(f"/{SLUG}/api/agent/whoami").status_code == 200
    before = settle(g)
    for _ in range(WATCH_S):
        r = reader.c.get(f"/{SLUG}/api/agent/whoami")
        assert r.status_code == 200 and r.json()["agent"] == "gwen", r.text
        assert reader.messages().status_code == 200
        time.sleep(1)
    assert writes(g) == before, f"{writes(g) - before} writes for {2 * WATCH_S} tool calls that only read"


def test_an_agent_that_holds_its_own_poll_writes_nothing(g):
    cred = redeem(new_link(g.alice), computer="pc-g2").json()["credential"]
    poller = Agent(g.srv, cred, "s-g2", client="claude-code").register("gus").online()
    try:
        assert until(lambda: g.alice.is_online("gus"), 8)
        time.sleep(2)                                       # its coming online is written and announced by now
        before = writes(g)
        time.sleep(WATCH_S)
        assert g.alice.is_online("gus"), "it is online all the while"
        assert writes(g) == before, f"{writes(g) - before} writes in {WATCH_S} s of one agent's open poll"
    finally:
        poller._stop.set()
        until(lambda: not g.alice.is_online("gus"), OFFLINE_S + 8)
        settle(g)


def test_a_connected_computer_that_says_the_same_writes_nothing(g):
    """The resident program reports again whenever a session's last activity moved: up to three times a minute for as
    long as an agent works. The list of sessions is the same each time."""
    cred = redeem(new_link(g.alice), computer="pc-g3").json()["credential"]
    Agent(g.srv, cred, "s-g3", client="claude-code").register("gail")
    pc = Computer(g.srv, cred)

    def report(active_at: float) -> None:
        r = pc.c.post(f"/{SLUG}/api/computer/sessions", json={
            "sessions": [{"session": "s-g3", "product": "claude-code", "active_at": active_at}],
            "quotas": QUOTAS, "git": True, "version": "0.1.16", "machine": "3" * 32})
        assert r.status_code == 200, r.text

    report(time.time() - 600)
    pc.connect()
    try:
        assert until(lambda: agent(g, "gail")["online"], 8)
        assert agent(g, "gail")["work"] == "idle"
        time.sleep(2)                                       # its coming online is written and announced by now
        before = writes(g)
        for _ in range(WATCH_S):
            report(time.time())
            time.sleep(1)
        a = agent(g, "gail")
        assert a["online"] and a["work"] == "active" and a["last_active"], f"what the computer says is shown: {a}"
        assert mine(g, "pc-g3")["quotas"], "and its quotas, to its person"
        assert writes(g) == before, f"{writes(g) - before} writes in {WATCH_S} s of one connected computer"
    finally:
        pc.disconnect()
        until(lambda: not agent(g, "gail")["online"], OFFLINE_S + 8)
        settle(g)


def test_what_a_computer_left_behind_is_shown_after_it_went_and_after_a_restart(g):
    """What the server knew of a computer is written when the computer goes: when it was last heard, its quotas, the
    last activity of its sessions. (This passes before the slice, where every poll and report wrote it; it guards the
    writing at the departure, and was seen failing with that taken out.)"""
    cred = redeem(new_link(g.alice), computer="pc-g4").json()["credential"]
    Agent(g.srv, cred, "s-g4", client="claude-code").register("gene")
    pc = Computer(g.srv, cred)
    r = pc.c.post(f"/{SLUG}/api/computer/sessions", json={
        "sessions": [{"session": "s-g4", "product": "claude-code", "active_at": time.time() - 900}], "quotas": QUOTAS})
    assert r.status_code == 200, r.text
    pc.connect()
    assert until(lambda: agent(g, "gene")["online"], 8)
    acted = time.time() - 30
    r = pc.c.post(f"/{SLUG}/api/computer/sessions", json={                 # the same list; only what it says moved
        "sessions": [{"session": "s-g4", "product": "claude-code", "active_at": acted}], "quotas": QUOTAS})
    assert r.status_code == 200, r.text
    time.sleep(2.5)                                         # it stays connected a little longer
    pc.disconnect()
    left = time.time()
    assert until(lambda: mine(g, "pc-g4")["connected"] is False, OFFLINE_S + 8)

    def stamp(iso: str) -> float:
        import datetime
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

    def check(when: str) -> None:
        c, a = mine(g, "pc-g4"), agent(g, "gene")
        assert c["last_seen"] and abs(stamp(c["last_seen"]) - left) < 4, f"{when}: last seen when it went, {c['last_seen']}"
        assert c["quotas"] and c["quotas"][0]["product"] == "claude-code", f"{when}: its quotas are still its person's to see"
        assert a["last_active"] and abs(stamp(a["last_active"]) - acted) < 2, \
            f"{when}: its session's last activity is the last one it reported, {a['last_active']}"

    check("after it went")
    g.srv.stop()
    g.srv.start()
    time.sleep(1.5)
    check("after a restart")
