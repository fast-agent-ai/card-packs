"""Standalone JSON CLI bridge for the Herdr Session Finder mod.

Read-only bridge over the existing ``_session_finder`` SQLite index, query parser,
live Herdr terminal matcher, and resume argv builder. Never scans disk, never
writes to the index or launches sessions. It queries the local herdr-core
for live status and has zero fast-agent host dependencies.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from collections.abc import Sequence

PROTOCOL_VERSION = 1
DEFAULT_LIMIT = 80
MAX_LIMIT = 200
_MAX_TITLE_CHARS = 200
_MAX_SUMMARY_CHARS = 240
_MAX_SNIPPET_CHARS = 240
_INDEXED_TOOL_CAP = 5
_TOOL_COUNT_RE = re.compile(r"^.+\s+×(\d+)$")
DEFAULT_LAUNCH_PREFIX = "fast-agent go"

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
store_mod = importlib.import_module(f"{_PACKAGE_NAME}.store")


class BridgeError(Exception):
    """Structured error serialized as a JSON envelope on stdout."""

    def __init__(self, code: str, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises ``BridgeError`` instead of writing plain text."""

    def error(self, message: str) -> NoReturn:
        raise BridgeError("invalid_arguments", message, exit_code=2)


def _collapse_and_truncate(text: str, max_chars: int) -> str | None:
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[: max_chars - 1].rstrip()}…"


def _normalize_cwd(raw_cwd: str | None) -> str | None:
    if not raw_cwd:
        return None
    expanded = Path(raw_cwd).expanduser()
    try:
        if expanded.exists():
            return str(expanded.resolve())
    except OSError:
        pass
    return os.path.normpath(str(expanded))


def _build_summary(card: Any, *, title: str) -> str | None:
    title_norm = " ".join(title.split())
    for candidate in (card.last_prompt, card.first_prompt, card.last_reply):
        cleaned = " ".join(str(candidate or "").split())
        if not cleaned or cleaned == title_norm:
            continue
        return _collapse_and_truncate(cleaned, _MAX_SUMMARY_CHARS)
    return None


def _is_effectively_resumable(card: Any) -> bool:
    return bool(
        card.resumable
        and card.state != "pruned"
        and card.parent_uid is None
        and card.kind not in ("worker", "child")
    )


def _serialize_live_terminal(live_info: Any | None) -> dict[str, str | None] | None:
    if live_info is None:
        return None
    return {
        "terminal_id": str(live_info.terminal_id),
        "where": live_info.where or None,
        "cwd": live_info.cwd or None,
        "status": live_info.status or None,
        "pane_id": live_info.pane_id or None,
    }


def _nonnegative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _summarize_indexed_tool_calls(tools_used: str | None) -> tuple[int | None, bool]:
    """Sum recorded/indexed tool-call counts from ``card.tools_used``.

    Caveats:
    - Derived strictly from already-indexed ``SessionCard`` fields in SQLite
      (never reads session transcripts on browse/resolve and makes no schema
      changes).
    - ``card.tools_used`` only stores the scanner's top-5 ``"name ×n"``
      aggregates (``Counter.most_common(5)``). When 5 (or more) entries are
      present, less-frequent tools may have been omitted, so
      ``indexed_tool_calls_lower_bound`` is ``True`` and ``indexed_tool_calls``
      is a lower bound on total tool calls.
    - Empty or unparseable ``tools_used`` provides no evidence of tool-call
      counts (e.g., skipped-large transcripts or no recorded tool entries), so
      this returns ``(None, False)`` rather than a synthetic ``0``.
    """
    if not tools_used or not isinstance(tools_used, str):
        return None, False

    parts = [part.strip() for part in tools_used.split(",") if part.strip()]
    if not parts:
        return None, False

    total = 0
    for part in parts:
        match = _TOOL_COUNT_RE.match(part)
        if match is None:
            return None, False
        count = int(match.group(1))
        if count <= 0:
            return None, False
        total += count

    return total, len(parts) >= _INDEXED_TOOL_CAP


