"""Data models and shared contracts for session-atlas."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

PLUGIN_NAME = "session-atlas"
PLUGIN_VERSION = "0.1.0"
SCHEMA_VERSION = 2
DEFAULT_MACHINE = "local"

SessionKind = Literal["human", "child", "worker", "test", "empty"]
SessionState = Literal["present", "pruned"]
BrowserScope = Literal["all", "here", "live", "dirs"]
EnterActionMode = Literal["auto", "prefill", "pane", "copy"]
ActionKind = Literal[
    "noop_current",
    "focus_herdr",
    "prefill_resume",
    "open_herdr_pane",
    "open_tmux_window",
    "copy_command",
    "show_summary",
    "insert_reference",
]


def collapse_home(path_str: str, home_path: str | None = None) -> str:
    """Render a filesystem path relative to ``~`` when under the user's home."""
    if not path_str:
        return ""
    resolved_home = (home_path or str(Path.home())).rstrip("/")
    normalized = path_str.rstrip("/") or "/"
    if normalized == resolved_home:
        return "~"
    prefix = f"{resolved_home}/"
    if normalized.startswith(prefix):
        return f"~/{normalized[len(prefix):]}"
    return normalized


def short_directory_label(path_str: str, *, repo_root: str = "", home_path: str | None = None) -> str:
    """Return a concise workspace label for table/picker columns."""
    if not path_str:
        return "?"
    resolved_home = (home_path or str(Path.home())).rstrip("/")
    normalized = path_str.rstrip("/") or "/"
    if normalized == resolved_home:
        return "~"
    if repo_root:
        norm_repo = repo_root.rstrip("/")
        repo_name = Path(norm_repo).name
        if normalized == norm_repo and repo_name:
            return repo_name
        repo_prefix = f"{norm_repo}/"
        if normalized.startswith(repo_prefix) and repo_name:
            rel = normalized[len(repo_prefix):]
            return f"{repo_name}/{rel}"
    name = Path(normalized).name
    return name or normalized


def read_git_info(directory: str | Path) -> tuple[str, str]:
    """Read ``(repo_root, branch_or_short_sha)`` by walking parents for ``.git``.

    Pure-Python, zero subprocesses; supports regular repos and worktree ``gitdir:`` files.
    Returns ``("", "")`` when the directory is not inside a git repository.
    """
    try:
        current = Path(directory).expanduser()
        if not current.is_dir():
            return "", ""
        current = current.resolve()
    except OSError:
        return "", ""

    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        git_dir: Path | None = None
        try:
            if dot_git.is_dir():
                git_dir = dot_git
            elif dot_git.is_file():
                raw_ptr = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if raw_ptr.startswith("gitdir:"):
                    target = raw_ptr[7:].strip()
                    if target:
                        resolved_target = Path(target)
                        if not resolved_target.is_absolute():
                            resolved_target = (candidate / resolved_target).resolve()
                        git_dir = resolved_target
        except OSError:
            continue

        if git_dir is None:
            continue

        branch = ""
        try:
            head_text = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
            if head_text.startswith("ref:"):
                ref = head_text[4:].strip()
                prefix = "refs/heads/"
                branch = ref[len(prefix):] if ref.startswith(prefix) else ref
            elif head_text:
                branch = head_text[:8]
        except OSError:
            branch = ""
        return str(candidate), branch

    return "", ""


@dataclass(slots=True)
class SessionCard:
    """Compact structured representation of one fast-agent session."""

    uid: str
    session_id: str
    home_dir: str
    workspace_dir: str
    session_dir: str
    machine: str = DEFAULT_MACHINE
    parent_uid: str | None = None
    kind: SessionKind = "human"
    state: SessionState = "present"
    cwd: str = ""
    repo_root: str = ""
    git_branch: str = ""
    github_repo: str = ""
    title: str = ""
    label: str = ""
    first_prompt: str = ""
    last_prompt: str = ""
    last_reply: str = ""
    prompts_preview: tuple[str, ...] = ()
    active_agent: str = ""
    model: str = ""
    models: str = ""
    shell_enabled: bool = False
    user_turns: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    created_ms: int = 0
    last_activity_ms: int = 0
    pinned: bool = False
    forked_from: str | None = None
    acp_session_id: str | None = None
    resumable: bool = True
    terminal_id: str | None = None
    terminal_active: bool = False
    tools_used: str = ""
    files_touched: str = ""
    worker_count: int = 0
    fingerprint: str = ""
    indexed_ms: int = 0
    source_schema: int = 0

    @property
    def effective_cwd(self) -> str:
        return self.cwd or self.workspace_dir

    @property
    def pretty_path(self) -> str:
        return collapse_home(self.effective_cwd)

    @property
    def short_dir(self) -> str:
        return short_directory_label(self.effective_cwd, repo_root=self.repo_root)

    @property
    def display_title(self) -> str:
        for candidate in (self.title, self.label, self.first_prompt, self.last_prompt):
            cleaned = " ".join(candidate.split())
            if cleaned:
                return cleaned
        return self.session_id


