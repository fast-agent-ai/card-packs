"""Schema v3 plugin tools for session-finder (CI-safe: no runtime fast_agent import)."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from fast_agent.plugins import PluginToolContext  # noqa: F401

_PLUGIN_DIR = Path(__file__).resolve().parent
_PACKAGE_DIR = _PLUGIN_DIR / "_session_finder"
_PACKAGE_NAME = "_session_finder"


def _ensure_package() -> None:
    """Register the sibling ``_session_finder`` package without mutating ``sys.path``."""
    existing = sys.modules.get(_PACKAGE_NAME)
    existing_file = getattr(existing, "__file__", None)
    expected_init = (_PACKAGE_DIR / "__init__.py").resolve()
    if existing is not None and existing_file is not None:
        try:
            if Path(existing_file).resolve() == expected_init:
                return
        except OSError:
            pass

    spec = importlib.util.spec_from_file_location(
        _PACKAGE_NAME,
        expected_init,
        submodule_search_locations=[str(_PACKAGE_DIR)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {_PACKAGE_NAME} from {_PACKAGE_DIR}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_PACKAGE_NAME] = module
    spec.loader.exec_module(module)


_ensure_package()

launch = importlib.import_module(f"{_PACKAGE_NAME}.launch")
models = importlib.import_module(f"{_PACKAGE_NAME}.models")
query_mod = importlib.import_module(f"{_PACKAGE_NAME}.query")
render = importlib.import_module(f"{_PACKAGE_NAME}.render")
scanner = importlib.import_module(f"{_PACKAGE_NAME}.scanner")
store_mod = importlib.import_module(f"{_PACKAGE_NAME}.store")


def _extract_config(ctx: Any) -> dict[str, Any]:
    if ctx is None:
        return {}
    if isinstance(ctx, Mapping):
        cfg = ctx.get("config")
        return dict(cfg) if isinstance(cfg, Mapping) else {}
    config = getattr(ctx, "config", None)
    if isinstance(config, Mapping):
        return dict(config)
    settings = getattr(ctx, "settings", None)
    if settings is not None:
        plugins = getattr(settings, "plugins", None)
        raw_cfg = getattr(plugins, "config", None) if plugins is not None else None
        if isinstance(raw_cfg, Mapping):
            entry = raw_cfg.get(models.PLUGIN_NAME, {})
            if isinstance(entry, Mapping):
                return dict(entry)
    return {}


def _launch_prefix(config: Mapping[str, object]) -> str:
    prefix = config.get("launch_prefix")
    return prefix if isinstance(prefix, str) and prefix.strip() else "fast-agent go"


def _resolve_current_context(ctx: Any) -> tuple[str | None, str | None]:
    current_home: str | None = None
    current_cwd: str | None = None

    if ctx is not None:
        context = getattr(ctx, "context", None)
        manager = getattr(context, "session_manager", None) if context is not None else None
        if manager is not None:
            base_dir = getattr(manager, "base_dir", None)
            if isinstance(base_dir, Path):
                current_home = str(base_dir.parent.resolve())
            ws_dir = getattr(manager, "workspace_dir", None)
            if isinstance(ws_dir, Path):
                current_cwd = str(ws_dir.resolve())
        session_cwd = getattr(ctx, "session_cwd", None)
        if current_cwd is None and isinstance(session_cwd, Path):
            current_cwd = str(session_cwd.resolve())
        elif current_cwd is None and isinstance(session_cwd, str) and session_cwd:
            current_cwd = str(Path(session_cwd).resolve())

    if current_cwd is None:
        current_cwd = str(Path.cwd().resolve())
    if current_home is None:
        candidate = Path(current_cwd) / ".fast-agent"
        if candidate.is_dir():
            current_home = str(candidate.resolve())
    return current_home, current_cwd


def _read_session_transcript(card: Any, *, max_chars: int) -> str:
    """Read bounded first-prompt + recent-tail excerpts from active session history."""
    budget = max(500, min(max_chars, 32_000))
    session_dir = Path(card.session_dir) if card.session_dir else None
    entries: list[str] = []

    if session_dir is not None and session_dir.is_dir():
        history_files = scanner._active_history_files(session_dir)
        for hf, st in history_files:
            if st.st_size > scanner._MAX_HISTORY_BYTES:
                continue
            try:
                raw = json.loads(hf.read_text(encoding="utf-8", errors="ignore"))
            except (OSError, json.JSONDecodeError):
                continue
            messages = raw.get("messages", raw) if isinstance(raw, dict) else raw
            if not isinstance(messages, list):
                continue
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                role_raw = str(msg.get("role", "unknown"))
                role = role_raw.upper()
                text = scanner._extract_text_from_content(msg.get("content")).strip()
                if not text:
                    continue
                if role_raw == "user" and scanner._is_synthetic_user_message(text):
                    continue
                entries.append(f"[{role}] {text}")

    if entries:
        # Always preserve the opening prompt, then fill remaining budget from the recent tail
        # so long or compacted sessions return their conclusions.
        first_block = (
            f"[USER (first)] {card.first_prompt}"
            if card.first_prompt and card.first_prompt not in entries[0]
            else ""
        )
        prefix_len = len(first_block) + 2 if first_block else 0
        tail_budget = max(200, budget - prefix_len)

        tail: list[str] = []
        used = 0
        for entry in reversed(entries):
            needed = len(entry) + (2 if tail else 0)
            if used + needed > tail_budget:
                if not tail:
                    tail.append(entry[:tail_budget] + "…")
                break
            tail.append(entry)
            used += needed
        tail.reverse()

        parts = [first_block, *tail] if first_block else tail
        return "\n\n".join(parts)[:budget]

    fallback_parts: list[str] = []
    if card.first_prompt:
        fallback_parts.append(f"[USER (first)] {card.first_prompt}")
    if card.last_prompt and card.last_prompt != card.first_prompt:
        fallback_parts.append(f"[USER (last)] {card.last_prompt}")
    if card.last_reply:
        fallback_parts.append(f"[ASSISTANT (last)] {card.last_reply}")
    return "\n\n".join(fallback_parts)[:budget]


async def sessions_search(
    ctx: Any,
    query: str = "",
    directory: str | None = None,
    since: str | None = None,
    scope: Literal["all", "here"] = "all",
    include_workers: bool = False,
    limit: int = 8,
) -> dict[str, Any]:
    """Search indexed fast-agent sessions across workspaces."""
    config = _extract_config(ctx)
    db_path = store_mod.resolve_db_path(config)
    current_home, current_cwd = _resolve_current_context(ctx)
    clamped_limit = max(1, min(int(limit), 50))

    parsed = query_mod.parse_query(query.strip(), natural_time=False)
    overrides: dict[str, Any] = {}
    if directory and directory.strip():
        overrides["directory_filter"] = directory.strip()
    if since and since.strip():
        try:
            since_ms, since_label = query_mod.parse_window_ms(since.strip())
            overrides["since_ms"] = since_ms
            overrides["since_label"] = since_label
            if since_label == "yesterday":
                overrides["until_ms"] = query_mod._local_midnight_ms(int(store_mod._now_ms()))
        except ValueError:
            pass
    if scope == "here" and current_home:
        overrides["home_filter"] = current_home
    if include_workers:
        overrides["include_workers"] = True
    if overrides:
        parsed = replace(parsed, **overrides)

    with store_mod.FinderStore(db_path) as store:
        hits = store.search(
            parsed,
            current_home=current_home,
            current_cwd=current_cwd,
            limit=clamped_limit,
        )

    launch_prefix = _launch_prefix(config)
    live_map = await asyncio.to_thread(launch.probe_live_sessions, [h.card for h in hits])
    results: list[dict[str, Any]] = []
    for hit in hits:
        card = hit.card
        same = bool(current_home and card.home_dir and launch._paths_equal(card.home_dir, current_home))
        is_non_resumable = card.parent_uid is not None or not card.resumable
        if is_non_resumable:
            resume_command: str | None = None
            shell_cmd: str | None = None
        else:
            _, shell_cmd = launch.build_resume_command(card, launch_prefix=launch_prefix)
            resume_command = (
                f"/resume {card.session_id}" if same else f"/sessions open {card.session_id}"
            )
        live_info = live_map.get(card.uid)
        results.append(
            {
                "session_id": card.session_id,
                "uid": card.uid,
                "title": card.display_title,
                "directory": card.effective_cwd,
                "pretty_path": card.pretty_path,
                "short_dir": card.short_dir,
                "git_branch": card.git_branch,
                "model": card.model,
                "user_turns": card.user_turns,
                "last_activity_ms": card.last_activity_ms,
                "age": render.format_age(card.last_activity_ms),
                "state": card.state,
                "resumable": not is_non_resumable,
                "same_home": same,
                "live_terminal_id": live_info.terminal_id if live_info else None,
                "snippet": hit.snippet,
                "first_prompt": card.first_prompt[:240],
                "resume_command": resume_command,
                "shell_command": shell_cmd,
            }
        )

    return {
        "count": len(results),
        "interpretation": parsed.interpretation,
        "results": results,
    }


async def sessions_read(
    ctx: Any,
    session_id: str,
    max_chars: int = 6000,
) -> dict[str, Any]:
    """Read structured metadata and bounded transcript excerpts for one session."""
    config = _extract_config(ctx)
    db_path = store_mod.resolve_db_path(config)
    current_home, _ = _resolve_current_context(ctx)

    with store_mod.FinderStore(db_path) as store:
        card = store.get_session(session_id, current_home=current_home)
        if card is None:
            return {"found": False, "error": f"Session '{session_id}' not found in index."}
        children = store.get_children(card.uid)

    transcript = await asyncio.to_thread(_read_session_transcript, card, max_chars=max_chars)
    same = bool(current_home and card.home_dir and launch._paths_equal(card.home_dir, current_home))
    is_non_resumable = card.parent_uid is not None or not card.resumable
    if is_non_resumable:
        resume_command: str | None = None
        shell_cmd: str | None = None
    else:
        _, shell_cmd = launch.build_resume_command(card, launch_prefix=_launch_prefix(config))
        resume_command = (
            f"/resume {card.session_id}" if same else f"/sessions open {card.session_id}"
        )

    return {
        "found": True,
        "session_id": card.session_id,
        "uid": card.uid,
        "title": card.display_title,
        "directory": card.effective_cwd,
        "pretty_path": card.pretty_path,
        "git_branch": card.git_branch,
        "model": card.model,
        "models": card.models,
        "user_turns": card.user_turns,
        "total_tokens": card.total_tokens,
        "cost_usd": card.cost_usd,
        "state": card.state,
        "resumable": not is_non_resumable,
        "same_home": same,
        "tools_used": card.tools_used,
        "files_touched": card.files_touched,
        "first_prompt": card.first_prompt,
        "last_prompt": card.last_prompt,
        "last_reply": card.last_reply,
        "children": [
            {"session_id": c.session_id, "kind": c.kind, "title": c.display_title}
            for c in children
        ],
        "transcript": transcript,
        "resume_command": resume_command,
        "shell_command": shell_cmd,
    }


async def sessions_open(
    ctx: Any,
    session_id: str,
    mode: Literal["auto", "pane", "command"] = "auto",
) -> dict[str, Any]:
    """Record a session suggestion and focus/open in Herdr or return the resume command."""
    config = _extract_config(ctx)
    db_path = store_mod.resolve_db_path(config)
    current_home, _ = _resolve_current_context(ctx)

    with store_mod.FinderStore(db_path) as store:
        card = store.get_session(session_id, current_home=current_home)
        if card is None:
            return {"status": "not_found", "error": f"Session '{session_id}' not found in index."}
        store.record_suggestion(card.uid, "Selected by agent")

    same = bool(current_home and card.home_dir and launch._paths_equal(card.home_dir, current_home))

    if card.parent_uid is not None or not card.resumable:
        parent_sid: str | None = None
        if card.parent_uid:
            parts = card.parent_uid.split(":", 2)
            if len(parts) == 3 and parts[2]:
                parent_sid = parts[2]
        return {
            "status": "non_resumable",
            "reason": "Nested child/worker session cannot be resumed directly by ID.",
            "same_home": same,
            "session_id": card.session_id,
            "parent_session_id": parent_sid,
            "title": card.display_title,
            "directory": card.pretty_path,
            "user_command": f"/sessions show {card.session_id}",
            "resume_command": None,
            "shell_command": None,
        }

    resume_cmd = f"/resume {card.session_id}"
    user_cmd = resume_cmd if same else f"/sessions open {card.session_id}"
    _, shell_cmd = launch.build_resume_command(card, launch_prefix=_launch_prefix(config))

    if card.state == "pruned":
        return {
            "status": "needs_user",
            "reason": "Session files were pruned from disk; only the archived summary remains.",
            "same_home": same,
            "session_id": card.session_id,
            "title": card.display_title,
            "directory": card.pretty_path,
            "user_command": user_cmd,
            "resume_command": resume_cmd,
            "shell_command": shell_cmd,
        }

    if mode in ("auto", "pane") and launch.is_herdr_available():
        live_map = await asyncio.to_thread(launch.probe_live_sessions, [card])
        live_info = live_map.get(card.uid)
        if live_info is not None:
            opt = models.LaunchOption(
                action="focus_herdr",
                label=f"Focus live Herdr pane {live_info.terminal_id}",
                detail=live_info.cwd or card.pretty_path,
                terminal_id=live_info.terminal_id,
            )
            outcome = await launch.execute_launch_option(opt, card, config=config)
            return {
                "status": outcome.status,
                "action": outcome.action,
                "message": outcome.message,
                "terminal_id": outcome.terminal_id,
                "same_home": same,
                "session_id": card.session_id,
                "user_command": user_cmd,
                "resume_command": resume_cmd,
                "shell_command": shell_cmd,
            }
        allow_pane_launch = config.get("allow_agent_pane_launch") is True
        if allow_pane_launch and (mode == "pane" or not same):
            opt = models.LaunchOption(
                action="open_herdr_pane",
                label=f"Open in sibling Herdr pane at {card.pretty_path}",
                detail=shell_cmd,
                command=shell_cmd,
            )
            outcome = await launch.execute_launch_option(opt, card, config=config)
            return {
                "status": outcome.status,
                "action": outcome.action,
                "message": outcome.message,
                "terminal_id": outcome.terminal_id,
                "same_home": same,
                "session_id": card.session_id,
                "user_command": user_cmd,
                "resume_command": resume_cmd,
                "shell_command": shell_cmd,
            }

    return {
        "status": "needs_user",
        "same_home": same,
        "session_id": card.session_id,
        "title": card.display_title,
        "directory": card.pretty_path,
        "user_command": user_cmd,
        "resume_command": resume_cmd,
        "shell_command": shell_cmd,
    }
