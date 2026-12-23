"""Smart session launching, live Herdr detection, and clipboard helpers."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from .models import (
    EnterActionMode,
    LaunchOption,
    LaunchOutcome,
    LiveTerminalInfo,
    SessionCard,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _hc_binary() -> str | None:
    return shutil.which("hc")


def _is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in os.uname().release.lower()
    except AttributeError:
        return False


def _herdr_app_binary() -> str | None:
    return shutil.which("herdr-app") or (shutil.which("herdr-app.exe") if _is_wsl() else None)


def _tmux_binary() -> str | None:
    return shutil.which("tmux")


def is_herdr_available() -> bool:
    """Return True when running inside Herdr with ``hc`` on PATH."""
    return bool(os.environ.get("HC_TERMINAL_ID", "").strip()) and _hc_binary() is not None


def is_tmux_available() -> bool:
    """Return True when running inside tmux with ``tmux`` on PATH."""
    return bool(os.environ.get("TMUX", "").strip()) and _tmux_binary() is not None


def _paths_equal(a: str | Path, b: str | Path) -> bool:
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return str(a).rstrip("/") == str(b).rstrip("/")


def _is_default_workspace_home(home_dir: str, cwd: str) -> bool:
    """Return True when ``home_dir`` is the workspace's default ``<cwd>/.fast-agent``."""
    if not home_dir or not cwd:
        return False
    return _paths_equal(home_dir, Path(cwd).expanduser() / ".fast-agent")


def build_resume_command(
    card: SessionCard,
    *,
    launch_prefix: str = "fast-agent go",
) -> tuple[list[str], str]:
    """Build ``(argv, shell_command)`` to resume ``card``.

    Omits ``--model`` so ``--resume`` restores the session's recorded model.
    Includes ``-x`` when ``card.shell_enabled`` is True.
    Never passes ``--home <cwd>/.fast-agent`` for the default workspace home,
    because passing ``--home`` overrides ``FAST_AGENT_HOME`` and hides global
    plugins in ``~/.fast-agent``.
    """
    prefix_tokens = shlex.split(launch_prefix) or ["fast-agent", "go"]
    resolved_bin = shutil.which(prefix_tokens[0]) or prefix_tokens[0]

    cwd = card.effective_cwd
    flags: list[str] = []
    if card.shell_enabled:
        flags.append("-x")
    if card.home_dir and (not cwd or not _is_default_workspace_home(card.home_dir, cwd)):
        flags.extend(["--home", card.home_dir])
    flags.extend(["--resume", card.session_id])

    argv = [resolved_bin, *prefix_tokens[1:], *flags]
    human_argv = [*prefix_tokens, *flags]
    human_cmd = shlex.join(human_argv)
    if cwd:
        shell_command = f"cd {shlex.quote(cwd)} && {human_cmd}"
    else:
        shell_command = human_cmd
    return argv, shell_command


def _extract_hc_terminals(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("terminals", "items", "sessions"):
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _record_is_live(record: dict[str, Any]) -> bool:
    state = record.get("state")
    if isinstance(state, str):
        return state.casefold() == "live"
    return bool(record.get("alive", False))


def _record_labels(record: dict[str, Any]) -> dict[str, str]:
    raw = record.get("labels")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v}