def _serialize_item(
    card: Any,
    *,
    snippet: str = "",
    live_info: Any | None = None,
) -> dict[str, Any]:
    title = _collapse_and_truncate(card.display_title, _MAX_TITLE_CHARS) or card.session_id
    effective_cwd = card.effective_cwd or None
    workspace = card.short_dir if effective_cwd else None
    machine = card.machine or models.DEFAULT_MACHINE
    # Size/effort counters are reported strictly from indexed SessionCard fields
    # (never reading transcripts on browse/resolve). indexed_tool_calls is a
    # recorded/indexed-only sum of card.tools_used's top-5 "name ×n" aggregates;
    # it is None when unknown/no evidence and lower-bounded when capped at 5.
    indexed_tool_calls, indexed_tool_calls_lower_bound = _summarize_indexed_tool_calls(
        card.tools_used
    )
    return {
        "uid": card.uid,
        "id": card.session_id,
        "title": title,
        "cwd": effective_cwd,
        "workspace": workspace,
        "workspace_root": card.repo_root or card.workspace_dir or None,
        "machine": machine,
        "model": card.model or None,
        "last_activity_ms": int(card.last_activity_ms),
        "user_turns": _nonnegative_int(card.user_turns),
        "total_tokens": _nonnegative_int(card.total_tokens),
        "indexed_tool_calls": indexed_tool_calls,
        "indexed_tool_calls_lower_bound": indexed_tool_calls_lower_bound,
        "pinned": bool(card.pinned),
        "state": card.state,
        "kind": card.kind,
        "resumable": _is_effectively_resumable(card),
        "summary": _build_summary(card, title=title),
        "snippet": _collapse_and_truncate(snippet, _MAX_SNIPPET_CHARS),
        "live_terminal": _serialize_live_terminal(live_info),
    }


def _open_store(db_path: str | Path | None = None) -> Any:
    resolved = Path(db_path).expanduser() if db_path is not None else store_mod.resolve_db_path()
    try:
        return store_mod.FinderStore(resolved, read_only=True)
    except FileNotFoundError as exc:
        raise BridgeError(
            "index_unavailable",
            f"Session Finder index not found at {resolved}",
            exit_code=2,
        ) from exc
    except store_mod.IncompatibleIndexError as exc:
        raise BridgeError("index_incompatible", str(exc), exit_code=2) from exc
    except sqlite3.Error as exc:
        raise BridgeError(
            "index_error",
            f"Failed to open Session Finder index at {resolved}: {exc}",
            exit_code=2,
        ) from exc


def _match_local_live(
    store: Any,
    snapshot: tuple[dict[str, Any], dict[str, Any]],
) -> dict[str, Any]:
    by_terminal, by_session = snapshot
    by_terminal = {tid: info for tid, info in by_terminal.items() if "/" not in tid}
    by_session = {
        sid: info for sid, info in by_session.items() if "/" not in info.terminal_id
    }
    candidates = store.local_live_candidates(by_terminal.keys(), by_session.keys())
    return launch.probe_live_sessions(candidates, snapshot=(by_terminal, by_session))


