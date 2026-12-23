"""Unit and integration tests for session-finder UI, launch, render, tools, and commands."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "session-finder"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


session_finder = _load_module("session_finder_plugin_test", PLUGIN_DIR / "session_finder.py")
finder_tools = _load_module("finder_tools_plugin_test", PLUGIN_DIR / "finder_tools.py")

import _session_finder.launch as launch  # noqa: E402
import _session_finder.models as models  # noqa: E402
import _session_finder.picker as picker  # noqa: E402
import _session_finder.render as render  # noqa: E402
import _session_finder.scanner as scanner  # noqa: E402
import _session_finder.store as store_mod  # noqa: E402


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
    parent_uid: str | None = None,
    resumable: bool = True,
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
        parent_uid=parent_uid,
        resumable=resumable,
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

    with store_mod.FinderStore(db_path) as st:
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
            db_path="/tmp/finder.sqlite3",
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
                "SESSION_FINDER_DATA_DIR": str(self.root / "data"),
            },
        )
        self._env_patch.start()
        self.db_path = self.root / "finder.sqlite3"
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
                config={"session-finder": {"db_path": str(self.db_path)}}
            )
        )
        return SimpleNamespace(
            command_name="session",
            arguments=arguments,
            agent=agent,
            settings=settings,
            session_cwd=self.ws_a,
            context=None,
            is_tui=is_tui,
            message_history=stored_history,
            load_message_history=_load_history,
        )

    def test_live_help_includes_search_and_native_session_arguments(self) -> None:
        from rich.text import Text

        ctx = self._make_ctx("help", is_tui=True)
        ctx.run_sheet = object()
        result = asyncio.run(session_finder.sessions_command(ctx))
        help_text = Text.from_markup(result.message).plain
        self.assertIn("/session [query]", help_text)
        self.assertIn("/session resume [id|number]", help_text)
        self.assertIn("/session -- list", help_text)
        self.assertNotIn("/sessions", help_text)

    def test_finder_tools_search_read_and_open(self) -> None:
        ctx = SimpleNamespace(
            config={"db_path": str(self.db_path)},
            session_cwd=self.ws_a,
            context=None,
        )
        with patch.object(launch, "probe_live_sessions", return_value={}):
            res = asyncio.run(finder_tools.sessions_search(ctx, query="ARD well-known"))
        self.assertGreaterEqual(res["count"], 1)
        self.assertEqual(res["results"][0]["session_id"], self.card_a.session_id)

        read_res = asyncio.run(finder_tools.sessions_read(ctx, self.card_a.session_id))
        self.assertTrue(read_res["found"])
        self.assertIn("ARD well-known", read_res["transcript"])

        # Search with multi-word since="last week" and mid-query natural time words
        with patch.object(launch, "probe_live_sessions", return_value={}):
            res_since = asyncio.run(
                finder_tools.sessions_search(ctx, query="ARD well-known", since="last week")
            )
        self.assertGreaterEqual(res_since["count"], 1)

        # Safe default: even when Herdr is available, non-live sessions return needs_user
        # unless allow_agent_pane_launch is explicitly True.
        with (
            patch.object(launch, "is_herdr_available", return_value=True),
            patch.object(launch, "probe_live_sessions", return_value={}),
        ):
            open_res = asyncio.run(finder_tools.sessions_open(ctx, self.card_b.session_id))
        self.assertEqual(open_res["status"], "needs_user")
        self.assertFalse(open_res["same_home"])
        self.assertIn(self.card_b.session_id, open_res["user_command"])
        self.assertIn(self.card_b.session_id, open_res["shell_command"])

        with store_mod.FinderStore(self.db_path) as st:
            suggestions = st.recent_suggestions()
        self.assertIn(self.card_b.uid, suggestions)

    def test_complete_sessions_sql_only(self) -> None:
        settings = SimpleNamespace(
            plugins=SimpleNamespace(
                config={"session-finder": {"db_path": str(self.db_path)}}
            )
        )
        ctx_top = SimpleNamespace(
            command_name="session",
            arguments="",
            current_token="",
            completed_tokens=(),
            settings=settings,
            session_cwd=self.ws_a,
        )
        top_items = asyncio.run(session_finder.complete_sessions(ctx_top))
        values = {c.value for c in top_items}
        self.assertIn("dirs", values)
        self.assertIn("ask", values)
        self.assertIn("@proj-a", values)

        ctx_show = SimpleNamespace(
            command_name="session",
            arguments="show ",
            current_token="",
            completed_tokens=("show",),
            settings=settings,
            session_cwd=self.ws_a,
        )
        show_items = asyncio.run(session_finder.complete_sessions(ctx_show))
        self.assertIn(self.card_a.session_id, {c.value for c in show_items})

        ctx_dirs = SimpleNamespace(
            command_name="session",
            arguments="dirs ",
            current_token="3",
            completed_tokens=("dirs",),
            settings=settings,
            session_cwd=self.ws_a,
        )
        dirs_items = asyncio.run(session_finder.complete_sessions(ctx_dirs))
        self.assertIn("30d", {c.value for c in dirs_items})

        # After a window is already given, dirs should only offer unused flags.
        ctx_dirs_after = SimpleNamespace(
            command_name="session",
            arguments="dirs 7d --plain ",
            current_token="",
            completed_tokens=("dirs", "7d", "--plain"),
            settings=settings,
            session_cwd=self.ws_a,
        )
        dirs_after_values = {c.value for c in asyncio.run(session_finder.complete_sessions(ctx_dirs_after))}
        self.assertEqual(dirs_after_values, {"--browse", "--all"})

        # show/open after an id should only offer flags, not repeat session ids.
        ctx_show_after = SimpleNamespace(
            command_name="session",
            arguments=f"show {self.card_a.session_id} ",
            current_token="",
            completed_tokens=("show", self.card_a.session_id),
            settings=settings,
            session_cwd=self.ws_a,
        )
        self.assertEqual(
            {c.value for c in asyncio.run(session_finder.complete_sessions(ctx_show_after))},
            {"--plain"},
        )

        ctx_open_after = SimpleNamespace(
            command_name="session",
            arguments=f"open {self.card_a.session_id} ",
            current_token="",
            completed_tokens=("open", self.card_a.session_id),
            settings=settings,
            session_cwd=self.ws_a,
        )
        self.assertEqual(
            {c.value for c in asyncio.run(session_finder.complete_sessions(ctx_open_after))},
            {"--pane", "--here", "--copy"},
        )

        # sweep, status, ask, and scope subcommands should offer contextual flags/filters.
        ctx_sweep = SimpleNamespace(
            command_name="session",
            arguments="sweep --all ",
            current_token="",
            completed_tokens=("sweep", "--all"),
            settings=settings,
            session_cwd=self.ws_a,
        )
        self.assertEqual(
            {c.value for c in asyncio.run(session_finder.complete_sessions(ctx_sweep))},
            {"--dry-run", "--plain"},
        )

        ctx_status = SimpleNamespace(
            command_name="session",
            arguments="status ",
            current_token="",
            completed_tokens=("status",),
            settings=settings,
            session_cwd=self.ws_a,
        )
        self.assertEqual(
            {c.value for c in asyncio.run(session_finder.complete_sessions(ctx_status))},
            {"--plain"},
        )

        ctx_ask = SimpleNamespace(
            command_name="session",
            arguments="ask what did we do ",
            current_token="",
            completed_tokens=("ask", "what", "did", "we", "do"),
            settings=settings,
            session_cwd=self.ws_a,
        )
        self.assertEqual(
            {c.value for c in asyncio.run(session_finder.complete_sessions(ctx_ask))},
            {"--fast"},
        )

        ctx_all = SimpleNamespace(
            command_name="session",
            arguments="all ",
            current_token="",
            completed_tokens=("all",),
            settings=settings,
            session_cwd=self.ws_a,
        )
        all_values = {c.value for c in asyncio.run(session_finder.complete_sessions(ctx_all))}
        self.assertIn("@proj-a", all_values)
        self.assertIn("is:pinned", all_values)

    def test_sessions_command_status_dirs_show(self) -> None:
        res_status = asyncio.run(session_finder.sessions_command(self._make_ctx("status --plain")))
        self.assertIn("Index Status", res_status.message)

        res_dirs = asyncio.run(session_finder.sessions_command(self._make_ctx("dirs 30d --plain")))
        self.assertIn("proj-a", res_dirs.message)

        with patch.object(launch, "probe_live_sessions", return_value={}):
            res_show = asyncio.run(
                session_finder.sessions_command(
                    self._make_ctx(f"show {self.card_a.session_id} --plain")
                )
            )
        self.assertIn("ARD well-known", res_show.message)

    def test_sessions_command_ask_uses_toolless_request_params_and_filters_hallucinated_ids(
        self,
    ) -> None:
        captured_calls: list[tuple[object, object]] = []

        class _FakeGenerateAgent:
            async def generate(self, prompt: str, request_params=None, tools=None) -> str:
                captured_calls.append((request_params, tools))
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
        ctx.agent = _FakeGenerateAgent()
        original = list(ctx.message_history)

        res = asyncio.run(session_finder.sessions_command(ctx))
        self.assertEqual(ctx.message_history, original)
        self.assertEqual(len(captured_calls), 1)
        params, tools = captured_calls[0]
        self.assertIsNotNone(params)
        self.assertIs(params.use_history, False)
        self.assertEqual(params.max_iterations, 1)
        self.assertEqual(tools, [])
        self.assertIn("261130-1000-aaaa", res.markdown)
        self.assertNotIn("hallucinated-9999", res.markdown)
        self.assertEqual(res.buffer_prefill, "/resume 261130-1000-aaaa")

        # Send-only agent must NEVER be invoked; fallback cleanly to local FTS5 ranking
        send_called = False

        class _SendOnlyAgent:
            async def send(self, prompt: str) -> str:
                nonlocal send_called
                send_called = True
                return "[]"

        ctx2 = self._make_ctx("ask ARD well-known", is_tui=True)
        ctx2.agent = _SendOnlyAgent()
        res2 = asyncio.run(session_finder.sessions_command(ctx2))
        self.assertFalse(send_called)
        self.assertIn("261130-1000-aaaa", res2.markdown)

    def test_plugin_yaml_and_host_loaders_contract(self) -> None:
        manifest_path = PLUGIN_DIR / "plugin.yaml"
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 3)
        self.assertEqual(data["name"], "session-finder")
        self.assertEqual(data["version"], models.PLUGIN_VERSION)
        self.assertEqual(set(data["commands"]), {"session"})
        self.assertIn("post_user_turn", data["hooks"])
        self.assertEqual(
            set(data["tools"].keys()),
            {"sessions_search", "sessions_read", "sessions_open"},
        )

        try:
            from fast_agent.command_actions.loader import (
                load_plugin_command_action_function,
                load_plugin_command_completion_function,
            )
            from fast_agent.plugins.manifest import load_plugin_manifest
            from fast_agent.plugins.models import PluginPostUserTurnContext
            from fast_agent.plugins.post_user_turn import (
                load_plugin_post_user_turn_function,
            )
        except ImportError:
            return

        loaded = load_plugin_manifest(PLUGIN_DIR)
        self.assertEqual(loaded.schema_version, 3)
        self.assertEqual(loaded.name, "session-finder")
        self.assertEqual(loaded.version, models.PLUGIN_VERSION)
        self.assertEqual(set(loaded.commands), {"session"})
        self.assertIsNotNone(loaded.post_user_turn)

        # Load all three host entrypoints through fast-agent's real loaders
        action_fn = load_plugin_command_action_function(
            "./session_finder.py:sessions_command",
            base_path=PLUGIN_DIR,
        )
        completer_fn = load_plugin_command_completion_function(
            "./session_finder.py:complete_sessions",
            base_path=PLUGIN_DIR,
        )
        post_turn_fn = load_plugin_post_user_turn_function(
            f"{PLUGIN_DIR / 'session_finder.py'}:on_post_user_turn"
        )
        self.assertTrue(callable(action_fn))
        self.assertTrue(callable(completer_fn))
        self.assertTrue(callable(post_turn_fn))

        # Await the host-loaded async completer
        settings = SimpleNamespace(
            plugins=SimpleNamespace(
                config={"session-finder": {"db_path": str(self.db_path)}}
            )
        )
        ctx_top = SimpleNamespace(
            command_name="session",
            arguments="",
            current_token="",
            completed_tokens=(),
            settings=settings,
            session_cwd=self.ws_a,
        )
        items = asyncio.run(completer_fn(ctx_top))
        self.assertIn("dirs", {c.value for c in items})

        # Verify on_post_user_turn honors ctx.config['data_dir'] from real PluginPostUserTurnContext
        with tempfile.TemporaryDirectory() as hook_tmp:
            hook_root = Path(hook_tmp)
            hook_data_dir = hook_root / "custom-finder-data"
            hook_ws = hook_root / "hook-ws"
            hook_sessions = hook_ws / ".fast-agent" / "sessions"
            hook_sid = "261201-1500-hook"
            hook_sdir = hook_sessions / hook_sid
            hook_sdir.mkdir(parents=True, exist_ok=True)
            (hook_sdir / "session.json").write_text(
                json.dumps(
                    {
                        "schema_version": 8,
                        "name": hook_sid,
                        "created_at": "2026-12-01T15:00:00Z",
                        "last_activity": "2026-12-01T15:01:00Z",
                        "metadata": {"title": "Hook config data_dir check"},
                    }
                ),
                encoding="utf-8",
            )
            fake_manager = SimpleNamespace(
                base_dir=hook_sessions,
                workspace_dir=hook_ws,
                current_session=SimpleNamespace(info=SimpleNamespace(name=hook_sid)),
            )
            hook_ctx = PluginPostUserTurnContext(
                plugin_name="session-finder",
                agent_name="default",
                turn_usage=(),
                session_usage=(),
                config={"data_dir": str(hook_data_dir)},
                session_id=hook_sid,
            )
            with patch(
                "fast_agent.session.get_active_session_manager",
                return_value=fake_manager,
            ):
                asyncio.run(post_turn_fn(hook_ctx))

            expected_db = hook_data_dir / "finder.sqlite3"
            self.assertTrue(expected_db.is_file())
            with store_mod.FinderStore(expected_db) as st:
                found = st.get_session(hook_sid)
            self.assertIsNotNone(found)
            self.assertEqual(found.title, "Hook config data_dir check")

    def test_sweep_dry_run_leaves_zero_filesystem_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fresh_data_dir = Path(tmp) / "never-created-dir"
            settings = SimpleNamespace(
                plugins=SimpleNamespace(
                    config={"session-finder": {"data_dir": str(fresh_data_dir)}}
                )
            )
            ctx = SimpleNamespace(
                command_name="session",
                arguments=f"sweep --dry-run --plain {self.ws_a}",
                agent=None,
                settings=settings,
                session_cwd=self.ws_a,
                context=None,
                is_tui=False,
                message_history=[],
            )
            res = asyncio.run(session_finder.sessions_command(ctx))
            self.assertIn("DRY RUN", res.message)
            self.assertFalse(fresh_data_dir.exists())
            self.assertFalse((fresh_data_dir / "finder.sqlite3").exists())

            # Also verify dry-run against an existing DB does not mutate it
            with store_mod.FinderStore(self.db_path) as st:
                before_total = st.status().sessions_total
            res2 = asyncio.run(
                session_finder.sessions_command(
                    self._make_ctx(f"sweep --dry-run --plain {self.ws_a}")
                )
            )
            self.assertIn("DRY RUN", res2.message)
            with store_mod.FinderStore(self.db_path) as st:
                after_total = st.status().sessions_total
            self.assertEqual(before_total, after_total)

    def test_non_resumable_child_session_across_launch_render_tools_and_commands(self) -> None:
        parent_dir = self.ws_a / ".fast-agent" / "sessions" / self.card_a.session_id
        child_dir = parent_dir / "children" / "261130-1005-chld"
        child_dir.mkdir(parents=True, exist_ok=True)
        (parent_dir / "session.json").write_text(
            json.dumps(
                {
                    "schema_version": 8,
                    "name": self.card_a.session_id,
                    "created_at": "2026-11-30T10:00:00Z",
                    "last_activity": "2026-11-30T10:05:00Z",
                    "metadata": {"title": "ARD well-known endpoint refactor"},
                }
            ),
            encoding="utf-8",
        )
        (child_dir / "session.json").write_text(
            json.dumps(
                {
                    "schema_version": 8,
                    "name": "261130-1005-chld",
                    "created_at": "2026-11-30T10:05:00Z",
                    "last_activity": "2026-11-30T10:06:00Z",
                    "metadata": {"title": "Nested worker subagent"},
                }
            ),
            encoding="utf-8",
        )
        with store_mod.FinderStore(self.db_path) as st:
            session_finder.scanner.scan_home(st, self.ws_a / ".fast-agent", workspace_dir=self.ws_a)
            child_card = st.get_session("261130-1005-chld")
        self.assertIsNotNone(child_card)
        assert child_card is not None
        self.assertIsNotNone(child_card.parent_uid)

        # 1. launch.plan_actions must omit all resume/pane/copy options
        opts = launch.plan_actions(
            child_card,
            current_home=str(self.ws_a / ".fast-agent"),
            herdr_available=True,
            tmux_available=True,
        )
        actions = [o.action for o in opts]
        self.assertEqual(actions[0], "show_summary")
        self.assertIn("non-resumable", opts[0].label.lower())
        self.assertIn(self.card_a.session_id, opts[0].detail)
        self.assertIn("insert_reference", actions)
        for forbidden in ("prefill_resume", "open_herdr_pane", "open_tmux_window", "copy_command"):
            self.assertNotIn(forbidden, actions)

        # 2. render_session_detail_card and render_sessions_markdown omit --resume
        detail_str = render.render_session_detail_card(
            child_card,
            resume_cmd=None,
            color=False,
        )
        self.assertIn("non-resumable child session", detail_str)
        self.assertIn(self.card_a.session_id, detail_str)
        self.assertNotIn("--resume 261130-1005-chld", detail_str)

        md_str = render.render_sessions_markdown(
            [models.SearchHit(card=child_card, score=10.0)],
            parsed=models.ParsedQuery(raw="nested"),
            current_home=str(self.ws_a / ".fast-agent"),
        )
        self.assertIn("non-resumable child session", md_str)
        self.assertNotIn("/resume 261130-1005-chld", md_str)

        # 3. finder_tools.sessions_search & sessions_open
        ctx = SimpleNamespace(
            config={"db_path": str(self.db_path)},
            session_cwd=self.ws_a,
            context=None,
        )
        with patch.object(launch, "probe_live_sessions", return_value={}):
            s_res = asyncio.run(
                finder_tools.sessions_search(ctx, query="Nested worker subagent", include_workers=True)
            )
        child_hits = [r for r in s_res["results"] if r["session_id"] == "261130-1005-chld"]
        self.assertEqual(len(child_hits), 1)
        self.assertFalse(child_hits[0]["resumable"])
        self.assertIsNone(child_hits[0]["resume_command"])
        self.assertIsNone(child_hits[0]["shell_command"])

        open_res = asyncio.run(finder_tools.sessions_open(ctx, "261130-1005-chld"))
        self.assertEqual(open_res["status"], "non_resumable")
        self.assertEqual(open_res["parent_session_id"], self.card_a.session_id)
        self.assertIsNone(open_res["resume_command"])
        self.assertIsNone(open_res["shell_command"])

        # 4. /session open <child_id> falls back to show_summary without --resume
        with patch.object(launch, "probe_live_sessions", return_value={}):
            cmd_open = asyncio.run(
                session_finder.sessions_command(self._make_ctx("open 261130-1005-chld"))
            )
        self.assertIn("non-resumable child session", cmd_open.message)
        self.assertNotIn("--resume 261130-1005-chld", cmd_open.message)

    def test_probe_live_sessions_label_requires_lock_when_locks_dir_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "proj" / ".fast-agent"
            locks_dir = home_dir / "sessions" / ".locks"
            locks_dir.mkdir(parents=True, exist_ok=True)

            # Session B now owns the lock after an in-pane /resume from A -> B
            (locks_dir / "261201-1200-sessB-0123456789ab.owner.json").write_text(
                json.dumps(
                    {
                        "session_id": "261201-1200-sessB",
                        "host": socket.gethostname(),
                        "pid": os.getpid(),
                    }
                ),
                encoding="utf-8",
            )
            card_a = _make_card(
                "261201-1100-sessA",
                home_dir=str(home_dir),
                terminal_id="t9ab",
                terminal_active=True,
                last_activity_ms=1000,
            )
            card_b = _make_card(
                "261201-1200-sessB",
                home_dir=str(home_dir),
                terminal_id="t9ab",
                terminal_active=True,
                last_activity_ms=2000,
            )
            # Pane still carries stale launch-time label session=261201-1100-sessA
            info = models.LiveTerminalInfo(
                terminal_id="t9ab",
                where="ws / 1",
                cwd=str(home_dir.parent),
                status="working",
            )
            snapshot = ({"t9ab": info}, {"261201-1100-sessA": info})
            live_map = launch.probe_live_sessions([card_a, card_b], snapshot=snapshot)
            self.assertNotIn(card_a.uid, live_map)
            self.assertIn(card_b.uid, live_map)
            self.assertEqual(live_map[card_b.uid].terminal_id, "t9ab")

    def _run_native(self, args, drive):
        ctx = self._make_ctx(args, is_tui=True)
        ctx.run_sheet = drive
        ctx.terminal_interaction = lambda: self.fail("Native sheets must not take the TTY")
        with (
            patch.object(launch, "fetch_live_terminal_snapshot", return_value=({}, {})),
            patch.object(scanner, "scan_home", return_value=models.SweepStats()),
            patch.object(picker, "run_session_browser", side_effect=AssertionError("classic picker")),
        ):
            return asyncio.run(session_finder.sessions_command(ctx))

    def test_native_search_preview_actions_and_resume(self) -> None:
        from fast_agent.ui.live.sheet_host import KeyEvent, PasteEvent, layout_frame

        async def drive(sheet):
            await sheet.initial_effect()()
            frame = sheet.frame()
            self.assertEqual(len(frame.rows), 2)
            for width in (40, 72, 120):
                lines = layout_frame(sheet.frame(cols=width), width, 16)
                self.assertTrue(all(line.cell_len <= width for line, _ in lines))
            await sheet.handle(PasteEvent("sqlite")).effect()
            frame = sheet.frame()
            self.assertEqual([r.key for r in frame.rows], [self.card_b.uid])
            self.assertIn("busy_timeout", " ".join(line.plain for line in frame.detail.lines))
            await sheet.handle(KeyEvent("escape")).effect()
            await sheet.handle(KeyEvent("tab")).effect()
            self.assertEqual([r.key for r in sheet.frame().rows], [self.card_a.uid])
            sheet.handle(KeyEvent("ctrl_o"))
            self.assertIn("insert_reference", [r.key for r in sheet.frame().rows])
            sheet.handle(KeyEvent("escape"))
            step = sheet.handle(KeyEvent("enter"))
            self.assertTrue(step.done)
            return step.result

        result = self._run_native("", drive)
        self.assertEqual(result.buffer_prefill, f"/resume {self.card_a.session_id}")

    def test_native_directory_drill_and_safe_cancel(self) -> None:
        from fast_agent.ui.live.sheet_host import KeyEvent, PasteEvent, TextEvent

        async def drive(sheet):
            await sheet.initial_effect()()
            frame = sheet.frame()
            self.assertIn("7d", frame.summary)
            self.assertIn("last 14 days", " ".join(line.plain for line in frame.detail.lines))
            await sheet.handle(KeyEvent("enter")).effect()
            self.assertEqual(len(sheet.frame().rows), 1)
            sheet.handle(TextEvent("d"))
            sheet.handle(TextEvent("x"))
            self.assertEqual(sheet.frame().status_kind, "warning")
            sheet.handle(PasteEvent("y"))
            self.assertEqual(sheet.frame().status_kind, "warning")
            sheet.handle(KeyEvent("escape"))
            await sheet.handle(KeyEvent("escape")).effect()
            self.assertEqual(len(sheet.frame().rows), 2)
            self.assertTrue(sheet.handle(KeyEvent("escape")).done)

        with patch.object(launch, "delete_or_prune_session") as delete:
            result = self._run_native("dirs --browse 7d", drive)
            delete.assert_not_called()
        self.assertIsNone(result.message)
        self.assertIsNone(result.buffer_prefill)

    def test_native_delete_needs_visible_review_and_runs_once_off_loop(self) -> None:
        import threading

        from fast_agent.ui.live.sheet_host import SheetHost
        from fast_agent.ui.live.stream_session import TerminalInputParser

        ui_thread = threading.get_ident()
        calls = []
        release = threading.Event()

        def delete(card, **kwargs):
            calls.append((card.uid, threading.get_ident()))
            release.wait(3)
            return "busy"

        async def drive(sheet):
            ready = asyncio.Event()
            finished = asyncio.Event()

            def redraw():
                frame = sheet.frame()
                if frame.rows:
                    ready.set()
                if "active/busy" in frame.status:
                    finished.set()

            host = SheetHost(sheet, on_redraw=redraw)
            parser = TerminalInputParser()

            def send(data):
                for event in parser.feed(data):
                    host.handle_event(event)

            try:
                await asyncio.wait_for(ready.wait(), 3)
                send(b"dxy")
                self.assertIn("Delete 1", host.frame().title)
                self.assertIn("Not deleted", host.frame().status)
                send(b"n")
                send(b"\x1b[3~y")  # Delete key + y, separate events in one read.
                self.assertIn("Not deleted", host.frame().status)
                await asyncio.sleep(0.4)
                send(b"\x1b[200~y\x1b[201~")
                self.assertEqual(calls, [])
                send(b"yy")
                self.assertIn("Deleting", host.frame().status)
                release.set()
                await asyncio.wait_for(finished.wait(), 3)
                self.assertEqual([uid for uid, _ in calls], [self.card_a.uid])
                self.assertNotEqual(calls[0][1], ui_thread)
            finally:
                release.set()
                host.finish(None)

        with patch.object(launch, "delete_or_prune_session", side_effect=delete):
            self._run_native("", drive)

    def test_native_hidden_directories_and_focused_backspace(self) -> None:
        from fast_agent.ui.live.sheet_host import KeyEvent, TextEvent

        async def drive(sheet):
            await sheet.initial_effect()()
            sheet.handle(TextEvent("/"))
            sheet.handle(KeyEvent("backspace"))
            self.assertNotIn("hidden included", sheet.frame().summary)
            sheet.handle(KeyEvent("escape"))
            await sheet.handle(KeyEvent("ctrl_x")).effect()
            self.assertEqual(len(sheet.frame().rows), 1)
            await sheet.handle(TextEvent("h")).effect()
            self.assertEqual(len(sheet.frame().rows), 2)
            self.assertTrue(any(row.dim for row in sheet.frame().rows))

        self._run_native("dirs --browse", drive)

    def test_native_prune_only_refresh_disables_resume(self) -> None:
        def scan(store, home_path, **kwargs):
            if str(home_path) == self.card_a.home_dir:
                return models.SweepStats(pruned_marked=store.mark_pruned([self.card_a.session_dir]))
            return models.SweepStats()

        async def drive(sheet):
            await sheet.initial_effect()()
            self.assertTrue(sheet.frame().rows[0].dim)
            selected = sheet.handle(KeyEvent("enter")).result
            self.assertEqual(selected.option.action, "show_summary")

        from fast_agent.ui.live.sheet_host import KeyEvent

        ctx = self._make_ctx("here", is_tui=True)
        ctx.run_sheet = drive
        with (
            patch.object(session_finder, "_ensure_bootstrapped"),
            patch.object(launch, "fetch_live_terminal_snapshot", return_value=({}, {})),
            patch.object(scanner, "scan_home", side_effect=scan),
        ):
            asyncio.run(session_finder.sessions_command(ctx))

    def test_native_slow_search_cannot_replace_newer_results(self) -> None:
        import threading

        from fast_agent.ui.live.sheet_host import KeyEvent, PasteEvent

        async def drive(sheet):
            await sheet.initial_effect()()
            started, release = threading.Event(), threading.Event()
            read = sheet._read

            def slow_read(request):
                if request.query == "sqlite":
                    started.set()
                    release.wait(5)
                read(request)

            sheet._read = slow_read
            old = asyncio.create_task(sheet.handle(PasteEvent("sqlite")).effect())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                sheet.handle(KeyEvent("ctrl_u"))
                await sheet.handle(PasteEvent("refactor")).effect()
            finally:
                release.set()
                await old
            self.assertEqual([r.key for r in sheet.frame().rows], [self.card_a.uid])

        self._run_native("", drive)

    def test_unavailable_terminal_returns_text_without_starting_picker(self) -> None:
        from fast_agent.command_actions import TerminalInteractionUnavailable

        def unavailable():
            raise TerminalInteractionUnavailable("no tty")

        ctx = self._make_ctx("sqlite", is_tui=True)
        ctx.terminal_interaction = unavailable
        with (
            patch.object(launch, "fetch_live_terminal_snapshot", return_value=({}, {})),
            patch.object(picker, "run_session_browser") as browser,
        ):
            res = asyncio.run(session_finder.sessions_command(ctx))
        browser.assert_not_called()
        self.assertIn(self.card_b.session_id, res.markdown)

    def test_dirs_browse_carries_window_and_all_flags(self) -> None:
        captured_states: list[picker.SessionBrowserState] = []

        async def _fake_run_browser(state, **kwargs):
            captured_states.append(state)
            # Also invoke on_query_change to verify dir reload preserves window/flags
            kwargs["on_query_change"](state)

        ctx = self._make_ctx("dirs 7d --all --browse", is_tui=True)
        with (
            patch.object(launch, "fetch_live_terminal_snapshot", return_value=({}, {})),
            patch.object(picker, "run_session_browser", side_effect=_fake_run_browser),
        ):
            res = asyncio.run(session_finder.sessions_command(ctx))

        self.assertEqual(res.message, "Session browser closed.")
        self.assertEqual(len(captured_states), 1)
        st = captured_states[0]
        self.assertEqual(st.scope, "dirs")
        self.assertIsNotNone(st.dirs_since_ms)
        self.assertEqual(st.dirs_window_label, "7d")
        self.assertTrue(st.show_hidden_dirs)
        self.assertTrue(st.include_workers)

    def test_round2_regressions_status_dry_run_copy_and_drilldown(self) -> None:
        import sqlite3

        # 1. /session status on a missing DB must NOT create the DB file
        with tempfile.TemporaryDirectory() as tmp:
            missing_db = Path(tmp) / "fresh" / "finder.sqlite3"
            ctx_missing = SimpleNamespace(
                arguments="status --plain",
                config={"db_path": str(missing_db)},
                session_cwd=Path(tmp),
                is_tui=False,
                message_history=[],
                agent=None,
                context=None,
            )
            res_missing = asyncio.run(session_finder.sessions_command(ctx_missing))
            self.assertFalse(missing_db.exists())
            self.assertIn("0", res_missing.message)

            # 2. /session status and sweep --dry-run on an incompatible v1 DB must NOT mutate it
            v1_db = Path(tmp) / "v1" / "finder.sqlite3"
            v1_db.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(v1_db))
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
            conn.execute("INSERT INTO meta (key, value) VALUES ('sentinel', 'keep-me')")
            conn.commit()
            conn.close()

            ctx_v1_status = SimpleNamespace(
                arguments="status --plain",
                config={"db_path": str(v1_db)},
                session_cwd=Path(tmp),
                is_tui=False,
                message_history=[],
                agent=None,
                context=None,
            )
            res_v1_status = asyncio.run(session_finder.sessions_command(ctx_v1_status))
            self.assertIn(str(v1_db), res_v1_status.message)

            ctx_v1_sweep = SimpleNamespace(
                arguments=f"sweep {tmp} --dry-run --plain",
                config={"db_path": str(v1_db)},
                session_cwd=Path(tmp),
                is_tui=False,
                message_history=[],
                agent=None,
                context=None,
            )
            res_v1_sweep = asyncio.run(session_finder.sessions_command(ctx_v1_sweep))
            self.assertIn("DRY RUN", res_v1_sweep.message)

            conn2 = sqlite3.connect(str(v1_db))
            meta_rows = dict(conn2.execute("SELECT key, value FROM meta").fetchall())
            conn2.close()
            self.assertEqual(meta_rows, {"schema_version": "1", "sentinel": "keep-me"})

        # 3. copy_action() returns None for non-resumable child or pruned sessions
        child_card = _make_card(
            "261130-1005-chld",
            parent_uid=self.card_a.uid,
            resumable=False,
            kind="worker",
        )
        pruned_card = _make_card("261130-1006-prnd", state="pruned")
        st_child = picker.SessionBrowserState(hits=[models.SearchHit(card=child_card, score=1.0)])
        self.assertIsNone(st_child.copy_action())
        st_pruned = picker.SessionBrowserState(hits=[models.SearchHit(card=pruned_card, score=1.0)])
        self.assertIsNone(st_pruned.copy_action())

        # 4. _build_query_loader preserves dirs_since_ms and include_all_kinds when drilled
        captured_state: list[picker.SessionBrowserState] = []

        async def _fake_run_browser(state, **kwargs):
            state.drill_into_current_dir()
            kwargs["on_query_change"](state)
            captured_state.append(state)

        ctx_drill = self._make_ctx("dirs 7d --all --browse", is_tui=True)
        with (
            patch.object(launch, "fetch_live_terminal_snapshot", return_value=({}, {})),
            patch.object(picker, "run_session_browser", side_effect=_fake_run_browser),
        ):
            asyncio.run(session_finder.sessions_command(ctx_drill))

        self.assertEqual(len(captured_state), 1)
        drilled = captured_state[0]
        self.assertIsNotNone(drilled.drilled_cwd)
        self.assertEqual(drilled.parsed.since_ms, drilled.dirs_since_ms)
        self.assertTrue(drilled.parsed.include_all_kinds)


class InteractiveDeleteAndPinTests(unittest.TestCase):
    def _dispatch_key(self, browser: picker._SessionBrowser, key: str, data: str | None = None) -> tuple[bool, Any]:
        """Dispatch a single prompt_toolkit key binding without a TTY."""
        from prompt_toolkit.key_binding.key_processor import KeyPress
        from prompt_toolkit.keys import KEY_ALIASES, Keys

        exited = False
        exit_result: Any = None

        class _FakeApp:
            def exit(self, result: Any = None) -> None:
                nonlocal exited, exit_result
                exited = True
                exit_result = result

            def invalidate(self) -> None:
                pass

        class _FakeEvent:
            def __init__(self, d: str) -> None:
                self.data = d
                self.app = _FakeApp()

        kb = browser.app.key_bindings
        resolved_key: Any = KEY_ALIASES.get(key, key)
        if isinstance(resolved_key, str) and len(resolved_key) > 1:
            resolved_key = Keys(resolved_key)
        kp = KeyPress(resolved_key, data if data is not None else key)
        matches = kb.get_bindings_for_keys((kp.key,))
        self.assertTrue(matches, f"No binding matched key={key!r}")
        matches[-1].call(_FakeEvent(kp.data))
        return exited, exit_result

    def test_mark_delete_guards_red_styling_search_focus_and_esc_safety(self) -> None:
        now = int(time.time() * 1000)
        normal = _make_card("261201-1000-norm", cwd="/tmp/ws/a", last_activity_ms=now - 1000)
        pinned = _make_card("261201-1001-pinn", cwd="/tmp/ws/a", pinned=True, last_activity_ms=now - 2000)
        active = _make_card("261201-1002-actv", cwd="/tmp/ws/a", last_activity_ms=now - 3000)
        live = _make_card("261201-1003-live", cwd="/tmp/ws/a", last_activity_ms=now - 4000)
        child = _make_card(
            "261201-1004-chld",
            cwd="/tmp/ws/a",
            parent_uid=normal.uid,
            kind="worker",
            resumable=False,
            last_activity_ms=now - 5000,
        )
        pruned = _make_card("261201-1005-prnd", cwd="/tmp/ws/b", state="pruned", last_activity_ms=now - 6000)

        hits = [
            models.SearchHit(card=normal, score=10.0),
            models.SearchHit(card=pinned, score=9.0),
            models.SearchHit(card=active, score=8.0),
            models.SearchHit(
                card=live,
                score=7.0,
                live_terminal=models.LiveTerminalInfo(terminal_id="t99", where="ws / 1"),
            ),
            models.SearchHit(card=child, score=6.0),
            models.SearchHit(card=pruned, score=5.0),
        ]
        state = picker.SessionBrowserState(
            hits=hits,
            current_home=active.home_dir,
            current_session_id=active.session_id,
            drilled_from_dirs=True,
            drilled_cwd="/tmp/ws/a",
        )
        delete_called = False

        def _on_delete(cards):
            nonlocal delete_called
            delete_called = True
            return {}

        browser = picker._SessionBrowser(
            state,
            on_query_change=lambda st: None,
            on_confirm_delete=_on_delete,
        )

        # Default mode is LIST mode (search_focused=False)
        self.assertFalse(state.search_focused)

        # Press 'd' on normal -> marked, stays on row, rendered red with ✗
        self._dispatch_key(browser, "d")
        self.assertIn(normal.uid, state.marked_for_delete)
        self.assertEqual(state.cursor, 0)
        row_frags = browser._render_rows()
        self.assertTrue(
            any(style == "class:marked-delete-selected" and "❯✗" in text for style, text in row_frags)
        )
        preview_frags = browser._render_preview()
        self.assertTrue(
            any(style == "class:marked-delete" and "MARKED FOR DELETE" in text for style, text in preview_frags)
        )

        # Guards: pinned, active, live, child cannot be marked
        state.cursor = 1  # pinned
        self._dispatch_key(browser, "d")
        self.assertNotIn(pinned.uid, state.marked_for_delete)
        self.assertIn("Pinned", state.status_notice)

        state.cursor = 2  # active
        self._dispatch_key(browser, "d")
        self.assertNotIn(active.uid, state.marked_for_delete)
        self.assertIn("active/live", state.status_notice)

        state.cursor = 3  # live
        self._dispatch_key(browser, "d")
        self.assertNotIn(live.uid, state.marked_for_delete)
        self.assertIn("active/live", state.status_notice)

        state.cursor = 4  # child
        self._dispatch_key(browser, "d")
        self.assertNotIn(child.uid, state.marked_for_delete)
        self.assertIn("Child", state.status_notice)

        # Pruned ghost CAN be marked
        state.cursor = 5
        self._dispatch_key(browser, "d")
        self.assertIn(pruned.uid, state.marked_for_delete)
        self.assertIn("purge from index", state.status_notice)

        # Marks persist across scope changes and show hidden count in header
        state.set_scope("here")
        header_frags = browser._render_header()
        self.assertTrue(
            any(style == "class:marked-delete" and "2 marked" in text and "1 hidden" in text for style, text in header_frags)
        )
        state.set_scope("all")

        # '/' enters search mode: typing 'd' and 'p' edits query instead of marking/pinning
        self._dispatch_key(browser, "/")
        self.assertTrue(state.search_focused)
        self._dispatch_key(browser, "d")
        self._dispatch_key(browser, "p")
        self.assertEqual(state.query, "dp")
        self.assertIn(normal.uid, state.marked_for_delete)
        # Enter exits search mode keeping query
        self._dispatch_key(browser, "enter")
        self.assertFalse(state.search_focused)
        self.assertEqual(state.query, "dp")

        # 'x' opens confirm, 'n' cancels keeping marks
        self._dispatch_key(browser, "x")
        self.assertTrue(state.confirm_delete_open)
        self.assertIn("Confirm Delete", browser._preview_title())
        self._dispatch_key(browser, "n")
        self.assertFalse(state.confirm_delete_open)
        self.assertEqual(len(state.marked_for_delete), 2)
        self.assertFalse(delete_called)

        # 'Esc' in LIST mode with marked items exits IMMEDIATELY without deleting (even when drilled_from_dirs=True)
        exited, result = self._dispatch_key(browser, "escape")
        self.assertTrue(exited)
        self.assertIsNone(result)
        self.assertFalse(delete_called)

    def test_pin_toggle_and_confirm_delete_disk_ghost_and_busy(self) -> None:
        from fast_agent.session.session_manager import SessionManager

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "proj"
            ws.mkdir(parents=True, exist_ok=True)
            home = ws / ".fast-agent"
            db_path = Path(tmp) / "finder.sqlite3"
            now = int(time.time() * 1000)

            seed_mgr = SessionManager(
                cwd=ws,
                home_override=home,
                respect_env_override=False,
                surface="test-seed",
                retain_multiple=True,
            )
            sess_idle = seed_mgr.create_session_with_id("261201-1000-pinn", metadata={"title": "Idle pin target"})
            sess_del = seed_mgr.create_session_with_id("261201-1001-delt", metadata={"title": "Delete target"})
            sdir_idle = sess_idle.directory
            sdir_del = sess_del.directory
            seed_mgr.close()

            # Real active SessionManager holding exclusive owner lease on 261201-1002-busy
            active_mgr = SessionManager(
                cwd=ws,
                home_override=home,
                respect_env_override=False,
                surface="test-active",
            )
            sess_busy = active_mgr.create_session_with_id("261201-1002-busy", metadata={"title": "Active target"})
            sdir_busy = sess_busy.directory

            try:
                cards = [
                    _make_card("261201-1000-pinn", cwd=str(ws), home_dir=str(home), last_activity_ms=now - 1000),
                    _make_card("261201-1001-delt", cwd=str(ws), home_dir=str(home), last_activity_ms=now - 2000),
                    _make_card("261201-1002-busy", cwd=str(ws), home_dir=str(home), last_activity_ms=now - 3000),
                    _make_card("261201-1003-ghst", cwd=str(ws), home_dir=str(home), state="pruned", last_activity_ms=now - 4000),
                ]

                with store_mod.FinderStore(db_path) as store:
                    store.upsert_bundles(
                        [
                            models.IndexedSessionBundle(
                                card=c,
                                text=models.SessionTextPayload(
                                    uid=c.uid,
                                    title_text=c.title,
                                    prompts_text="",
                                    replies_text="",
                                    place_text=str(ws),
                                ),
                            )
                            for c in cards
                        ]
                    )

                    state = picker.SessionBrowserState(
                        hits=[models.SearchHit(card=c, score=10.0) for c in cards],
                        current_home=str(home),
                        current_session_id="261201-1002-busy",
                    )

                    def _reload(st: picker.SessionBrowserState) -> None:
                        st.hits = store.search(models.ParsedQuery(raw=""))

                    browser = picker._SessionBrowser(
                        state,
                        on_query_change=_reload,
                        on_toggle_pin=lambda card, new_p: launch.toggle_session_pin(
                            card,
                            new_pinned=new_p,
                            store=store,
                            active_session_manager=active_mgr,
                        ),
                        on_confirm_delete=lambda marked: {
                            c.uid: launch.delete_or_prune_session(
                                c,
                                store=store,
                                current_home=str(home),
                                current_session_id="261201-1002-busy",
                            )
                            for c in marked
                        },
                    )

                    # 1a. Press 'p' on idle session -> persists via temporary SessionManager and releases owner lock!
                    state.cursor = 0
                    self._dispatch_key(browser, "p")
                    self.assertTrue(state.hits[0].card.pinned)
                    disk_meta_idle = json.loads((sdir_idle / "session.json").read_text(encoding="utf-8"))
                    self.assertTrue(disk_meta_idle["metadata"].get("pinned"))
                    locks_dir = home / "sessions" / ".locks"
                    owner_files = list(locks_dir.glob("*261201-1000-pinn*.owner.json"))
                    self.assertEqual(owner_files, [])

                    # 1b. Press 'p' on the currently active session owned by active_mgr -> succeeds without SessionBusyError!
                    state.cursor = 2
                    self._dispatch_key(browser, "p")
                    self.assertTrue(state.hits[2].card.pinned)
                    self.assertTrue(active_mgr.current_session.snapshot.metadata.pinned)
                    disk_meta_busy = json.loads((sdir_busy / "session.json").read_text(encoding="utf-8"))
                    self.assertTrue(disk_meta_busy["metadata"].get("pinned"))
                    # Unpin busy session again so we can test busy guard below
                    self._dispatch_key(browser, "p")
                    self.assertFalse(state.hits[2].card.pinned)
                    self.assertFalse(active_mgr.current_session.snapshot.metadata.pinned)

                    # 2. Guard: cannot pin pruned ghost
                    state.cursor = 3
                    self._dispatch_key(browser, "p")
                    self.assertIn("Pruned", state.status_notice)

                    # 3. Mark disk session + ghost + inject busy session into marked_for_delete
                    state.cursor = 1
                    self._dispatch_key(browser, "d")
                    state.cursor = 3
                    self._dispatch_key(browser, "d")
                    state.marked_for_delete[cards[2].uid] = cards[2]

                    # Guard: cannot pin a session currently marked for delete
                    state.cursor = 1
                    self._dispatch_key(browser, "p")
                    self.assertIn("Marked for delete", state.status_notice)

                    # 4. Confirm delete with 'x' then 'y'
                    self._dispatch_key(browser, "x")
                    self.assertTrue(state.confirm_delete_open)
                    self._dispatch_key(browser, "y")
                    self.assertFalse(state.confirm_delete_open)

                    # Disk session deleted from disk + FinderStore; ghost purged; busy skipped & kept marked
                    self.assertFalse(sdir_del.exists())
                    self.assertIsNone(store.get_session(cards[1].uid))
                    self.assertIsNone(store.get_session(cards[3].uid))
                    self.assertTrue(sdir_busy.exists())
                    self.assertIsNotNone(store.get_session(cards[2].uid))
                    self.assertIn(cards[2].uid, state.marked_for_delete)
                    self.assertNotIn(cards[1].uid, state.marked_for_delete)
                    self.assertNotIn(cards[3].uid, state.marked_for_delete)
                    self.assertIn("Deleted 1", state.status_notice)
                    self.assertIn("purged 1", state.status_notice)
                    self.assertIn("1 skipped", state.status_notice)

                    # 5. Pressing Esc closes without deleting busy session, and idle pin remains persisted
                    exited, result = self._dispatch_key(browser, "escape")
                    self.assertTrue(exited)
                    self.assertIsNone(result)
                    self.assertTrue(sdir_busy.exists())
                    stored_pin_after = store.get_session(cards[0].uid)
                    assert stored_pin_after is not None
                    self.assertTrue(stored_pin_after.pinned)
            finally:
                active_mgr.close()

    def test_mutation_safety_backup_dir_external_lock_and_stale_pin(self) -> None:
        from fast_agent.session.session_manager import SessionManager

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "proj"
            ws.mkdir(parents=True, exist_ok=True)
            home = ws / ".fast-agent"
            db_path = Path(tmp) / "finder.sqlite3"

            mgr = SessionManager(
                cwd=ws,
                home_override=home,
                respect_env_override=False,
                surface="test-seed",
                retain_multiple=True,
            )
            orig = mgr.create_session_with_id("261201-1200-orig", metadata={"title": "Original"})
            stale_pin_sess = mgr.create_session_with_id("261201-1201-stpn", metadata={"title": "Later pinned"})
            orig_dir = orig.directory
            stale_dir = stale_pin_sess.directory
            mgr.close()

            # Copy original directory to <id>-backup (JSON inside still says session_id == 261201-1200-orig!)
            backup_dir = orig_dir.parent / "261201-1200-orig-backup"
            shutil.copytree(orig_dir, backup_dir)

            with store_mod.FinderStore(db_path) as store:
                scanner.scan_home(store, home, workspace_dir=ws)
                all_hits = store.search(models.ParsedQuery(raw=""))
                by_dir = {Path(h.card.session_dir).resolve(): h.card for h in all_hits}
                orig_card = by_dir[orig_dir.resolve()]
                backup_card = by_dir[backup_dir.resolve()]
                stale_card = by_dir[stale_dir.resolve()]
                self.assertEqual(backup_card.session_id, "261201-1200-orig")
                self.assertNotEqual(backup_card.uid, orig_card.uid)

                # 1. Selecting backup_card for pin or delete MUST refuse and NEVER touch orig_dir!
                ok_pin, pin_msg = launch.toggle_session_pin(backup_card, new_pinned=True, store=store)
                self.assertFalse(ok_pin)
                self.assertIn("Non-canonical", pin_msg)
                del_res = launch.delete_or_prune_session(backup_card, store=store)
                self.assertEqual(del_res, "error")
                self.assertTrue(orig_dir.exists())
                self.assertTrue(backup_dir.exists())
                self.assertIsNotNone(store.get_session(orig_card.uid))
                self.assertIsNotNone(store.get_session(backup_card.uid))

                # 2. Session owned by another live SessionManager cannot be pinned or deleted
                other_mgr = SessionManager(
                    cwd=ws,
                    home_override=home,
                    respect_env_override=False,
                    surface="other-terminal",
                )
                try:
                    loaded = other_mgr.load_session("261201-1200-orig")
                    self.assertIsNotNone(loaded)
                    ok_busy_pin, busy_msg = launch.toggle_session_pin(orig_card, new_pinned=True, store=store)
                    self.assertFalse(ok_busy_pin)
                    self.assertIn("active", busy_msg)
                    self.assertEqual(launch.delete_or_prune_session(orig_card, store=store), "busy")
                    self.assertTrue(orig_dir.exists())
                finally:
                    other_mgr.close()

                # 3. Stale mark protection: stale_card marked while unpinned, then pinned externally before confirm
                state = picker.SessionBrowserState(hits=[models.SearchHit(card=stale_card, score=10.0)])
                self.assertTrue(state.toggle_mark_delete())
                ext_mgr = SessionManager(
                    cwd=ws,
                    home_override=home,
                    respect_env_override=False,
                    surface="ext-pin",
                )
                try:
                    ext_sess = ext_mgr.load_session("261201-1201-stpn")
                    assert ext_sess is not None
                    ext_sess.set_pinned(True)
                finally:
                    ext_mgr.close()

                outcome = launch.delete_or_prune_session(stale_card, store=store)
                self.assertEqual(outcome, "pinned")
                self.assertTrue(stale_dir.exists())
                summary = state.apply_delete_outcomes({stale_card.uid: outcome})
                self.assertIn("skipped (pinned)", summary)
                self.assertNotIn(stale_card.uid, state.marked_for_delete)
                self.assertTrue(state.hits[0].card.pinned)

                # 4. Import failure fails closed for disk mutations, while pruned ghost purge still works
                ghost_card = _make_card("261201-1299-ghst", cwd=str(ws), home_dir=str(home), state="pruned")
                store.upsert_bundles(
                    [
                        models.IndexedSessionBundle(
                            card=ghost_card,
                            text=models.SessionTextPayload(
                                uid=ghost_card.uid,
                                title_text="ghost",
                                prompts_text="",
                                replies_text="",
                                place_text=str(ws),
                            ),
                        )
                    ]
                )
                with patch.dict(sys.modules, {"fast_agent.session.session_manager": None}):
                    ok_imp, _ = launch.toggle_session_pin(orig_card, new_pinned=True, store=store)
                    self.assertFalse(ok_imp)
                    self.assertEqual(launch.delete_or_prune_session(orig_card, store=store), "error")
                    self.assertTrue(orig_dir.exists())
                    self.assertEqual(launch.delete_or_prune_session(ghost_card, store=store), "purged")
                    self.assertIsNone(store.get_session(ghost_card.uid))


    def test_open_herdr_pane_validates_pane_split_schema_and_changes_cwd(self) -> None:
        valid_herdr_do_args = {
            "pane.split": {"direction", "pane", "argv", "mod", "props"},
            "pane.rename": {"pane", "name"},
            "pane.focus": {"pane", "terminal"},
            "terminal.open": {"argv", "folder", "place", "name"},
        }
        recorded_do_calls: list[tuple[str, dict[str, Any]]] = []

        async def _fake_run_command(binary: str, *args: str, expect_json: bool = True, timeout: float = 10.0):
            if binary == "/usr/bin/hc" and args == ("get", "t100", "--json"):
                return {"address": "t100", "state": "live", "cols": 180, "rows": 50, "cwd": "/tmp/caller"}
            if binary == "/usr/bin/hc" and args == ("get", "t200", "--json"):
                return {"address": "t200", "state": "live", "agent": "fast-agent"}
            if binary == "/usr/bin/hc" and args[:2] == ("label", "t200"):
                return ""
            if binary == "/usr/bin/herdr-app" and args == ("ls",):
                return {"spaces": [{"tabs": [{"terminals": [{"terminal": "t100", "pane": "p10"}]}]}]}
            if binary == "/usr/bin/herdr-app" and args == ("commands",):
                return json.dumps([
                    {"name": name, "args": [{"name": arg} for arg in sorted(names)]}
                    for name, names in valid_herdr_do_args.items()
                ])
            if binary == "/usr/bin/herdr-app" and args == ("status",):
                # Origin pane is NOT focused -> must use explicit-pane pane.split
                return {"focused_pane": "p99"}
            if binary == "/usr/bin/herdr-app" and args[0] == "do":
                cmd_name = args[1]
                payload = json.loads(args[2])
                unknown = set(payload.keys()) - valid_herdr_do_args[cmd_name]
                if unknown:
                    raise RuntimeError(
                        f"{cmd_name}: unknown argument(s): {', '.join(sorted(unknown))}"
                    )
                recorded_do_calls.append((cmd_name, payload))
                if cmd_name == "pane.split":
                    return {"pane": "p11", "terminal": "t200"}
                return ""
            raise AssertionError(f"Unexpected command: {binary} {args}")

        with tempfile.TemporaryDirectory() as tmp:
            start_dir = Path(tmp) / "caller-dir"
            # Problematic path with leading hyphen, spaces, quotes, $VAR, backticks, and semicolon
            target_dir = Path(tmp) / '-dir with \'single\' "double" $HOME `id`; semi'
            start_dir.mkdir(parents=True, exist_ok=True)
            target_dir.mkdir(parents=True, exist_ok=True)

            card = _make_card(
                "2611271235-T69Gjc",
                cwd=str(target_dir),
                home_dir=str(target_dir / ".fast-agent"),
                title="HF MCP server session",
            )
            with (
                patch.dict(os.environ, {"HC_TERMINAL_ID": "t100"}),
                patch.object(launch, "_hc_binary", return_value="/usr/bin/hc"),
                patch.object(launch, "_herdr_app_binary", return_value="/usr/bin/herdr-app"),
                patch.object(launch, "_run_command", side_effect=_fake_run_command),
            ):
                probe_script = (
                    "import json, os, sys; "
                    "print(json.dumps({'cwd': os.getcwd(), 'pwd': os.environ.get('PWD'), 'args': sys.argv[1:]}))"
                )
                outcome = asyncio.run(
                    launch._open_herdr_pane(
                        card,
                        config={
                            "launch_prefix": shlex.join([sys.executable, "-c", probe_script]),
                        },
                    )
                )

            self.assertEqual(outcome.status, "opened", msg=outcome.message)
            self.assertEqual(outcome.terminal_id, "t200")
            split_calls = [payload for cmd, payload in recorded_do_calls if cmd == "pane.split"]
            self.assertEqual(len(split_calls), 1)
            split_payload = split_calls[0]
            self.assertNotIn("cwd", split_payload)
            self.assertEqual(split_payload["direction"], "right")
            self.assertEqual(split_payload["pane"], "p10")

            # Execute the exact split argv from start_dir (simulating herdr-app spawning in caller pane's cwd)
            proc = subprocess.run(
                split_payload["argv"],
                cwd=str(start_dir),
                capture_output=True,
                text=True,
                check=True,
            )
            observed = json.loads(proc.stdout.strip())
            self.assertEqual(Path(observed["cwd"]).resolve(), target_dir.resolve())
            if os.name != "nt":
                self.assertEqual(Path(observed["pwd"]).resolve(), target_dir.resolve())
            self.assertIn("--resume", observed["args"])
            self.assertIn("2611271235-T69Gjc", observed["args"])

    def test_open_herdr_pane_uses_native_terminal_open_when_focused_and_local(self) -> None:
        valid_herdr_do_args = {
            "terminal.open": {"argv", "folder", "place", "name"},
            "pane.rename": {"pane", "name"},
        }
        herdr_commands_json = json.dumps(
            [
                {
                    "name": "terminal.open",
                    "args": [
                        {"name": "argv", "required": False},
                        {"name": "folder", "required": False},
                        {"name": "place", "required": False},
                        {"name": "name", "required": False},
                    ],
                },
                {"name": "pane.rename", "args": [{"name": "pane"}, {"name": "name"}]},
            ]
        )
        recorded_do_calls: list[tuple[str, dict[str, Any]]] = []
        recorded_hc_labels: list[tuple[str, ...]] = []
        startup_checked = False

        async def _fake_run_command(binary: str, *args: str, expect_json: bool = True, timeout: float = 10.0):
            nonlocal startup_checked
            if binary == "/usr/bin/hc" and args == ("get", "t100", "--json"):
                return {"address": "t100", "state": "live", "cols": 180, "rows": 50, "cwd": "/tmp/caller"}
            if binary == "/usr/bin/hc" and args == ("get", "t200", "--json"):
                startup_checked = True
                return {"address": "t200", "state": "live", "agent": "fast-agent"}
            if binary == "/usr/bin/hc" and args[:2] == ("label", "t200"):
                recorded_hc_labels.append(args)
                return ""
            if binary == "/usr/bin/herdr-app" and args == ("ls",):
                return {
                    "spaces": [
                        {
                            "id": "sp1",
                            "machine": None,
                            "tabs": [{"id": "tb1", "terminals": [{"terminal": "t100", "pane": "p10"}]}],
                        }
                    ]
                }
            if binary == "/usr/bin/herdr-app" and args == ("status",):
                return {"space": "sp1", "tab": "tb1", "focused_pane": "p10"}
            if binary == "/usr/bin/herdr-app" and args == ("commands",):
                return herdr_commands_json
            if binary == "/usr/bin/herdr-app" and args[0] == "do":
                cmd_name = args[1]
                payload = json.loads(args[2])
                unknown = set(payload.keys()) - valid_herdr_do_args[cmd_name]
                if unknown:
                    raise RuntimeError(
                        f"{cmd_name}: unknown argument(s): {', '.join(sorted(unknown))}"
                    )
                recorded_do_calls.append((cmd_name, payload))
                if cmd_name == "terminal.open":
                    return {"pane": "p11", "terminal": "t200"}
                return ""
            raise AssertionError(f"Unexpected command: {binary} {args}")

        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / '-quoted \'dir\' "with" $VAR & spaces; semi'
            target_dir.mkdir(parents=True, exist_ok=True)
            card = _make_card(
                "2611271235-T69Gjc",
                cwd=str(target_dir),
                home_dir=str(target_dir / ".fast-agent"),
                title="Native Herdr Launch Session",
            )
            with (
                patch.dict(os.environ, {"HC_TERMINAL_ID": "t100"}),
                patch.object(launch, "_hc_binary", return_value="/usr/bin/hc"),
                patch.object(launch, "_herdr_app_binary", return_value="/usr/bin/herdr-app"),
                patch.object(launch, "_run_command", side_effect=_fake_run_command),
            ):
                outcome = asyncio.run(
                    launch._open_herdr_pane(
                        card,
                        config={"launch_prefix": "fast-agent go"},
                    )
                )

            self.assertEqual(outcome.status, "opened", msg=outcome.message)
            self.assertEqual(outcome.terminal_id, "t200")
            self.assertTrue(startup_checked)
            self.assertEqual(recorded_hc_labels, [("label", "t200", "session=2611271235-T69Gjc")])

            open_calls = [payload for cmd, payload in recorded_do_calls if cmd == "terminal.open"]
            self.assertEqual(len(open_calls), 1)
            self.assertFalse(any(cmd == "pane.split" for cmd, _ in recorded_do_calls))
            open_payload = open_calls[0]
            self.assertEqual(open_payload["folder"], str(target_dir))
            self.assertEqual(open_payload["place"], "right")
            self.assertEqual(open_payload["name"], "Native Herdr Launch Session")
            # Native argv: must NOT be wrapped in sh -c / cmd.exe
            self.assertNotIn("-c", open_payload["argv"][:2])
            self.assertEqual(open_payload["argv"][-2:], ["--resume", "2611271235-T69Gjc"])

            rename_calls = [payload for cmd, payload in recorded_do_calls if cmd == "pane.rename"]
            self.assertEqual(
                rename_calls,
                [{"pane": "p11", "name": "Native Herdr Launch Session"}],
            )

    def test_open_herdr_pane_fallbacks_for_unfocused_remote_legacy_and_headless(self) -> None:
        full_commands_json = json.dumps(
            [
                {
                    "name": "terminal.open",
                    "args": [
                        {"name": "argv"},
                        {"name": "folder"},
                        {"name": "place"},
                        {"name": "name"},
                    ],
                }
            ]
        )
        legacy_commands_json = json.dumps(
            [{"name": "pane.split", "args": [{"name": "direction"}, {"name": "pane"}, {"name": "argv"}]}]
        )

        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "workspace"
            target_dir.mkdir(parents=True, exist_ok=True)
            card = _make_card(
                "2611271235-T69Gjc",
                cwd=str(target_dir),
                home_dir=str(target_dir / ".fast-agent"),
                title="Fallback check",
            )

            cases = [
                (
                    "layout_block_focused",
                    "t100",
                    {"spaces": [{"id": "sp1", "machine": None, "tabs": [{"id": "tb1", "terminals": [{"terminal": "t100", "pane": "p10"}]}]}]},
                    {"space": "sp1", "tab": "tb1", "focused_pane": None},
                    full_commands_json,
                    "pane.split",
                    "p10",
                ),
                (
                    "remote_machine_space",
                    "workstation-remote/t100",
                    {
                        "spaces": [
                            {
                                "id": "workstation-remote/sp1",
                                "machine": "workstation-remote",
                                "tabs": [
                                    {
                                        "id": "workstation-remote/tb1",
                                        "terminals": [{"terminal": "workstation-remote/t100", "pane": "workstation-remote/p10"}],
                                    }
                                ],
                            }
                        ]
                    },
                    {"space": "workstation-remote/sp1", "tab": "workstation-remote/tb1", "focused_pane": "workstation-remote/p10"},
                    full_commands_json,
                    "pane.split",
                    "workstation-remote/p10",
                ),
                (
                    "legacy_herdr_without_terminal_open",
                    "t100",
                    {"spaces": [{"id": "sp1", "machine": None, "tabs": [{"id": "tb1", "terminals": [{"terminal": "t100", "pane": "p10"}]}]}]},
                    {"space": "sp1", "tab": "tb1", "focused_pane": "p10"},
                    legacy_commands_json,
                    "pane.split",
                    "p10",
                ),
                (
                    "headless_no_pane_in_ls",
                    "t100",
                    {"spaces": []},
                    {"space": "sp1", "tab": "tb1", "focused_pane": "p10"},
                    full_commands_json,
                    "hc.run",
                    None,
                ),
            ]

            for label, tid, ls_resp, status_resp, cmds_resp, expected_path, expected_pane in cases:
                with self.subTest(case=label):
                    recorded_do: list[tuple[str, dict[str, Any]]] = []
                    recorded_hc_run: list[tuple[str, ...]] = []

                    async def _fake_run_command(
                        binary: str, *args: str, expect_json: bool = True, timeout: float = 10.0
                    ):
                        if binary == "/usr/bin/hc" and args == ("get", tid, "--json"):
                            return {
                                "address": tid,
                                "state": "live",
                                "cols": 180,
                                "rows": 50,
                                "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"},
                            }
                        if binary == "/usr/bin/hc" and args == ("get", "t200", "--json"):
                            return {"address": "t200", "state": "live", "agent": "fast-agent"}
                        if binary == "/usr/bin/hc" and args[:2] == ("label", "t200"):
                            return ""
                        if binary == "/usr/bin/hc" and args[0] == "run":
                            recorded_hc_run.append(args)
                            return {"address": "t200"}
                        if binary == "/usr/bin/herdr-app" and args == ("ls",):
                            return ls_resp
                        if binary == "/usr/bin/herdr-app" and args == ("status",):
                            return status_resp
                        if binary == "/usr/bin/herdr-app" and args == ("commands",):
                            return cmds_resp
                        if binary == "/usr/bin/herdr-app" and args[0] == "do":
                            cmd_name = args[1]
                            payload = json.loads(args[2])
                            recorded_do.append((cmd_name, payload))
                            if cmd_name == "pane.split":
                                return {"pane": "p11", "terminal": "t200"}
                            return ""
                        raise AssertionError(f"Unexpected command: {binary} {args}")

                    with (
                        patch.dict(os.environ, {"HC_TERMINAL_ID": tid}),
                        patch.object(launch, "_hc_binary", return_value="/usr/bin/hc"),
                        patch.object(launch, "_herdr_app_binary", return_value="/usr/bin/herdr-app"),
                        patch.object(launch, "_run_command", side_effect=_fake_run_command),
                    ):
                        outcome = asyncio.run(launch._open_herdr_pane(card))

                    self.assertEqual(outcome.status, "opened", msg=outcome.message)
                    self.assertFalse(any(cmd == "terminal.open" for cmd, _ in recorded_do))
                    if expected_path == "pane.split":
                        split_calls = [p for c, p in recorded_do if c == "pane.split"]
                        self.assertEqual(len(split_calls), 1)
                        self.assertEqual(split_calls[0]["pane"], expected_pane)
                    else:
                        self.assertEqual(len(recorded_hc_run), 1)
                        self.assertIn("--cwd", recorded_hc_run[0])
                        self.assertIn(str(target_dir), recorded_hc_run[0])

    def test_open_herdr_pane_does_not_retry_after_ambiguous_terminal_open_error(self) -> None:
        commands_json = json.dumps(
            [
                {
                    "name": "terminal.open",
                    "args": [{"name": "argv"}, {"name": "folder"}, {"name": "place"}, {"name": "name"}],
                }
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "workspace"
            target_dir.mkdir(parents=True, exist_ok=True)
            card = _make_card(
                "2611271235-T69Gjc",
                cwd=str(target_dir),
                home_dir=str(target_dir / ".fast-agent"),
                title="Ambiguous failure",
            )

            for err in (
                subprocess.TimeoutExpired(cmd=["herdr-app", "do", "terminal.open"], timeout=10.0),
                RuntimeError("ipc socket closed while waiting for reply"),
            ):
                with self.subTest(error=type(err).__name__):
                    recorded_do: list[str] = []
                    recorded_hc_run: list[tuple[str, ...]] = []

                    async def _fake_run_command(
                        binary: str, *args: str, expect_json: bool = True, timeout: float = 10.0
                    ):
                        if binary == "/usr/bin/hc" and args == ("get", "t100", "--json"):
                            return {"address": "t100", "state": "live", "cols": 180, "rows": 50}
                        if binary == "/usr/bin/hc" and args[0] == "run":
                            recorded_hc_run.append(args)
                            return {"address": "t999"}
                        if binary == "/usr/bin/herdr-app" and args == ("ls",):
                            return {"spaces": [{"id": "sp1", "machine": None, "tabs": [{"id": "tb1", "terminals": [{"terminal": "t100", "pane": "p10"}]}]}]}
                        if binary == "/usr/bin/herdr-app" and args == ("status",):
                            return {"space": "sp1", "tab": "tb1", "focused_pane": "p10"}
                        if binary == "/usr/bin/herdr-app" and args == ("commands",):
                            return commands_json
                        if binary == "/usr/bin/herdr-app" and args[0] == "do":
                            recorded_do.append(args[1])
                            if args[1] == "terminal.open":
                                raise err
                            return {"pane": "p99", "terminal": "t999"}
                        raise AssertionError(f"Unexpected command: {binary} {args}")

                    with (
                        patch.dict(os.environ, {"HC_TERMINAL_ID": "t100"}),
                        patch.object(launch, "_hc_binary", return_value="/usr/bin/hc"),
                        patch.object(launch, "_herdr_app_binary", return_value="/usr/bin/herdr-app"),
                        patch.object(launch, "_run_command", side_effect=_fake_run_command),
                    ):
                        outcome = asyncio.run(launch._open_herdr_pane(card))

                    self.assertEqual(outcome.status, "error")
                    self.assertEqual(recorded_do, ["terminal.open"])
                    self.assertEqual(recorded_hc_run, [])

    def test_focus_herdr_prefers_direct_terminal_focus_with_legacy_fallback(self) -> None:
        card = _make_card("2611271235-T69Gjc", cwd="/tmp/project", title="Live session")
        opt = models.LaunchOption(
            action="focus_herdr",
            label="Focus live Herdr pane t200",
            detail="/tmp/project",
            terminal_id="t200",
        )

        # Case 1: Herdr 0.1.18 advertises pane.focus {terminal} -> focus directly without ls
        recorded_calls: list[tuple[str, ...]] = []

        async def _fake_direct(binary: str, *args: str, expect_json: bool = True, timeout: float = 10.0):
            recorded_calls.append(args)
            if args == ("commands",):
                return json.dumps([{"name": "pane.focus", "args": [{"name": "pane"}, {"name": "terminal"}]}])
            if args[:2] == ("do", "pane.focus"):
                self.assertEqual(json.loads(args[2]), {"terminal": "t200"})
                return ""
            raise AssertionError(f"Unexpected command: {binary} {args}")

        with (
            patch.object(launch, "_herdr_app_binary", return_value="/usr/bin/herdr-app"),
            patch.object(launch, "_run_command", side_effect=_fake_direct),
        ):
            outcome = asyncio.run(launch._focus_herdr(opt, card))
        self.assertEqual(outcome.status, "focused")
        self.assertEqual(outcome.terminal_id, "t200")
        self.assertFalse(any(call == ("ls",) for call in recorded_calls))

        # Case 2: Older Herdr without terminal arg on pane.focus -> fall back to ls + pane.focus {pane}
        legacy_calls: list[tuple[str, ...]] = []

        async def _fake_legacy(binary: str, *args: str, expect_json: bool = True, timeout: float = 10.0):
            legacy_calls.append(args)
            if args == ("commands",):
                return json.dumps([{"name": "pane.focus", "args": [{"name": "pane"}]}])
            if args == ("ls",):
                return {"spaces": [{"tabs": [{"terminals": [{"terminal": "t200", "pane": "p20"}]}]}]}
            if args[:2] == ("do", "pane.focus"):
                self.assertEqual(json.loads(args[2]), {"pane": "p20"})
                return ""
            raise AssertionError(f"Unexpected command: {binary} {args}")

        with (
            patch.object(launch, "_herdr_app_binary", return_value="/usr/bin/herdr-app"),
            patch.object(launch, "_run_command", side_effect=_fake_legacy),
        ):
            legacy_outcome = asyncio.run(launch._focus_herdr(opt, card))
        self.assertEqual(legacy_outcome.status, "focused")
        self.assertIn("p20", legacy_outcome.message)
        self.assertTrue(any(call == ("ls",) for call in legacy_calls))


if __name__ == "__main__":
    unittest.main()
