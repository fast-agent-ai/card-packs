"""Unit tests for session-finder backend modules (store, scanner, query)."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "session-finder"
PACKAGE_DIR = PLUGIN_DIR / "_session_finder"


def _load_package() -> None:
    expected_init = (PACKAGE_DIR / "__init__.py").resolve()
    existing = sys.modules.get("_session_finder")
    existing_file = getattr(existing, "__file__", None)
    if (
        existing is not None
        and existing_file is not None
        and Path(existing_file).resolve() == expected_init
    ):
        return
    spec = importlib.util.spec_from_file_location(
        "_session_finder",
        expected_init,
        submodule_search_locations=[str(PACKAGE_DIR)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_session_finder"] = module
    spec.loader.exec_module(module)


_load_package()

models = importlib.import_module("_session_finder.models")
query_mod = importlib.import_module("_session_finder.query")
scanner_mod = importlib.import_module("_session_finder.scanner")
store_mod = importlib.import_module("_session_finder.store")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _make_v8_session(
    session_dir: Path,
    *,
    session_id: str,
    cwd: str = "/home/alice/project",
    created_at: str = "2026-11-30T10:00:00+00:00",
    last_activity: str = "2026-11-30T11:00:00+00:00",
    title: str | None = None,
    pinned: bool = False,
    model: str = "gpt-6-astra",
    branch: str = "main",
    repo_root: str = "/home/alice/project",
    forked_from: str | None = None,
    child_link: dict[str, object] | None = None,
    terminal_id: str | None = None,
    terminal_active: bool = False,
    first_user_preview: str = "",
    messages: list[dict[str, object]] | None = None,
) -> Path:
    session_dir.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "schema_version": 8,
        "session_id": session_id,
        "created_at": created_at,
        "last_activity": last_activity,
        "metadata": {
            "title": title,
            "label": None,
            "first_user_preview": first_user_preview,
            "last_user_prompt": first_user_preview,
            "pinned": pinned,
            "extras": {},
        },
        "continuation": {
            "active_agent": "agent",
            "cwd": cwd,
            "git": {
                "current": {
                    "cwd": cwd,
                    "repository_root": repo_root,
                    "commit": "abc1234",
                    "captured_at": last_activity,
                    "branch": branch,
                    "github_repository": "alice/project",
                    "dirty": False,
                }
            },
            "lineage": {
                "forked_from": forked_from,
                "acp_session_id": None,
            },
            "agents": {
                "agent": {
                    "shell_enabled": True,
                    "history_file": "history_agent.json",
                    "model": model,
                    "model_spec": f"responses.{model}",
                    "provider": "responses",
                }
            },
        },
        "analysis": {
            "usage_summary": {
                "total_tokens": 12345,
                "model": model,
                "cost_usd": 0.12,
            }
        },
        "execution": {
            "resumable": child_link is None,
            "child_link": child_link,
            "status": "completed",
            "terminal_attachment": (
                {
                    "terminal_id": terminal_id,
                    "active": terminal_active,
                    "updated_at": last_activity,
                }
                if terminal_id
                else None
            ),
        },
    }
    _write_json(session_dir / "session.json", snapshot)
    if messages is not None:
        _write_json(session_dir / "history_agent.json", {"messages": messages})
    return session_dir


class QueryTests(unittest.TestCase):
    def test_parse_window_ms_variants_and_errors(self) -> None:
        fixed_now = int(datetime(2026, 12, 1, 15, 30, tzinfo=UTC).timestamp() * 1000)

        since_all, label_all = query_mod.parse_window_ms("all", now_ms=fixed_now)
        self.assertIsNone(since_all)
        self.assertEqual(label_all, "all")

        since_7d, label_7d = query_mod.parse_window_ms("7d", now_ms=fixed_now)
        self.assertEqual(label_7d, "7d")
        self.assertEqual(since_7d, fixed_now - 7 * 86_400_000)

        since_24h, label_24h = query_mod.parse_window_ms("24h", now_ms=fixed_now)
        self.assertEqual(label_24h, "24h")
        self.assertEqual(since_24h, fixed_now - 24 * 3_600_000)

        for token in ("today", "yesterday", "this week", "last week", "last month", "2w"):
            since_val, lbl = query_mod.parse_window_ms(token, now_ms=fixed_now)
            self.assertIsNotNone(since_val)
            self.assertEqual(lbl, token)

        with self.assertRaises(ValueError):
            query_mod.parse_window_ms("bogus-window", now_ms=fixed_now)

    def test_parse_query_facets_and_interpretation(self) -> None:
        fixed_now = int(datetime(2026, 12, 1, 15, 30, tzinfo=UTC).timestamp() * 1000)
        parsed = query_mod.parse_query(
            'ard well-known @card-packs model:claude machine:local since:yesterday is:pinned is:fork',
            now_ms=fixed_now,
        )
        self.assertEqual(parsed.text_query, "ard well-known")
        self.assertEqual(parsed.fts_terms, ("ard", "well", "known"))
        self.assertEqual(parsed.directory_filter, "card-packs")
        self.assertEqual(parsed.model_filter, "claude")
        self.assertEqual(parsed.machine_filter, "local")
        self.assertEqual(parsed.since_label, "yesterday")
        self.assertIsNotNone(parsed.since_ms)
        self.assertIsNotNone(parsed.until_ms)
        self.assertTrue(parsed.pinned_only)
        self.assertTrue(parsed.forked_only)
        self.assertIn('text "ard well-known"', parsed.interpretation)
        self.assertIn("@card-packs", parsed.interpretation)
        self.assertIn("since yesterday", parsed.interpretation)

    def test_parse_query_natural_time_phrases(self) -> None:
        fixed_now = int(datetime(2026, 12, 1, 15, 30, tzinfo=UTC).timestamp() * 1000)
        p1 = query_mod.parse_query("oauth bug last 3 days", now_ms=fixed_now)
        self.assertEqual(p1.text_query, "oauth bug")
        self.assertEqual(p1.since_label, "3d")

        p2 = query_mod.parse_query("mcp transport last week", now_ms=fixed_now)
        self.assertEqual(p2.text_query, "mcp transport")
        self.assertEqual(p2.since_label, "last week")

        p3 = query_mod.parse_query("pinned", now_ms=fixed_now)
        self.assertTrue(p3.pinned_only)
        self.assertEqual(p3.text_query, "")

        # "live" inside a multi-word search should remain text, not a facet
        p4 = query_mod.parse_query("live reload bug", now_ms=fixed_now)
        self.assertFalse(p4.live_only)
        self.assertEqual(p4.text_query, "live reload bug")

    def test_mid_query_time_words_and_quotes(self) -> None:
        fixed_now = int(datetime(2026, 12, 1, 15, 30, tzinfo=UTC).timestamp() * 1000)

        # Mid-query bare time words must NOT be stripped into since facets
        p_mid = query_mod.parse_query("usage tracker today heatmap", now_ms=fixed_now)
        self.assertIsNone(p_mid.since_ms)
        self.assertIsNone(p_mid.since_label)
        self.assertEqual(p_mid.text_query, "usage tracker today heatmap")
        self.assertIn("today", p_mid.fts_terms)

        p_24h = query_mod.parse_query("fix 24h window bug", now_ms=fixed_now)
        self.assertIsNone(p_24h.since_ms)
        self.assertEqual(p_24h.text_query, "fix 24h window bug")

        # Quoted time tokens remain literal text even at the end
        p_quoted = query_mod.parse_query('usage tracker "today"', now_ms=fixed_now)
        self.assertIsNone(p_quoted.since_ms)
        self.assertEqual(p_quoted.text_query, "usage tracker today")

        # natural_time=False disables bare time extraction completely
        p_no_nat = query_mod.parse_query(
            "usage tracker today", now_ms=fixed_now, natural_time=False
        )
        self.assertIsNone(p_no_nat.since_ms)
        self.assertEqual(p_no_nat.text_query, "usage tracker today")

        # Trailing bare time word marks soft_time_fallback
        p_trail = query_mod.parse_query("usage tracker today", now_ms=fixed_now)
        self.assertEqual(p_trail.since_label, "today")
        self.assertEqual(p_trail.soft_time_fallback, "today")
        self.assertEqual(p_trail.text_query, "usage tracker")

        # Unicode word tokens are preserved
        p_uni = query_mod.parse_query("café résumé", now_ms=fixed_now)
        self.assertEqual(p_uni.fts_terms, ("café", "résumé"))

    def test_matches_card_instant(self) -> None:
        card = models.SessionCard(
            uid="u1",
            session_id="2611301200-abc123",
            home_dir="/home/alice/card-packs/.fast-agent",
            workspace_dir="/home/alice/card-packs",
            session_dir="/home/alice/card-packs/.fast-agent/sessions/2611301200-abc123",
            cwd="/home/alice/card-packs",
            title="Implement ARD well-known discovery",
            model="gpt-6-astra",
        )
        self.assertTrue(query_mod.matches_card_instant(card, "ard disc"))
        self.assertTrue(query_mod.matches_card_instant(card, "card-packs"))
        self.assertFalse(query_mod.matches_card_instant(card, "kubernetes"))


class ScannerAndStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.fake_home = self.tmp_path / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "SESSION_FINDER_DATA_DIR": str(self.tmp_path / "data"),
            },
        )
        self._env_patch.start()
        self.db_path = self.tmp_path / "data" / "finder.sqlite3"
        self.store = store_mod.FinderStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_permissions_on_db_and_parent_dir(self) -> None:
        if os.name == "posix":
            dir_mode = stat.S_IMODE(self.db_path.parent.stat().st_mode)
            db_mode = stat.S_IMODE(self.db_path.stat().st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(db_mode, 0o600)

    def test_legacy_v5_and_v8_parsing_and_ignore_previous_history(self) -> None:
        home_dir = self.tmp_path / "proj" / ".fast-agent"
        sessions_dir = home_dir / "sessions"

        # 1. Legacy (unversioned)
        legacy_dir = sessions_dir / "2601010900-leg001"
        _write_json(
            legacy_dir / "session.json",
            {
                "name": "2601010900-leg001",
                "created_at": "2026-01-01T09:00:00Z",
                "last_activity": "2026-01-01T09:30:00Z",
                "history_files": ["history_agent.json"],
                "metadata": {
                    "agent_name": "agent",
                    "model": "claude-opus-4",
                    "cwd": "/home/alice/legacy-repo",
                    "first_user_preview": "Migrate legacy config",
                },
            },
        )
        _write_json(
            legacy_dir / "history_agent.json",
            {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Migrate legacy config"}]},
                    {"role": "assistant", "content": [{"type": "text", "text": "Done migrating."}]},
                ]
            },
        )
        # Previous backup file must be completely ignored!
        _write_json(
            legacy_dir / "history_agent_previous.json",
            {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "SECRET_PREVIOUS_BACKUP_TOKEN"}]},
                ]
            },
        )

        # 2. Schema v5
        v5_dir = sessions_dir / "2606011000-v50001"
        _write_json(
            v5_dir / "session.json",
            {
                "schema_version": 5,
                "session_id": "2606011000-v50001",
                "created_at": "2026-06-01T10:00:00+00:00",
                "last_activity": "2026-06-01T10:15:00+00:00",
                "metadata": {"title": None, "pinned": False, "first_user_preview": "Fix v5 parser"},
                "continuation": {
                    "active_agent": "dev",
                    "cwd": "/home/alice/v5-repo",
                    "agents": {"dev": {"model": "gpt-5.6-sol"}},
                },
                "analysis": {},
                "execution": {"resumable": True, "child_link": None},
            },
        )
        _write_json(
            v5_dir / "history_dev.json",
            {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Fix v5 parser"}]},
                    {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Edited parser."}],
                        "tool_calls": {
                            "c1": {
                                "params": {
                                    "name": "edit_file",
                                    "arguments": {"path": "/home/alice/v5-repo/src/parser.py"},
                                }
                            },
                            "c2": {
                                "params": {
                                    "name": "shell",
                                    "arguments": {"command": "pytest tests/test_parser.py"},
                                }
                            },
                        },
                    },
                ]
            },
        )

        # 3. Schema v8
        v8_dir = _make_v8_session(
            sessions_dir / "2611301200-v80001",
            session_id="2611301200-v80001",
            cwd="/home/alice/v8-repo",
            repo_root="/home/alice/v8-repo",
            title="Build Session Finder",
            pinned=True,
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "Build /.well-known/ard.json support"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Added well-known endpoint."}]},
            ],
        )

        fp_before = scanner_mod.compute_session_fingerprint(legacy_dir)
        # Mutating history_agent_previous.json MUST NOT change fingerprint
        _write_json(legacy_dir / "history_agent_previous.json", {"messages": [{"role": "user", "content": "changed"}]})
        fp_after = scanner_mod.compute_session_fingerprint(legacy_dir)
        self.assertEqual(fp_before, fp_after)

        stats = scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/proj"))
        self.assertEqual(stats.sessions_total, 3)
        self.assertEqual(stats.sessions_updated, 3)

        # Previous backup token must NOT be indexed
        prev_hits = self.store.search(query_mod.parse_query("SECRET_PREVIOUS_BACKUP_TOKEN"))
        self.assertEqual(prev_hits, [])

        # Verify legacy, v5, v8 cards
        leg = self.store.get_session("leg001")
        self.assertIsNotNone(leg)
        assert leg is not None
        self.assertEqual(leg.source_schema, 0)
        self.assertEqual(leg.model, "claude-opus-4")
        self.assertEqual(leg.kind, "human")

        v5 = self.store.get_session("v50001")
        self.assertIsNotNone(v5)
        assert v5 is not None
        self.assertEqual(v5.source_schema, 5)
        self.assertIn("edit_file ×1", v5.tools_used)
        self.assertIn("src/parser.py", v5.files_touched)

        v8 = self.store.get_session("2611301200-v80001")
        self.assertIsNotNone(v8)
        assert v8 is not None
        self.assertEqual(v8.source_schema, 8)
        self.assertTrue(v8.pinned)
        self.assertEqual(v8.git_branch, "main")
        self.assertEqual(Path(v8.session_dir), v8_dir.resolve())

    def test_history_rewind_replaces_fts_text(self) -> None:
        home_dir = self.tmp_path / "rewind_proj" / ".fast-agent"
        sdir = _make_v8_session(
            home_dir / "sessions" / "2611301300-rew001",
            session_id="2611301300-rew001",
            cwd="/home/alice/rewind_proj",
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "Initial setup"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Ready."}]},
                {"role": "user", "content": [{"type": "text", "text": "Discuss zeppelin_hallucination"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Details about zeppelin_hallucination."}]},
            ],
        )

        scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/rewind_proj"))
        hits_before = self.store.search(query_mod.parse_query("zeppelin_hallucination"))
        self.assertEqual(len(hits_before), 1)

        # Simulate /history rewind + new turn (shorter history, previous rotated)
        shutil.copy2(sdir / "history_agent.json", sdir / "history_agent_previous.json")
        _write_json(
            sdir / "history_agent.json",
            {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Initial setup"}]},
                    {"role": "assistant", "content": [{"type": "text", "text": "Ready."}]},
                    {"role": "user", "content": [{"type": "text", "text": "Discuss submarine_refactor"}]},
                ]
            },
        )

        stats2 = scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/rewind_proj"))
        self.assertEqual(stats2.sessions_updated, 1)

        self.assertEqual(self.store.search(query_mod.parse_query("zeppelin_hallucination")), [])
        hits_after = self.store.search(query_mod.parse_query("submarine_refactor"))
        self.assertEqual(len(hits_after), 1)

    def test_tombstones_pruned_and_revived(self) -> None:
        home_dir = self.tmp_path / "tomb_proj" / ".fast-agent"
        sdir = _make_v8_session(
            home_dir / "sessions" / "2611301400-tmb001",
            session_id="2611301400-tmb001",
            cwd="/home/alice/tomb_proj",
            terminal_id="t9z9",
            terminal_active=True,
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "Investigate quantum_tombstone"}]},
            ],
        )

        scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/tomb_proj"))
        card = self.store.get_session("tmb001")
        self.assertIsNotNone(card)
        assert card is not None
        self.assertEqual(card.state, "present")
        self.assertTrue(card.terminal_active)

        # Delete session directory on disk -> should become pruned tombstone, still searchable!
        shutil.rmtree(sdir)
        stats = scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/tomb_proj"))
        self.assertEqual(stats.pruned_marked, 1)

        pruned_card = self.store.get_session("tmb001")
        self.assertIsNotNone(pruned_card)
        assert pruned_card is not None
        self.assertEqual(pruned_card.state, "pruned")
        self.assertFalse(pruned_card.terminal_active)

        hits = self.store.search(query_mod.parse_query("quantum_tombstone"))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].card.state, "pruned")
        self.assertEqual(self.store.status().pruned_count, 1)

        # Recreate directory -> state returns to present
        _make_v8_session(
            sdir,
            session_id="2611301400-tmb001",
            cwd="/home/alice/tomb_proj",
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "Investigate quantum_tombstone"}]},
            ],
        )
        scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/tomb_proj"))
        revived = self.store.get_session("tmb001")
        assert revived is not None
        self.assertEqual(revived.state, "present")

    def test_noise_classification_and_children(self) -> None:
        home_dir = self.tmp_path / "cls_proj" / ".fast-agent"
        sessions_dir = home_dir / "sessions"

        # 1. Human parent with a child under children/
        parent_dir = _make_v8_session(
            sessions_dir / "2611301500-hum001",
            session_id="2611301500-hum001",
            cwd="/home/alice/cls_proj",
            messages=[{"role": "user", "content": [{"type": "text", "text": "Refactor router"}]}],
        )
        _make_v8_session(
            parent_dir / "children" / "2611301501-chd001",
            session_id="2611301501-chd001",
            cwd="/home/alice/cls_proj",
            child_link={"parent_session_id": "2611301500-hum001", "parent_agent_name": "agent", "tool_name": "subagent"},
            messages=[{"role": "user", "content": [{"type": "text", "text": "Inspect router.py"}]}],
        )

        # 2. Worker (<hc from=...>) -> strips tag for preview, classified as worker
        _make_v8_session(
            sessions_dir / "2611301502-wrk001",
            session_id="2611301502-wrk001",
            cwd="/home/alice/cls_proj",
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "text", "text": '<hc from="t1y2">Run backend audit</hc>'}],
                }
            ],
        )

        # 3. Worker (Read /tmp/ brief)
        _make_v8_session(
            sessions_dir / "2611301503-wrk002",
            session_id="2611301503-wrk002",
            cwd="/home/alice/cls_proj",
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Read /tmp/brief.md and report"}],
                }
            ],
        )

        # 4. Empty (no user messages and no preview)
        _make_v8_session(
            sessions_dir / "2611301504-emp001",
            session_id="2611301504-emp001",
            cwd="/home/alice/cls_proj",
            first_user_preview="",
            messages=[],
        )

        # 5. Test (passthrough model)
        _make_v8_session(
            sessions_dir / "2611301505-tst001",
            session_id="2611301505-tst001",
            cwd="/home/alice/cls_proj",
            model="passthrough",
            first_user_preview="test prompt",
            messages=[{"role": "user", "content": [{"type": "text", "text": "test prompt"}]}],
        )

        # 6. Pinned override (would otherwise be worker/test, but pinned -> human)
        _make_v8_session(
            sessions_dir / "2611301506-pin001",
            session_id="2611301506-pin001",
            cwd="/tmp/scratch",
            pinned=True,
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "text", "text": '<hc from="t1y2">Important pinned run</hc>'}],
                }
            ],
        )

        scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/cls_proj"))

        parent = self.store.get_session("hum001")
        assert parent is not None
        self.assertEqual(parent.kind, "human")
        self.assertEqual(parent.worker_count, 1)
        children = self.store.get_children(parent.uid)
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0].kind, "child")

        wrk1 = self.store.get_session("wrk001")
        assert wrk1 is not None
        self.assertEqual(wrk1.kind, "worker")
        self.assertEqual(wrk1.first_prompt, "Run backend audit")

        wrk2 = self.store.get_session("wrk002")
        assert wrk2 is not None
        self.assertEqual(wrk2.kind, "worker")

        emp = self.store.get_session("emp001")
        assert emp is not None
        self.assertEqual(emp.kind, "empty")

        tst = self.store.get_session("tst001")
        assert tst is not None
        self.assertEqual(tst.kind, "test")

        pinned_card = self.store.get_session("pin001")
        assert pinned_card is not None
        self.assertEqual(pinned_card.kind, "human")

        # Default search shows only human (hum001 + pin001)
        default_hits = self.store.search(query_mod.parse_query(""))
        self.assertEqual({h.card.session_id for h in default_hits}, {"2611301500-hum001", "2611301506-pin001"})

        # is:workers includes human + child + worker
        worker_hits = self.store.search(query_mod.parse_query("is:workers"))
        self.assertEqual(len(worker_hits), 5)

        # is:all includes human + child + worker + test (still excludes empty)
        all_hits = self.store.search(query_mod.parse_query("is:all"))
        self.assertEqual(len(all_hits), 6)

    def test_sweep_roots_pruned_dirs_symlinks_dry_run_and_incremental(self) -> None:
        workspace_root = self.tmp_path / "workspace"
        real_proj = workspace_root / "app"
        _make_v8_session(
            real_proj / ".fast-agent" / "sessions" / "2611301600-swp001",
            session_id="2611301600-swp001",
            cwd="/home/alice/app",
            messages=[{"role": "user", "content": [{"type": "text", "text": "Build app"}]}],
        )

        # Should be skipped: inside PRUNED_DIRS (node_modules)
        _make_v8_session(
            workspace_root / "node_modules" / "pkg" / ".fast-agent" / "sessions" / "2611301601-nm0001",
            session_id="2611301601-nm0001",
            cwd="/home/alice/app",
            messages=[{"role": "user", "content": [{"type": "text", "text": "Should skip"}]}],
        )

        # Should be skipped: symlinked directory
        external = self.tmp_path / "external_target"
        _make_v8_session(
            external / ".fast-agent" / "sessions" / "2611301602-sym001",
            session_id="2611301602-sym001",
            cwd="/home/alice/external",
            messages=[{"role": "user", "content": [{"type": "text", "text": "Symlinked"}]}],
        )
        (workspace_root / "linked_proj").symlink_to(external, target_is_directory=True)

        # Dry run writes nothing
        dry_stats = scanner_mod.sweep_roots(self.store, [workspace_root], dry_run=True)
        self.assertTrue(dry_stats.dry_run)
        self.assertEqual(dry_stats.homes_found, 1)
        self.assertEqual(dry_stats.sessions_updated, 1)
        self.assertEqual(self.store.status().sessions_total, 0)

        # Real sweep indexes 1 session
        stats1 = scanner_mod.sweep_roots(self.store, [workspace_root])
        self.assertEqual(stats1.homes_found, 1)
        self.assertEqual(stats1.sessions_updated, 1)
        self.assertEqual(self.store.status().sessions_total, 1)
        self.assertIsNotNone(self.store.status().last_sweep_ms)

        # Incremental re-sweep skips unchanged (0 updates)
        stats2 = scanner_mod.sweep_roots(self.store, [workspace_root])
        self.assertEqual(stats2.sessions_updated, 0)
        self.assertEqual(stats2.sessions_skipped_unchanged, 1)

    def test_fts5_punctuation_torture_and_content_only_match(self) -> None:
        home_dir = self.tmp_path / "fts_proj" / ".fast-agent"
        _make_v8_session(
            home_dir / "sessions" / "2611301700-fts001",
            session_id="2611301700-fts001",
            cwd="/home/alice/fts_proj",
            title="ARD discovery endpoints",
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "Check /.well-known/ard.json and foo/bar-baz"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Also verified C++ bindings and hidden_needle_xyz."}]},
            ],
        )
        scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/fts_proj"))

        torture_queries = [
            "c++",
            "foo/bar-baz",
            '"unclosed quote',
            "(parens)",
            "/.well-known/ard.json",
            "NOT OR AND * ^",
            "+++",
        ]
        for raw in torture_queries:
            parsed = query_mod.parse_query(raw)
            hits = self.store.search(parsed)
            self.assertIsInstance(hits, list)

        well_known_hits = self.store.search(query_mod.parse_query("/.well-known/ard.json"))
        self.assertEqual(len(well_known_hits), 1)

        # Match only in assistant reply -> content_only_match == True
        reply_hits = self.store.search(query_mod.parse_query("hidden_needle_xyz"))
        self.assertEqual(len(reply_hits), 1)
        self.assertTrue(reply_hits[0].content_only_match)
        self.assertIn("«hidden»", reply_hits[0].snippet)
        self.assertIn("«needle»", reply_hits[0].snippet)

    def test_directory_summaries_sparkline_and_hidden_homes(self) -> None:
        now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        now_ms = int(now.timestamp() * 1000)
        home_a = self.tmp_path / "alpha" / ".fast-agent"
        home_b = self.tmp_path / "beta" / ".fast-agent"

        # 2 sessions today, 1 session 3 days ago in alpha
        _make_v8_session(
            home_a / "sessions" / "2612011100-alp001",
            session_id="2612011100-alp001",
            cwd="/home/alice/alpha",
            repo_root="/home/alice/alpha",
            last_activity=now.isoformat(),
            messages=[{"role": "user", "content": [{"type": "text", "text": "Today 1"}]}],
        )
        _make_v8_session(
            home_a / "sessions" / "2612011000-alp002",
            session_id="2612011000-alp002",
            cwd="/home/alice/alpha",
            repo_root="/home/alice/alpha",
            last_activity=(now - timedelta(hours=1)).isoformat(),
            messages=[{"role": "user", "content": [{"type": "text", "text": "Today 2"}]}],
        )
        _make_v8_session(
            home_a / "sessions" / "2611281000-alp003",
            session_id="2611281000-alp003",
            cwd="/home/alice/alpha",
            repo_root="/home/alice/alpha",
            last_activity=(now - timedelta(days=3)).isoformat(),
            messages=[{"role": "user", "content": [{"type": "text", "text": "Three days ago"}]}],
        )

        # 1 session in beta
        _make_v8_session(
            home_b / "sessions" / "2612010900-bet001",
            session_id="2612010900-bet001",
            cwd="/home/alice/beta",
            repo_root="/home/alice/beta",
            last_activity=(now - timedelta(hours=2)).isoformat(),
            messages=[{"role": "user", "content": [{"type": "text", "text": "Beta task"}]}],
        )

        scanner_mod.scan_home(self.store, home_a, workspace_dir=Path("/home/alice/alpha"))
        scanner_mod.scan_home(self.store, home_b, workspace_dir=Path("/home/alice/beta"))

        summaries = self.store.directory_summaries(now_ms=now_ms)
        self.assertEqual(len(summaries), 2)
        alpha_sum = next(s for s in summaries if s.directory == "/home/alice/alpha")
        self.assertEqual(len(alpha_sum.daily_counts_14d), 14)
        self.assertEqual(alpha_sum.daily_counts_14d[13], 2)  # today
        self.assertEqual(alpha_sum.daily_counts_14d[10], 1)  # 3 days ago
        self.assertEqual(sum(alpha_sum.daily_counts_14d), 3)

        # Hide beta by basename
        matched = self.store.set_home_hidden("beta", True)
        self.assertEqual(matched, ["/home/alice/beta"])
        self.assertEqual(self.store.status().homes_hidden, 1)

        # Hidden home excluded from default search and directory_summaries
        default_hits = self.store.search(query_mod.parse_query(""))
        self.assertTrue(all(h.card.session_id != "2612010900-bet001" for h in default_hits))
        visible_summaries = self.store.directory_summaries(now_ms=now_ms)
        self.assertEqual(len(visible_summaries), 1)

        # Explicit @beta directory_filter still finds hidden home!
        explicit_hits = self.store.search(query_mod.parse_query("@beta"))
        self.assertEqual(len(explicit_hits), 1)
        self.assertEqual(explicit_hits[0].card.session_id, "2612010900-bet001")

        # Unhide beta
        self.store.set_home_hidden("beta", False)
        self.assertEqual(self.store.status().homes_hidden, 0)

    def test_fts5_order_by_bm25_over_70_matches(self) -> None:
        home_dir = self.tmp_path / "bm25_proj" / ".fast-agent"
        now_ms = int(datetime(2026, 12, 1, 12, 0, tzinfo=UTC).timestamp() * 1000)
        bundles = []
        # First 72 sessions mention "zephyr" only once in low-weight replies
        for i in range(72):
            sid = f"26110110{i:02d}-low{i:03d}"
            card = models.SessionCard(
                uid=f"local:low{i:03d}:{sid}",
                session_id=sid,
                home_dir=str(home_dir),
                workspace_dir=str(home_dir.parent),
                session_dir=str(home_dir / "sessions" / sid),
                cwd=str(home_dir.parent),
                title=f"Routine task {i}",
                first_prompt=f"Do routine thing {i}",
                last_reply="Mentioned zephyr once in passing.",
                last_activity_ms=now_ms - (i + 1) * 60_000,
            )
            text = models.SessionTextPayload(
                uid=card.uid,
                title_text=card.title,
                prompts_text=card.first_prompt,
                replies_text=card.last_reply,
                place_text=card.cwd,
            )
            bundles.append(models.IndexedSessionBundle(card=card, text=text))

        # 73rd session inserted LAST has "zephyr" in title + prompts (high BM25 weight)
        best_sid = "2611011900-best99"
        best_card = models.SessionCard(
            uid=f"local:best99:{best_sid}",
            session_id=best_sid,
            home_dir=str(home_dir),
            workspace_dir=str(home_dir.parent),
            session_dir=str(home_dir / "sessions" / best_sid),
            cwd=str(home_dir.parent),
            title="Zephyr architecture design and zephyr router",
            first_prompt="Design the zephyr core module and zephyr tests",
            last_reply="Implemented zephyr.",
            last_activity_ms=now_ms,
        )
        bundles.append(
            models.IndexedSessionBundle(
                card=best_card,
                text=models.SessionTextPayload(
                    uid=best_card.uid,
                    title_text=best_card.title,
                    prompts_text=best_card.first_prompt,
                    replies_text=best_card.last_reply,
                    place_text=best_card.cwd,
                ),
            )
        )
        self.store.upsert_bundles(
            bundles,
            home=models.HomeRecord(
                home_dir=str(home_dir),
                workspace_dir=str(home_dir.parent),
                first_seen_ms=now_ms,
                last_scan_ms=now_ms,
            ),
        )

        hits = self.store.search(query_mod.parse_query("zephyr"), limit=10)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0].card.session_id, best_sid)

    def test_compacted_history_preserves_first_user_preview_and_compacted_files(self) -> None:
        home_dir = self.tmp_path / "compact_proj" / ".fast-agent"
        sdir = _make_v8_session(
            home_dir / "sessions" / "2612011000-cmp001",
            session_id="2612011000-cmp001",
            cwd="/home/alice/compact_proj",
            first_user_preview="Implement the real usage heatmap",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "[COMPACTED HISTORY] Earlier conversation covered cobalt_checkpoint details.",
                        }
                    ],
                },
                {"role": "user", "content": [{"type": "text", "text": "<hc>worker finished</hc>"}]},
                {"role": "user", "content": [{"type": "text", "text": "Polish the heatmap legend"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Done!"}]},
            ],
        )
        _write_json(
            sdir / "compacted_2612010900_agent.json",
            {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Implement the real usage heatmap"}]},
                    {"role": "user", "content": [{"type": "text", "text": "Add 14-day buckets"}]},
                ]
            },
        )

        scanner_mod.scan_home(self.store, home_dir, workspace_dir=Path("/home/alice/compact_proj"))
        card = self.store.get_session("cmp001")
        self.assertIsNotNone(card)
        assert card is not None
        self.assertEqual(card.kind, "human")
        self.assertEqual(card.first_prompt, "Implement the real usage heatmap")
        self.assertEqual(card.display_title, "Implement the real usage heatmap")
        self.assertEqual(card.last_prompt, "Polish the heatmap legend")
        # 2 pre-compaction + 1 post-compaction = 3 real user turns (excluding [COMPACTED HISTORY] & bare <hc>)
        self.assertEqual(card.user_turns, 3)

        # Compacted summary text remains searchable in replies_text
        comp_hits = self.store.search(query_mod.parse_query("cobalt_checkpoint"))
        self.assertEqual(len(comp_hits), 1)
        self.assertEqual(comp_hits[0].card.session_id, "2612011000-cmp001")

    def test_naive_timestamp_uses_local_timezone(self) -> None:
        if not hasattr(time, "tzset"):
            self.skipTest("time.tzset not available on this platform")
        old_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/Los_Angeles"
            time.tzset()
            naive = "2026-11-30T10:00:00"
            parsed_ms = scanner_mod._parse_iso_ms(naive)
            expected_local_ms = int(datetime(2026, 11, 30, 10, 0, 0).timestamp() * 1000)
            utc_ms = int(datetime(2026, 11, 30, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)
            self.assertEqual(parsed_ms, expected_local_ms)
            self.assertNotEqual(parsed_ms, utc_ms)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_exact_cwd_drilldown_and_home_filter(self) -> None:
        home_root = self.fake_home
        src_dir = home_root / "source"
        sub_dir = src_dir / "fast-agent"
        now_ms = int(datetime(2026, 12, 1, 12, 0, tzinfo=UTC).timestamp() * 1000)

        specs = [
            ("2612011000-home01", home_root / ".fast-agent", home_root, now_ms - 500_000),
            ("2612011001-src001", src_dir / ".fast-agent", src_dir, now_ms - 400_000),
            ("2612011002-sub001", sub_dir / ".fast-agent", sub_dir, now_ms - 300_000),
            ("2612011003-sub002", sub_dir / ".fast-agent", sub_dir, now_ms - 200_000),
            ("2612011004-sub003", sub_dir / ".fast-agent", sub_dir, now_ms - 100_000),
        ]
        for sid, hdir, cwd, ts in specs:
            card = models.SessionCard(
                uid=f"local:{sid}:{sid}",
                session_id=sid,
                home_dir=str(hdir),
                workspace_dir=str(cwd),
                session_dir=str(hdir / "sessions" / sid),
                cwd=str(cwd),
                title=f"Session in {cwd.name}",
                last_activity_ms=ts,
            )
            self.store.upsert_bundles(
                [
                    models.IndexedSessionBundle(
                        card=card,
                        text=models.SessionTextPayload(
                            uid=card.uid,
                            title_text=card.title,
                            prompts_text="",
                            replies_text="",
                            place_text=str(cwd),
                        ),
                    )
                ],
                home=models.HomeRecord(
                    home_dir=str(hdir),
                    workspace_dir=str(cwd),
                    first_seen_ms=ts,
                    last_scan_ms=ts,
                ),
            )

        # Exact drill-down on ~ matches ONLY ~ (not ~/source or ~/source/fast-agent)
        hits_home = self.store.search(models.ParsedQuery(raw="", exact_cwd=str(home_root)))
        self.assertEqual([h.card.session_id for h in hits_home], ["2612011000-home01"])

        # Exact drill-down on ~/source matches ONLY ~/source (not ~/source/fast-agent)
        hits_src = self.store.search(models.ParsedQuery(raw="", exact_cwd=str(src_dir)))
        self.assertEqual([h.card.session_id for h in hits_src], ["2612011001-src001"])

        # scope="here" via home_filter pushes into SQL before LIMIT even when newer sessions exist elsewhere
        hits_here = self.store.search(
            models.ParsedQuery(raw="", home_filter=str(home_root / ".fast-agent")),
            limit=2,
        )
        self.assertEqual([h.card.session_id for h in hits_here], ["2612011000-home01"])

    def test_schema_v2_auto_rebuild_and_readonly_init(self) -> None:
        # Downgrade schema_version to 1 to verify automatic clean rebuild on open
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '1')")
        conn.commit()
        conn.close()

        with self.assertRaises(store_mod.IncompatibleIndexError):
            store_mod.FinderStore(self.db_path, read_only=True)

        # Read-only failure must NOT have mutated schema_version
        conn = sqlite3.connect(str(self.db_path))
        row_ro = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        conn.close()
        self.assertEqual(row_ro[0], "1")

        with store_mod.FinderStore(self.db_path) as rebuilt:
            row = rebuilt._conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(str(row["value"]), str(models.SCHEMA_VERSION))

    def test_set_session_pinned_and_delete_sessions_cascades_and_recomputes_workers(self) -> None:
        now_ms = int(time.time() * 1000)
        parent = models.SessionCard(
            uid="local:parent:parent",
            session_id="261201-1000-prnt",
            home_dir="/tmp/ws/.fast-agent",
            workspace_dir="/tmp/ws",
            session_dir="/tmp/ws/.fast-agent/sessions/261201-1000-prnt",
            cwd="/tmp/ws",
            title="Parent session",
            last_activity_ms=now_ms,
            fingerprint="fp-initial",
        )
        child1 = models.SessionCard(
            uid="local:child1:child1",
            session_id="261201-1001-ch01",
            home_dir="/tmp/ws/.fast-agent",
            workspace_dir="/tmp/ws",
            session_dir="/tmp/ws/.fast-agent/sessions/261201-1000-prnt/subagents/ch01",
            parent_uid=parent.uid,
            kind="worker",
            cwd="/tmp/ws",
            title="Child one",
            last_activity_ms=now_ms + 1,
        )
        child2 = models.SessionCard(
            uid="local:child2:child2",
            session_id="261201-1002-ch02",
            home_dir="/tmp/ws/.fast-agent",
            workspace_dir="/tmp/ws",
            session_dir="/tmp/ws/.fast-agent/sessions/261201-1000-prnt/subagents/ch02",
            parent_uid=parent.uid,
            kind="worker",
            cwd="/tmp/ws",
            title="Child two",
            last_activity_ms=now_ms + 2,
        )
        bundles = [
            models.IndexedSessionBundle(
                card=c,
                text=models.SessionTextPayload(
                    uid=c.uid,
                    title_text=c.title,
                    prompts_text="hello world",
                    replies_text="",
                    place_text="/tmp/ws",
                ),
            )
            for c in (parent, child1, child2)
        ]
        self.store.upsert_bundles(bundles)
        self.store.record_suggestion(parent.uid, "relevant parent")
        self.store.record_suggestion(child1.uid, "relevant child")

        # Pin toggle with fingerprint update
        self.assertTrue(self.store.set_session_pinned(parent.uid, True, fingerprint="fp-pinned"))
        got = self.store.get_session(parent.uid)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertTrue(got.pinned)
        self.assertEqual(got.fingerprint, "fp-pinned")
        self.assertEqual(got.worker_count, 2)

        self.assertTrue(self.store.set_session_pinned(parent.uid, False))
        got2 = self.store.get_session(parent.uid)
        assert got2 is not None
        self.assertFalse(got2.pinned)
        self.assertFalse(self.store.set_session_pinned("nonexistent-uid", True))

        # Deleting one child recomputes parent worker_count to 1
        self.assertEqual(self.store.delete_sessions([child1.uid]), 1)
        got3 = self.store.get_session(parent.uid)
        assert got3 is not None
        self.assertEqual(got3.worker_count, 1)
        self.assertNotIn(child1.uid, self.store.recent_suggestions())

        # Deleting parent cascades to remaining child across sessions, session_text, and suggestions
        self.assertEqual(self.store.delete_sessions([parent.uid]), 2)
        self.assertIsNone(self.store.get_session(parent.uid))
        self.assertIsNone(self.store.get_session(child2.uid))
        self.assertEqual(self.store.recent_suggestions(), {})
        fts_left = self.store._conn.execute("SELECT COUNT(*) FROM session_text").fetchone()[0]
        self.assertEqual(fts_left, 0)


if __name__ == "__main__":
    unittest.main()
