"""Rich 16-color ANSI cards and Markdown renderers for session-finder."""

from __future__ import annotations

import datetime as _dt
import io
import time
from pathlib import Path
from typing import TYPE_CHECKING

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .models import (
    DirSummary,
    LiveTerminalInfo,
    ParsedQuery,
    SearchHit,
    SessionCard,
    StoreStatus,
    SweepStats,
    collapse_home,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_SPARK_BARS = " ▁▂▃▄▅▆▇█"


def format_age(ts_ms: int, *, now_ms: int | None = None) -> str:
    """Format a millisecond timestamp as compact relative age (e.g. ``15m``, ``2h``, ``3d``)."""
    if ts_ms <= 0:
        return "—"
    ref = now_ms if now_ms is not None else int(time.time() * 1000)
    delta_s = max(0, (ref - ts_ms) // 1000)
    if delta_s < 60:
        return "now"
    if delta_s < 3600:
        return f"{delta_s // 60}m"
    if delta_s < 86_400:
        return f"{delta_s // 3600}h"
    days = delta_s // 86_400
    if days < 30:
        return f"{days}d"
    if days < 365:
        return f"{days // 30}mo"
    return f"{days // 365}y"


def format_ago(ts_ms: int, *, now_ms: int | None = None) -> str:
    """Format a millisecond timestamp as ``just now`` or ``<age> ago``."""
    age = format_age(ts_ms, now_ms=now_ms)
    if age == "—":
        return "—"
    if age == "now":
        return "just now"
    return f"{age} ago"


def format_timestamp(ts_ms: int) -> str:
    """Format a millisecond timestamp in local ISO-ish ``YYYY-MM-DD HH:MM``."""
    if ts_ms <= 0:
        return "—"
    dt = _dt.datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M")


def format_time_short(ts_ms: int, *, now_ms: int | None = None) -> str:
    """Format ``HH:MM`` for today, or compact age for older timestamps."""
    if ts_ms <= 0:
        return "—"
    ref = now_ms if now_ms is not None else int(time.time() * 1000)
    now_dt = _dt.datetime.fromtimestamp(ref / 1000.0).astimezone()
    dt = _dt.datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
    if dt.date() == now_dt.date():
        return dt.strftime("%H:%M")
    return format_age(ts_ms, now_ms=ref)


def format_sparkline(counts: Sequence[int]) -> str:
    """Render a sequence of daily counts using Unicode eighth-block sparkline glyphs."""
    if not counts:
        return "·" * 14
    peak = max(counts)
    if peak <= 0:
        return "·" * len(counts)
    chars: list[str] = []
    for count in counts:
        if count <= 0:
            chars.append("·")
        else:
            idx = max(1, min(len(_SPARK_BARS) - 1, round((count / peak) * (len(_SPARK_BARS) - 1))))
            chars.append(_SPARK_BARS[idx])
    return "".join(chars)


def format_tokens(tokens: int) -> str:
    """Compact token count (e.g. ``1.2k``, ``3.4M``)."""
    if tokens <= 0:
        return "0"
    if tokens < 1_000:
        return str(tokens)
    if tokens < 1_000_000:
        return f"{tokens / 1_000:.1f}k"
    return f"{tokens / 1_000_000:.2f}M"


def format_bytes(size: int) -> str:
    """Compact human-readable byte size."""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def _same_path(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return a.rstrip("/") == b.rstrip("/")


def _render_to_str(renderable: object, *, color: bool, width: int) -> str:
    console = Console(
        file=io.StringIO(),
        record=True,
        force_terminal=color,
        color_system="standard" if color else None,
        width=max(width, 40),
        highlight=False,
    )
    console.print(renderable)
    return console.export_text(styles=color).rstrip("\n")


def _truncate(text: str, max_len: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


def render_dirs_card(
    summaries: Sequence[DirSummary],
    *,
    window_label: str,
    current_cwd: str | None = None,
    color: bool = True,
    width: int = 100,
) -> str:
    """Render a Rich 16-color ANSI card summarizing activity across directories."""
    if not summaries:
        empty = Panel(
            Text(
                f"No session activity found for window '{window_label}'.\n"
                "Run `/sessions sweep` to index `.fast-agent` workspaces.",
                style="bright_black",
            ),
            title=Text(f"Session Finder · Directories ({window_label})", style="bold bright_cyan"),
            border_style="cyan",
            box=box.ROUNDED,
            width=min(width, 100),
        )
        return _render_to_str(empty, color=color, width=width)

    table = Table(
        box=box.SIMPLE_HEAD,
        expand=True,
        pad_edge=False,
        header_style="bold cyan",
    )
    table.add_column("Directory", ratio=4, no_wrap=True, overflow="ellipsis")
    table.add_column("Branch", ratio=2, no_wrap=True, overflow="ellipsis")
    table.add_column("Sess", justify="right", width=5, no_wrap=True)
    table.add_column("Turns", justify="right", width=6, no_wrap=True)
    table.add_column("Last", justify="right", width=5, no_wrap=True)
    table.add_column("14d Activity", width=14, no_wrap=True)

    now_ms = int(time.time() * 1000)
    total_sessions = 0
    total_turns = 0

    for item in summaries:
        total_sessions += item.session_count
        total_turns += item.total_turns
        is_here = _same_path(item.directory, current_cwd)
        dir_text = Text()
        if is_here:
            dir_text.append("◆ ", style="bold bright_cyan")
        if item.hidden:
            dir_text.append(item.pretty_path, style="dim bright_black")
            dir_text.append(" [hidden]", style="dim bright_black")
        else:
            dir_text.append(item.pretty_path, style="bold" if is_here else "")

        branch_text = (
            Text(f"⎇ {item.git_branch}", style="magenta")
            if item.git_branch
            else Text("—", style="bright_black")
        )
        spark = Text(format_sparkline(item.daily_counts_14d), style="green")
        table.add_row(
            dir_text,
            branch_text,
            Text(str(item.session_count), style="bright_cyan"),
            Text(str(item.total_turns), style="cyan"),
            Text(format_age(item.last_activity_ms, now_ms=now_ms), style="bright_black"),
            spark,
        )

    subtitle = (
        f"[bright_black]{len(summaries)} dirs · {total_sessions} sessions · "
        f"{total_turns} turns · `/sessions dirs --browse` for interactive[/bright_black]"
    )
    panel = Panel(
        table,
        title=Text(f"Session Finder · Directories ({window_label})", style="bold bright_cyan"),
        subtitle=subtitle,
        border_style="cyan",
        box=box.ROUNDED,
        width=width,
    )
    return _render_to_str(panel, color=color, width=width)


def render_session_detail_card(
    card: SessionCard,
    *,
    children: Sequence[SessionCard] = (),
    live_info: LiveTerminalInfo | None = None,
    resume_cmd: str = "",
    same_home: bool = False,
    color: bool = True,
    width: int = 100,
) -> str:
    """Render a detailed Rich 16-color ANSI summary card for one session."""
    body = Text()

    body.append("Directory  ", style="bold cyan")
    body.append(card.pretty_path or card.effective_cwd or "—", style="bold")
    if card.git_branch:
        body.append(f"  ⎇ {card.git_branch}", style="magenta")
    if same_home:
        body.append("  ◆ current home", style="bright_cyan")
    body.append("\n")

    body.append("Session    ", style="bold cyan")
    body.append(card.session_id, style="bright_cyan")
    badges: list[tuple[str, str]] = []
    if live_info is not None:
        where = f" ({live_info.where})" if live_info.where else ""
        badges.append((f"● LIVE {live_info.terminal_id}{where}", "bold green"))
    if card.pinned:
        badges.append(("★ pinned", "yellow"))
    if card.forked_from:
        badges.append((f"⑂ forked from {card.forked_from}", "magenta"))
    if card.shell_enabled:
        badges.append(("shell -x", "cyan"))
    if card.state == "pruned":
        badges.append(("⊘ pruned", "dim bright_black"))
    if card.kind != "human":
        badges.append((f"kind:{card.kind}", "bright_black"))
    for label, style in badges:
        body.append("  ")
        body.append(label, style=style)
    body.append("\n")

    body.append("Activity   ", style="bold cyan")
    created = format_timestamp(card.created_ms)
    last_act = format_timestamp(card.last_activity_ms)
    ago = format_ago(card.last_activity_ms)
    body.append(f"{created} → {last_act} ({ago})\n", style="bright_black")

    body.append("Stats      ", style="bold cyan")
    model_str = card.model or card.models or "—"
    body.append(model_str, style="cyan")
    body.append(f"  ·  {card.user_turns} turns", style="")
    if card.total_tokens:
        body.append(f"  ·  {format_tokens(card.total_tokens)} tok", style="bright_cyan")
    if card.cost_usd is not None:
        body.append(f"  ·  ${card.cost_usd:.4f}", style="green")
    if card.worker_count or children:
        count = max(card.worker_count, len(children))
        body.append(f"  ·  ⚙ {count} child/worker", style="yellow")
    body.append("\n")

    if card.first_prompt:
        body.append("\nFirst ask\n", style="bold yellow")
        body.append(_truncate(card.first_prompt, 260) + "\n")

    if card.last_prompt and card.last_prompt.strip() != card.first_prompt.strip():
        body.append("\nRecent prompt\n", style="bold yellow")
        body.append(_truncate(card.last_prompt, 220) + "\n")

    if card.last_reply:
        body.append("\nLast reply\n", style="bold green")
        body.append(_truncate(card.last_reply, 260) + "\n")

    if card.tools_used or card.files_touched:
        body.append("\nTools / Files\n", style="bold cyan")
        if card.tools_used:
            body.append("Tools: ", style="bright_black")
            body.append(_truncate(card.tools_used, 160) + "\n")
        if card.files_touched:
            body.append("Files: ", style="bright_black")
            body.append(_truncate(card.files_touched, 160) + "\n")

    if children:
        body.append(f"\nChild / Worker Sessions ({len(children)})\n", style="bold magenta")
        for child in children[:6]:
            body.append(f"  ⚙ {child.session_id} ", style="cyan")
            body.append(f"[{child.kind}] ", style="bright_black")
            body.append(_truncate(child.display_title, 70) + "\n")
        if len(children) > 6:
            body.append(f"  … and {len(children) - 6} more\n", style="bright_black")

    is_non_resumable = card.parent_uid is not None or not card.resumable
    if is_non_resumable and card.state != "pruned":
        body.append("\nResume\n", style="bold bright_cyan")
        parent_note = ""
        if card.parent_uid:
            parts = card.parent_uid.split(":", 2)
            if len(parts) == 3 and parts[2]:
                parent_note = f" (parent: {parts[2]})"
        body.append(f"non-resumable child session{parent_note}", style="yellow")
    elif resume_cmd and card.state != "pruned":
        body.append("\nResume\n", style="bold bright_cyan")
        body.append(resume_cmd, style="green")

    title = _truncate(card.display_title, max(24, width - 26))
    panel = Panel(
        body,
        title=Text(title, style="bold bright_cyan"),
        border_style="green" if live_info is not None else "cyan",
        box=box.ROUNDED,
        width=width,
    )
    return _render_to_str(panel, color=color, width=width)


def render_sweep_card(
    stats: SweepStats,
    *,
    color: bool = True,
    width: int = 96,
) -> str:
    """Render a Rich 16-color ANSI summary card for a completed directory sweep."""
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold cyan", no_wrap=True)
    grid.add_column()

    roots_display = ", ".join(collapse_home(r) for r in stats.roots) or "—"
    grid.add_row("Roots", Text(roots_display))
    grid.add_row("Directories visited", str(stats.dirs_visited))
    grid.add_row("Homes discovered", str(stats.homes_found))
    grid.add_row(
        "Sessions indexed",
        f"[bold green]{stats.sessions_updated} updated[/bold green] · "
        f"[bright_black]{stats.sessions_skipped_unchanged} unchanged[/bright_black] · "
        f"{stats.sessions_total} total",
    )
    if stats.by_kind:
        kind_parts = [f"{k}: {v}" for k, v in sorted(stats.by_kind.items())]
        grid.add_row("By kind", "  ".join(kind_parts))
    if stats.pruned_marked:
        grid.add_row("Pruned tombstones", f"[yellow]{stats.pruned_marked}[/yellow]")
    elapsed_s = stats.elapsed_ms / 1000.0
    grid.add_row("Elapsed", f"{elapsed_s:.2f}s")

    mode_tag = " (DRY RUN)" if stats.dry_run else ""
    panel = Panel(
        grid,
        title=f"[bold bright_cyan]Session Finder · Sweep Complete{mode_tag}[/bold bright_cyan]",
        border_style="yellow" if stats.dry_run else "green",
        box=box.ROUNDED,
        width=width,
    )
    return _render_to_str(panel, color=color, width=width)


def render_status_card(
    status: StoreStatus,
    *,
    tools_available: bool = False,
    color: bool = True,
    width: int = 96,
) -> str:
    """Render a Rich 16-color ANSI diagnostics card for ``/sessions status``."""
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold cyan", no_wrap=True)
    grid.add_column()

    grid.add_row(
        "Database",
        Text(f"{collapse_home(status.db_path)} ({format_bytes(status.db_size_bytes)})"),
    )
    hidden_note = f" ({status.homes_hidden} hidden)" if status.homes_hidden else ""
    grid.add_row("Homes tracked", f"{status.homes_total}{hidden_note}")
    grid.add_row("Sessions indexed", str(status.sessions_total))
    if status.by_kind:
        kind_parts = [f"{k}: {v}" for k, v in sorted(status.by_kind.items())]
        grid.add_row("By kind", "  ".join(kind_parts))
    grid.add_row("Pruned tombstones", str(status.pruned_count))
    last_sweep = (
        f"{format_timestamp(status.last_sweep_ms)} ({format_ago(status.last_sweep_ms)})"
        if status.last_sweep_ms
        else "never"
    )
    grid.add_row("Last sweep", last_sweep)
    tools_text = "[green]enabled[/green]" if tools_available else "[bright_black]inactive[/bright_black]"
    grid.add_row("Agent tools", tools_text)

    panel = Panel(
        grid,
        title="[bold bright_cyan]Session Finder · Index Status[/bold bright_cyan]",
        border_style="cyan",
        box=box.ROUNDED,
        width=width,
    )
    return _render_to_str(panel, color=color, width=width)


def _format_markdown_snippet(snippet: str) -> str:
    """Convert ``«term»`` highlight markers to ``**term**``, skipping inside backtick spans."""
    out: list[str] = []
    in_code = False
    for ch in snippet:
        if ch == "`":
            in_code = not in_code
            out.append(ch)
        elif ch in ("«", "»"):
            if not in_code:
                out.append("**")
        else:
            out.append(ch)
    return "".join(out)


def render_sessions_markdown(
    hits: Sequence[SearchHit],
    *,
    parsed: ParsedQuery,
    current_home: str | None = None,
) -> str:
    """Render search hits as concise Markdown for non-TUI clients."""
    header = "### Session Finder"
    if parsed.interpretation:
        header += f" — _{parsed.interpretation}_"

    if not hits:
        return (
            f"{header}\n\n"
            "No matching sessions found. Try broadening your query or running `/sessions sweep`."
        )

    now_ms = int(time.time() * 1000)
    lines: list[str] = [header, ""]
    for idx, hit in enumerate(hits[:25], start=1):
        card = hit.card
        same = _same_path(card.home_dir, current_home)
        badges: list[str] = []
        if hit.live_terminal is not None:
            badges.append("● live")
        if same:
            badges.append("◆ here")
        if card.pinned:
            badges.append("★")
        if card.forked_from:
            badges.append("⑂")
        if card.worker_count > 0:
            badges.append(f"⚙{card.worker_count}")
        if card.state == "pruned":
            badges.append("⊘ pruned")
        if hit.content_only_match:
            badges.append("≈ match")
        badge_str = f" ({', '.join(badges)})" if badges else ""
        age = format_age(card.last_activity_ms, now_ms=now_ms)
        title = _truncate(card.display_title, 72)
        lines.append(
            f"{idx}. **{title}** — `{card.short_dir}` · {age} · {card.user_turns}t{badge_str}  "
        )
        if card.parent_uid is not None or not card.resumable:
            detail = (
                f"   ID: `{card.session_id}` · _non-resumable child session_ · "
                f"Inspect: `/sessions show {card.session_id}`"
            )
        else:
            cmd_hint = f"`/resume {card.session_id}`" if same else f"`/sessions open {card.session_id}`"
            detail = f"   ID: `{card.session_id}` · Open: {cmd_hint}"
        if hit.snippet:
            clean_snip = _format_markdown_snippet(hit.snippet)
            detail += f"\n   > {clean_snip}"
        lines.append(detail)

    if len(hits) > 25:
        lines.append(f"\n_… and {len(hits) - 25} more matches._")
    return "\n".join(lines)


def render_ask_markdown(
    question: str,
    ranked_items: Sequence[tuple[SearchHit, int, str]],
    *,
    current_home: str | None = None,
) -> str:
    """Render grounded ``/sessions ask`` reranked results as Markdown."""
    lines: list[str] = [f"### Sessions matching: _{question}_", ""]
    if not ranked_items:
        lines.append(
            "No relevant sessions found in the local index. "
            "Run `/sessions sweep` if you have workspaces that haven't been indexed yet."
        )
        return "\n".join(lines)

    now_ms = int(time.time() * 1000)
    for idx, (hit, score, reason) in enumerate(ranked_items, start=1):
        card = hit.card
        same = _same_path(card.home_dir, current_home)
        age = format_age(card.last_activity_ms, now_ms=now_ms)
        title = _truncate(card.display_title, 72)
        lines.append(
            f"{idx}. **{title}** (`{score}%`) — `{card.pretty_path}` · {age} · {card.user_turns}t"
        )
        if reason:
            lines.append(f"   {reason}")
        if card.parent_uid is not None or not card.resumable:
            lines.append(
                f"   ID: `{card.session_id}` · _non-resumable child session_ · "
                f"Inspect: `/sessions show {card.session_id}`"
            )
        else:
            open_cmd = f"/resume {card.session_id}" if same else f"/sessions open {card.session_id}"
            lines.append(f"   ID: `{card.session_id}` · Open: `{open_cmd}`")

    return "\n".join(lines)
