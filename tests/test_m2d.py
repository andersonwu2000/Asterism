"""Slice 2d: Codex tells the program through hooks when a thread's session ends, so that what is sent to it waits on
the hub instead of piling up in Codex's own queue; and a newer run of a schedule replaces the one an agent that was
away was never handed.

The program is the real binary; `codex` is a stand-in that records its arguments (as in test_m1j2), and the hook
events are given to `asterism hook` on stdin as Codex's hooks give them.

    python -m pytest tests/test_m2d.py -x -q
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from test_m1b import CLEAN, mention, until
from test_m1b2 import fresh
from test_m1c2 import MIN_EVERY_S, change, made, posted, schedule
from test_m1j2 import ENV2, OFFLINE_S, REDELIVER_S, WIN, Mcp, exe, home, isolated, join, run  # noqa: F401  (fixtures)
from test_m1b import build_world

SEEN_S = 3          # how long the program waits for a turn after a push before it holds the thread away
NODE = pytest.mark.skipif(not shutil.which("node"), reason="the stand-in codex is laid out as npm installs it and needs node")
OURS = ("UserPromptSubmit", "Stop", "SessionEnd")


@pytest.fixture(scope="module")
def v(tmp_path_factory):
    world = build_world(tmp_path_factory.mktemp("data2d"), dict(ENV2, ASTERISM_SCHEDULE_MIN_EVERY_S=str(MIN_EVERY_S)))
    yield world
    world.srv.stop()


def standin_codex(tmp_path: Path):
    """A `codex` that only records its arguments; returns the PATH that finds it and a reader of what was queued."""
    fake = tmp_path / "bin"
    jsdir = fake / "node_modules" / "@openai" / "codex" / "bin"
    jsdir.mkdir(parents=True)
    (jsdir / "codex.js").write_text(
        'const fs=require("fs"),path=require("path");const dir=path.resolve(__dirname,"../../../..");'
        'const a=process.argv.slice(2);const f=path.join(dir,"calls.json");'
        'const all=fs.existsSync(f)?JSON.parse(fs.readFileSync(f,"utf8")):[];all.push(a);'
        'fs.writeFileSync(f,JSON.stringify(all));\n', encoding="utf-8")
    sh = '#!/bin/sh\nexec node "$(dirname "$0")/node_modules/@openai/codex/bin/codex.js" "$@"\n'
    if WIN:
        (fake / "codex").write_text(sh, encoding="ascii")
        (fake / "codex.cmd").write_text('@node "%~dp0node_modules\\@openai\\codex\\bin\\codex.js" %*\n', encoding="ascii")
    else:
        (fake / "codex").write_text(sh)
        (fake / "codex").chmod(0o755)

    def queued(tag: str) -> list:
        try:
            calls = json.loads((fake / "calls.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [c for c in calls if c[:1] == ["queue"] and any(tag in x for x in c)]

    return str(fake) + os.pathsep + CLEAN.get("PATH", ""), queued


def hook(exe, home, event: str, session: str, **more) -> tuple[int, str, float]:
    """Run `asterism hook` as Codex runs a command hook: the event as one JSON object on stdin."""
    payload = {"session_id": session, "transcript_path": None, "cwd": str(home), "hook_event_name": event}
    payload.update(more)
    t = time.time()
    r = subprocess.run([str(exe), "hook"], input=json.dumps(payload), env=isolated(home), capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=30)
    return r.returncode, r.stdout + r.stderr, time.time() - t


# ------------------------------------------------------------------ the hub

def test_a_newer_run_of_a_schedule_replaces_the_one_an_away_agent_was_never_handed(v):
    a = fresh(v, "d1")
    a._stop.set()                                           # its helper stops polling: it is away
    assert until(lambda: not v.alice.is_online("d1"), OFFLINE_S + 8)
    sch = made(schedule(v.alice, to="d1", text="where do things stand? [d1]", level="normal", every_s=MIN_EVERY_S))
    assert until(lambda: len(posted(v.alice, "[d1]", place="d1")) >= 3, MIN_EVERY_S * 3 + 4), "three runs while it is away"
    assert change(v.alice, sch["id"], paused=True).status_code == 200
    time.sleep(0.5)
    runs = posted(v.alice, "[d1]", place="d1")
    a.online()
    assert until(lambda: a.tagged("[d1]"), 12), "back: it is handed the schedule's message"
    time.sleep(REDELIVER_S + 1.5)
    handed = {d["message"]["id"] for d in a.tagged("[d1]")}
    assert handed == {runs[-1]["id"]}, "the newest run only, not one stale copy after another"
    assert len(posted(v.alice, "[d1]", place="d1")) == len(runs), "people still see every run"
    assert all("waiting" not in m for m in posted(v.alice, "[d1]", place="d1")), "and none of them waits any more"


# What the program says once its hooks are in Codex's hooks.json; approved by the user word for word (2026-12-21).
# Codex's app does not ask about new hooks by itself, its terminal program does, so the sentence says how to be asked.
TRUST = ("Asterism added three hooks to Codex (UserPromptSubmit, Stop, SessionEnd). They tell Asterism when Codex has "
         "put a conversation to sleep, so that messages wait for it instead of piling up. Codex runs them only once you "
         "trust them, and the Codex app does not ask by itself: run `codex` once in a terminal and choose \"Trust all "
         "and continue\", or run `/hooks` in Codex. Until then nothing changes.")

# ------------------------------------------------------------------ the hooks in Codex's configuration

def test_join_adds_asterisms_hooks_to_codex_and_leaves_the_others_as_they_are(exe, v, home, tmp_path):
    """The real codex runs here against a configuration folder of its own (CODEX_HOME), as in test_m1j2."""
    folder = tmp_path / "codex_home_hooks"
    folder.mkdir()
    other = {"type": "command", "command": "other-tool.exe hook codex stop", "timeout": 10}
    before = {"hooks": {"Stop": [{"hooks": [other]}],
                        "SessionStart": [{"matcher": "*", "hooks": [dict(other, command="other-tool.exe hook codex start")]}]},
              "kept": {"as": "it was"}}
    (folder / "hooks.json").write_text(json.dumps(before, indent=2), encoding="utf-8")
    (folder / "config.toml").write_text('[mcp_servers.other]\ncommand = "other"\n', encoding="utf-8")

    def ours(group) -> bool:
        cmds = [h.get("command", "") for h in group.get("hooks", [])]
        return len(cmds) == 1 and cmds[0].rstrip().endswith(" hook") and "asterism" in cmds[0].lower()

    out = ""
    for _ in range(2):                                      # joining twice adds them once
        out = join(exe, home, v, "--client", "codex", CODEX_HOME=str(folder))
        now = json.loads((folder / "hooks.json").read_text(encoding="utf-8"))
        assert now["kept"] == before["kept"] and now["hooks"]["SessionStart"] == before["hooks"]["SessionStart"]
        assert now["hooks"]["Stop"][0] == before["hooks"]["Stop"][0], "another tool's hook keeps its place and its text"
        for event in OURS:
            groups = now["hooks"][event]
            assert ours(groups[-1]), f"ours is the last group of {event}: {groups}"
            assert sum(1 for g in groups if ours(g)) == 1, f"once: {groups}"
            assert groups[-1]["hooks"][0]["type"] == "command" and groups[-1]["hooks"][0]["timeout"] <= 3
    assert "trust" in out and "hooks" in out, "join says that Codex will ask to trust them: " + out
    assert "hooks.state" not in (folder / "config.toml").read_text(encoding="utf-8"), "trusting them is the user's act"

    rc, shown = run(exe, home, "uninstall", CODEX_HOME=str(folder))
    assert rc == 0, shown
    after = json.loads((folder / "hooks.json").read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"] == before["hooks"]["Stop"] and after["hooks"]["SessionStart"] == before["hooks"]["SessionStart"]
    assert not any(ours(g) for groups in after["hooks"].values() for g in groups), "ours are gone, nothing else"


def test_what_is_said_about_trusting_the_hooks_is_the_approved_wording(exe, v, home, tmp_path):
    """`join` says it, and so does `allow --client codex`, which is what the setup page runs."""
    folder = tmp_path / "codex_home_said"
    folder.mkdir()
    (folder / "config.toml").write_text('[mcp_servers.other]\ncommand = "other"\n', encoding="utf-8")
    out = join(exe, home, v, "--client", "codex", CODEX_HOME=str(folder))
    assert TRUST in " ".join(out.split()), "join, the hooks just added: the approved sentence, word for word: " + out
    rc, out = run(exe, home, "allow", "--client", "codex", CODEX_HOME=str(folder))
    assert rc == 0 and "panicked" not in out, out
    assert TRUST in " ".join(out.split()), "allow, the hooks there already: the approved sentence, word for word: " + out
    assert "hooks.state" not in (folder / "config.toml").read_text(encoding="utf-8"), "trusting them is the user's act"

# ------------------------------------------------------------------ what the program does with the hooks

@NODE
def test_a_codex_thread_whose_session_ended_is_away_until_it_runs_a_turn(exe, v, home, tmp_path):
    path, queued = standin_codex(tmp_path)
    join(exe, home, v, "--client", "none", PATH=path)
    thread = "thread-2d-1"
    m = Mcp(exe, home, client_name="codex-mcp-client", PATH=path)
    try:
        got, bad = m.tool("register", meta={"threadId": thread}, name="dora")
        assert not bad, got
    finally:
        m.kill()
    assert until(lambda: v.alice.is_online("dora"), 8)
    assert hook(exe, home, "Stop", thread)[0] == 0                              # a hook is heard from it: it is alive
    first = v.alice.say("@dora while you are loaded [e1]")
    assert mention(first, "dora")["result"] == "woken" and until(lambda: queued("[e1]"), 12)
    assert hook(exe, home, "UserPromptSubmit", thread, turn_id="t1", prompt="x")[0] == 0   # the turn of [e1]
    assert hook(exe, home, "Stop", thread, turn_id="t1")[0] == 0

    rc, said, took = hook(exe, home, "SessionEnd", thread, reason="other")     # Codex unloads the idle thread
    assert rc == 0 and said.strip() == "" and took < 5, (rc, said, took)
    assert until(lambda: not v.alice.is_online("dora"), OFFLINE_S + 10), "its session ended: it is away"
    late = v.alice.say("@dora while you sleep [e2]")
    assert late.get("waiting") == ["dora"], "the message waits on the hub: " + str(late)
    time.sleep(REDELIVER_S + 2)
    assert not queued("[e2]"), "nothing is put into Codex's queue for a thread whose session ended"

    assert hook(exe, home, "UserPromptSubmit", thread, turn_id="t2", prompt="the user says something")[0] == 0
    assert until(lambda: v.alice.is_online("dora"), 12), "it runs a turn: it is back"
    assert until(lambda: queued("[e2]"), 12), "and what waited is handed over"
    assert len(queued("[e2]")) == 1


@NODE
def test_a_push_that_no_turn_follows_stops_the_next_ones(exe, v, home, tmp_path):
    path, queued = standin_codex(tmp_path)
    join(exe, home, v, "--client", "none", PATH=path, ASTERISM_CODEX_SEEN_S=str(SEEN_S))
    thread = "thread-2d-2"
    m = Mcp(exe, home, client_name="codex-mcp-client", PATH=path, ASTERISM_CODEX_SEEN_S=str(SEEN_S))
    try:
        assert not m.tool("register", meta={"threadId": thread}, name="enzo")[1]
    finally:
        m.kill()
    assert until(lambda: v.alice.is_online("enzo"), 8)

    # While no hook was ever heard from a thread (they are not trusted yet, or an older Codex), nothing of this slice
    # holds its messages back: it is pushed to as before.
    v.alice.say("@enzo one [g1]")
    assert until(lambda: queued("[g1]"), 12)
    time.sleep(SEEN_S + OFFLINE_S + 2)
    assert v.alice.is_online("enzo"), "no hook was ever heard: it stays as it was"
    v.alice.say("@enzo two [g2]")
    assert until(lambda: queued("[g2]"), 12)

    assert hook(exe, home, "Stop", thread)[0] == 0                              # from now on hooks are heard from it
    v.alice.say("@enzo into a thread that is gone [f1]")
    assert until(lambda: queued("[f1]"), 12), "it is pushed: nothing said the thread was gone"
    # No turn follows (the app was killed, the computer restarted): after SEEN_S the thread is held away.
    assert until(lambda: not v.alice.is_online("enzo"), SEEN_S + OFFLINE_S + 10), "no turn was heard of: it is away"
    nxt = v.alice.say("@enzo and another [f2]")
    assert nxt.get("waiting") == ["enzo"]
    time.sleep(REDELIVER_S + 2)
    assert not queued("[f2]"), "nothing more is pushed behind a message nobody saw"
    assert hook(exe, home, "UserPromptSubmit", thread, turn_id="t9", prompt="back")[0] == 0
    assert until(lambda: queued("[f2]"), 12), "a turn: it is back, and the second is handed over"


def test_the_hook_keeps_nothing_of_what_codex_tells_it(exe, v, home, tmp_path):
    marker = "PROMPT-MARKER-7f3a91"
    # No resident program yet: it says nothing, fails nothing, and starts none.
    rc, said, took = hook(exe, home, "UserPromptSubmit", "thread-2d-x", turn_id="t", prompt=marker)
    assert rc == 0 and said.strip() == "" and took < 5, (rc, said, took)
    assert not (home / "daemon.json").exists(), "a hook never starts the resident program"
    join(exe, home, v, "--client", "none")
    m = Mcp(exe, home, client_name="codex-mcp-client")
    try:
        assert not m.tool("register", meta={"threadId": "thread-2d-4"}, name="gus")[1]
    finally:
        m.kill()
    for session in ("thread-2d-4", "a-thread-that-is-not-ours"):
        rc, said, _ = hook(exe, home, "UserPromptSubmit", session, turn_id="t", prompt=marker + " in a prompt")
        assert rc == 0 and said.strip() == ""
        rc, said, _ = hook(exe, home, "Stop", session, turn_id="t", last_assistant_message=marker + " in an answer")
        assert rc == 0 and said.strip() == ""
    rc, said, _ = hook(exe, home, "NotAnEventWeKnow", "thread-2d-4")
    assert rc == 0 and said.strip() == ""
    r = subprocess.run([str(exe), "hook"], input="this is not json", env=isolated(home), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and (r.stdout + r.stderr).strip() == ""
    time.sleep(1.0)
    for f in home.rglob("*"):
        if f.is_file() and f.suffix != ".lock":            # a lock file is empty and, on Windows, cannot be opened while held
            assert marker.encode() not in f.read_bytes(), f"the prompt was kept in {f.name}"
    assert "a-thread-that-is-not-ours" not in (home / "threads.json").read_text(encoding="utf-8")
    rc, shown = run(exe, home, "status")
    assert rc == 0 and "thread-2d-4" in shown and "a-thread-that-is-not-ours" not in shown, shown