def _record_tid(record: dict[str, Any]) -> str:
    for key in ("address", "id", "terminal_id", "terminal"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


_OWNER_JSON_SUFFIX = ".owner.json"
_OWNER_SHA_SUFFIX_RE = re.compile(r"-[0-9a-fA-F]{12}$")


def _record_where(record: dict[str, Any]) -> str:
    top_where = record.get("where")
    if isinstance(top_where, str) and top_where.strip():
        return top_where.strip()
    labels = _record_labels(record)
    parts: list[str] = []
    if "herdr.space" in labels:
        parts.append(labels["herdr.space"])
    if "herdr.tab" in labels:
        parts.append(labels["herdr.tab"])
    if parts:
        return "/".join(parts)
    title = record.get("title") or record.get("name")
    if isinstance(title, str) and title.strip():
        return title.strip()
    return ""


def _record_status_text(record: dict[str, Any]) -> str:
    status = record.get("status")
    if isinstance(status, dict):
        state = status.get("state") or status.get("app")
        if isinstance(state, str) and state:
            return state
    if isinstance(status, str) and status:
        return status
    state = record.get("state")
    return state if isinstance(state, str) else "live"


def _to_live_info(record: dict[str, Any]) -> LiveTerminalInfo | None:
    tid = _record_tid(record)
    if not tid or not _record_is_live(record) or not _is_fast_agent_running(record):
        return None
    cwd = record.get("cwd")
    return LiveTerminalInfo(
        terminal_id=tid,
        where=_record_where(record),
        cwd=cwd if isinstance(cwd, str) else "",
        status=_record_status_text(record),
    )


def _probe_local_locks(home_dirs: set[str]) -> tuple[dict[str, int], set[str]]:
    """Inspect ``<home_dir>/sessions/.locks/*.owner.json`` for live local session locks.

    Returns ``(owned_session_id_to_pid, homes_with_locks_dir)``.
    """
    owned: dict[str, int] = {}
    homes_with_locks: set[str] = set()
    local_host = socket.gethostname()

    for home_dir in home_dirs:
        if not home_dir:
            continue
        locks_dir = Path(home_dir) / "sessions" / ".locks"
        if not locks_dir.is_dir():
            continue
        homes_with_locks.add(home_dir)
        try:
            entries = list(locks_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(_OWNER_JSON_SUFFIX) or not entry.is_file():
                continue
            try:
                data = json.loads(entry.read_text(encoding="utf-8", errors="ignore"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            host = data.get("host")
            if isinstance(host, str) and host and host != local_host:
                continue
            pid = data.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            except OSError:
                continue

            raw_sid = data.get("session_id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                session_id = raw_sid.strip()
            else:
                stem = entry.name[: -len(_OWNER_JSON_SUFFIX)]
                session_id = _OWNER_SHA_SUFFIX_RE.sub("", stem)
            if session_id:
                owned[session_id] = pid
    return owned, homes_with_locks


def fetch_live_terminal_snapshot(
    *,
    timeout_sec: float = 1.5,
) -> tuple[dict[str, LiveTerminalInfo], dict[str, LiveTerminalInfo]]:
    """Query ``hc ls --json`` once and return ``(by_tid, by_session_id)`` for live fast-agent terminals."""
    by_tid: dict[str, LiveTerminalInfo] = {}
    by_session_id: dict[str, LiveTerminalInfo] = {}

    hc = _hc_binary()
    if hc is None:
        return by_tid, by_session_id

    try:
        proc = subprocess.run(
            [hc, "ls", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            payload = json.loads(proc.stdout)
            for record in _extract_hc_terminals(payload):
                info = _to_live_info(record)
                if info is None:
                    continue
                by_tid[info.terminal_id] = info
                labels = _record_labels(record)
                sess_label = labels.get("session")
                if sess_label:
                    by_session_id[sess_label] = info
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError):
        pass

    return by_tid, by_session_id


def probe_live_sessions(
    cards: Sequence[SessionCard],
    *,
    timeout_sec: float = 1.5,
    snapshot: tuple[dict[str, LiveTerminalInfo], dict[str, LiveTerminalInfo]] | None = None,
) -> dict[str, LiveTerminalInfo]:
    """Detect live Herdr terminals for ``cards``, returning ``{card.uid: LiveTerminalInfo}``.

    Maps at most one session per ``terminal_id``: explicit ``session=<id>`` labels win first;
    otherwise requires ``card.terminal_active == True`` (plus local ``.owner.json`` lock
    ownership when ``<home_dir>/sessions/.locks`` exists) and picks only the single newest
    ``last_activity_ms`` card for each ``terminal_id``.
    """
    if not cards:
        return {}

    by_tid, by_session_id = (
        snapshot if snapshot is not None else fetch_live_terminal_snapshot(timeout_sec=timeout_sec)
    )
    if not by_tid and not by_session_id:
        return {}

    home_dirs = {card.home_dir for card in cards if card.home_dir and card.machine == "local"}
    owned_locks, homes_with_locks = _probe_local_locks(home_dirs)

    result: dict[str, LiveTerminalInfo] = {}
    claimed_tids: set[str] = set()

    # Pass 1: explicit session=<id> label matches (require active lock when .locks exists)
    for card in cards:
        info = by_session_id.get(card.session_id)
        if info is not None and info.terminal_id not in claimed_tids:
            if card.home_dir in homes_with_locks and card.session_id not in owned_locks:
                continue
            result[card.uid] = info
            claimed_tids.add(info.terminal_id)

    # Pass 2: terminal_id fallback — require terminal_active (+ lock ownership if .locks exists),
    # picking only the single newest card per terminal_id.
    best_by_tid: dict[str, SessionCard] = {}
    for card in cards:
        if card.uid in result:
            continue
        tid = card.terminal_id
        if not tid or tid in claimed_tids or tid not in by_tid:
            continue
        if not card.terminal_active:
            continue
        if card.home_dir in homes_with_locks and card.session_id not in owned_locks:
            continue
        prev = best_by_tid.get(tid)
        if prev is None or card.last_activity_ms > prev.last_activity_ms:
            best_by_tid[tid] = card

    for tid, card in best_by_tid.items():
        result[card.uid] = by_tid[tid]

    return result


def plan_actions(
    card: SessionCard,
    *,
    current_home: str | None = None,
    current_session_id: str | None = None,
    live_info: LiveTerminalInfo | None = None,
    herdr_available: bool = False,
    tmux_available: bool = False,
    enter_mode: EnterActionMode = "auto",
    launch_prefix: str = "fast-agent go",
) -> list[LaunchOption]:
    """Plan ordered launch/inspection options for ``card`` (``options[0]`` is ``Enter``)."""
    same_home = bool(current_home and card.home_dir and _paths_equal(card.home_dir, current_home))
    _, shell_cmd = build_resume_command(card, launch_prefix=launch_prefix)
    resume_cmd = f"/resume {card.session_id}"
    pretty = card.pretty_path or card.short_dir

    options: list[LaunchOption] = []
    seen_actions: set[str] = set()

    def _add(opt: LaunchOption) -> None:
        if opt.action not in seen_actions:
            seen_actions.add(opt.action)
            options.append(opt)

    is_current = bool(current_session_id and card.session_id == current_session_id and same_home)
    is_pruned = card.state == "pruned"
    is_non_resumable = card.parent_uid is not None or not card.resumable

    if is_current:
        _add(
            LaunchOption(
                action="noop_current",
                label="Already in this session",
                detail=card.session_id,
            )
        )
    elif is_pruned:
        _add(
            LaunchOption(
                action="show_summary",
                label="Show archived summary (session files pruned)",
                detail=pretty,
            )
        )
    elif is_non_resumable:
        parent_sid = ""
        if card.parent_uid:
            parts = card.parent_uid.split(":", 2)
            if len(parts) == 3 and parts[2]:
                parent_sid = parts[2]
        detail = f"Parent: {parent_sid} · {pretty}" if parent_sid else pretty
        _add(
            LaunchOption(
                action="show_summary",
                label="Inspect child/worker session summary (non-resumable)",
                detail=detail,
            )
        )
    elif live_info is not None and (herdr_available or _herdr_app_binary() is not None):
        where_suffix = f" ({live_info.where})" if live_info.where else ""
        _add(
            LaunchOption(
                action="focus_herdr",
                label=f"Focus live Herdr pane {live_info.terminal_id}{where_suffix}",
                detail=live_info.cwd or pretty,
                command=f"hc attach {live_info.terminal_id}",
                terminal_id=live_info.terminal_id,
            )
        )
    elif same_home and enter_mode in ("auto", "prefill"):
        _add(
            LaunchOption(
                action="prefill_resume",
                label=f"Resume here ({resume_cmd})",
                detail=pretty,
                command=resume_cmd,
            )
        )
    elif herdr_available and enter_mode in ("auto", "pane"):
        _add(
            LaunchOption(
                action="open_herdr_pane",
                label=f"Open in sibling Herdr pane at {pretty}",
                detail=shell_cmd,
                command=shell_cmd,
            )
        )
    elif tmux_available and enter_mode in ("auto", "pane"):
        _add(
            LaunchOption(
                action="open_tmux_window",
                label=f"Open in new tmux window at {pretty}",
                detail=shell_cmd,
                command=shell_cmd,
            )
        )
    else:
        _add(
            LaunchOption(
                action="copy_command",
                label=f"Copy & print launch command for {pretty}",
                detail=shell_cmd,
                command=shell_cmd,
            )
        )

    if not is_pruned and not is_current and not is_non_resumable:
        if same_home:
            _add(
                LaunchOption(
                    action="prefill_resume",
                    label=f"Resume here ({resume_cmd})",
                    detail=pretty,
                    command=resume_cmd,
                )
            )
        if herdr_available:
            _add(
                LaunchOption(
                    action="open_herdr_pane",
                    label=f"Open in sibling Herdr pane at {pretty}",
                    detail=shell_cmd,
                    command=shell_cmd,
                )
            )
        if tmux_available:
            _add(
                LaunchOption(
                    action="open_tmux_window",
                    label=f"Open in new tmux window at {pretty}",
                    detail=shell_cmd,
                    command=shell_cmd,
                )
            )
        _add(
            LaunchOption(
                action="copy_command",
                label=f"Copy & print launch command for {pretty}",
                detail=shell_cmd,
                command=shell_cmd,
            )
        )

    _add(
        LaunchOption(
            action="show_summary",
            label="Show session summary",
            detail=card.display_title,
        )
    )
    _add(
        LaunchOption(
            action="insert_reference",
            label="Insert session reference into prompt",
            detail=f"{card.session_id} ({card.short_dir})",
        )
    )

    return options


def emit_osc52_clipboard(text: str) -> bool:
    """Best-effort OSC 52 terminal clipboard copy."""
    if not text:
        return False
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    seq = f"\x1b]52;c;{encoded}\x07"
    try:
        if sys.stdout.isatty():
            sys.stdout.write(seq)
            sys.stdout.flush()
            return True
    except OSError:
        pass
    try:
        with open("/dev/tty", "w", encoding="utf-8") as tty:
            tty.write(seq)
            tty.flush()
        return True
    except OSError:
        return False


def _decode_json_output(
    command: list[str], result: subprocess.CompletedProcess[str]
) -> dict[str, Any]:
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise RuntimeError(detail)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from {shlex.join(command)}") from exc
    if not isinstance(payload, dict):
        raise TypeError(f"Unexpected JSON type from {shlex.join(command)}")
    if isinstance(payload.get("error"), str) and payload["error"]:
        raise RuntimeError(payload["error"])
    return payload


async def _run_command(
    binary: str,
    *arguments: str,
    expect_json: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any] | str:
    command = [binary, *arguments]
    result = await asyncio.to_thread(
        subprocess.run,
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if not expect_json:
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
            raise RuntimeError(detail)
        return result.stdout
    return _decode_json_output(command, result)


class _HerdrPaneContext(NamedTuple):
    pane_id: str
    space_id: str | None
    tab_id: str | None
    machine: str | None


def _find_pane_context(
    ls_payload: dict[str, Any], terminal_id: str
) -> _HerdrPaneContext | None:
    spaces = ls_payload.get("spaces")
    if not isinstance(spaces, list):
        return None
    for space in spaces:
        if not isinstance(space, dict):
            continue
        raw_space_id = space.get("id")
        space_id = raw_space_id if isinstance(raw_space_id, str) and raw_space_id else None
        raw_machine = space.get("machine")
        machine = (
            raw_machine.strip()
            if isinstance(raw_machine, str) and raw_machine.strip()
            else None
        )
        tabs = space.get("tabs")
        if not isinstance(tabs, list):
            continue
        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            raw_tab_id = tab.get("id")
            tab_id = raw_tab_id if isinstance(raw_tab_id, str) and raw_tab_id else None
            terminals = tab.get("terminals")
            if not isinstance(terminals, list):
                continue
            for entry in terminals:
                if not isinstance(entry, dict):
                    continue
                if entry.get("terminal") == terminal_id:
                    pane = entry.get("pane")
                    if isinstance(pane, str) and pane:
                        return _HerdrPaneContext(
                            pane_id=pane,
                            space_id=space_id,
                            tab_id=tab_id,
                            machine=machine,
                        )
    return None


def _find_pane_for_terminal(ls_payload: dict[str, Any], terminal_id: str) -> str | None:
    ctx = _find_pane_context(ls_payload, terminal_id)
    return ctx.pane_id if ctx is not None else None


def _is_local_herdr_context(terminal_id: str, pane_ctx: _HerdrPaneContext) -> bool:
    """Return True when ``terminal_id`` and its pane live on the local Herdr machine."""
    if pane_ctx.machine:
        return False
    if "/" in terminal_id or "/" in pane_ctx.pane_id:
        return False
    if pane_ctx.space_id and "/" in pane_ctx.space_id:
        return False
    return not (pane_ctx.tab_id and "/" in pane_ctx.tab_id)


def _is_origin_focused_model_pane(
    status_payload: Any, pane_ctx: _HerdrPaneContext
) -> bool:
    """Return True when ``pane_ctx`` is the app's currently focused model pane."""
    if not isinstance(status_payload, dict):
        return False
    focused_pane = status_payload.get("focused_pane")
    if not isinstance(focused_pane, str) or focused_pane != pane_ctx.pane_id:
        return False
    status_space = status_payload.get("space")
    if (
        pane_ctx.space_id
        and isinstance(status_space, str)
        and status_space
        and status_space != pane_ctx.space_id
    ):
        return False
    status_tab = status_payload.get("tab")
    return not (
        pane_ctx.tab_id
        and isinstance(status_tab, str)
        and status_tab
        and status_tab != pane_ctx.tab_id
    )


async def _probe_herdr_command_args(
    herdr_app: str, command_name: str
) -> set[str] | None:
    """Return the advertised argument names for ``command_name``, or None if unavailable."""
    try:
        raw = await _run_command(herdr_app, "commands", expect_json=False)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError):
        return None
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None
    else:
        payload = raw
    if not isinstance(payload, list):
        return None
    for entry in payload:
        if not isinstance(entry, dict) or entry.get("name") != command_name:
            continue
        args = entry.get("args")
        if not isinstance(args, list):
            return set()
        return {
            arg["name"]
            for arg in args
            if isinstance(arg, dict) and isinstance(arg.get("name"), str) and arg["name"]
        }
    return None


def _pane_split_argv(argv: list[str], cwd: str) -> list[str]:
    """Wrap ``argv`` so ``herdr-app do pane.split`` (which accepts no ``cwd``) starts in ``cwd``."""
    if os.name == "nt":
        line = f"{subprocess.list2cmdline(['cd', '/d', cwd])} && {subprocess.list2cmdline(argv)}"
        return ["cmd.exe", "/d", "/c", line]
    sh_bin = shutil.which("sh") or "/bin/sh"
    return [sh_bin, "-c", 'cd "$1" && shift && exec "$@"', "sh", cwd, *argv]


def _auto_direction(terminal_record: dict[str, Any]) -> str:
    cols = terminal_record.get("cols")
    rows = terminal_record.get("rows")
    if isinstance(cols, int) and isinstance(rows, int) and cols > 0 and rows > 0:
        return "right" if cols >= rows * 2 else "down"
    return "right"


def _is_fast_agent_running(record: dict[str, Any]) -> bool:
    agent = record.get("agent")
    if isinstance(agent, str):
        return agent == "fast-agent"
    status = record.get("status")
    if isinstance(status, dict) and status.get("app") == "fast-agent":
        return True
    foreground = record.get("foreground")
    if isinstance(foreground, dict) and foreground.get("name") == "fast-agent":
        return True
    return False


async def _confirm_startup(hc: str, terminal_id: str, timeout_ms: int = 3_000) -> str | None:
    if timeout_ms <= 0:
        return None
    deadline = asyncio.get_running_loop().time() + (timeout_ms / 1_000)
    while True:
        record = await _run_command(hc, "get", terminal_id, "--json")
        assert isinstance(record, dict)
        if _is_fast_agent_running(record):
            return None
        state = record.get("state")
        if isinstance(state, str) and state != "live":
            exit_code = record.get("exit_code")
            return f"fast-agent exited early (state={state}, exit_code={exit_code})"
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(0.1)
    return None


async def _focus_herdr(option: LaunchOption, card: SessionCard) -> LaunchOutcome:
    tid = option.terminal_id or card.terminal_id
    if not tid:
        return LaunchOutcome(
            action="focus_herdr",
            status="error",
            message="No Herdr terminal ID available to focus.",
        )

    herdr_app = _herdr_app_binary()
    if herdr_app is not None:
        focus_args = await _probe_herdr_command_args(herdr_app, "pane.focus")
        if focus_args is not None and "terminal" in focus_args:
            try:
                await _run_command(
                    herdr_app,
                    "do",
                    "pane.focus",
                    json.dumps({"terminal": tid}),
                    expect_json=False,
                )
                return LaunchOutcome(
                    action="focus_herdr",
                    status="focused",
                    message=f"Focused live Herdr terminal {tid} for {card.session_id}.",
                    terminal_id=tid,
                )
            except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError):
                pass
        try:
            ls_payload = await _run_command(herdr_app, "ls")
            if isinstance(ls_payload, dict):
                pane_id = _find_pane_for_terminal(ls_payload, tid)
                if pane_id:
                    await _run_command(
                        herdr_app,
                        "do",
                        "pane.focus",
                        json.dumps({"pane": pane_id}),
                        expect_json=False,
                    )
                    return LaunchOutcome(
                        action="focus_herdr",
                        status="focused",
                        message=f"Focused live Herdr pane {pane_id} ({tid}) for {card.session_id}.",
                        terminal_id=tid,
                    )
        except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError):
            pass

    attach_cmd = f"hc attach {tid}"
    return LaunchOutcome(
        action="focus_herdr",
        status="shown",
        message=f"Session {card.session_id} is live in Herdr terminal {tid}. Attach with: {attach_cmd}",
        markdown=(
            f"Session `{card.session_id}` is live in Herdr terminal `{tid}`.\n\n"
            f"```sh\n{attach_cmd}\n```"
        ),
        command=attach_cmd,
        terminal_id=tid,
    )


async def _open_herdr_pane(
    card: SessionCard,
    *,
    config: Mapping[str, object] | None = None,
) -> LaunchOutcome:
    cfg = config or {}
    prefix = cfg.get("launch_prefix")
    launch_prefix = prefix if isinstance(prefix, str) and prefix.strip() else "fast-agent go"
    argv, shell_cmd = build_resume_command(card, launch_prefix=launch_prefix)

    hc = _hc_binary()
    current_tid = os.environ.get("HC_TERMINAL_ID", "").strip()
    if hc is None or not current_tid:
        return LaunchOutcome(
            action="open_herdr_pane",
            status="error",
            message="Herdr is not available in this terminal.",
            markdown=f"Herdr is unavailable. Resume manually:\n\n```sh\n{shell_cmd}\n```",
            command=shell_cmd,
        )

    direction_cfg = cfg.get("direction", "auto")
    direction_str = (
        direction_cfg
        if isinstance(direction_cfg, str) and direction_cfg in ("auto", "right", "down")
        else "auto"
    )
    timeout_cfg = cfg.get("startup_timeout_ms", 3_000)
    startup_timeout_ms = (
        min(max(timeout_cfg, 0), 30_000)
        if isinstance(timeout_cfg, int) and not isinstance(timeout_cfg, bool)
        else 3_000
    )

    try:
        current_record = await _run_command(hc, "get", current_tid, "--json")
        assert isinstance(current_record, dict)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError) as exc:
        return LaunchOutcome(
            action="open_herdr_pane",
            status="error",
            message=f"Could not query herdr-core: {exc}",
            markdown=f"Could not query herdr-core ({exc}). Resume manually:\n\n```sh\n{shell_cmd}\n```",
            command=shell_cmd,
        )

    direction = _auto_direction(current_record) if direction_str == "auto" else direction_str
    herdr_app = _herdr_app_binary()
    current_pane_ctx: _HerdrPaneContext | None = None
    if herdr_app is not None:
        try:
            ls_payload = await _run_command(herdr_app, "ls")
            if isinstance(ls_payload, dict):
                current_pane_ctx = _find_pane_context(ls_payload, current_tid)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError):
            current_pane_ctx = None

    cwd = card.effective_cwd or str(Path.cwd())
    if not Path(cwd).is_dir():
        return LaunchOutcome(
            action="open_herdr_pane",
            status="error",
            message=f"Target directory no longer exists: {cwd}",
            markdown=(
                f"Target directory `{cwd}` no longer exists.\n\n"
                f"Resume manually:\n\n```sh\n{shell_cmd}\n```"
            ),
            command=shell_cmd,
        )

    use_native_open = False
    open_args: set[str] | None = None
    if (
        herdr_app is not None
        and current_pane_ctx is not None
        and _is_local_herdr_context(current_tid, current_pane_ctx)
    ):
        open_args = await _probe_herdr_command_args(herdr_app, "terminal.open")
        if open_args is not None and {"folder", "argv", "place"}.issubset(open_args):
            try:
                status_payload = await _run_command(herdr_app, "status")
            except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError):
                status_payload = None
            use_native_open = _is_origin_focused_model_pane(status_payload, current_pane_ctx)

    new_pane_id: str | None = None
    new_tid: str | None = None
    warnings: list[str] = []

    try:
        if herdr_app is not None and current_pane_ctx is not None:
            title = card.display_title[:60]
            if use_native_open:
                open_payload: dict[str, Any] = {
                    "folder": cwd,
                    "argv": argv,
                    "place": direction,
                }
                if title and open_args is not None and "name" in open_args:
                    open_payload["name"] = title
                opened = await _run_command(
                    herdr_app, "do", "terminal.open", json.dumps(open_payload)
                )
                assert isinstance(opened, dict)
                raw_tid = opened.get("terminal")
                if not isinstance(raw_tid, str) or not raw_tid:
                    raise RuntimeError("herdr-app terminal.open did not return a terminal ID")
                raw_pane = opened.get("pane")
                new_pane_id = raw_pane if isinstance(raw_pane, str) and raw_pane else None
                new_tid = raw_tid
            else:
                split_argv = _pane_split_argv(argv, cwd)
                split_payload = json.dumps(
                    {
                        "direction": direction,
                        "pane": current_pane_ctx.pane_id,
                        "argv": split_argv,
                    }
                )
                split = await _run_command(herdr_app, "do", "pane.split", split_payload)
                assert isinstance(split, dict)
                raw_pane = split.get("pane")
                raw_tid = split.get("terminal")
                if not isinstance(raw_pane, str) or not raw_pane:
                    raise RuntimeError("herdr-app pane.split did not return a pane ID")
                if not isinstance(raw_tid, str) or not raw_tid:
                    raise RuntimeError("herdr-app pane.split did not return a terminal ID")
                new_pane_id = raw_pane
                new_tid = raw_tid

            try:
                await _run_command(
                    hc, "label", new_tid, f"session={card.session_id}", expect_json=False
                )
            except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError) as exc:
                warnings.append(f"label: {exc}")

            if new_pane_id and title:
                try:
                    await _run_command(
                        herdr_app,
                        "do",
                        "pane.rename",
                        json.dumps({"pane": new_pane_id, "name": title}),
                        expect_json=False,
                    )
                except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError) as exc:
                    warnings.append(f"rename: {exc}")
        else:
            labels = _record_labels(current_record)
            run_args = [
                "run",
                "--bg",
                "--no-parent",
                "--keep",
                "--json",
                "--cwd",
                cwd,
                "--label",
                f"session={card.session_id}",
            ]
            if "herdr.space" in labels:
                run_args.extend(["--label", f"herdr.space={labels['herdr.space']}"])
            if "herdr.tab" in labels:
                run_args.extend(["--label", f"herdr.tab={labels['herdr.tab']}"])
            run_args.append("--")
            run_args.extend(argv)

            launched = await _run_command(hc, *run_args)
            assert isinstance(launched, dict)
            raw_tid = launched.get("address")
            if not isinstance(raw_tid, str) or not raw_tid:
                raise RuntimeError("hc run did not return a terminal address")
            new_tid = raw_tid

        try:
            startup_warn = await _confirm_startup(hc, new_tid, timeout_ms=startup_timeout_ms)
            if startup_warn:
                warnings.append(startup_warn)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError) as exc:
            warnings.append(f"startup: {exc}")
    except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError) as exc:
        return LaunchOutcome(
            action="open_herdr_pane",
            status="error",
            message=f"Could not open Herdr pane for {card.session_id}: {exc}",
            markdown=(
                f"Could not open Herdr pane for `{card.session_id}`: {exc}\n\n"
                f"Resume manually:\n\n```sh\n{shell_cmd}\n```"
            ),
            command=shell_cmd,
        )

    loc = (
        f"Herdr pane `{new_pane_id}` (`{new_tid}`)"
        if new_pane_id
        else f"Herdr terminal `{new_tid}`"
    )
    warn_str = f" Warnings: {'; '.join(warnings)}" if warnings else ""
    return LaunchOutcome(
        action="open_herdr_pane",
        status="opened",
        message=f"Opened session {card.session_id} in {loc} at {card.pretty_path}.{warn_str}",
        markdown=f"Opened session `{card.session_id}` in {loc} at `{card.pretty_path}`.{warn_str}",
        command=shell_cmd,
        terminal_id=new_tid,
    )


