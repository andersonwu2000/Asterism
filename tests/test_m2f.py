"""Slice 2f: a running computer takes a new version within minutes.

The hub names the version it offers in the answer of the poll the computer holds anyway; the resident program acts on
it with the update it already has, and only ever towards a newer version. Before, a computer waited up to a day (seen
on 2026-12-21: the hub offered 0.1.15 and the computer would have stayed on 0.1.14 for 8 more hours).

The program is the real binary and the server a real one in test mode, as in test_m1j2.py.

    python -m pytest tests/test_m2f.py -x -q
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import httpx

from test_m1b import SLUG, until
from test_m1j import redeem
from test_m1j2 import (WIN, alive, daemon_info, exe, home, new_link, platform_key, run, sha256_of, v)  # noqa: F401

NAME = "asterism.exe" if WIN else "asterism"
SOON = 60            # a poll is held 25 s at most; the wait before the update is set to a second here


def offer(v, exe, version: str, sha256: str | None = None) -> Path:
    """Make the server offer the built program as `version` (`sha256`: what the manifest says of it, when not the
    truth); returns the folder to remove afterwards."""
    dist = v.srv.data / "dist"
    dist.mkdir(exist_ok=True)
    offered = "asterism-" + platform_key() + (".exe" if WIN else "")
    (dist / offered).write_bytes(Path(exe).read_bytes())
    (dist / "manifest.json").write_text(json.dumps({"version": version, "files": {platform_key(): {
        "name": offered, "sha256": sha256 or sha256_of(dist / offered), "size": (dist / offered).stat().st_size}}}), encoding="utf-8")
    return dist


def older_copy(exe, home) -> Path:
    """An installed program that is not the build the server will offer (it runs; a few bytes are appended)."""
    installed = home / "bin" / NAME
    installed.parent.mkdir(parents=True)
    installed.write_bytes(Path(exe).read_bytes() + b"\0old-copy")
    if not WIN:
        installed.chmod(0o755)
    return installed


def test_the_computers_poll_names_the_version_the_server_offers(exe, v):
    cred = redeem(new_link(v.alice), computer="pc-2f").json()["credential"]
    c = httpx.Client(base_url=v.srv.url, timeout=30, headers={"Authorization": "Bearer " + cred})

    def polled() -> dict:
        r = c.get(f"/{SLUG}/api/computer/poll", params={"timeout": 1}, timeout=10)
        assert r.status_code == 200, r.text
        return r.json()

    assert c.post(f"/{SLUG}/api/computer/sessions", json={"sessions": []}).status_code == 200
    assert "program" not in polled(), "nothing is offered, so nothing is named"
    dist = offer(v, exe, "9.9.9")
    try:
        got = polled()
        assert got.get("program") == "9.9.9" and not got.get("deliveries"), got
    finally:
        shutil.rmtree(dist, ignore_errors=True)


def test_a_running_computer_takes_a_newly_offered_version_soon(exe, v, home):
    installed = older_copy(exe, home)
    rc, out = run(installed, home, "join", new_link(v.alice), "--client", "none", ASTERISM_UPDATE_SPREAD_S="1")
    assert rc == 0, out
    first = daemon_info(home)["pid"]
    time.sleep(6)                                           # its check after a start found nothing; the next is a day away
    dist = offer(v, exe, "9.9.9")
    try:
        assert until(lambda: sha256_of(installed) == sha256_of(Path(exe)), SOON, 0.5), "the offered build was not installed"
        assert until(lambda: (daemon_info(home) or {}).get("pid") not in (None, first) and alive(daemon_info(home)["pid"]), 20), \
            "the new program took over as the resident program"
        assert until(lambda: not alive(first), 10), "and the old one is gone"
        second = daemon_info(home)["pid"]
        log = (home / "daemon.log").read_text(encoding="utf-8", errors="replace")
        assert "updated from" in log and "9.9.9" in log, log[-400:]
        time.sleep(35)                                      # more than one poll with the same offer
        assert daemon_info(home)["pid"] == second and alive(second), "the same offer is not taken twice"
    finally:
        shutil.rmtree(dist, ignore_errors=True)


def test_an_offer_that_is_not_newer_is_left_alone(exe, v, home):
    """A session's tool process replaces a resident program older than itself, so a computer taken back to an older
    build would fight its own open conversations: the program only ever moves to a newer version."""
    installed = older_copy(exe, home)
    before = sha256_of(installed)
    dist = offer(v, exe, "0.0.1")
    try:
        rc, out = run(installed, home, "join", new_link(v.alice), "--client", "none", ASTERISM_UPDATE_SPREAD_S="1")
        assert rc == 0, out
        first = daemon_info(home)["pid"]
        time.sleep(40)                                      # the check after a start, and more than one poll
        assert sha256_of(installed) == before, "an older version was installed over a newer one"
        assert daemon_info(home)["pid"] == first and alive(first), "and the resident program was not restarted"
    finally:
        shutil.rmtree(dist, ignore_errors=True)


def test_a_build_that_cannot_be_taken_is_not_fetched_again_at_every_poll(exe, v, home):
    """A check whose download fails remembers nothing, so that a repaired release is taken. Every poll names the offer
    again: without a rule each computer would fetch a broken release's build again about every minute and a half.
    A triggered check for the same version is not repeated within ASTERISM_UPDATE_RETRY_S (an hour)."""
    installed = older_copy(exe, home)
    before = sha256_of(installed)
    rc, out = run(installed, home, "join", new_link(v.alice), "--client", "none", ASTERISM_UPDATE_SPREAD_S="1")
    assert rc == 0, out
    first = daemon_info(home)["pid"]
    time.sleep(6)                                           # its check after a start found nothing

    def failures() -> int:
        log = home / "daemon.log"
        return log.read_text(encoding="utf-8", errors="replace").count("update to 9.9.9 failed") if log.exists() else 0

    dist = offer(v, exe, "9.9.9", sha256="0" * 64)
    try:
        assert until(lambda: failures() >= 1, SOON, 0.5), "the offered build was not tried"
        time.sleep(65)                                      # more than two polls with the same offer
        assert failures() == 1, f"the same build was fetched {failures()} times in a minute"
        assert sha256_of(installed) == before, "a build that does not match its SHA-256 was installed"
        assert daemon_info(home)["pid"] == first and alive(first), "the resident program goes on as it was"
    finally:
        shutil.rmtree(dist, ignore_errors=True)