def search_sessions(
    *,
    query: str = "",
    limit: int = DEFAULT_LIMIT,
    scope: str = "all",
    cwd: str | None = None,
    db_path: str | Path | None = None,
    live_snapshot: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Search indexed sessions and return the versioned JSON payload."""
    if limit <= 0:
        raise BridgeError("invalid_arguments", "--limit must be a positive integer", exit_code=2)
    bounded_limit = min(limit, MAX_LIMIT)

    if scope not in ("all", "here", "live"):
        raise BridgeError(
            "invalid_arguments",
            f"Unsupported scope: {scope!r} (expected all, here, or live)",
            exit_code=2,
        )

    norm_cwd = _normalize_cwd(cwd)
    if scope == "here" and norm_cwd is None:
        norm_cwd = _normalize_cwd(os.getcwd())

    parsed = query_mod.parse_query(query)
    overrides: dict[str, Any] = {}
    if scope == "here" and norm_cwd and not parsed.exact_cwd:
        overrides["exact_cwd"] = norm_cwd
    if scope == "live" and not parsed.live_only:
        overrides["live_only"] = True
    if overrides:
        parsed = replace(parsed, **overrides)

    snapshot = (
        live_snapshot if live_snapshot is not None else launch.fetch_live_terminal_snapshot()
    )

    try:
        with _open_store(db_path) as store:
            matched = _match_local_live(store, snapshot)
            hits = store.search(
                parsed,
                current_cwd=norm_cwd,
                live_uids=tuple(matched) if parsed.live_only else None,
                limit=bounded_limit,
            )
    except BridgeError:
        raise
    except sqlite3.Error as exc:
        raise BridgeError("index_error", f"Search query failed: {exc}", exit_code=2) from exc

    items = [
        _serialize_item(
            hit.card,
            snippet=hit.snippet,
            live_info=matched.get(hit.card.uid),
        )
        for hit in hits
    ]
    return {"version": PROTOCOL_VERSION, "items": items}


def _decide_launch(
    card: Any,
    *,
    live_info: Any | None,
    launch_prefix: str = DEFAULT_LAUNCH_PREFIX,
) -> tuple[dict[str, Any] | None, str | None]:
    machine = card.machine or models.DEFAULT_MACHINE
    if card.state == "pruned":
        return None, "Session files have been pruned."
    if machine != models.DEFAULT_MACHINE:
        return None, f"Remote sessions on '{machine}' cannot be launched locally."
    if card.kind in ("worker", "child") or card.parent_uid is not None or not card.resumable:
        return None, f"Session kind '{card.kind}' is not resumable."
    if live_info is not None:
        return None, f"Session is already live in terminal {live_info.terminal_id}."

    cwd = card.effective_cwd
    if not cwd:
        return None, "Session has no working directory."
    cwd_path = Path(cwd).expanduser()
    try:
        dir_exists = cwd_path.is_dir()
    except OSError:
        dir_exists = False
    if not dir_exists:
        return None, f"Working directory does not exist: {cwd}"

    argv, shell_cmd = launch.build_resume_command(card, launch_prefix=launch_prefix)
    return {
        "argv": argv,
        "cwd": cwd,
        "command": shell_cmd,
    }, None


def resolve_session(
    *,
    uid: str,
    db_path: str | Path | None = None,
    launch_prefix: str = DEFAULT_LAUNCH_PREFIX,
    live_snapshot: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve one session by exact UID, refreshing live matching before deciding launch."""
    if not uid or not uid.strip():
        raise BridgeError("invalid_arguments", "--uid is required", exit_code=2)
    try:
        with _open_store(db_path) as store:
            card = store.get_session(uid)
            if card is None or card.uid != uid:
                raise BridgeError("not_found", f"Session not found: {uid}", exit_code=1)
            snapshot = (
                live_snapshot if live_snapshot is not None else launch.fetch_live_terminal_snapshot()
            )
            live_info = _match_local_live(store, snapshot).get(card.uid)
    except BridgeError:
        raise
    except sqlite3.Error as exc:
        raise BridgeError("index_error", f"Failed to look up session: {exc}", exit_code=2) from exc

    item = _serialize_item(card, live_info=live_info)
    launch_spec, reason = _decide_launch(
        card,
        live_info=live_info,
        launch_prefix=launch_prefix,
    )
    payload: dict[str, Any] = {
        "version": PROTOCOL_VERSION,
        "item": item,
        "launch": launch_spec,
    }
    if reason is not None:
        payload["reason"] = reason
    return payload


def _build_parser() -> _JsonArgumentParser:
    parser = _JsonArgumentParser(
        prog="finder_bridge.py",
        description="Read-only JSON CLI bridge for Session Finder.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    search_p = subparsers.add_parser("search", help="Search indexed sessions.")
    search_p.add_argument("--query", default="", help="Search query text and facets.")
    search_p.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Maximum number of items to return (1..{MAX_LIMIT}, default {DEFAULT_LIMIT}).",
    )
    search_p.add_argument(
        "--scope",
        choices=("all", "here", "live"),
        default="all",
        help="Filter scope: all, here, or live.",
    )
    search_p.add_argument("--cwd", default=None, help="Current working directory for here/ranking.")
    search_p.add_argument("--db-path", default=None, help="Optional override path to finder.sqlite3.")

    resolve_p = subparsers.add_parser("resolve", help="Resolve one session by exact UID.")
    resolve_p.add_argument("--uid", required=True, help="Exact session UID.")
    resolve_p.add_argument("--db-path", default=None, help="Optional override path to finder.sqlite3.")
    resolve_p.add_argument(
        "--launch-prefix",
        default=DEFAULT_LAUNCH_PREFIX,
        help="Command prefix for building resume argv.",
    )
    return parser


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        if args.command == "search":
            payload = search_sessions(
                query=args.query,
                limit=args.limit,
                scope=args.scope,
                cwd=args.cwd,
                db_path=args.db_path,
            )
        elif args.command == "resolve":
            payload = resolve_session(
                uid=args.uid,
                db_path=args.db_path,
                launch_prefix=args.launch_prefix,
            )
        else:
            raise BridgeError("invalid_arguments", f"Unknown command: {args.command}", exit_code=2)
    except BridgeError as exc:
        _emit_json(
            {
                "version": PROTOCOL_VERSION,
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                },
            }
        )
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001
        _emit_json(
            {
                "version": PROTOCOL_VERSION,
                "error": {
                    "code": "internal_error",
                    "message": str(exc),
                },
            }
        )
        return 1

    _emit_json(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