async def _open_tmux_window(
    card: SessionCard,
    *,
    config: Mapping[str, object] | None = None,
) -> LaunchOutcome:
    cfg = config or {}
    prefix = cfg.get("launch_prefix")
    launch_prefix = prefix if isinstance(prefix, str) and prefix.strip() else "fast-agent go"
    argv, shell_cmd = build_resume_command(card, launch_prefix=launch_prefix)

    tmux = _tmux_binary()
    if tmux is None or not os.environ.get("TMUX", "").strip():
        return LaunchOutcome(
            action="open_tmux_window",
            status="error",
            message="tmux is not available in this terminal.",
            markdown=f"tmux is unavailable. Resume manually:\n\n```sh\n{shell_cmd}\n```",
            command=shell_cmd,
        )

    cwd = card.effective_cwd or str(Path.cwd())
    if not Path(cwd).is_dir():
        return LaunchOutcome(
            action="open_tmux_window",
            status="error",
            message=f"Target directory no longer exists: {cwd}",
            markdown=(
                f"Target directory `{cwd}` no longer exists.\n\n"
                f"Resume manually:\n\n```sh\n{shell_cmd}\n```"
            ),
            command=shell_cmd,
        )
    try:
        await _run_command(tmux, "new-window", "-c", cwd, "--", *argv, expect_json=False)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, TypeError) as exc:
        return LaunchOutcome(
            action="open_tmux_window",
            status="error",
            message=f"Could not open tmux window: {exc}",
            markdown=f"Could not open tmux window ({exc}). Resume manually:\n\n```sh\n{shell_cmd}\n```",
            command=shell_cmd,
        )

    return LaunchOutcome(
        action="open_tmux_window",
        status="opened",
        message=f"Opened session {card.session_id} in a new tmux window at {card.pretty_path}.",
        markdown=f"Opened session `{card.session_id}` in a new tmux window at `{card.pretty_path}`.",
        command=shell_cmd,
    )


