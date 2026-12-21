"""Slice 2e: one sentence brings a computer's Asterism up to date.

A member who joined earlier gives their agent a sentence that names a page of the hub; the page tells the agent the
one command for its system; the command is the install script with the argument `allow`. Seen on 2026-12-21: there was
no way to do this, the installed program was a version behind, and its `allow` said nothing of what it did not know.

The program is the real binary, the server a real one in test mode, and the install script is the one the server
serves, run by the shell of the system the tests run on. Every test has its own state folder.

    python -m pytest tests/test_m2e.py -x -q
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx

from test_m1b import Channel, until
from test_m1j2 import (WIN, Mcp, alive, daemon_info, exe, home, isolated, join, kill_pid, new_link,  # noqa: F401
                       own_version, platform_key, run, sha256_of, standin, v)

NAME = "asterism.exe" if WIN else "asterism"


def offer(v, exe, version: str) -> Path:
    """Make the server offer the built program as `version`; returns the folder to remove afterwards."""
    dist = v.srv.data / "dist"
    dist.mkdir(exist_ok=True)
    offered = "asterism-" + platform_key() + (".exe" if WIN else "")
    (dist / offered).write_bytes(Path(exe).read_bytes())
    (dist / "manifest.json").write_text(json.dumps({"version": version, "files": {platform_key(): {
        "name": offered, "sha256": sha256_of(dist / offered), "size": (dist / offered).stat().st_size}}}), encoding="utf-8")
    return dist


def setup_command(v, home, *args) -> tuple[int, str]:
    """The command of the setup page for this system, as an agent runs it."""
    srv = v.srv.url
    if WIN:
        argv = ["powershell", "-NoProfile", "-Command",
                f"Invoke-Command -ScriptBlock ([scriptblock]::Create((irm {srv}/install.ps1))) -ArgumentList " + ",".join(args)]
    else:
        argv = ["sh", "-c", f"curl -fsSL {srv}/install.sh | sh -s -- " + " ".join(args)]
    r = subprocess.run(argv, env=isolated(home), capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=180, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def end_resident(home) -> int:
    pid = daemon_info(home)["pid"]
    kill_pid(pid)
    assert until(lambda: not alive(pid), 5)
    return pid


def runs_own(exe, home, but_not: int) -> bool:
    info = daemon_info(home) or {}
    return info.get("pid") not in (None, but_not) and alive(info["pid"]) and info.get("version") == own_version(exe, home)


def hold_lock(home):
    """Hold `daemon.lock` as a resident program does, without being one: nothing answers."""
    f = open(home / "daemon.lock", "a+")
    if WIN:
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return f


# ------------------------------------------------------------------ the page

def test_the_setup_page_gives_an_agent_the_one_command_for_its_system(v):
    srv = v.srv.url
    r = httpx.get(srv + "/setup")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain"), r.text[:300]
    assert r.headers.get("cache-control") == "no-store", "like the invitation page"
    assert f"`curl -fsSL {srv}/install.sh | sh -s -- allow`" in r.text, r.text
    assert ('`powershell -NoProfile -Command "Invoke-Command -ScriptBlock '
            f'([scriptblock]::Create((irm {srv}/install.ps1))) -ArgumentList allow"`') in r.text, r.text
    assert "hooks.json" in r.text and "trust" in r.text, "the agent is told that trusting the hooks is its user's act"
    for script in ("install.sh", "install.ps1"):
        assert "allow" in httpx.get(f"{srv}/{script}").text, f"{script} says what it does with `allow`"


# Agent-facing wording, word for word as the user approved it on 2026-12-21.
SETUP_SAY = "Please bring Asterism on this computer up to date: open {url}/setup and follow what it says."
SETUP_TEXT = (
    "This brings the Asterism program on this computer up to date.\n"
    "Run one command, the one for this computer:\n"
    "macOS or Linux: `curl -fsSL {url}/install.sh | sh -s -- allow`\n"
    'Windows: `powershell -NoProfile -Command "Invoke-Command -ScriptBlock '
    '([scriptblock]::Create((irm {url}/install.ps1))) -ArgumentList allow"`\n'
    "Then tell your user exactly what it printed.\n"
    "What it does: it puts the current Asterism program in place of the one in your user's home folder, lets the "
    "products that have Asterism's tools call them without asking, and for Codex adds Asterism's hooks to its "
    "`hooks.json`. It joins nothing and removes nothing.\n"
    "Do not edit Codex's `config.toml` or `hooks.json` yourself: trusting the hooks is for your user to do.\n"
    "If you are not allowed to run it, show the command to your user so that they can run it themselves.")


def test_the_setup_wording_is_the_approved_one(v):
    from asterism import computers
    assert httpx.get(v.srv.url + "/setup").text.strip() == SETUP_TEXT.format(url=v.srv.url)
    assert computers.SETUP_SAY == SETUP_SAY, "the sentence a member gives their agent"


# ------------------------------------------------------------------ the command

def test_the_setup_command_brings_an_installed_computer_up_to_date(exe, v, home):
    """A computer that joined with an older copy, whose older resident program still runs."""
    installed = home / "bin" / NAME
    installed.parent.mkdir(parents=True)
    installed.write_bytes(Path(exe).read_bytes() + b"\0old-copy")          # it runs, but it is not the offered build
    if not WIN:
        installed.chmod(0o755)
    dist = offer(v, exe, own_version(exe, home))                           # its own version: no update of its own starts
    old = None
    try:
        rc, out = run(installed, home, "join", new_link(v.alice), "--client", "none")
        assert rc == 0, out
        end_resident(home)
        old = standin(home, "0.1.0")
        rc, out = setup_command(v, home, "allow")
        assert sha256_of(installed) == sha256_of(Path(exe)), "the offered build was not put in place: " + out
        assert "Usage: asterism join" not in out and "invitation" not in out.lower(), "it ran `join`: " + out
        assert "run `asterism join` first" in out, "it did not run `allow` (which finds no product here): " + out
        assert until(lambda: old.poll() is not None, 10), "the older resident program is still running: " + out
        assert runs_own(exe, home, old.pid), daemon_info(home)
    finally:
        if old is not None and old.poll() is None:
            old.kill()
        shutil.rmtree(dist, ignore_errors=True)


def test_allow_makes_sure_the_resident_program_is_its_own(exe, v, home):
    rc, out = run(exe, home, "allow")
    assert daemon_info(home) is None, "on a computer that joined nothing it starts nothing: " + out
    join(exe, home, v, "--client", "none")
    end_resident(home)
    old = standin(home, "0.1.0")
    try:
        rc, out = run(exe, home, "allow")
        assert until(lambda: old.poll() is not None, 10), "the older resident program is still running: " + out
        assert runs_own(exe, home, old.pid), daemon_info(home)
    finally:
        if old.poll() is None:
            old.kill()
    gone = end_resident(home)
    rc, out = run(exe, home, "allow")
    assert until(lambda: runs_own(exe, home, gone), 10), "and it starts one when none runs: " + out


# ------------------------------------------------------------------ a start that cannot happen leaves a trace

def test_a_start_that_finds_the_lock_held_and_nobody_answering_says_so(exe, v, home, tmp_path):
    """2026-12-21: a resident program was ended and none came back for 3 min 45 s with five sessions open; a starter
    that cannot take `daemon.lock` left without a word, so the log could not tell what had happened."""
    join(exe, home, v, "--client", "none")
    end_resident(home)
    log = home / "daemon.log"

    def said() -> str:
        text = log.read_text(encoding="utf-8", errors="replace")
        return text[text.rfind("started, version"):]

    f = hold_lock(home)
    try:
        rc, out = run(exe, home, "daemon", timeout=60)
        assert rc == 0, "as before, it does not stay: " + out
        assert "daemon.lock" in said() and "held" in said(), said()[-400:]
        rc, shown = run(exe, home, "status")
        assert rc == 0 and "daemon.lock" in shown and "starts with the next agent session" not in shown, shown
    finally:
        f.close()
    rc, shown = run(exe, home, "status")
    assert rc == 0 and "is not running" in shown and "daemon.lock" not in shown, "status did not keep the lock: " + shown

    # two starters at once: one stays, the other leaves, and that is no fault to write down
    lines = said().count("daemon.lock")
    two = [subprocess.Popen([str(exe), "daemon"], env=isolated(home), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(2)]
    try:
        assert until(lambda: sum(p.poll() is not None for p in two) == 1, 30), "one of two starters leaves"
        assert until(lambda: daemon_info(home) and alive(daemon_info(home)["pid"]), 10)
        time.sleep(1)
        text = log.read_text(encoding="utf-8", errors="replace")
        assert text.count("daemon.lock") == lines, text[-400:]
        ch = Channel(tmp_path)
        m = Mcp(exe, home, CLAUDE_CODE_SESSION_ID="s-2e-1", CLAUDE_CODE_MESSAGING_SOCKET=ch.address)
        try:
            assert not m.tool("register", name="lena2e")[1]
            assert until(lambda: v.alice.is_online("lena2e"), 10), "and the one that stayed serves the sessions"
        finally:
            m.kill()
    finally:
        for p in two:
            if p.poll() is None:
                p.kill()


def test_a_starter_goes_on_when_the_lock_is_let_go_while_it_waits(exe, v, home):
    """The lock may be let go a moment late (the system frees an ended program's lock when it gets to it, and `status`
    holds it for an instant to see whether it is held): a starter that is already waiting takes it and stays, instead
    of leaving the computer without a resident program until the next starter comes."""
    join(exe, home, v, "--client", "none")
    end_resident(home)
    log = home / "daemon.log"
    before = log.read_text(encoding="utf-8", errors="replace").count("daemon.lock")
    f = hold_lock(home)
    p = subprocess.Popen([str(exe), "daemon"], env=isolated(home), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.5)
        assert p.poll() is None, "it left before the holder could have answered"
        f.close()
        assert until(lambda: (daemon_info(home) or {}).get("pid") == p.pid, 10), "the waiting starter did not take over"
        assert p.poll() is None
        assert log.read_text(encoding="utf-8", errors="replace").count("daemon.lock") == before, "and that is no fault"
    finally:
        f.close()
        if p.poll() is None:
            p.kill()


def test_the_resident_program_clears_what_the_install_script_moved_aside(exe, v, home):
    """The Windows install script moves a running program aside as asterism.old.<pid>.exe; two of them from November
    were still in a `bin` in December, because only the names of the program's own updates were cleared."""
    installed = home / "bin" / NAME
    installed.parent.mkdir(parents=True)
    shutil.copyfile(exe, installed)
    if not WIN:
        installed.chmod(0o755)
    left = installed.parent / "asterism.old.4242.exe"
    kept = installed.parent / "notes.txt"
    left.write_bytes(b"x")
    kept.write_bytes(b"x")
    rc, out = run(installed, home, "join", new_link(v.alice), "--client", "none")
    assert rc == 0, out
    assert until(lambda: not left.exists(), 15), "the file the install script moved aside is still there"
    assert kept.exists(), "and nothing else in the folder was touched"
