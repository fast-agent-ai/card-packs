#!/usr/bin/env python3
"""Offline stand-in for finder_bridge.py (same CLI and JSON protocol), fed by fixture.json.

Point the mod at it for manual testing without an index:
  shared("session-finder.bridge") = "<this file>"   (or props.bridge via openOverlay)
MOCK_FINDER_MODE=error|slow|garbage|empty changes behaviour for error-state testing.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = os.path.expanduser("~")
MODE = os.environ.get("MOCK_FINDER_MODE", "")


def expand(p: str) -> str:
    return HOME + p[1:] if p.startswith("~") else p


def load() -> list[dict]:
    data = json.loads((HERE / "fixture.json").read_text())
    now = int(time.time() * 1000)
    out = []
    for raw in data["items"]:
        it = dict(raw)
        it["last_activity_ms"] = now - int(it.pop("age_min", 0)) * 60000
        it["cwd"] = expand(it["cwd"])
        it["workspace_root"] = expand(it["workspace_root"])
        out.append(it)
    return out


def fail(code: str, message: str, status: int = 1) -> None:
    print(json.dumps({"version": 1, "error": {"code": code, "message": message}}))
    sys.exit(status)


def opts(argv: list[str]) -> dict[str, str]:
    o = {}
    for a in argv:
        if a.startswith("--") and "=" in a:
            k, v = a[2:].split("=", 1)
            o[k] = v
    return o


def main() -> None:
    if len(sys.argv) < 2:
        fail("usage", "usage: mock_bridge.py search|resolve ...", 2)
    cmd, o = sys.argv[1], opts(sys.argv[2:])
    if MODE == "slow":
        time.sleep(1.5)
    if MODE == "error":
        fail("index_locked", "database is locked (mock)")
    if MODE == "garbage":
        print("Traceback (most recent call last):\n  oops")
        sys.exit(1)
    items = [] if MODE == "empty" else load()
    if cmd == "search":
        q = o.get("query", "").lower().strip()
        scope = o.get("scope", "all")
        cwd = o.get("cwd", "")
        if scope not in ("all", "here", "live"):
            fail("bad_scope", f"unknown scope {scope!r}", 2)
        res = []
        for it in items:
            if scope == "live" and not it.get("live_terminal"):
                continue
            if scope == "here" and not (cwd and (it["cwd"] == cwd or it["cwd"].startswith(cwd.rstrip("/") + "/"))):
                continue
            hay = " ".join(str(it.get(k, "")) for k in ("title", "summary", "cwd", "model")).lower()
            if q and not all(w in hay for w in q.split()):
                continue
            res.append(it)
        if not q:
            res.sort(key=lambda x: (not x["pinned"], -x["last_activity_ms"]))
        limit = int(o.get("limit", "80"))
        print(json.dumps({"version": 1, "items": res[:limit]}))
    elif cmd == "resolve":
        uid = o.get("uid", "")
        it = next((x for x in items if x["uid"] == uid), None)
        if not it:
            fail("not_found", f"no session {uid}")
        if it["state"] == "pruned":
            print(json.dumps({"version": 1, "item": it, "launch": None, "reason": "Transcript pruned; metadata only."}))
            return
        if not it["resumable"]:
            print(json.dumps({"version": 1, "item": it, "launch": None, "reason": "Session has no turns to resume."}))
            return
        argv = ["fast-agent", "go", "--resume", it["id"]]
        print(json.dumps({"version": 1, "item": it, "launch": {"argv": argv, "cwd": it["cwd"], "command": shlex.join(argv)}}))
    else:
        fail("usage", f"unknown command {cmd!r}", 2)


if __name__ == "__main__":
    main()
