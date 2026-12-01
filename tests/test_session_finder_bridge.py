"""Tests for the standalone read-only JSON CLI bridge (finder_bridge.py)."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "session-finder"
BRIDGE_PATH = PLUGIN_DIR / "finder_bridge.py"


def _load_bridge() -> Any:
    spec = importlib.util.spec_from_file_location("finder_bridge", BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["finder_bridge"] = module
    spec.loader.exec_module(module)
    return module


bridge = _load_bridge()
models = importlib.import_module("_session_finder.models")
store_mod = importlib.import_module("_session_finder.store")

EXPECTED_ITEM_KEYS = {
    "uid",
    "id",
    "title",
    "cwd",
    "workspace",
    "workspace_root",
    "machine",
    "model",
    "last_activity_ms",
    "user_turns",
    "total_tokens",
    "indexed_tool_calls",
    "indexed_tool_calls_lower_bound",
    "pinned",
    "state",
    "kind",
    "resumable",
    "summary",
    "snippet",
    "live_terminal",
}


def _make_bundle(
    *,
    uid: str,
    session_id: str,
    cwd: str,
    home_dir: str | None = None,
    machine: str = "local",
    kind: str = "human",
    state: str = "present",
    parent_uid: str | None = None,
    title: str = "",
    first_prompt: str = "",
    last_prompt: str = "",
    last_reply: str = "",
    model: str = "claude-sonnet-4-5",
    shell_enabled: bool = False,
    user_turns: int = 2,
    total_tokens: int = 0,
    tools_used: str = "",
    last_activity_ms: int = 1_700_000_000_000,
    pinned: bool = False,
    resumable: bool = True,
    terminal_id: str | None = None,
    terminal_active: bool = False,
) -> Any:
    resolved_home = home_dir if home_dir is not None else (f"{cwd}/.fast-agent" if cwd else "")
    session_dir = f"{resolved_home}/sessions/{session_id}" if resolved_home else f"/tmp/{session_id}"
    card = models.SessionCard(
        uid=uid,
        session_id=session_id,
        home_dir=resolved_home,
        workspace_dir=cwd,
        session_dir=session_dir,
        machine=machine,
        parent_uid=parent_uid,
        kind=kind,
        state=state,
        cwd=cwd,
        repo_root=cwd,
        title=title,
        first_prompt=first_prompt,
        last_prompt=last_prompt,
        last_reply=last_reply,
        model=model,
        models=model,
        shell_enabled=shell_enabled,
        user_turns=user_turns,
        total_tokens=total_tokens,
        tools_used=tools_used,
        created_ms=last_activity_ms - 10_000,
        last_activity_ms=last_activity_ms,
        pinned=pinned,
        resumable=resumable,
        terminal_id=terminal_id,
        terminal_active=terminal_active,
    )
    text = models.SessionTextPayload(
        uid=uid,
        title_text=title,
        prompts_text=" ".join(p for p in (first_prompt, last_prompt) if p),
        replies_text=last_reply,
        place_text=cwd,
    )
    return models.IndexedSessionBundle(card=card, text=text)


def _write_mock_hc(bin_dir: Path, payload: list[dict[str, Any]]) -> Path:
    hc_path = bin_dir / "hc"
    script = "\n".join(
        [
            "#!/usr/bin/env python3",
            "import json",
            f"print(json.dumps({payload!r}))",
            "",
        ]
    )
    hc_path.write_text(script, encoding="utf-8")
    hc_path.chmod(0o755)
    return hc_path


class TestFinderBridgeUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "finder.sqlite3"
        self.proj_a = self.tmp_path / "proj-alpha"
        self.proj_b = self.tmp_path / "proj-beta"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.missing_dir = self.tmp_path / "deleted-project"

        with store_mod.FinderStore(self.db_path) as store:
            store.upsert_home(
                models.HomeRecord(
                    home_dir=str(self.proj_a / ".fast-agent"),
                    workspace_dir=str(self.proj_a),
                    machine="local",
                )
            )
            store.upsert_home(
                models.HomeRecord(
                    home_dir=str(self.proj_b / ".fast-agent"),
                    workspace_dir=str(self.proj_b),
                    machine="local",
                )
            )
            store.upsert_bundles(
                [
                    _make_bundle(
                        uid="local:aaa:sess-alpha-1",
                        session_id="sess-alpha-1",
                        cwd=str(self.proj_a),
                        title="Fix OAuth token refresh",
                        first_prompt="Investigate OAuth token refresh loop",
                        last_prompt="Add retry backoff to OAuth client",
                        last_reply="Updated token refresh with exponential backoff.",
                        model="claude-sonnet-4-5",
                        shell_enabled=True,
                        user_turns=5,
                        total_tokens=12_345,
                        tools_used="read_file ×3, edit_file ×2",
                        last_activity_ms=1_700_000_500_000,
                        pinned=True,
                        terminal_id="t10",
                        terminal_active=True,
                    ),
                    _make_bundle(
                        uid="local:bbb:sess-beta-1",
                        session_id="sess-beta-1",
                        cwd=str(self.proj_b),
                        home_dir=str(self.tmp_path / "custom-home"),
                        title="Database migration plan",
                        first_prompt="Plan zero-downtime migration",
                        last_prompt="Plan zero-downtime migration",
                        last_reply="Step 1: add nullable column.",
                        model="gpt-5",
                        last_activity_ms=1_700_000_400_000,
                    ),
                    _make_bundle(
                        uid="local:ccc:sess-worker-1",
                        session_id="sess-worker-1",
                        cwd=str(self.proj_a),
                        kind="worker",
                        parent_uid="local:aaa:sess-alpha-1",
                        title="Worker lint run",
                        last_activity_ms=1_700_000_350_000,
                    ),
                    _make_bundle(
                        uid="local:ddd:sess-pruned-1",
                        session_id="sess-pruned-1",
                        cwd=str(self.proj_a),
                        state="pruned",
                        title="Archived refactor",
                        last_activity_ms=1_700_000_300_000,
                    ),
                    _make_bundle(
                        uid="local:eee:sess-missing-dir",
                        session_id="sess-missing-dir",
                        cwd=str(self.missing_dir),
                        title="Deleted workspace session",
                        last_activity_ms=1_700_000_250_000,
                    ),
                    _make_bundle(
                        uid="remote-box:fff:sess-remote-1",
                        session_id="sess-remote-1",
                        cwd="/srv/app",
                        home_dir="/srv/app/.fast-agent",
                        machine="remote-box",
                        title="Remote deploy debug",
                        last_activity_ms=1_700_000_200_000,
                    ),
                ]
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_search_default_empty_query_recent_and_item_shape(self) -> None:
        result = bridge.search_sessions(
            query="",
            limit=80,
            scope="all",
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        self.assertEqual(result["version"], 1)
        items = result["items"]
        # Default query excludes workers; returns human sessions ordered by last_activity_ms DESC
        uids = [item["uid"] for item in items]
        self.assertEqual(
            uids,
            [
                "local:aaa:sess-alpha-1",
                "local:bbb:sess-beta-1",
                "local:ddd:sess-pruned-1",
                "local:eee:sess-missing-dir",
                "remote-box:fff:sess-remote-1",
            ],
        )

        first = items[0]
        self.assertEqual(set(first.keys()), EXPECTED_ITEM_KEYS)
        self.assertEqual(first["id"], "sess-alpha-1")
        self.assertEqual(first["title"], "Fix OAuth token refresh")
        self.assertEqual(first["cwd"], str(self.proj_a))
        self.assertEqual(first["workspace"], "proj-alpha")
        self.assertEqual(first["machine"], "local")
        self.assertEqual(first["model"], "claude-sonnet-4-5")
        self.assertIsInstance(first["last_activity_ms"], int)
        self.assertEqual(first["user_turns"], 5)
        self.assertEqual(first["total_tokens"], 12_345)
        self.assertEqual(first["indexed_tool_calls"], 5)
        self.assertIs(first["indexed_tool_calls_lower_bound"], False)
        self.assertTrue(first["pinned"])
        self.assertEqual(first["state"], "present")
        self.assertEqual(first["kind"], "human")
        self.assertTrue(first["resumable"])
        self.assertEqual(first["summary"], "Add retry backoff to OAuth client")
        self.assertIsNone(first["snippet"])
        self.assertIsNone(first["live_terminal"])

        # Pruned item reports resumable=False
        pruned = next(i for i in items if i["uid"] == "local:ddd:sess-pruned-1")
        self.assertFalse(pruned["resumable"])
        self.assertEqual(pruned["state"], "pruned")

        # Remote item preserves machine name
        remote = next(i for i in items if i["uid"] == "remote-box:fff:sess-remote-1")
        self.assertEqual(remote["machine"], "remote-box")

    def test_search_fts_query_and_snippet(self) -> None:
        result = bridge.search_sessions(
            query="OAuth backoff",
            limit=10,
            scope="all",
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["uid"], "local:aaa:sess-alpha-1")
        self.assertIsInstance(item["snippet"], str)
        self.assertTrue(item["snippet"])

    def test_search_scope_here_filters_by_cwd(self) -> None:
        result = bridge.search_sessions(
            query="",
            limit=80,
            scope="here",
            cwd=str(self.proj_b),
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        uids = [item["uid"] for item in result["items"]]
        self.assertEqual(uids, ["local:bbb:sess-beta-1"])

    def test_search_scope_live_filters_before_limiting(self) -> None:
        # Insert 30 newer non-live sessions so the live session is far past limit=3.
        extra_bundles = [
            _make_bundle(
                uid=f"local:extra:{idx}",
                session_id=f"extra-{idx}",
                cwd=str(self.proj_a),
                title=f"Newer session {idx}",
                last_activity_ms=1_800_000_000_000 + idx * 1000,
            )
            for idx in range(30)
        ]
        with store_mod.FinderStore(self.db_path) as store:
            store.upsert_bundles(extra_bundles)

        live_info = models.LiveTerminalInfo(
            terminal_id="t10",
            where="work/main",
            cwd=str(self.proj_a),
            status="running",
            pane_id="p1",
        )
        snapshot = ({"t10": live_info}, {"sess-alpha-1": live_info})

        result = bridge.search_sessions(
            query="",
            limit=3,
            scope="live",
            db_path=self.db_path,
            live_snapshot=snapshot,
        )
        self.assertEqual([i["uid"] for i in result["items"]], ["local:aaa:sess-alpha-1"])
        self.assertEqual(
            result["items"][0]["live_terminal"],
            {
                "terminal_id": "t10",
                "where": "work/main",
                "cwd": str(self.proj_a),
                "status": "running",
                "pane_id": "p1",
            },
        )

        # Empty snapshot yields empty items for live scope.
        empty = bridge.search_sessions(
            query="",
            limit=3,
            scope="live",
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        self.assertEqual(empty, {"version": 1, "items": []})

    def test_live_matching_is_independent_of_search_and_local_only(self) -> None:
        with store_mod.FinderStore(self.db_path) as store:
            store.upsert_bundles(
                [
                    _make_bundle(
                        uid="local:new:latest",
                        session_id="latest",
                        cwd=str(self.proj_a),
                        title="Current discussion",
                        last_activity_ms=1_800_000_000_000,
                        terminal_id="t10",
                        terminal_active=True,
                    ),
                    _make_bundle(
                        uid="remote-box:new:remote",
                        session_id="remote",
                        cwd="/srv/app",
                        title="Remote discussion",
                        machine="remote-box",
                        last_activity_ms=1_900_000_000_000,
                        terminal_id="t10",
                        terminal_active=True,
                    ),
                ]
            )
        snapshot = ({"t10": models.LiveTerminalInfo(terminal_id="t10")}, {})
        live = bridge.search_sessions(scope="live", db_path=self.db_path, live_snapshot=snapshot)
        self.assertEqual([item["id"] for item in live["items"]], ["latest"])

        old = bridge.search_sessions(query="OAuth", db_path=self.db_path, live_snapshot=snapshot)
        self.assertEqual([item["live_terminal"] for item in old["items"]], [None])
        for uid in ("local:aaa:sess-alpha-1", "remote-box:new:remote"):
            with self.subTest(uid=uid):
                resolved = bridge.resolve_session(uid=uid, db_path=self.db_path, live_snapshot=snapshot)
                self.assertIsNone(resolved["item"]["live_terminal"])

    def test_resolve_launchable_default_and_custom_home(self) -> None:
        # Default home (<cwd>/.fast-agent): omits --home, includes -x because shell_enabled=True
        res_a = bridge.resolve_session(
            uid="local:aaa:sess-alpha-1",
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        self.assertEqual(res_a["version"], 1)
        self.assertEqual(set(res_a["item"].keys()), EXPECTED_ITEM_KEYS)
        self.assertNotIn("reason", res_a)
        launch_a = res_a["launch"]
        self.assertIsNotNone(launch_a)
        self.assertEqual(launch_a["cwd"], str(self.proj_a))
        self.assertIn("-x", launch_a["argv"])
        self.assertNotIn("--home", launch_a["argv"])
        self.assertEqual(launch_a["argv"][-2:], ["--resume", "sess-alpha-1"])
        self.assertIn("--resume sess-alpha-1", launch_a["command"])

        # Custom home: includes --home <custom_home>
        res_b = bridge.resolve_session(
            uid="local:bbb:sess-beta-1",
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        self.assertNotIn("reason", res_b)
        launch_b = res_b["launch"]
        self.assertIsNotNone(launch_b)
        self.assertIn("--home", launch_b["argv"])
        self.assertIn(str(self.tmp_path / "custom-home"), launch_b["argv"])
        self.assertEqual(launch_b["cwd"], str(self.proj_b))

    def test_resolve_refreshes_live_and_returns_null_launch_for_focus(self) -> None:
        live_info = models.LiveTerminalInfo(
            terminal_id="t10",
            where="dev/finder",
            cwd=str(self.proj_a),
            status="idle",
        )
        with patch.object(
            bridge.launch,
            "fetch_live_terminal_snapshot",
            return_value=({"t10": live_info}, {"sess-alpha-1": live_info}),
        ) as mock_fetch:
            res = bridge.resolve_session(
                uid="local:aaa:sess-alpha-1",
                db_path=self.db_path,
            )
            mock_fetch.assert_called_once()

        self.assertIsNone(res["launch"])
        self.assertIn("reason", res)
        self.assertIn("t10", res["reason"])
        self.assertEqual(res["item"]["live_terminal"]["terminal_id"], "t10")

    def test_resolve_non_launchable_cases_still_display_item(self) -> None:
        cases = [
            ("local:ccc:sess-worker-1", "worker"),
            ("local:ddd:sess-pruned-1", "pruned"),
            ("local:eee:sess-missing-dir", "does not exist"),
            ("remote-box:fff:sess-remote-1", "remote-box"),
        ]
        for uid, expected_substr in cases:
            with self.subTest(uid=uid):
                res = bridge.resolve_session(
                    uid=uid,
                    db_path=self.db_path,
                    live_snapshot=({}, {}),
                )
                self.assertEqual(res["version"], 1)
                self.assertEqual(res["item"]["uid"], uid)
                self.assertIsNone(res["launch"])
                self.assertIn("reason", res)
                self.assertIn(expected_substr, res["reason"].lower())

    def test_resolve_requires_exact_uid(self) -> None:
        # Passing session_id instead of full uid must fail with not_found
        with self.assertRaises(bridge.BridgeError) as ctx:
            bridge.resolve_session(
                uid="sess-alpha-1",
                db_path=self.db_path,
                live_snapshot=({}, {}),
            )
        self.assertEqual(ctx.exception.code, "not_found")

        # Passing unique suffix/prefix must also fail with not_found
        with self.assertRaises(bridge.BridgeError) as ctx2:
            bridge.resolve_session(
                uid="alpha-1",
                db_path=self.db_path,
                live_snapshot=({}, {}),
            )
        self.assertEqual(ctx2.exception.code, "not_found")

    def test_read_only_db_never_writes(self) -> None:
        # Flush WAL and switch to DELETE journal so the copied file is self-contained.
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()

        ro_dir = self.tmp_path / "ro-dir"
        ro_dir.mkdir()
        ro_db = ro_dir / "finder.sqlite3"
        ro_db.write_bytes(self.db_path.read_bytes())
        ro_db.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        try:
            res = bridge.search_sessions(
                query="",
                limit=10,
                scope="all",
                db_path=ro_db,
                live_snapshot=({}, {}),
            )
            self.assertEqual(res["version"], 1)
            self.assertGreaterEqual(len(res["items"]), 1)
        finally:
            ro_dir.chmod(0o700)
            ro_db.chmod(0o600)

    def test_output_truncation_limits_long_fields(self) -> None:
        long_text = "word " * 500
        with store_mod.FinderStore(self.db_path) as store:
            store.upsert_bundles(
                [
                    _make_bundle(
                        uid="local:long:sess-long",
                        session_id="sess-long",
                        cwd=str(self.proj_a),
                        title=long_text,
                        last_prompt="Different " + long_text,
                        last_activity_ms=1_900_000_000_000,
                    )
                ]
            )
        res = bridge.resolve_session(
            uid="local:long:sess-long",
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        self.assertLessEqual(len(res["item"]["title"]), bridge._MAX_TITLE_CHARS)
        self.assertLessEqual(len(res["item"]["summary"]), bridge._MAX_SUMMARY_CHARS)

    def test_size_effort_fields_absent_uncapped_and_capped_in_search_and_resolve(self) -> None:
        with store_mod.FinderStore(self.db_path) as store:
            store.upsert_bundles(
                [
                    _make_bundle(
                        uid="local:size:absent",
                        session_id="size-absent",
                        cwd=str(self.proj_a),
                        title="No recorded tool evidence",
                        user_turns=0,
                        total_tokens=0,
                        tools_used="",
                        last_activity_ms=1_900_000_300_000,
                    ),
                    _make_bundle(
                        uid="local:size:uncapped",
                        session_id="size-uncapped",
                        cwd=str(self.proj_a),
                        title="Four indexed tool aggregates",
                        user_turns=7,
                        total_tokens=42_000,
                        tools_used="read_file ×3, edit_file ×2, shell ×1, grep ×4",
                        last_activity_ms=1_900_000_200_000,
                    ),
                    _make_bundle(
                        uid="local:size:capped",
                        session_id="size-capped",
                        cwd=str(self.proj_a),
                        title="Five indexed tool aggregates (top-5 cap)",
                        user_turns=25,
                        total_tokens=1_250_000,
                        tools_used="read_file ×10, edit_file ×8, shell ×5, grep ×3, glob ×1",
                        last_activity_ms=1_900_000_100_000,
                    ),
                    _make_bundle(
                        uid="local:size:unparseable",
                        session_id="size-unparseable",
                        cwd=str(self.proj_a),
                        title="Legacy uncounted tools string",
                        user_turns=3,
                        total_tokens=900,
                        tools_used="shell, read_file",
                        last_activity_ms=1_900_000_050_000,
                    ),
                    _make_bundle(
                        uid="local:size:negative",
                        session_id="size-negative",
                        cwd=str(self.proj_a),
                        title="Negative counters clamped to zero",
                        user_turns=-4,
                        total_tokens=-100,
                        tools_used="read_file ×0",
                        last_activity_ms=1_900_000_025_000,
                    ),
                ]
            )

        expected = {
            "local:size:absent": (0, 0, None, False),
            "local:size:uncapped": (7, 42_000, 10, False),
            "local:size:capped": (25, 1_250_000, 27, True),
            "local:size:unparseable": (3, 900, None, False),
            "local:size:negative": (0, 0, None, False),
        }

        search_res = bridge.search_sessions(
            query="",
            limit=20,
            scope="all",
            db_path=self.db_path,
            live_snapshot=({}, {}),
        )
        by_uid = {item["uid"]: item for item in search_res["items"]}

        for uid, (exp_turns, exp_tokens, exp_tools, exp_lower) in expected.items():
            with self.subTest(uid=uid):
                search_item = by_uid[uid]
                resolve_res = bridge.resolve_session(
                    uid=uid,
                    db_path=self.db_path,
                    live_snapshot=({}, {}),
                )
                resolve_item = resolve_res["item"]
                for source, item in (("search", search_item), ("resolve", resolve_item)):
                    self.assertEqual(set(item.keys()), EXPECTED_ITEM_KEYS, source)
                    self.assertEqual(item["user_turns"], exp_turns, source)
                    self.assertEqual(item["total_tokens"], exp_tokens, source)
                    self.assertEqual(item["indexed_tool_calls"], exp_tools, source)
                    self.assertIs(item["indexed_tool_calls_lower_bound"], exp_lower, source)

    def test_summarize_indexed_tool_calls_edge_cases(self) -> None:
        cases = [
            ("", (None, False)),
            ("   ", (None, False)),
            (None, (None, False)),
            ("shell, read_file", (None, False)),
            ("read_file ×3, bogus", (None, False)),
            ("read_file ×0", (None, False)),
            ("read_file ×1", (1, False)),
            ("mcp:github/search ×4, edit_file ×2", (6, False)),
            ("a ×1, b ×2, c ×3, d ×4", (10, False)),
            ("a ×1, b ×2, c ×3, d ×4, e ×5", (15, True)),
            ("a ×1, b ×2, c ×3, d ×4, e ×5, f ×6", (21, True)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(bridge._summarize_indexed_tool_calls(raw), expected)


class TestFinderBridgeCLI(unittest.TestCase):
    """End-to-end CLI tests invoked from an unrelated working directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.other_cwd = self.tmp_path / "unrelated-cwd"
        self.other_cwd.mkdir()
        self.proj_dir = self.tmp_path / "workspace-one"
        self.proj_dir.mkdir()
        self.bin_dir = self.tmp_path / "mock-bin"
        self.bin_dir.mkdir()
        self.db_path = self.tmp_path / "finder.sqlite3"

        with store_mod.FinderStore(self.db_path) as store:
            store.upsert_home(
                models.HomeRecord(
                    home_dir=str(self.proj_dir / ".fast-agent"),
                    workspace_dir=str(self.proj_dir),
                    machine="local",
                )
            )
            store.upsert_bundles(
                [
                    _make_bundle(
                        uid="local:cli:sess-1",
                        session_id="sess-1",
                        cwd=str(self.proj_dir),
                        title="CLI bridge smoke test",
                        last_prompt="Verify JSON output from another CWD",
                        last_activity_ms=1_700_000_900_000,
                        terminal_id="t77",
                        terminal_active=True,
                    ),
                    _make_bundle(
                        uid="local:cli:sess-2",
                        session_id="sess-2",
                        cwd=str(self.proj_dir),
                        title="Second offline session",
                        last_activity_ms=1_700_000_800_000,
                    ),
                ]
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(
        self,
        args: list[str],
        *,
        db_path: Path | None = None,
        hc_payload: list[dict[str, Any]] | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        _write_mock_hc(self.bin_dir, hc_payload or [])
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.tmp_path),
            "SESSION_FINDER_DB_PATH": str(db_path if db_path is not None else self.db_path),
        }
        proc = subprocess.run(
            [sys.executable, str(BRIDGE_PATH), *args],
            cwd=str(self.other_cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        data = json.loads(proc.stdout)
        return proc.returncode, data, proc.stderr

    def test_cli_search_and_live_from_other_cwd(self) -> None:
        hc_records = [
            {
                "id": "t77",
                "state": "live",
                "agent": "fast-agent",
                "cwd": str(self.proj_dir),
                "labels": {"session": "sess-1", "herdr.space": "dev", "herdr.tab": "finder"},
                "status": {"app": "fast-agent", "state": "idle"},
            }
        ]
        code, data, _ = self._run_cli(
            ["search", "--query=", "--limit=80", "--scope=live"],
            hc_payload=hc_records,
        )
        self.assertEqual(code, 0)
        self.assertEqual(data["version"], 1)
        self.assertEqual([i["uid"] for i in data["items"]], ["local:cli:sess-1"])
        self.assertEqual(data["items"][0]["live_terminal"]["terminal_id"], "t77")
        self.assertEqual(data["items"][0]["live_terminal"]["where"], "dev/finder")

    def test_cli_resolve_launchable_from_other_cwd(self) -> None:
        code, data, _ = self._run_cli(["resolve", "--uid=local:cli:sess-2"])
        self.assertEqual(code, 0)
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["item"]["uid"], "local:cli:sess-2")
        self.assertIsNotNone(data["launch"])
        self.assertEqual(data["launch"]["cwd"], str(self.proj_dir))
        self.assertEqual(data["launch"]["argv"][-2:], ["--resume", "sess-2"])

    def test_cli_unavailable_index_returns_json_error_envelope(self) -> None:
        missing_db = self.tmp_path / "does-not-exist.sqlite3"
        code, data, _ = self._run_cli(
            ["search", "--query=", "--limit=10"],
            db_path=missing_db,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["error"]["code"], "index_unavailable")
        self.assertIn("not found", data["error"]["message"].lower())

    def test_cli_incompatible_index_returns_json_error_envelope(self) -> None:
        bad_db = self.tmp_path / "bad.sqlite3"
        conn = sqlite3.connect(bad_db)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '999')")
        conn.commit()
        conn.close()

        code, data, _ = self._run_cli(
            ["search", "--query=", "--limit=10"],
            db_path=bad_db,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["error"]["code"], "index_incompatible")

    def test_cli_invalid_arguments_and_not_found_return_json_error_envelope(self) -> None:
        code, data, _ = self._run_cli(["search", "--scope=bogus"])
        self.assertNotEqual(code, 0)
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["error"]["code"], "invalid_arguments")

        code2, data2, _ = self._run_cli(["resolve", "--uid=sess-1"])
        self.assertNotEqual(code2, 0)
        self.assertEqual(data2["version"], 1)
        self.assertEqual(data2["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