async def execute_launch_option(
    option: LaunchOption,
    card: SessionCard,
    *,
    config: Mapping[str, object] | None = None,
) -> LaunchOutcome:
    """Execute the chosen ``LaunchOption`` for ``card``."""
    cfg = config or {}
    prefix = cfg.get("launch_prefix")
    launch_prefix = prefix if isinstance(prefix, str) and prefix.strip() else "fast-agent go"
    _, shell_cmd = build_resume_command(card, launch_prefix=launch_prefix)

    if option.action == "noop_current":
        return LaunchOutcome(
            action="noop_current",
            status="noop",
            message=f"Already in session {card.session_id}.",
        )

    if option.action == "prefill_resume":
        resume_cmd = f"/resume {card.session_id}"
        return LaunchOutcome(
            action="prefill_resume",
            status="prefill",
            message=f"Ready to resume {card.session_id}. Press Enter to run {resume_cmd}.",
            buffer_prefill=resume_cmd,
            command=resume_cmd,
        )

    if option.action == "insert_reference":
        ref = f"Session `{card.session_id}` ({card.pretty_path}): {card.display_title}"
        return LaunchOutcome(
            action="insert_reference",
            status="prefill",
            message=f"Inserted reference to {card.session_id}.",
            buffer_prefill=ref,
        )

    if option.action == "show_summary":
        return LaunchOutcome(
            action="show_summary",
            status="shown",
            message=f"Showing summary for {card.session_id}.",
            command=shell_cmd,
        )

    if option.action == "copy_command":
        copied = emit_osc52_clipboard(shell_cmd)
        note = "Copied to clipboard (OSC 52)." if copied else "Run in a shell:"
        return LaunchOutcome(
            action="copy_command",
            status="copied",
            message=f"{note}\n{shell_cmd}",
            markdown=f"{note}\n\n```sh\n{shell_cmd}\n```",
            command=shell_cmd,
        )

    if option.action == "focus_herdr":
        return await _focus_herdr(option, card)

    if option.action == "open_herdr_pane":
        return await _open_herdr_pane(card, config=config)

    if option.action == "open_tmux_window":
        return await _open_tmux_window(card, config=config)

    return LaunchOutcome(
        action=option.action,
        status="error",
        message=f"Unsupported action: {option.action}",
    )


