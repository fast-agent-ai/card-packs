"""Unit and integration tests for session-atlas UI, launch, render, tools, and commands."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "session-atlas"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


session_atlas = _load_module("session_atlas_plugin_test", PLUGIN_DIR / "session_atlas.py")
atlas_tools = _load_module("atlas_tools_plugin_test", PLUGIN_DIR / "atlas_tools.py")

import _session_atlas.launch as launch  # noqa: E402
import _session_atlas.models as models  # noqa: E402
import _session_atlas.picker as picker  # noqa: E402
import _session_atlas.render as render  # noqa: E402
import _session_atlas.store as store_mod  # noqa: E402


def _make_card(
    session_id: str = "261130-1000-abcd",
    *,
    cwd: str = "/tmp/ws/proj-a",
    home_dir: str | None = None,
    title: str = "Investigate ARD well-known discovery",
    first_prompt: str = "Look into ARD well-known endpoint parsing",
    last_prompt: str = "Add unit tests for ARD well-known",
    last_reply: str = "Added tests and verified edge cases.",
    model: str = "claude-sonnet-4",
    shell_enabled: bool = True,
    state: str = "present",
    kind: str = "human",
    user_turns: int = 4,
    last_activity_ms: int | None = None,
    git_branch: str = "main",
    pinned: bool = False,
    forked_from: str | None = None,
    worker_count: int = 0,
    terminal_id: str | None = None,
    terminal_active: bool = False,
) -> models.SessionCard:
    now = last_activity_ms if last_activity_ms is not None else int(time.time() * 1000)
    resolved_home = home_dir if home_dir is not None else f"{cwd}/.fast-agent"
    return models.SessionCard(
        uid=f"local:{resolved_home}:{session_id}",
        session_id=session_id,
        home_dir=resolved_home,
        workspace_dir=cwd,
        session_dir=f"{resolved_home}/sessions/{session_id}",
        cwd=cwd,
        repo_root=cwd,
        git_branch=git_branch,
        title=title,
        first_prompt=first_prompt,
        last_prompt=last_prompt,
        last_reply=last_reply,
        model=model,
        models=model,
        shell_enabled=shell_enabled,
        user_turns=user_turns,
        total_tokens=12_400,
        cost_usd=0.042,
        created_ms=now - 300_000,
        last_activity_ms=now,
        pinned=pinned,
        forked_from=forked_from,
        worker_count=worker_count,
        terminal_id=terminal_id,
        terminal_active=terminal_active,
        state=state,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        tools_used="shell, read_file",
        files_touched="src/ard.py",
    )


def _populate_store(
    db_path: Path, ws_a: Path, ws_b: Path
) -> tuple[models.SessionCard, models.SessionCard]:
    now = int(time.time() * 1000)
    home_a = ws_a / ".fast-agent"
    home_b = ws_b / ".fast-agent"
    home_a.mkdir(parents=True, exist_ok=True)
    home_b.mkdir(parents=True, exist_ok=True)

    card_a = _make_card(
        "261130-1000-aaaa",
        cwd=str(ws_a),
        home_dir=str(home_a),
        title="ARD well-known endpoint refactor",
        first_prompt="Refactor ARD well-known discovery endpoint",
        last_reply="Updated parser and tests for well-known JSON.",
        last_activity_ms=now - 60_000,
    )
    card_b = _make_card(
        "261129-0900-bbbb",
        cwd=str(ws_b),
        home_dir=str(home_b),
        title="Fix SQLite WAL locking on NFS",
        first_prompt="Debug sqlite busy timeout on NFS mounts",
        last_reply="Increased busy_timeout to 5000ms.",
        last_activity_ms=now - 86_400_000,
        shell_enabled=False,
    )

    with store_mod.AtlasStore(db_path) as st:
        st.upsert_bundles(
            [
                models.IndexedSessionBundle(
                    card=card_a,
                    text=models.SessionTextPayload(
                        uid=card_a.uid,
                        title_text=card_a.title,
                        prompts_text=card_a.first_prompt,
                        replies_text=card_a.last_reply,
                        place_text=f"{card_a.cwd} {card_a.git_branch}",
                    ),
                )
            ],
            home=models.HomeRecord(
                home_dir=str(home_a),
                workspace_dir=str(ws_a),
                first_seen_ms=now,
                last_scan_ms=now,
            ),
        )
        st.upsert_bundles(
            [
                models.IndexedSessionBundle(
                    card=card_b,
                    text=models.SessionTextPayload(
                        uid=card_b.uid,
                        title_text=card_b.title,
                        prompts_text=card_b.first_prompt,
                        replies_text=card_b.last_reply,
                        place_text=f"{card_b.cwd} {card_b.git_branch}",
                    ),
                )
            ],
            home=models.HomeRecord(
                home_dir=str(home_b),
                workspace_dir=str(ws_b),
                first_seen_ms=now,
                last_scan_ms=now,
            ),
        )
    return card_a, card_b


class LaunchTests(unittest.TestCase):
    def test_build_resume_command_omits_default_workspace_home(self) -> None:
        card = _make_card(
            "261130-1000-abcd",
            cwd="/tmp/ws/proj-a",
            home_dir="/tmp/ws/proj-a/.fast-agent",
            shell_enabled=True,
        )
        argv, shell_cmd = launch.build_resume_command(card)
        self.assertNotIn("--home", argv)
        self.assertNotIn("--home", shell_cmd)
        self.assertNotIn("--model", argv)
        self.assertNotIn("--model", shell_cmd)
        self.assertIn("-x", argv)
        self.assertIn("--resume", argv)
        self.assertIn("261130-1000-abcd", argv)
        self.assertTrue(
            shell_cmd.startswith("cd /tmp/ws/proj-a && fast-agent go -x --resume 261130-1000-abcd")
        )

    def test_build_resume_command_includes_custom_home_and_omits_shell_flag(self) -> None:
        card = _make_card(
            "261130-1000-cust",
            cwd="/tmp/ws/proj-a",
            home_dir="/tmp/custom-home",
            shell_enabled=False,
        )
        argv, shell_cmd = launch.build_resume_command(card)
        self.assertIn("--home", argv)
        self.assertIn("/tmp/custom-home", argv)
        self.assertNotIn("-x", argv)
        self.assertIn("--home /tmp/custom-home", shell_cmd)
        self.assertNotIn("--model", shell_cmd)

    def test_plan_actions_decision_table(self) -> None:
        card = _make_card("s-1", cwd="/tmp/ws/a", home_dir="/tmp/ws/a/.fast-agent")
        pruned = _make_card("s-pruned", cwd="/tmp/ws/a", state="pruned")
        live = models.LiveTerminalInfo(terminal_id="t9x1", where="dev/tab1", status="live")

        opts = launch.plan_actions(
            card,
            current_home="/tmp/ws/a/.fast-agent",
            current_session_id="s-1",
            herdr_available=True,
        )
        self.assertEqual(opts[0].action, "noop_current")

        opts = launch.plan_actions(
            pruned, current_home="/tmp/ws/a/.fast-agent", herdr_available=True
        )
        self.assertEqual(opts[0].action, "show_summary")

        opts = launch.plan_actions(
            card,
            current_home="/tmp/ws/a/.fast-agent",
            live_info=live,
            herdr_available=True,
        )
        self.assertEqual(opts[0].action, "focus_herdr")
        self.assertEqual(opts[0].terminal_id, "t9x1")

        opts = launch.plan_actions(
            card,
            current_home="/tmp/ws/a/.fast-agent",
            herdr_available=True,
        )
        self.assertEqual(opts[0].action, "prefill_resume")
        self.assertIn("open_herdr_pane", [o.action for o in opts[1:]])

        opts = launch.plan_actions(
            card,
            current_home="/tmp/ws/other/.fast-agent",
            herdr_available=True,
            tmux_available=True,
        )
        self.assertEqual(opts[0].action, "open_herdr_pane")

        opts = launch.plan_actions(
            card,
            current_home="/tmp/ws/other/.fast-agent",
            herdr_available=False,
            tmux_available=True,
        )
        self.assertEqual(opts[0].action, "open_tmux_window")

        opts = launch.plan_actions(
            card,
            current_home="/tmp/ws/other/.fast-agent",
            herdr_available=False,
            tmux_available=False,
        )
        self.assertEqual(opts[0].action, "copy_command")

    def test_probe_live_sessions_real_hc_ls_shape_and_owner_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "proj" / ".fast-agent"
            locks_dir = home_dir / "sessions" / ".locks"
            locks_dir.mkdir(parents=True, exist_ok=True)

            # Active owner lock for new_live (current PID is alive)
            (locks_dir / "261201-1200-live01-0123456789ab.owner.json").write_text(
                json.dumps(
                    {
                        "session_id": "261201-1200-live01",
                        "host": socket.gethostname(),
                        "pid": os.getpid(),
                    }
                ),
                encoding="utf-8",
            )

            bash_card = _make_card(
                "261201-1100-bash01",
                home_dir=str(home_dir),
                terminal_id="t1xf",
                terminal_active=True,
                last_activity_ms=3000,
            )
            stale_same_tid = _make_card(
                "261201-1130-old001",
                home_dir=str(home_dir),
                terminal_id="t1vg",
                terminal_active=True,
                last_activity_ms=1000,
            )
            active_live = _make_card(
                "261201-1200-live01",
                home_dir=str(home_dir),
                terminal_id="t1vg",
                terminal_active=True,
                last_activity_ms=2000,
            )

            fake_hc_payload = [
                {
                    "address": "t1xf",
                    "agent": "bash",
                    "cwd": str(home_dir.parent),
                    "state": "live",
                    "where": "tasks / 2",
                },
                {
                    "address": "t1vg",
                    "agent": "fast-agent",
                    "cwd": str(home_dir.parent),
                    "state": "live",
                    "status": "working",
                    "where": "fast-agent / 1",
                },
            ]
            fake_proc = subprocess.CompletedProcess(
                args=["hc", "ls", "--json"],
                returncode=0,
                stdout=json.dumps(fake_hc_payload),
                stderr="",
            )
            with (
                patch.object(launch, "_hc_binary", return_value="/usr/bin/hc"),
                patch.object(subprocess, "run", return_value=fake_proc),
            ):
                live_map = launch.probe_live_sessions([bash_card, stale_same_tid, active_live])

            self.assertNotIn(bash_card.uid, live_map)
            self.assertNotIn(stale_same_tid.uid, live_map)
            self.assertIn(active_live.uid, live_map)
            self.assertEqual(live_map[active_live.uid].terminal_id, "t1vg")
            self.assertEqual(live_map[active_live.uid].where, "fast-agent / 1")

    def test_execute_launch_option_prefill_and_copy(self) -> None:
        card = _make_card("s-exec")
        opt_prefill = models.LaunchOption(action="prefill_resume", label="Resume", detail="")
        out = asyncio.run(launch.execute_launch_option(opt_prefill, card))
        self.assertEqual(out.status, "prefill")
        self.assertEqual(out.buffer_prefill, "/resume s-exec")

        opt_ref = models.LaunchOption(action="insert_reference", label="Ref", detail="")
        out_ref = asyncio.run(launch.execute_launch_option(opt_ref, card))
        self.assertEqual(out_ref.status, "prefill")
        self.assertIn("s-exec", out_ref.buffer_prefill or "")

        opt_copy = models.LaunchOption(action="copy_command", label="Copy", detail="")
        with patch.object(launch, "emit_osc52_clipboard", return_value=False):
            out_copy = asyncio.run(launch.execute_launch_option(opt_copy, card))
        self.assertEqual(out_copy.status, "copied")
        self.assertIn("--resume s-exec", out_copy.command)


class BrowserStateTests(unittest.TestCase):
    def test_typing_spaces_scopes_drilldown_action_menu_and_workers(self) -> None:
        now = int(time.time() * 1000)
        card1 = _make_card("s-today", cwd="/tmp/ws/alpha", last_activity_ms=now - 10_000)
        card2 = _make_card("s-old", cwd="/tmp/ws/beta", last_activity_ms=now - 3 * 86_400_000)
        hit1 = models.SearchHit(card=card1, score=10.0)
        hit2 = models.SearchHit(card=card2, score=5.0)
        dir_a = models.DirSummary(
            directory="/tmp/ws/alpha",
            pretty_path="/tmp/ws/alpha",
            short_label="alpha",
            home_dir="/tmp/ws/alpha/.fast-agent",
            session_count=2,
            total_turns=8,
            last_activity_ms=now,
            daily_counts_14d=(0,) * 13 + (2,),
            recent_sessions=(card1,),
        )

        state = picker.SessionBrowserState(
            hits=[hit1, hit2],
            dirs=[dir_a],
            current_home="/tmp/ws/alpha/.fast-agent",
            herdr_available=True,
        )

        for ch in "ard well-known":
            state.type_text(ch)
        self.assertEqual(state.query, "ard well-known")
        state.clear_query()
        self.assertEqual(state.query, "")

        rows = state.display_rows(now_ms=now)
        self.assertEqual(rows[0].kind, "header")
        self.assertEqual(rows[1].kind, "item")
        self.assertEqual(state.cursor_line_index(now_ms=now), 1)
        state.move(1)
        self.assertEqual(state.cursor, 1)
        self.assertEqual(rows[state.cursor_line_index(now_ms=now)].item_index, 1)

        self.assertEqual(state.cycle_scope(1), "here")
        self.assertEqual(len(state.visible_hits), 1)
        self.assertEqual(state.cycle_scope(1), "live")
        self.assertEqual(len(state.visible_hits), 0)
        self.assertEqual(state.cycle_scope(1), "dirs")
        self.assertEqual(len(state.visible_dirs), 1)

        self.assertTrue(state.drill_into_current_dir())
        self.assertEqual(state.scope, "all")
        self.assertEqual(state.query, "")
        self.assertEqual(state.drilled_cwd, dir_a.directory)
        self.assertTrue(state.drilled_from_dirs)
        self.assertTrue(state.backspace())
        self.assertEqual(state.scope, "dirs")
        self.assertIsNone(state.drilled_cwd)
        self.assertEqual(state.query, "")

        self.assertTrue(state.drill_into_current_dir())
        self.assertTrue(state.pop_drill_to_dirs())
        self.assertEqual(state.scope, "dirs")

        state.type_text("alpha beta gamma")
        state.delete_word()
        self.assertEqual(state.query, "alpha beta ")
        state.delete_word()
        self.assertEqual(state.query, "alpha ")
        state.clear_query()

        self.assertTrue(state.toggle_workers())
        self.assertFalse(state.toggle_workers())
        self.assertTrue(state.toggle_hidden_dirs())
        self.assertFalse(state.toggle_hidden_dirs())
        self.assertEqual(state.toggle_sort(), "recency")
        self.assertEqual(state.toggle_sort(), "relevance")

        state.set_scope("all")
        self.assertTrue(state.open_action_menu())
        self.assertTrue(state.action_menu_open)
        self.assertGreaterEqual(len(state.action_options), 3)
        state.move(1)
        self.assertEqual(state.action_cursor, 1)
        sel = state.selected_action()
        self.assertIsNotNone(sel)
        assert sel is not None
        self.assertEqual(sel.option.action, state.action_options[1].action)
        state.close_action_menu()
        self.assertFalse(state.action_menu_open)

        copy_sel = state.copy_action()
        self.assertIsNotNone(copy_sel)
        assert copy_sel is not None
        self.assertEqual(copy_sel.option.action, "copy_command")


class RenderTests(unittest.TestCase):
    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
    _EXTENDED_COLOR_RE = re.compile(r"\x1b\[[0-9;]*(?:38|48);(?:5|2);")

    def test_plain_and_16_color_ansi_cards(self) -> None:
        card = _make_card("261130-1000-rend")
        d = models.DirSummary(
            directory=card.cwd,
            pretty_path=card.pretty_path,
            short_label=card.short_dir,
            home_dir=card.home_dir,
            git_branch="main",
            session_count=3,
            total_turns=12,
            last_activity_ms=card.last_activity_ms,
            models=("claude-sonnet-4",),
            daily_counts_14d=(0, 1, 0, 2, 3, 0, 0, 1, 0, 0, 2, 1, 0, 4),
            recent_sessions=(card,),
        )
        stats = models.SweepStats(
            roots=("/tmp/ws",),
            dirs_visited=12,
            homes_found=2,
            sessions_total=5,
            sessions_updated=3,
            sessions_skipped_unchanged=2,
            by_kind={"human": 4, "worker": 1},
            elapsed_ms=145,
        )
        status = models.StoreStatus(
            db_path="/tmp/atlas.sqlite3",
            db_size_bytes=65536,
            homes_total=2,
            homes_hidden=0,
            sessions_total=5,
            by_kind={"human": 4, "worker": 1},
            pruned_count=1,
            last_sweep_ms=card.last_activity_ms,
        )

        for plain_out, color_out in (
            (
                render.render_dirs_card([d], window_label="30d", color=False),
                render.render_dirs_card([d], window_label="30d", color=True),
            ),
            (
                render.render_session_detail_card(
                    card, resume_cmd="/resume 261130-1000-rend", color=False
                ),
                render.render_session_detail_card(
                    card, resume_cmd="/resume 261130-1000-rend", color=True
                ),
            ),
            (
                render.render_sweep_card(stats, color=False),
                render.render_sweep_card(stats, color=True),
            ),
            (
                render.render_status_card(status, tools_available=True, color=False),
                render.render_status_card(status, tools_available=True, color=True),
            ),
        ):
            self.assertIsNone(
                self._ANSI_RE.search(plain_out),
                f"Unexpected ANSI in plain output:\n{plain_out}",
            )
            self.assertIsNotNone(self._ANSI_RE.search(color_out), "Expected ANSI in colored output")
            self.assertIsNone(
                self._EXTENDED_COLOR_RE.search(color_out),
                f"Found non-16-color 256/truecolor escape in:\n{color_out}",
            )

    def test_rich_markup_torture_title_and_format_ago(self) -> None:
        now = int(time.time() * 1000)
        torture = _make_card(
            "261201-1000-mrk1",
            title="fix [/bold] in list[int] and [red]tag",
            last_activity_ms=now,
        )
        plain = render.render_session_detail_card(torture, color=False)
        colored = render.render_session_detail_card(torture, color=True)
        self.assertIn("fix [/bold] in list[int]", plain)
        self.assertIn("fix [/bold] in list[int]", colored)
        self.assertNotIn("now ago", plain)
        self.assertIn("just now", plain)
        self.assertEqual(render.format_ago(now, now_ms=now), "just now")
        self.assertEqual(render.format_ago(now - 300_000, now_ms=now), "5m ago")


class ToolsAndCommandsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "SESSION_ATLAS_DATA_DIR": str(self.root / "data"),
            },
        )
        self._env_patch.start()
        self.db_path = self.root / "atlas.sqlite3"
        self.ws_a = self.root / "proj-a"
        self.ws_b = self.root / "proj-b"
        self.card_a, self.card_b = _populate_store(self.db_path, self.ws_a, self.ws_b)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _make_ctx(
        self,
        arguments: str = "",
        *,
        is_tui: bool = False,
        agent: object | None = None,
        history: list[str] | None = None,
    ) -> SimpleNamespace:
        stored_history = list(history or ["prior-turn-1", "prior-turn-2"])

        def _load_history(msgs):
            stored_history.clear()
            stored_history.extend(msgs or [])

        settings = SimpleNamespace(
            plugins=SimpleNamespace(
                config={"session-atlas": {"db_path": str(self.db_path)}}
            )
        )
        return SimpleNamespace(
            command_name="sessions",
            arguments=arguments,
            agent=agent,
            settings=settings,
            session_cwd=self.ws_a,
            context=None,
            is_tui=is_tui,
            message_history=stored_history,
            load_message_history=_load_history,
        )

    def test_atlas_tools_search_read_and_open(self) -> None:
        ctx = SimpleNamespace(
            config={"db_path": str(self.db_path)},
            session_cwd=self.ws_a,
            context=None,
        )
        with patch.object(launch, "probe_live_sessions", return_value={}):
            res = asyncio.run(atlas_tools.sessions_search(ctx, query="ARD well-known"))
        self.assertGreaterEqual(res["count"], 1)
        self.assertEqual(res["results"][0]["session_id"], self.card_a.session_id)

        read_res = asyncio.run(atlas_tools.sessions_read(ctx, self.card_a.session_id))
        self.assertTrue(read_res["found"])
        self.assertIn("ARD well-known", read_res["transcript"])

        # Search with multi-word since="last week" and mid-query natural time words
        with patch.object(launch, "probe_live_sessions", return_value={}):
            res_since = asyncio.run(
                atlas_tools.sessions_search(ctx, query="ARD well-known", since="last week")
            )
        self.assertGreaterEqual(res_since["count"], 1)

        # Safe default: even when Herdr is available, non-live sessions return needs_user
        # unless allow_agent_pane_launch is explicitly True.
        with (
            patch.object(launch, "is_herdr_available", return_value=True),
            patch.object(launch, "probe_live_sessions", return_value={}),
        ):
            open_res = asyncio.run(atlas_tools.sessions_open(ctx, self.card_b.session_id))
        self.assertEqual(open_res["status"], "needs_user")
        self.assertFalse(open_res["same_home"])
        self.assertIn(self.card_b.session_id, open_res["user_command"])
        self.assertIn(self.card_b.session_id, open_res["shell_command"])

        with store_mod.AtlasStore(self.db_path) as st:
            suggestions = st.recent_suggestions()
        self.assertIn(self.card_b.uid, suggestions)

    def test_complete_sessions_sql_only(self) -> None:
        settings = SimpleNamespace(
            plugins=SimpleNamespace(
                config={"session-atlas": {"db_path": str(self.db_path)}}
            )
        )
        ctx_top = SimpleNamespace(
            command_name="sessions",
            arguments="",
            current_token="",
            completed_tokens=(),
            settings=settings,
            session_cwd=self.ws_a,
        )
        top_items = session_atlas.complete_sessions(ctx_top)
        values = {c.value for c in top_items}
        self.assertIn("dirs", values)
        self.assertIn("ask", values)
        self.assertIn("@proj-a", values)

        ctx_show = SimpleNamespace(
            command_name="sessions",
            arguments="show ",
            current_token="",
            completed_tokens=("show",),
            settings=settings,
            session_cwd=self.ws_a,
        )
        show_items = session_atlas.complete_sessions(ctx_show)
        self.assertIn(self.card_a.session_id, {c.value for c in show_items})

        ctx_dirs = SimpleNamespace(
            command_name="sessions",
            arguments="dirs ",
            current_token="3",
            completed_tokens=("dirs",),
            settings=settings,
            session_cwd=self.ws_a,
        )
        dirs_items = session_atlas.complete_sessions(ctx_dirs)
        self.assertIn("30d", {c.value for c in dirs_items})

    def test_sessions_command_status_dirs_show(self) -> None:
        res_status = asyncio.run(session_atlas.sessions_command(self._make_ctx("status --plain")))
        self.assertIn("Index Status", res_status.message)

        res_dirs = asyncio.run(session_atlas.sessions_command(self._make_ctx("dirs 30d --plain")))
        self.assertIn("proj-a", res_dirs.message)

        with patch.object(launch, "probe_live_sessions", return_value={}):
            res_show = asyncio.run(
                session_atlas.sessions_command(
                    self._make_ctx(f"show {self.card_a.session_id} --plain")
                )
            )
        self.assertIn("ARD well-known", res_show.message)

    def test_sessions_command_ask_restores_history_and_filters_hallucinated_ids(self) -> None:
        class _FakeAgent:
            def __init__(self, ctx_ref: SimpleNamespace) -> None:
                self._ctx = ctx_ref

            async def send(self, prompt: str) -> str:
                self._ctx.message_history.append("temp-rerank-turn")
                return json.dumps(
                    [
                        {
                            "id": "hallucinated-9999",
                            "score": 99,
                            "reason": "Should be ignored",
                        },
                        {
                            "id": "261130-1000-aaaa",
                            "score": 92,
                            "reason": "Matches ARD well-known endpoint refactor.",
                        },
                    ]
                )

        ctx = self._make_ctx("ask where did I work on ARD well-known", is_tui=True)
        ctx.agent = _FakeAgent(ctx)
        original = list(ctx.message_history)

        res = asyncio.run(session_atlas.sessions_command(ctx))
        self.assertEqual(ctx.message_history, original)
        self.assertIn("261130-1000-aaaa", res.markdown)
        self.assertNotIn("hallucinated-9999", res.markdown)
        self.assertEqual(res.buffer_prefill, "/resume 261130-1000-aaaa")

    def test_plugin_yaml_validation(self) -> None:
        manifest_path = PLUGIN_DIR / "plugin.yaml"
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 3)
        self.assertEqual(data["name"], "session-atlas")
        self.assertIn("sessions", data["commands"])
        self.assertIn("post_user_turn", data["hooks"])
        self.assertEqual(
            set(data["tools"].keys()),
            {"sessions_search", "sessions_read", "sessions_open"},
        )

        try:
            from fast_agent.plugins.manifest import load_plugin_manifest
        except ImportError:
            return
        loaded = load_plugin_manifest(PLUGIN_DIR)
        self.assertEqual(loaded.schema_version, 3)
        self.assertEqual(loaded.name, "session-atlas")
        self.assertIn("sessions", loaded.commands)
        self.assertIsNotNone(loaded.post_user_turn)


if __name__ == "__main__":
    unittest.main()
