"""Defensive multi-schema session scanner and directory sweeper."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import stat as stat_module
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .models import (
    DEFAULT_MACHINE,
    HomeRecord,
    IndexedSessionBundle,
    SessionCard,
    SessionKind,
    SessionTextPayload,
    SweepProgress,
    SweepStats,
    read_git_info,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping, Sequence

    from .store import FinderStore

PRUNED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".cache",
        ".cargo",
        ".tox",
        ".nox",
        ".locks",
        ".staging",
        "children",
        "site-packages",
        "archived-worktrees",
        "worktrees",
        "vendor",
        "third_party",
        ".next",
        ".turbo",
        "coverage",
        "htmlcov",
        "testdata",
        "fixtures",
        ".mergeability",
    }
)

_TEST_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        "tests",
        "test",
        "site-packages",
        "node_modules",
        "archived-worktrees",
    }
)

_FAST_AGENT_DIR = ".fast-agent"
_SESSIONS_DIR = "sessions"
_SESSION_FILE = "session.json"
_HISTORY_PREFIX = "history_"
_COMPACTED_PREFIX = "compacted_"
_HISTORY_SUFFIX = ".json"
_HISTORY_PREVIOUS_SUFFIX = "_previous.json"

_MAX_HISTORY_BYTES = 16 * 1024 * 1024  # 16 MB ceiling for top-level human sessions
_MAX_COMPACTED_BYTES = 8 * 1024 * 1024  # 8 MB cap per compacted_*.json file
_PROMPTS_FTS_BUDGET = 24_000
_REPLIES_FTS_BUDGET = 24_000
_PROGRESS_INTERVAL_S = 0.1

_HC_WRAPPER_RE = re.compile(r"^\s*<hc(?:\s+[^>]*)?>\s*(.*?)\s*</hc>\s*$", re.DOTALL)
_HC_PREFIX_RE = re.compile(r"^\s*<hc(?:\s+[^>]*)?>\s*", re.IGNORECASE)
_HC_SUFFIX_RE = re.compile(r"\s*</hc>\s*$", re.IGNORECASE)
_HC_BARE_NOTICE_RE = re.compile(r"^\s*<hc\s*>", re.IGNORECASE)
_HC_PEER_RE = re.compile(r"^\s*<hc\s+[^>]*\bfrom\s*=", re.IGNORECASE)
_C0_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_READ_TMP_BRIEF_RE = re.compile(r"^\s*Read\s+/tmp/\S+", re.IGNORECASE)
_PATH_TOKEN_RE = re.compile(r"(?:~|\.{1,2})?/[^\s'\"`;|&<>()]+|[\w.-]+/[\w./-]+")

_COMPACTED_HISTORY_PREFIX = "[COMPACTED HISTORY]"
_MCP_EVENT_PREFIX = "MCP event notifications from subscribed servers follow"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _is_regular_non_symlink(path: Path) -> os.stat_result | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat_module.S_ISREG(st.st_mode):
        return None
    return st


def _parse_iso_ms(value: object) -> int:
    if not isinstance(value, str) or not value.strip():
        return 0
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return 0
    # Naive ISO timestamps from fast-agent are local wall-clock time;
    # datetime.timestamp() interprets naive datetimes in the local timezone.
    return int(dt.timestamp() * 1000)


def _clean_whitespace(text: str, limit: int = 0) -> str:
    no_ctrl = _C0_CONTROL_RE.sub("", text)
    collapsed = " ".join(no_ctrl.split())
    if limit > 0 and len(collapsed) > limit:
        return f"{collapsed[: limit - 1]}…"
    return collapsed


def _strip_hc_tags(text: str) -> str:
    stripped = text.strip()
    match = _HC_WRAPPER_RE.match(stripped)
    if match:
        return match.group(1).strip()
    cleaned = _HC_PREFIX_RE.sub("", stripped)
    cleaned = _HC_SUFFIX_RE.sub("", cleaned)
    return cleaned.strip()


def _is_compacted_history_message(raw_text: str) -> bool:
    return raw_text.lstrip().startswith(_COMPACTED_HISTORY_PREFIX)


def _is_synthetic_user_message(raw_text: str) -> bool:
    stripped = raw_text.lstrip()
    if not stripped:
        return True
    if stripped.startswith(_COMPACTED_HISTORY_PREFIX):
        return True
    if stripped.startswith(_MCP_EVENT_PREFIX):
        return True
    if _HC_BARE_NOTICE_RE.match(stripped):
        return True
    return False


def _is_worker_prompt(raw_text: str) -> bool:
    stripped = raw_text.lstrip()
    if not stripped:
        return False
    if _HC_PEER_RE.match(stripped):
        return True
    return bool(_READ_TMP_BRIEF_RE.match(stripped))


def _is_test_path(path_str: str) -> bool:
    if not path_str:
        return False
    if path_str == "/tmp" or path_str.startswith(("/tmp/", "/var/tmp/")):
        return True
    parts = {part.casefold() for part in Path(path_str).parts}
    return bool(parts & _TEST_PATH_SEGMENTS)


def _active_history_files(session_dir: Path) -> list[tuple[Path, os.stat_result]]:
    files: list[tuple[Path, os.stat_result]] = []
    try:
        with os.scandir(session_dir) as it:
            entries = list(it)
    except OSError:
        return files

    for entry in sorted(entries, key=lambda e: e.name):
        name = entry.name
        if (
            not name.startswith(_HISTORY_PREFIX)
            or not name.endswith(_HISTORY_SUFFIX)
            or name.endswith(_HISTORY_PREVIOUS_SUFFIX)
        ):
            continue
        p = Path(entry.path)
        st = _is_regular_non_symlink(p)
        if st is not None:
            files.append((p, st))
    return files


def _compacted_history_files(session_dir: Path) -> list[tuple[Path, os.stat_result]]:
    files: list[tuple[Path, os.stat_result]] = []
    try:
        with os.scandir(session_dir) as it:
            entries = list(it)
    except OSError:
        return files

    for entry in sorted(entries, key=lambda e: e.name):
        name = entry.name
        if not name.startswith(_COMPACTED_PREFIX) or not name.endswith(_HISTORY_SUFFIX):
            continue
        p = Path(entry.path)
        st = _is_regular_non_symlink(p)
        if st is not None:
            files.append((p, st))
    return files


def compute_session_fingerprint(session_dir: Path) -> str | None:
    """Compute a fast stat-based fingerprint of ``session.json`` and active histories."""
    session_json = session_dir / _SESSION_FILE
    st = _is_regular_non_symlink(session_json)
    if st is None:
        return None

    hasher = hashlib.sha256()
    hasher.update(f"{_SESSION_FILE}:{st.st_mtime_ns}:{st.st_size}\n".encode())
    for hist_path, hist_st in _active_history_files(session_dir):
        hasher.update(f"{hist_path.name}:{hist_st.st_mtime_ns}:{hist_st.st_size}\n".encode())
    return hasher.hexdigest()[:32]


def _make_uid(machine: str, resolved_session_dir: str, session_id: str) -> str:
    digest = hashlib.sha1(f"{machine}:{resolved_session_dir}".encode()).hexdigest()[:12]
    return f"{machine}:{digest}:{session_id}"


def _infer_home_and_workspace(
    session_dir: Path,
    home_dir: Path | None,
    workspace_dir: Path | None,
) -> tuple[Path, Path]:
    resolved_session = session_dir.resolve()
    resolved_home = home_dir.resolve() if home_dir is not None else None
    if resolved_home is None:
        for parent in resolved_session.parents:
            if parent.name == _SESSIONS_DIR:
                resolved_home = parent.parent
                break
    if resolved_home is None:
        resolved_home = resolved_session.parent

    if workspace_dir is not None:
        resolved_ws = workspace_dir.resolve()
    elif resolved_home.name == _FAST_AGENT_DIR:
        resolved_ws = resolved_home.parent
    else:
        resolved_ws = resolved_home
    return resolved_home, resolved_ws


def _extract_text_from_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in (None, "text") and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "\n".join(part for part in parts if part)


def _normalize_touched_path(raw: str, *, repo_root: str, cwd: str) -> str:
    cleaned = raw.strip().strip("'\"`")
    if not cleaned or len(cleaned) > 240:
        return ""
    if cleaned.startswith(("http://", "https://", "-", "--")):
        return ""
    for base in (repo_root, cwd):
        if base:
            norm_base = base.rstrip("/") + "/"
            if cleaned.startswith(norm_base):
                rel = cleaned[len(norm_base) :]
                if rel:
                    return rel
    if "/" in cleaned:
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) >= 2:
            return "/".join(parts[-2:])
        return parts[-1] if parts else ""
    return cleaned


def _extract_tool_paths(
    arguments: object,
    *,
    repo_root: str,
    cwd: str,
    out: list[str],
    seen: set[str],
) -> None:
    if not isinstance(arguments, dict) or len(out) >= 8:
        return
    for key in ("path", "file_path", "filepath", "target_path", "cwd", "working_directory"):
        val = arguments.get(key)
        if isinstance(val, str) and val.strip():
            norm = _normalize_touched_path(val, repo_root=repo_root, cwd=cwd)
            if norm and norm not in seen:
                seen.add(norm)
                out.append(norm)
                if len(out) >= 8:
                    return
    cmd = arguments.get("command")
    if isinstance(cmd, str) and cmd.strip() and len(out) < 8:
        for match in _PATH_TOKEN_RE.findall(cmd):
            if match.startswith(("/dev/", "/proc/")):
                continue
            norm = _normalize_touched_path(match, repo_root=repo_root, cwd=cwd)
            if norm and norm not in seen and ("." in norm or "/" in norm):
                seen.add(norm)
                out.append(norm)
                if len(out) >= 8:
                    return


def _extract_tool_calls(msg: Mapping[str, Any]) -> list[tuple[str, object]]:
    calls: list[tuple[str, object]] = []
    raw_calls = msg.get("tool_calls")
    if isinstance(raw_calls, dict):
        for entry in raw_calls.values():
            if not isinstance(entry, dict):
                continue
            params = entry.get("params") if isinstance(entry.get("params"), dict) else entry
            name = params.get("name")
            if isinstance(name, str) and name:
                calls.append((name, params.get("arguments")))
    elif isinstance(raw_calls, list):
        for entry in raw_calls:
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function") if isinstance(entry.get("function"), dict) else entry
            name = fn.get("name")
            if isinstance(name, str) and name:
                calls.append((name, fn.get("arguments")))
    return calls


def _parse_history_files(
    history_files: Sequence[tuple[Path, os.stat_result]],
    *,
    repo_root: str,
    cwd: str,
    max_bytes: int = _MAX_HISTORY_BYTES,
    compacted_files: Sequence[tuple[Path, os.stat_result]] = (),
) -> dict[str, Any]:
    raw_user_prompts: list[str] = []
    clean_user_prompts: list[str] = []
    assistant_replies: list[str] = []
    tool_counts: Counter[str] = Counter()
    files_touched: list[str] = []
    files_seen: set[str] = set()
    skipped_large = False

    # Lightly scan compacted_*.json first so pre-compaction prompts and turn counts are preserved.
    for comp_path, comp_st in compacted_files:
        if comp_st.st_size > min(max_bytes, _MAX_COMPACTED_BYTES):
            continue
        try:
            payload = json.loads(comp_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        messages = payload.get("messages") if isinstance(payload, dict) else payload
        if not isinstance(messages, list):
            continue
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            if msg.get("is_template") or msg.get("tool_results"):
                continue
            raw_text = _extract_text_from_content(msg.get("content"))
            if not raw_text.strip():
                continue
            if _is_synthetic_user_message(raw_text):
                continue
            raw_user_prompts.append(raw_text)
            cleaned = _clean_whitespace(_strip_hc_tags(raw_text))
            if cleaned:
                clean_user_prompts.append(cleaned)

    for hist_path, hist_st in history_files:
        if hist_st.st_size > max_bytes:
            skipped_large = True
            continue
        try:
            payload = json.loads(hist_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue

        messages = payload.get("messages") if isinstance(payload, dict) else payload
        if not isinstance(messages, list):
            continue

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "user":
                if msg.get("is_template") or msg.get("tool_results"):
                    continue
                raw_text = _extract_text_from_content(msg.get("content"))
                if not raw_text.strip():
                    continue
                if _is_compacted_history_message(raw_text):
                    # Keep compacted context searchable at lower weight (replies_text)
                    # without hijacking first_prompt / last_prompt / user_turns.
                    cleaned_compacted = _clean_whitespace(raw_text)
                    if cleaned_compacted:
                        assistant_replies.append(cleaned_compacted)
                    continue
                if _is_synthetic_user_message(raw_text):
                    continue
                raw_user_prompts.append(raw_text)
                cleaned = _clean_whitespace(_strip_hc_tags(raw_text))
                if cleaned:
                    clean_user_prompts.append(cleaned)
            elif role == "assistant":
                reply_text = _extract_text_from_content(msg.get("content"))
                if reply_text.strip():
                    assistant_replies.append(_clean_whitespace(reply_text))
                for tool_name, tool_args in _extract_tool_calls(msg):
                    tool_counts[tool_name] += 1
                    _extract_tool_paths(
                        tool_args,
                        repo_root=repo_root,
                        cwd=cwd,
                        out=files_touched,
                        seen=files_seen,
                    )

    tools_used = ", ".join(f"{name} ×{count}" for name, count in tool_counts.most_common(5))
    return {
        "raw_user_prompts": raw_user_prompts,
        "clean_user_prompts": clean_user_prompts,
        "assistant_replies": assistant_replies,
        "tools_used": tools_used,
        "files_touched": ", ".join(files_touched[:8]),
        "skipped_large": skipped_large,
    }


def _classify_session(
    *,
    pinned: bool,
    title: str,
    parent_uid: str | None,
    session_dir: Path,
    has_child_link: bool,
    raw_first_prompt: str,
    user_turns: int,
    first_user_preview: str,
    effective_cwd: str,
    workspace_dir: str,
    model: str,
    models_list: Sequence[str],
    skipped_large: bool,
) -> SessionKind:
    # 1. Pinned or explicitly titled -> human
    if pinned or bool(title.strip()):
        return "human"
    # 2. Child session
    if parent_uid or "children" in session_dir.parts or has_child_link:
        return "child"
    # 3. Worker prompt (<hc ...> or Read /tmp/ brief)
    if _is_worker_prompt(raw_first_prompt) or _is_worker_prompt(first_user_preview):
        return "worker"
    # 4. Empty session (0 human/user text messages and no preview)
    if user_turns == 0 and not first_user_preview.strip() and not skipped_large:
        return "empty"
    # 5. Test / fixture session
    model_names = {m.casefold() for m in (model, *models_list) if m}
    if (
        "passthrough" in model_names
        or _is_test_path(effective_cwd)
        or _is_test_path(workspace_dir)
    ):
        return "test"
    # 6. Default human
    return "human"


def parse_session_dir(
    session_dir: Path,
    *,
    home_dir: Path | None = None,
    workspace_dir: Path | None = None,
    parent_uid: str | None = None,
    machine: str = DEFAULT_MACHINE,
    git_cache: dict[str, tuple[str, str]] | None = None,
) -> IndexedSessionBundle | None:
    """Parse one session directory into an ``IndexedSessionBundle``."""
    session_json_path = session_dir / _SESSION_FILE
    st = _is_regular_non_symlink(session_json_path)
    if st is None:
        return None

    try:
        data = json.loads(session_json_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    resolved_session_dir = session_dir.resolve()
    resolved_home, resolved_ws = _infer_home_and_workspace(
        resolved_session_dir, home_dir, workspace_dir
    )
    home_str = str(resolved_home)
    ws_str = str(resolved_ws)
    session_dir_str = str(resolved_session_dir)

    raw_schema = data.get("schema_version")
    source_schema = int(raw_schema) if isinstance(raw_schema, int) else 0

    raw_sid = data.get("session_id") or data.get("name") or resolved_session_dir.name
    session_id = str(raw_sid)
    uid = _make_uid(machine, session_dir_str, session_id)

    mtime_ms = int(st.st_mtime * 1000)
    created_ms = _parse_iso_ms(data.get("created_at")) or mtime_ms
    last_activity_ms = _parse_iso_ms(data.get("last_activity")) or created_ms

    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    cont = data.get("continuation") if isinstance(data.get("continuation"), dict) else {}
    analysis = data.get("analysis") if isinstance(data.get("analysis"), dict) else {}
    execution = data.get("execution") if isinstance(data.get("execution"), dict) else {}

    title = str(meta.get("title") or "").strip()
    label = str(meta.get("label") or "").strip()
    first_user_preview = str(meta.get("first_user_preview") or "").strip()
    last_user_prompt_meta = str(meta.get("last_user_prompt") or "").strip()
    pinned = meta.get("pinned") is True

    cwd = str(cont.get("cwd") or meta.get("cwd") or "").strip()
    effective_cwd = cwd or ws_str

    # Git metadata (nested continuation.git.current/started or legacy metadata.git)
    git_obj = cont.get("git") if isinstance(cont.get("git"), dict) else meta.get("git")
    git_snap: dict[str, Any] = {}
    if isinstance(git_obj, dict):
        if isinstance(git_obj.get("current"), dict):
            git_snap = git_obj["current"]
        elif isinstance(git_obj.get("started"), dict):
            git_snap = git_obj["started"]
        else:
            git_snap = git_obj
    repo_root = str(git_snap.get("repository_root") or "").strip()
    git_branch = str(git_snap.get("branch") or "").strip()
    github_repo = str(git_snap.get("github_repository") or "").strip()
    if (not repo_root or not git_branch) and effective_cwd:
        if git_cache is not None and effective_cwd in git_cache:
            detected_root, detected_branch = git_cache[effective_cwd]
        else:
            detected_root, detected_branch = read_git_info(effective_cwd)
            if git_cache is not None:
                git_cache[effective_cwd] = (detected_root, detected_branch)
        if not repo_root and detected_root:
            repo_root = detected_root
        if not git_branch and detected_branch:
            git_branch = detected_branch

    # Lineage
    lineage = cont.get("lineage") if isinstance(cont.get("lineage"), dict) else {}
    raw_fork = lineage.get("forked_from") or meta.get("forked_from")
    forked_from = str(raw_fork).strip() if isinstance(raw_fork, str) and raw_fork.strip() else None
    raw_acp = lineage.get("acp_session_id") or meta.get("acp_session_id")
    acp_session_id = str(raw_acp).strip() if isinstance(raw_acp, str) and raw_acp.strip() else None

    # Agents & models
    active_agent = str(cont.get("active_agent") or meta.get("agent_name") or "").strip()
    agents_dict = cont.get("agents") if isinstance(cont.get("agents"), dict) else {}
    models_seen: list[str] = []
    shell_enabled = False

    def _add_model(val: object) -> None:
        if isinstance(val, str) and val.strip():
            cleaned = val.strip()
            if cleaned not in models_seen:
                models_seen.append(cleaned)

    active_model = ""
    if active_agent and isinstance(agents_dict.get(active_agent), dict):
        active_info = agents_dict[active_agent]
        active_model = str(active_info.get("model") or active_info.get("model_spec") or "").strip()
        if active_info.get("shell_enabled") is True:
            shell_enabled = True
        _add_model(active_model)

    for agent_info in agents_dict.values():
        if not isinstance(agent_info, dict):
            continue
        _add_model(agent_info.get("model") or agent_info.get("model_spec"))

    usage_summary = (
        analysis.get("usage_summary") if isinstance(analysis.get("usage_summary"), dict) else {}
    )
    _add_model(usage_summary.get("model"))
    _add_model(meta.get("model"))

    model = active_model or (models_seen[0] if models_seen else "")
    models_csv = ", ".join(models_seen)

    total_tokens = int(usage_summary.get("total_tokens") or 0)
    raw_cost = usage_summary.get("cost_usd")
    cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else None

    # Execution metadata
    resumable = execution.get("resumable") is not False
    has_child_link = isinstance(execution.get("child_link"), dict) and bool(execution["child_link"])
    term_attach = (
        execution.get("terminal_attachment")
        if isinstance(execution.get("terminal_attachment"), dict)
        else {}
    )
    raw_tid = term_attach.get("terminal_id")
    terminal_id = str(raw_tid).strip() if isinstance(raw_tid, str) and raw_tid.strip() else None
    terminal_active = bool(terminal_id and term_attach.get("active") is True)

    # Check if this is clearly a test fixture before parsing potentially huge histories
    is_probable_test = (
        not pinned
        and not title
        and (
            "passthrough" in {m.casefold() for m in models_seen}
            or _is_test_path(effective_cwd)
            or _is_test_path(ws_str)
        )
    )

    history_files = _active_history_files(resolved_session_dir)
    if is_probable_test:
        hist_info: dict[str, Any] = {
            "raw_user_prompts": [first_user_preview] if first_user_preview else [],
            "clean_user_prompts": [_clean_whitespace(_strip_hc_tags(first_user_preview))]
            if first_user_preview
            else [],
            "assistant_replies": [],
            "tools_used": "",
            "files_touched": "",
            "skipped_large": False,
        }
    else:
        is_child_session = bool(
            parent_uid or "children" in resolved_session_dir.parts or has_child_link
        )
        compacted_files = (
            () if is_child_session else _compacted_history_files(resolved_session_dir)
        )
        hist_info = _parse_history_files(
            history_files,
            repo_root=repo_root,
            cwd=effective_cwd,
            max_bytes=512 * 1024 if is_child_session else _MAX_HISTORY_BYTES,
            compacted_files=compacted_files,
        )

    raw_user_prompts: list[str] = hist_info["raw_user_prompts"]
    clean_user_prompts: list[str] = hist_info["clean_user_prompts"]
    assistant_replies: list[str] = hist_info["assistant_replies"]
    skipped_large: bool = bool(hist_info["skipped_large"])

    raw_first_prompt = raw_user_prompts[0] if raw_user_prompts else first_user_preview
    user_turns = len(clean_user_prompts)
    if user_turns == 0 and skipped_large and first_user_preview:
        user_turns = 1

    kind = _classify_session(
        pinned=pinned,
        title=title,
        parent_uid=parent_uid,
        session_dir=resolved_session_dir,
        has_child_link=has_child_link,
        raw_first_prompt=raw_first_prompt,
        user_turns=user_turns,
        first_user_preview=first_user_preview,
        effective_cwd=effective_cwd,
        workspace_dir=ws_str,
        model=model,
        models_list=models_seen,
        skipped_large=skipped_large,
    )

    clean_meta_preview = (
        _clean_whitespace(_strip_hc_tags(first_user_preview), 240)
        if first_user_preview and not _is_synthetic_user_message(first_user_preview)
        else ""
    )
    first_prompt = (
        clean_meta_preview
        if clean_meta_preview
        else (_clean_whitespace(clean_user_prompts[0], 240) if clean_user_prompts else "")
    )
    last_prompt = (
        _clean_whitespace(clean_user_prompts[-1], 240)
        if clean_user_prompts
        else _clean_whitespace(_strip_hc_tags(last_user_prompt_meta or first_user_preview), 240)
    )
    last_reply = _clean_whitespace(assistant_replies[-1], 320) if assistant_replies else ""
    prompts_preview = tuple(
        _clean_whitespace(p, 160) for p in clean_user_prompts[:6] if p.strip()
    )
    if not prompts_preview and first_prompt:
        prompts_preview = (first_prompt[:160],)

    fingerprint = compute_session_fingerprint(resolved_session_dir) or ""
    indexed_ms = _now_ms()

    card = SessionCard(
        uid=uid,
        session_id=session_id,
        home_dir=home_str,
        workspace_dir=ws_str,
        session_dir=session_dir_str,
        machine=machine,
        parent_uid=parent_uid,
        kind=kind,
        state="present",
        cwd=cwd,
        repo_root=repo_root,
        git_branch=git_branch,
        github_repo=github_repo,
        title=title,
        label=label,
        first_prompt=first_prompt,
        last_prompt=last_prompt,
        last_reply=last_reply,
        prompts_preview=prompts_preview,
        active_agent=active_agent,
        model=model,
        models=models_csv,
        shell_enabled=shell_enabled,
        user_turns=user_turns,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
        created_ms=created_ms,
        last_activity_ms=last_activity_ms,
        pinned=pinned,
        forked_from=forked_from,
        acp_session_id=acp_session_id,
        resumable=resumable,
        terminal_id=terminal_id,
        terminal_active=terminal_active,
        tools_used=hist_info["tools_used"],
        files_touched=hist_info["files_touched"],
        worker_count=0,
        fingerprint=fingerprint,
        indexed_ms=indexed_ms,
        source_schema=source_schema,
    )

    title_text = " ".join(part for part in (title, label, session_id) if part)
    prompts_joined = "\n".join(clean_user_prompts) if clean_user_prompts else first_prompt
    replies_joined = "\n".join(assistant_replies)
    place_text = " ".join(
        part
        for part in (
            effective_cwd,
            card.short_dir,
            git_branch,
            github_repo,
            active_agent,
            model,
            models_csv,
            hist_info["tools_used"],
            hist_info["files_touched"],
        )
        if part
    )
    text_payload = SessionTextPayload(
        uid=uid,
        title_text=title_text,
        prompts_text=prompts_joined[:_PROMPTS_FTS_BUDGET],
        replies_text=replies_joined[:_REPLIES_FTS_BUDGET],
        place_text=place_text,
    )
    return IndexedSessionBundle(card=card, text=text_payload)


def index_single_session(
    store: FinderStore,
    session_dir: Path,
    *,
    home_dir: Path | None = None,
    workspace_dir: Path | None = None,
    source: str = "hook",
    machine: str = DEFAULT_MACHINE,
) -> SessionCard | None:
    """Index or refresh a single session directory immediately."""
    bundle = parse_session_dir(
        session_dir,
        home_dir=home_dir,
        workspace_dir=workspace_dir,
        machine=machine,
    )
    if bundle is None:
        return None
    now = _now_ms()
    home_rec = HomeRecord(
        home_dir=bundle.card.home_dir,
        workspace_dir=bundle.card.workspace_dir,
        machine=machine,
        hidden=False,
        source=source,
        first_seen_ms=now,
        last_scan_ms=now,
    )
    store.upsert_bundles([bundle], home=home_rec)
    return bundle.card


def _read_session_id_fast(session_dir: Path) -> str:
    try:
        data = json.loads((session_dir / _SESSION_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            raw = data.get("session_id") or data.get("name")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return session_dir.name


def scan_home(
    store: FinderStore,
    home_dir: Path,
    *,
    workspace_dir: Path | None = None,
    source: str = "current",
    machine: str = DEFAULT_MACHINE,
    dry_run: bool = False,
    git_cache: dict[str, tuple[str, str]] | None = None,
) -> SweepStats:
    """Scan one ``.fast-agent`` home directory (including ``children/`` subdirs)."""
    started = time.monotonic()
    resolved_home = home_dir.resolve()
    resolved_ws = (
        workspace_dir.resolve()
        if workspace_dir is not None
        else (resolved_home.parent if resolved_home.name == _FAST_AGENT_DIR else resolved_home)
    )
    home_str = str(resolved_home)
    ws_str = str(resolved_ws)
    sessions_dir = resolved_home / _SESSIONS_DIR

    stats = SweepStats(roots=(home_str,), homes_found=1, dry_run=dry_run)
    if not sessions_dir.is_dir() or sessions_dir.is_symlink():
        stats.elapsed_ms = int((time.monotonic() - started) * 1000)
        return stats

    known_fps = store.get_fingerprints_for_home(home_str, machine=machine)
    seen_dirs: set[str] = set()
    bundles_to_upsert: list[IndexedSessionBundle] = []

    try:
        with os.scandir(sessions_dir) as it:
            top_entries = sorted(it, key=lambda e: e.name)
    except OSError:
        stats.elapsed_ms = int((time.monotonic() - started) * 1000)
        return stats

    local_git_cache = git_cache if git_cache is not None else {}

    for entry in top_entries:
        if entry.name.startswith(".") or entry.name in PRUNED_DIRS:
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue

        session_dir = Path(entry.path).resolve()
        session_dir_str = str(session_dir)
        fp = compute_session_fingerprint(session_dir)
        if fp is None:
            continue

        stats.sessions_total += 1
        seen_dirs.add(session_dir_str)
        parent_uid: str | None = None

        if known_fps.get(session_dir_str) == fp:
            stats.sessions_skipped_unchanged += 1
            parent_uid = _make_uid(machine, session_dir_str, _read_session_id_fast(session_dir))
        else:
            bundle = parse_session_dir(
                session_dir,
                home_dir=resolved_home,
                workspace_dir=resolved_ws,
                machine=machine,
                git_cache=local_git_cache,
            )
            if bundle is not None:
                bundles_to_upsert.append(bundle)
                stats.sessions_updated += 1
                stats.by_kind[bundle.card.kind] = stats.by_kind.get(bundle.card.kind, 0) + 1
                parent_uid = bundle.card.uid

        # Scan nested children/<child_id> sessions
        children_dir = session_dir / "children"
        if children_dir.is_dir() and not children_dir.is_symlink():
            try:
                with os.scandir(children_dir) as cit:
                    child_entries = sorted(cit, key=lambda e: e.name)
            except OSError:
                child_entries = []

            for child_entry in child_entries:
                if child_entry.name.startswith(".") or child_entry.name in PRUNED_DIRS:
                    continue
                try:
                    if not child_entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue

                child_dir = Path(child_entry.path).resolve()
                child_dir_str = str(child_dir)
                child_fp = compute_session_fingerprint(child_dir)
                if child_fp is None:
                    continue

                stats.sessions_total += 1
                seen_dirs.add(child_dir_str)
                if known_fps.get(child_dir_str) == child_fp:
                    stats.sessions_skipped_unchanged += 1
                    continue
                child_bundle = parse_session_dir(
                    child_dir,
                    home_dir=resolved_home,
                    workspace_dir=resolved_ws,
                    parent_uid=parent_uid,
                    machine=machine,
                    git_cache=local_git_cache,
                )
                if child_bundle is not None:
                    bundles_to_upsert.append(child_bundle)
                    stats.sessions_updated += 1
                    stats.by_kind[child_bundle.card.kind] = (
                        stats.by_kind.get(child_bundle.card.kind, 0) + 1
                    )

    missing_dirs = [d for d in known_fps if d not in seen_dirs]
    if not dry_run:
        now = _now_ms()
        home_rec = HomeRecord(
            home_dir=home_str,
            workspace_dir=ws_str,
            machine=machine,
            hidden=False,
            source=source,
            first_seen_ms=now,
            last_scan_ms=now,
        )
        store.upsert_bundles(bundles_to_upsert, home=home_rec)
        if missing_dirs:
            stats.pruned_marked = store.mark_pruned(missing_dirs, machine=machine)
    else:
        stats.pruned_marked = len(missing_dirs)

    stats.elapsed_ms = int((time.monotonic() - started) * 1000)
    return stats


def _matches_exclude(path: Path, exclude_globs: Sequence[str]) -> bool:
    if not exclude_globs:
        return False
    path_str = str(path)
    name = path.name
    for pattern in exclude_globs:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(path_str, pattern):
            return True
    return False


def sweep_roots(
    store: FinderStore,
    roots: Sequence[Path | str],
    *,
    max_depth: int | None = 6,
    exclude_globs: Sequence[str] = (),
    dry_run: bool = False,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[SweepProgress], None] | None = None,
    machine: str = DEFAULT_MACHINE,
) -> SweepStats:
    """Discover ``.fast-agent/sessions`` homes under ``roots`` and index them incrementally."""
    started = time.monotonic()
    last_progress_t = 0.0
    resolved_roots = [Path(r).expanduser() for r in roots]
    stats = SweepStats(
        roots=tuple(str(r) for r in resolved_roots),
        dry_run=dry_run,
    )
    seen_homes: set[Path] = set()
    git_cache: dict[str, tuple[str, str]] = {}
    swept_resolved_roots: list[Path] = []

    def _emit_progress(current_dir: Path, *, force: bool = False) -> None:
        nonlocal last_progress_t
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and (now - last_progress_t) < _PROGRESS_INTERVAL_S:
            return
        last_progress_t = now
        on_progress(
            SweepProgress(
                dirs_visited=stats.dirs_visited,
                homes_found=stats.homes_found,
                sessions_scanned=stats.sessions_total,
                current_dir=str(current_dir),
            )
        )

    def _scan_found_home(home_dir: Path, workspace_dir: Path) -> None:
        resolved_home = home_dir.resolve()
        if resolved_home in seen_homes:
            return
        seen_homes.add(resolved_home)
        stats.homes_found += 1
        home_stats = scan_home(
            store,
            resolved_home,
            workspace_dir=workspace_dir,
            source="sweep",
            machine=machine,
            dry_run=dry_run,
            git_cache=git_cache,
        )
        stats.sessions_total += home_stats.sessions_total
        stats.sessions_updated += home_stats.sessions_updated
        stats.sessions_skipped_unchanged += home_stats.sessions_skipped_unchanged
        stats.pruned_marked += home_stats.pruned_marked
        for kind, count in home_stats.by_kind.items():
            stats.by_kind[kind] = stats.by_kind.get(kind, 0) + count
        _emit_progress(workspace_dir)

    for root in resolved_roots:
        if cancel_event is not None and cancel_event.is_set():
            break
        try:
            if not root.exists() or not root.is_dir():
                continue
            resolved_root = root.resolve()
        except OSError:
            continue
        swept_resolved_roots.append(resolved_root)
        if resolved_root.name == _FAST_AGENT_DIR:
            if (resolved_root / _SESSIONS_DIR).is_dir() and not (
                resolved_root / _SESSIONS_DIR
            ).is_symlink():
                _scan_found_home(resolved_root, resolved_root.parent)
            continue

        stack: list[tuple[Path, int]] = [(resolved_root, 0)]
        while stack:
            if cancel_event is not None and cancel_event.is_set():
                break
            current_dir, depth = stack.pop()
            stats.dirs_visited += 1
            _emit_progress(current_dir)

            try:
                with os.scandir(current_dir) as it:
                    entries = list(it)
            except OSError:
                continue

            subdirs: list[Path] = []
            for entry in entries:
                name = entry.name
                if name != _FAST_AGENT_DIR and (name.startswith(".") or name in PRUNED_DIRS):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue

                entry_path = Path(entry.path)
                if _matches_exclude(entry_path, exclude_globs):
                    continue

                if name == _FAST_AGENT_DIR:
                    sessions_sub = entry_path / _SESSIONS_DIR
                    if sessions_sub.is_dir() and not sessions_sub.is_symlink():
                        _scan_found_home(entry_path, current_dir)
                    continue

                if max_depth is None or depth < max_depth:
                    subdirs.append(entry_path)

            for subdir in sorted(subdirs, reverse=True):
                stack.append((subdir, depth + 1))

    cancelled = cancel_event is not None and cancel_event.is_set()
    if not cancelled and swept_resolved_roots:
        for tracked in store.list_homes(include_hidden=True, machine=machine):
            tracked_path = Path(tracked.home_dir)
            if tracked_path in seen_homes:
                continue
            under_swept = any(
                tracked_path == root or root in tracked_path.parents
                for root in swept_resolved_roots
            )
            if not under_swept:
                continue
            if not (tracked_path / _SESSIONS_DIR).is_dir():
                if not dry_run:
                    stats.pruned_marked += store.mark_home_pruned(
                        tracked.home_dir, machine=machine
                    )
                else:
                    stats.pruned_marked += len(
                        store.get_fingerprints_for_home(tracked.home_dir, machine=machine)
                    )

    if not dry_run and not cancelled:
        store.record_sweep_timestamp()

    stats.elapsed_ms = int((time.monotonic() - started) * 1000)
    return stats