def _canonical_session_dir_matches(manager: Any, card: SessionCard, sdir: Path) -> bool:
    """Verify that ``sdir`` is the canonical ``base_dir / session_id`` managed by ``manager``."""
    if card.parent_uid is not None or not card.session_id:
        return False
    try:
        expected = (Path(manager.base_dir) / card.session_id).resolve()
        return sdir.resolve() == expected
    except OSError:
        return False


def toggle_session_pin(
    card: SessionCard,
    *,
    new_pinned: bool,
    store: Any = None,
    active_session_manager: Any = None,
) -> tuple[bool, str]:
    """Persist a session's pinned state through the host SessionManager and FinderStore."""
    sdir = Path(card.session_dir)
    if card.state == "pruned" or not sdir.is_dir():
        return False, "Pruned session — directory no longer exists on disk."
    if card.parent_uid is not None:
        return False, "Child subagent sessions cannot be pinned directly."

    try:
        from fast_agent.session.locking import SessionBusyError
        from fast_agent.session.session_manager import SessionManager
    except ImportError:
        return False, "fast-agent session runtime unavailable."

    handled_by_active = False
    if active_session_manager is not None:
        curr = getattr(active_session_manager, "current_session", None)
        curr_dir = getattr(curr, "directory", None) if curr is not None else None
        curr_info = getattr(curr, "info", None) if curr is not None else None
        curr_name = getattr(curr, "session_id", None) or getattr(curr_info, "name", None)
        if (
            curr is not None
            and curr_dir is not None
            and curr_name == card.session_id
            and _paths_equal(str(curr_dir), str(sdir))
            and _canonical_session_dir_matches(active_session_manager, card, sdir)
        ):
            try:
                curr.set_pinned(new_pinned)
                handled_by_active = True
            except Exception as exc:
                return False, f"Failed to update pin: {exc}"

    if not handled_by_active:
        ws_cwd = Path(card.workspace_dir or card.cwd or Path(card.home_dir).parent)
        try:
            manager = SessionManager(
                cwd=ws_cwd,
                home_override=Path(card.home_dir),
                respect_env_override=False,
                surface="session-finder",
            )
        except Exception as exc:
            return False, f"Failed to open session store: {exc}"
        try:
            if not _canonical_session_dir_matches(manager, card, sdir):
                return False, "Non-canonical session directory — inspection only."
            if hasattr(manager, "patch_unowned"):
                def _pin(snapshot: Any) -> None:
                    snapshot.metadata.pinned = new_pinned

                if manager.patch_unowned(sdir, _pin) is None:
                    return False, "Session metadata not found."
            else:  # Legacy fast-agent, before the leased session API.
                sess = manager.get_session(card.session_id)
                if sess is None:
                    return False, "Session metadata not found."
                sess.set_pinned(new_pinned)
        except SessionBusyError:
            return False, "Session is active in another terminal — pin from that session."
        except Exception as exc:
            return False, f"Failed to update pin: {exc}"
        finally:
            manager.close()

    if store is not None:
        from . import scanner

        new_fp = scanner.compute_session_fingerprint(sdir)
        store.set_session_pinned(card.uid, new_pinned, fingerprint=new_fp)

    label = "Pinned ★" if new_pinned else "Unpinned"
    return True, f"{label}: {card.session_id}"