@dataclass(frozen=True, slots=True)
class SessionTextPayload:
    """Budgeted searchable text fields stored in the FTS5 virtual table."""

    uid: str
    title_text: str
    prompts_text: str
    replies_text: str
    place_text: str


@dataclass(frozen=True, slots=True)
class IndexedSessionBundle:
    """Parsed session card together with its searchable FTS5 text payload."""

    card: SessionCard
    text: SessionTextPayload


@dataclass(frozen=True, slots=True)
class HomeRecord:
    """Tracked ``.fast-agent`` home directory in the central registry."""

    home_dir: str
    workspace_dir: str
    machine: str = DEFAULT_MACHINE
    hidden: bool = False
    source: str = "sweep"
    first_seen_ms: int = 0
    last_scan_ms: int = 0


@dataclass(frozen=True, slots=True)
class DirSummary:
    """Aggregated workspace/directory activity summary."""

    directory: str
    pretty_path: str
    short_label: str
    home_dir: str
    hidden: bool = False
    git_branch: str = ""
    github_repo: str = ""
    session_count: int = 0
    total_turns: int = 0
    last_activity_ms: int = 0
    models: tuple[str, ...] = ()
    daily_counts_14d: tuple[int, ...] = ()
    recent_sessions: tuple[SessionCard, ...] = ()


@dataclass(frozen=True, slots=True)
class ParsedQuery:
    """Structured facets + lexical query parsed from free-text input."""

    raw: str
    fts_terms: tuple[str, ...] = ()
    text_query: str = ""
    directory_filter: str | None = None
    home_filter: str | None = None
    exact_cwd: str | None = None
    model_filter: str | None = None
    machine_filter: str | None = None
    since_ms: int | None = None
    until_ms: int | None = None
    since_label: str | None = None
    soft_time_fallback: str | None = None
    pinned_only: bool = False
    live_only: bool = False
    forked_only: bool = False
    include_workers: bool = False
    include_all_kinds: bool = False
    interpretation: str = ""


@dataclass(slots=True)
class SearchHit:
    """Ranked session result with optional match snippet and live metadata."""

    card: SessionCard
    score: float = 0.0
    snippet: str = ""
    content_only_match: bool = False
    suggested_reason: str | None = None
    live_terminal: LiveTerminalInfo | None = None


@dataclass(frozen=True, slots=True)
class LiveTerminalInfo:
    """Confirmed live terminal state (e.g. via Herdr ``hc`` or session lock)."""

    terminal_id: str
    where: str = ""
    cwd: str = ""
    status: str = ""
    pane_id: str | None = None


@dataclass(frozen=True, slots=True)
class SweepProgress:
    """Incremental progress snapshot during directory sweeping."""

    dirs_visited: int
    homes_found: int
    sessions_scanned: int
    current_dir: str


@dataclass(slots=True)
class SweepStats:
    """Summary returned by a directory sweep or lazy home refresh."""

    roots: tuple[str, ...] = ()
    dirs_visited: int = 0
    homes_found: int = 0
    sessions_total: int = 0
    sessions_updated: int = 0
    sessions_skipped_unchanged: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)
    pruned_marked: int = 0
    elapsed_ms: int = 0
    dry_run: bool = False


@dataclass(frozen=True, slots=True)
class StoreStatus:
    """High-level index diagnostics for ``/sessions status``."""

    db_path: str
    db_size_bytes: int
    homes_total: int
    homes_hidden: int
    sessions_total: int
    by_kind: dict[str, int]
    pruned_count: int
    last_sweep_ms: int | None


@dataclass(frozen=True, slots=True)
class LaunchOption:
    """One actionable way to open or inspect a session."""

    action: ActionKind
    label: str
    detail: str
    command: str = ""
    terminal_id: str | None = None


@dataclass(frozen=True, slots=True)
class LaunchOutcome:
    """Result of executing a session open/focus/copy/summary action."""

    action: ActionKind
    status: Literal["opened", "focused", "prefill", "copied", "shown", "noop", "error"]
    message: str = ""
    markdown: str = ""
    buffer_prefill: str | None = None
    command: str = ""
    terminal_id: str | None = None