def delete_or_prune_session(
    card: SessionCard,
    *,
    store: Any,
    current_home: str | None = None,
    current_session_id: str | None = None,
) -> Literal["deleted", "purged", "busy", "pinned", "error"]:
    """Delete a canonical session via host SessionManager, or purge a pruned ghost from FinderStore."""
    if (
        current_home
        and current_session_id
        and card.session_id == current_session_id
        and _paths_equal(card.home_dir, current_home)
    ):
        return "busy"

    sdir = Path(card.session_dir)
    if card.state == "pruned" or not sdir.exists():
        store.delete_sessions([card.uid])
        return "purged"
    if card.parent_uid is not None:
        return "error"

    try:
        from fast_agent.session.session_manager import SessionManager, is_session_pinned
    except ImportError:
        return "error"

    ws_cwd = Path(card.workspace_dir or card.cwd or Path(card.home_dir).parent)
    try:
        manager = SessionManager(
            cwd=ws_cwd,
            home_override=Path(card.home_dir),
            respect_env_override=False,
            surface="session-finder",
        )
    except Exception:
        return "error"

    try:
        if not _canonical_session_dir_matches(manager, card, sdir):
            return "error"
        delete = manager.delete_session_result
        if "protect_pinned" in inspect.signature(delete).parameters:
            res = delete(card.session_id, protect_pinned=True)
        else:
            # Older hosts only support a separate pin check before deletion.
            pinned = False
            if (sdir / "session.json").exists():
                if hasattr(manager, "read_session"):
                    target = manager.read_session(sdir)
                else:
                    sess = manager.get_session(card.session_id)
                    target = sess.info if sess else None
                if target is None:
                    return "error"
                pinned = is_session_pinned(target)
            res = None if pinned else delete(card.session_id)
        if res is None or res.status == "pinned":
            if store is not None:
                # Refresh the indexed pin, but leave the fingerprint for a full scan.
                store.set_session_pinned(card.uid, True)
            return "pinned"
    except Exception:
        return "error"
    finally:
        manager.close()

    if res.deleted or (res.status == "not_found" and not sdir.exists()):
        store.delete_sessions([card.uid])
        return "deleted"
    if res.status == "busy":
        return "busy"
    return "error"
