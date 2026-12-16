"""Interactive ``prompt_toolkit`` session browser for session-finder.

All selection, filtering, scope switching, directory drill-down, and action-menu
state lives in ``SessionBrowserState`` so it can be unit-tested without a TTY.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from prompt_toolkit.application import Application
from prompt_toolkit.data_structures import Point
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    DynamicContainer,
    HSplit,
    Layout,
    ScrollOffsets,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.styles import Style, merge_styles
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Frame

from .launch import build_resume_command, plan_actions
from .models import (
    BrowserScope,
    DirSummary,
    EnterActionMode,
    LaunchOption,
    ParsedQuery,
    SearchHit,
    SessionCard,
)
from .render import (
    format_age,
    format_ago,
    format_sparkline,
    format_time_short,
    format_timestamp,
    format_tokens,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from prompt_toolkit.formatted_text import StyleAndTextTuples
    from prompt_toolkit.key_binding import KeyPressEvent

SCOPES: tuple[BrowserScope, ...] = ("all", "here", "live", "dirs")
_PAGE = 10
_MIN_ROWS = 10
_MAX_ROWS = 20
_CHROME_ROWS = 7
_WIDE_THRESHOLD = 105

_FALLBACK_STYLE_MAP: dict[str, str] = {
    "selected": "reverse",
    "active": "ansigreen",
    "attention": "ansiyellow",
    "inactive": "ansibrightblack",
    "muted": "ansibrightblack",
    "focus": "ansicyan",
}


_EXTRA_STYLE_MAP: dict[str, str] = {
    "marked-delete": "ansired",
    "marked-delete-selected": "reverse ansired bold",
    "marked-delete-child": "ansired",
}


def _build_style() -> Any:
    extra = Style.from_dict(_EXTRA_STYLE_MAP)
    try:
        from fast_agent.ui.picker_theme import build_picker_style

        return merge_styles([build_picker_style(), extra])
    except ImportError:
        return merge_styles([Style.from_dict(_FALLBACK_STYLE_MAP), extra])


def _same_path(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return a.rstrip("/") == b.rstrip("/")


def _truncate(text: str, max_width: int) -> str:
    cleaned = " ".join(text.split())
    if max_width <= 0:
        return ""
    if get_cwidth(cleaned) <= max_width:
        return cleaned
    budget = max(1, max_width - 1)
    out: list[str] = []
    used = 0
    for ch in cleaned:
        w = get_cwidth(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + "…"


def _pad_right(text: str, target_width: int) -> str:
    width = get_cwidth(text)
    if width >= target_width:
        return text
    return text + (" " * (target_width - width))


def _day_bucket(ts_ms: int, *, now_ms: int) -> str:
    if ts_ms <= 0:
        return "Older"
    now_dt = _dt.datetime.fromtimestamp(now_ms / 1000.0).astimezone()
    dt = _dt.datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
    today = now_dt.date()
    d = dt.date()
    if d == today:
        return "Today"
    if d == today - _dt.timedelta(days=1):
        return "Yesterday"
    if (today - d).days < 7:
        return "This week"
    return dt.strftime("%b %Y")


@dataclass(frozen=True, slots=True)
class BrowserSelection:
    """Result returned when the user selects a session and launch option."""

    card: SessionCard
    option: LaunchOption


@dataclass(frozen=True, slots=True)
class DisplayRow:
    """One rendered line in the list pane (either a day header or a selectable item)."""

    kind: Literal["header", "item"]
    label: str = ""
    item_index: int | None = None


@dataclass(slots=True)
class SessionBrowserState:
    """Pure, TTY-free state machine for the interactive session browser."""

    hits: list[SearchHit] = field(default_factory=list)
    dirs: list[DirSummary] = field(default_factory=list)
    scope: BrowserScope = "all"
    query: str = ""
    cursor: int = 0
    include_workers: bool = False
    sort_mode: Literal["relevance", "recency"] = "relevance"
    parsed: ParsedQuery = field(default_factory=lambda: ParsedQuery(raw=""))
    search_focused: bool = False
    marked_for_delete: dict[str, SessionCard] = field(default_factory=dict)
    confirm_delete_open: bool = False
    action_menu_open: bool = False
    action_cursor: int = 0
    action_options: list[LaunchOption] = field(default_factory=list)
    drilled_from_dirs: bool = False
    drilled_cwd: str | None = None
    drilled_label: str = ""
    show_hidden_dirs: bool = False
    dirs_since_ms: int | None = None
    dirs_window_label: str = ""
    refresh_updated: int = 0
    status_notice: str = ""
    current_home: str | None = None
    current_cwd: str | None = None
    current_session_id: str | None = None
    herdr_available: bool = False
    tmux_available: bool = False
    enter_mode: EnterActionMode = "auto"
    launch_prefix: str = "fast-agent go"

    @property
    def has_text_query(self) -> bool:
        return bool(self.parsed.fts_terms or self.parsed.text_query.strip())

    @property
    def visible_hits(self) -> list[SearchHit]:
        items = list(self.hits)
        if self.scope == "here" and self.current_home:
            items = [h for h in items if _same_path(h.card.home_dir, self.current_home)]
        elif self.scope == "live":
            items = [h for h in items if h.live_terminal is not None]
        if self.sort_mode == "recency" or not self.has_text_query:
            items.sort(key=lambda h: h.card.last_activity_ms, reverse=True)
        return items

    @property
    def visible_dirs(self) -> list[DirSummary]:
        needle = self.query.strip().casefold()
        if not needle:
            return list(self.dirs)
        if needle.startswith("@"):
            needle = needle[1:]
        return [
            d
            for d in self.dirs
            if needle in d.short_label.casefold()
            or needle in d.pretty_path.casefold()
            or needle in d.directory.casefold()
            or needle in d.git_branch.casefold()
            or needle in d.github_repo.casefold()
        ]

    @property
    def visible_count(self) -> int:
        if self.scope == "dirs":
            return len(self.visible_dirs)
        return len(self.visible_hits)

    @property
    def current_hit(self) -> SearchHit | None:
        if self.scope == "dirs":
            return None
        items = self.visible_hits
        if 0 <= self.cursor < len(items):
            return items[self.cursor]
        return None

    @property
    def current_dir(self) -> DirSummary | None:
        if self.scope != "dirs":
            return None
        items = self.visible_dirs
        if 0 <= self.cursor < len(items):
            return items[self.cursor]
        return None

    def clamp_cursor(self) -> None:
        count = self.visible_count
        self.cursor = min(max(self.cursor, 0), max(count - 1, 0))
        if self.action_menu_open:
            ac = len(self.action_options)
            self.action_cursor = min(max(self.action_cursor, 0), max(ac - 1, 0))

    def type_text(self, text: str) -> None:
        if not text:
            return
        self.action_menu_open = False
        self.query += text
        self.cursor = 0

    def backspace(self) -> bool:
        """Delete one char, or pop back to ``dirs`` when query is empty after drill-down."""
        self.action_menu_open = False
        if self.drilled_from_dirs and self.scope != "dirs" and not self.query:
            return self.pop_drill_to_dirs()
        self.query = self.query[:-1]
        self.cursor = 0
        return False

    def delete_word(self) -> None:
        """Delete the previous whitespace-delimited word from ``query`` (Ctrl+W)."""
        self.action_menu_open = False
        stripped = self.query.rstrip()
        if not stripped:
            self.query = ""
        else:
            idx = stripped.rfind(" ")
            self.query = stripped[: idx + 1] if idx != -1 else ""
        self.cursor = 0

    def clear_query(self) -> None:
        self.action_menu_open = False
        self.query = ""
        self.drilled_from_dirs = False
        self.drilled_cwd = None
        self.drilled_label = ""
        self.cursor = 0

    def cycle_scope(self, delta: int) -> BrowserScope:
        self.action_menu_open = False
        idx = SCOPES.index(self.scope)
        self.scope = SCOPES[(idx + delta) % len(SCOPES)]
        self.drilled_from_dirs = False
        self.drilled_cwd = None
        self.drilled_label = ""
        self.cursor = 0
        return self.scope

    def set_scope(self, scope: BrowserScope) -> None:
        self.action_menu_open = False
        self.scope = scope
        self.cursor = 0

    def move(self, delta: int) -> None:
        if self.action_menu_open:
            count = len(self.action_options)
            self.action_cursor = min(max(self.action_cursor + delta, 0), max(count - 1, 0))
            return
        count = self.visible_count
        self.cursor = min(max(self.cursor + delta, 0), max(count - 1, 0))

    def move_to(self, index: int) -> None:
        if self.action_menu_open:
            count = len(self.action_options)
            self.action_cursor = min(max(index, 0), max(count - 1, 0))
            return
        count = self.visible_count
        self.cursor = min(max(index, 0), max(count - 1, 0))

    def toggle_workers(self) -> bool:
        self.action_menu_open = False
        self.include_workers = not self.include_workers
        self.cursor = 0
        return self.include_workers

    def toggle_hidden_dirs(self) -> bool:
        self.action_menu_open = False
        self.show_hidden_dirs = not self.show_hidden_dirs
        self.cursor = 0
        return self.show_hidden_dirs

    def toggle_sort(self) -> Literal["relevance", "recency"]:
        self.action_menu_open = False
        self.sort_mode = "recency" if self.sort_mode == "relevance" else "relevance"
        self.cursor = 0
        return self.sort_mode

    def drill_into_current_dir(self) -> bool:
        """Drill from ``dirs`` scope into ``all`` scope filtered to the exact directory."""
        d = self.current_dir
        if d is None:
            return False
        self.drilled_from_dirs = True
        self.drilled_cwd = d.directory
        self.drilled_label = d.pretty_path or d.short_label
        self.scope = "all"
        self.query = ""
        self.cursor = 0
        self.action_menu_open = False
        return True

    def pop_drill_to_dirs(self) -> bool:
        """Pop back to ``dirs`` scope if we arrived via directory drill-down."""
        if not self.drilled_from_dirs:
            return False
        self.scope = "dirs"
        self.query = ""
        self.drilled_from_dirs = False
        self.drilled_cwd = None
        self.drilled_label = ""
        self.cursor = 0
        self.action_menu_open = False
        return True

    def current_launch_options(self) -> list[LaunchOption]:
        hit = self.current_hit
        if hit is None:
            return []
        return plan_actions(
            hit.card,
            current_home=self.current_home,
            current_session_id=self.current_session_id,
            live_info=hit.live_terminal,
            herdr_available=self.herdr_available,
            tmux_available=self.tmux_available,
            enter_mode=self.enter_mode,
            launch_prefix=self.launch_prefix,
        )

    def open_action_menu(self) -> bool:
        if self.scope == "dirs":
            return False
        options = self.current_launch_options()
        if not options:
            return False
        self.action_options = options
        self.action_cursor = 0
        self.action_menu_open = True
        return True

    def close_action_menu(self) -> None:
        self.action_menu_open = False
        self.action_cursor = 0

    def is_marked_for_delete(self, card: SessionCard) -> bool:
        return card.uid in self.marked_for_delete or (
            card.parent_uid is not None and card.parent_uid in self.marked_for_delete
        )

    def focus_search(self) -> None:
        self.action_menu_open = False
        self.confirm_delete_open = False
        self.search_focused = True
        self.status_notice = ""

    def blur_search(self) -> None:
        self.search_focused = False

    def toggle_mark_delete(self) -> bool:
        if self.scope == "dirs":
            self.status_notice = "Open a directory first to mark sessions."
            return False
        hit = self.current_hit
        if hit is None:
            return False
        card = hit.card
        if card.uid in self.marked_for_delete:
            self.marked_for_delete.pop(card.uid, None)
            self.status_notice = f"Unmarked: {card.session_id}"
            return False
        is_active = (
            bool(self.current_session_id)
            and card.session_id == self.current_session_id
            and _same_path(card.home_dir, self.current_home)
        )
        if is_active or hit.live_terminal is not None:
            self.status_notice = "Cannot delete an active/live session."
            return False
        if card.pinned:
            self.status_notice = "Pinned session — press p to unpin first."
            return False
        if card.parent_uid is not None and card.state != "pruned":
            self.status_notice = "Child subagent session — mark its parent session instead."
            return False
        self.marked_for_delete[card.uid] = card
        if card.state == "pruned":
            self.status_notice = "Marked to purge from index (press x to confirm)."
        else:
            self.status_notice = "Marked for delete (press x to confirm, Esc closes safely)."
        return True

    def can_toggle_pin(self) -> tuple[bool, SessionCard | None, str]:
        if self.scope == "dirs":
            return False, None, "Open a directory first to pin sessions."
        hit = self.current_hit
        if hit is None:
            return False, None, ""
        card = hit.card
        if card.uid in self.marked_for_delete:
            return False, card, "Marked for delete — press d to unmark first."
        if card.state == "pruned":
            return False, card, "Pruned session — directory no longer exists on disk."
        if card.parent_uid is not None:
            return False, card, "Child subagent sessions cannot be pinned directly."
        return True, card, ""

    def apply_pin_result(self, uid: str, new_pinned: bool, *, notice: str = "") -> None:
        for hit in self.hits:
            if hit.card.uid == uid:
                hit.card = replace(hit.card, pinned=new_pinned)
        if notice:
            self.status_notice = notice

    def open_delete_confirm(self) -> bool:
        if not self.marked_for_delete:
            self.status_notice = "Nothing marked — press d on sessions to mark for delete."
            return False
        self.action_menu_open = False
        self.search_focused = False
        self.confirm_delete_open = True
        self.status_notice = ""
        return True

    def close_delete_confirm(self, *, notice: str = "") -> None:
        self.confirm_delete_open = False
        if notice:
            self.status_notice = notice

    def apply_delete_outcomes(self, outcomes: Mapping[str, str]) -> str:
        deleted_n = 0
        purged_n = 0
        busy_n = 0
        pinned_n = 0
        err_n = 0
        for uid, outcome in outcomes.items():
            if outcome == "deleted":
                deleted_n += 1
                self.marked_for_delete.pop(uid, None)
            elif outcome == "purged":
                purged_n += 1
                self.marked_for_delete.pop(uid, None)
            elif outcome == "pinned":
                pinned_n += 1
                self.marked_for_delete.pop(uid, None)
                for hit in self.hits:
                    if hit.card.uid == uid:
                        hit.card = replace(hit.card, pinned=True)
            elif outcome == "busy":
                busy_n += 1
            else:
                err_n += 1
        self.confirm_delete_open = False
        parts: list[str] = []
        if deleted_n:
            parts.append(f"Deleted {deleted_n} session(s)")
        if purged_n:
            parts.append(f"{'Purged' if not parts else 'purged'} {purged_n} ghost(s)")
        if pinned_n:
            parts.append(f"{pinned_n} skipped (pinned)")
        if busy_n:
            parts.append(f"{busy_n} skipped (active/busy)")
        if err_n:
            parts.append(f"{err_n} failed")
        summary = " · ".join(parts) if parts else "No sessions deleted."
        self.status_notice = summary
        return summary

    def selected_action(self) -> BrowserSelection | None:
        hit = self.current_hit
        if hit is None:
            return None
        if self.action_menu_open and self.action_options:
            idx = min(max(self.action_cursor, 0), len(self.action_options) - 1)
            return BrowserSelection(card=hit.card, option=self.action_options[idx])
        options = self.current_launch_options()
        if not options:
            return None
        return BrowserSelection(card=hit.card, option=options[0])

    def copy_action(self) -> BrowserSelection | None:
        hit = self.current_hit
        if hit is None:
            return None
        for opt in self.current_launch_options():
            if opt.action == "copy_command":
                return BrowserSelection(card=hit.card, option=opt)
        if hit.card.parent_uid is not None or not hit.card.resumable or hit.card.state == "pruned":
            return None
        _, shell_cmd = build_resume_command(hit.card, launch_prefix=self.launch_prefix)
        return BrowserSelection(
            card=hit.card,
            option=LaunchOption(
                action="copy_command",
                label=f"Copy & print launch command for {hit.card.pretty_path}",
                detail=shell_cmd,
                command=shell_cmd,
            ),
        )

    def display_rows(self, *, now_ms: int | None = None) -> list[DisplayRow]:
        """Return rendered rows including day headers when browsing by recency."""
        if self.scope == "dirs":
            return [DisplayRow(kind="item", item_index=i) for i in range(len(self.visible_dirs))]

        hits = self.visible_hits
        show_headers = not self.has_text_query and self.sort_mode in ("relevance", "recency")
        if not show_headers:
            return [DisplayRow(kind="item", item_index=i) for i in range(len(hits))]

        ref_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        rows: list[DisplayRow] = []
        last_bucket: str | None = None
        for idx, hit in enumerate(hits):
            bucket = _day_bucket(hit.card.last_activity_ms, now_ms=ref_ms)
            if bucket != last_bucket:
                rows.append(DisplayRow(kind="header", label=bucket))
                last_bucket = bucket
            rows.append(DisplayRow(kind="item", item_index=idx))
        return rows

    def cursor_line_index(self, *, now_ms: int | None = None) -> int:
        """Exact Y line index in ``display_rows`` for the current ``cursor``."""
        rows = self.display_rows(now_ms=now_ms)
        for line_idx, row in enumerate(rows):
            if row.kind == "item" and row.item_index == self.cursor:
                return line_idx
        return 0


class _SessionBrowser:
    """Inline ``prompt_toolkit`` TUI wrapping ``SessionBrowserState``."""

    def __init__(
        self,
        state: SessionBrowserState,
        *,
        on_query_change: Callable[[SessionBrowserState], None],
        on_toggle_hide_dir: Callable[[DirSummary], bool] | None = None,
        on_toggle_pin: Callable[[SessionCard, bool], tuple[bool, str]] | None = None,
        on_confirm_delete: Callable[[Sequence[SessionCard]], dict[str, str]] | None = None,
        on_background_refresh: Callable[[], Awaitable[int]] | None = None,
        refresh_stop_event: threading.Event | None = None,
    ) -> None:
        self.state = state
        self._on_query_change = on_query_change
        self._on_toggle_hide_dir = on_toggle_hide_dir
        self._on_toggle_pin = on_toggle_pin
        self._on_confirm_delete = on_confirm_delete
        self._on_background_refresh = on_background_refresh
        self._refresh_stop_event = refresh_stop_event
        self._refresh_task: asyncio.Task[None] | None = None

        self.list_control = FormattedTextControl(
            self._render_rows,
            focusable=True,
            show_cursor=False,
            get_cursor_position=lambda: Point(x=0, y=self.state.cursor_line_index()),
        )
        self.list_window = Window(
            self.list_control,
            wrap_lines=False,
            height=self._list_height,
            dont_extend_height=True,
            ignore_content_width=True,
            always_hide_cursor=True,
            scroll_offsets=ScrollOffsets(top=1),
            right_margins=[ScrollbarMargin(display_arrows=False)],
        )
        self.preview_window = Window(
            FormattedTextControl(
                self._render_preview,
                get_cursor_position=self._preview_cursor_position,
            ),
            wrap_lines=True,
            height=self._preview_height,
            dont_extend_height=True,
            ignore_content_width=True,
        )

        body = HSplit(
            [
                Window(FormattedTextControl(self._render_header), height=1),
                DynamicContainer(self._build_split_body),
                Window(FormattedTextControl(self._render_footer), height=2),
            ]
        )

        self.app: Application[BrowserSelection | None] = Application(
            layout=Layout(body, focused_element=self.list_window),
            key_bindings=self._create_key_bindings(),
            style=_build_style(),
            full_screen=False,
            mouse_support=False,
            erase_when_done=True,
        )

    def _is_wide(self) -> bool:
        try:
            return self.app.output.get_size().columns >= _WIDE_THRESHOLD
        except Exception:
            return True

    def _build_split_body(self) -> Any:
        list_frame = Frame(self.list_window, title=self._list_title, width=Dimension(weight=2))
        preview_title = self._preview_title
        if self._is_wide():
            preview_frame = Frame(
                self.preview_window, title=preview_title, width=Dimension(weight=3)
            )
            return VSplit([list_frame, preview_frame])
        preview_frame = Frame(self.preview_window, title=preview_title, height=Dimension.exact(10))
        return HSplit([list_frame, preview_frame])

    def _list_height(self) -> Dimension:
        try:
            available = self.app.output.get_size().rows - _CHROME_ROWS
        except Exception:
            available = 16
        if not self._is_wide():
            available = max(5, available - 10)
        rows = min(max(self.state.visible_count + 2, _MIN_ROWS), _MAX_ROWS, available)
        return Dimension.exact(max(rows, 4))

    def _preview_height(self) -> Dimension:
        if not self._is_wide():
            return Dimension.exact(8)
        return self._list_height()

    def _list_width(self) -> int:
        info = self.list_window.render_info
        return info.window_width if info is not None else 44

    def _preview_cursor_position(self) -> Point:
        if not self.state.action_menu_open:
            return Point(x=0, y=0)
        y = 3 if self.state.current_hit is not None else 0
        target = min(max(self.state.action_cursor, 0), max(len(self.state.action_options) - 1, 0))
        for idx in range(target):
            opt = self.state.action_options[idx]
            y += 2 if opt.detail else 1
        return Point(x=0, y=y)

    def _list_title(self) -> str:
        if self.state.scope == "dirs":
            parts = [f"Directories ({len(self.state.visible_dirs)})"]
            if self.state.dirs_window_label:
                parts.append(self.state.dirs_window_label)
            if self.state.show_hidden_dirs:
                parts.append("+hidden")
            return " ".join(parts)
        suffix = " +workers" if self.state.include_workers else ""
        return f"Sessions · {self.state.scope} ({len(self.state.visible_hits)}){suffix}"

    def _preview_title(self) -> str:
        if self.state.confirm_delete_open:
            return "Confirm Delete / Prune (y confirm · n/Esc cancel)"
        if self.state.action_menu_open:
            return "Actions (Enter select · Esc back)"
        if self.state.scope == "dirs":
            return "Directory Activity"
        return "Session Preview"

    def _reload(self) -> None:
        self._on_query_change(self.state)
        self.state.clamp_cursor()

    def _trigger_pin_toggle(self) -> None:
        state = self.state
        ok, card, msg = state.can_toggle_pin()
        if not ok:
            if msg:
                state.status_notice = msg
            return
        assert card is not None
        new_pinned = not card.pinned
        if self._on_toggle_pin is not None:
            success, res_msg = self._on_toggle_pin(card, new_pinned)
            if success:
                state.apply_pin_result(card.uid, new_pinned, notice=res_msg)
            else:
                state.status_notice = res_msg or "Failed to toggle pin."
        else:
            label = "Pinned ★" if new_pinned else "Unpinned"
            state.apply_pin_result(
                card.uid,
                new_pinned,
                notice=f"{label}: {card.session_id}",
            )

    def _trigger_confirm_delete(self) -> None:
        state = self.state
        if not state.marked_for_delete:
            state.close_delete_confirm()
            return
        if self._on_confirm_delete is None:
            state.close_delete_confirm(notice="Delete handler unavailable.")
            return
        cards = list(state.marked_for_delete.values())
        outcomes = self._on_confirm_delete(cards)
        state.apply_delete_outcomes(outcomes)
        self._reload()

    def _create_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()
        state = self.state

        @kb.add("up")
        def _up(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                return
            if state.search_focused:
                state.blur_search()
            state.move(-1)

        @kb.add("down")
        def _down(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                return
            if state.search_focused:
                state.blur_search()
            state.move(1)

        @kb.add("pageup")
        def _page_up(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                return
            if state.search_focused:
                state.blur_search()
            state.move(-_PAGE)

        @kb.add("pagedown")
        def _page_down(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                return
            if state.search_focused:
                state.blur_search()
            state.move(_PAGE)

        @kb.add("home")
        def _home(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                return
            if state.search_focused:
                state.blur_search()
            state.move_to(0)

        @kb.add("end")
        def _end(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                return
            if state.search_focused:
                state.blur_search()
            if state.action_menu_open:
                state.move_to(len(state.action_options) - 1)
            else:
                state.move_to(state.visible_count - 1)

        @kb.add("tab")
        def _next_scope_tab(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            if state.search_focused:
                state.blur_search()
            state.cycle_scope(1)
            self._reload()

        @kb.add("right")
        def _next_scope_right(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open or state.search_focused:
                return
            state.cycle_scope(1)
            self._reload()

        @kb.add("s-tab")
        def _prev_scope_stab(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            if state.search_focused:
                state.blur_search()
            state.cycle_scope(-1)
            self._reload()

        @kb.add("left")
        def _prev_scope_left(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open or state.search_focused:
                return
            state.cycle_scope(-1)
            self._reload()

        @kb.add("c-f")
        def _focus_search_ctrl_f(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            state.focus_search()

        @kb.add("c-t")
        def _toggle_workers(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            state.toggle_workers()
            self._reload()

        @kb.add("c-w")
        def _delete_word(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            if not state.search_focused:
                return
            state.delete_word()
            self._reload()

        @kb.add("c-s")
        def _toggle_sort(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            state.toggle_sort()

        @kb.add("c-o")
        def _toggle_action_menu(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.search_focused:
                return
            if state.action_menu_open:
                state.close_action_menu()
            else:
                state.open_action_menu()

        @kb.add("c-y")
        def _copy_cmd(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open or state.search_focused:
                return
            selection = state.copy_action()
            if selection is not None:
                event.app.exit(result=selection)
            elif state.current_hit is not None:
                state.status_notice = "Selected session is not directly resumable."

        @kb.add("c-x")
        def _toggle_hide(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open or state.search_focused:
                return
            if state.scope == "dirs" and state.current_dir is not None and self._on_toggle_hide_dir:
                changed = self._on_toggle_hide_dir(state.current_dir)
                if changed:
                    state.status_notice = f"Toggled hidden: {state.current_dir.short_label}"
                    self._reload()

        @kb.add("delete")
        def _delete_key(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open or state.search_focused:
                return
            state.open_delete_confirm()

        @kb.add("backspace")
        def _backspace(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            if state.search_focused:
                state.backspace()
                self._reload()
                return
            if state.scope == "dirs" and not state.query:
                state.toggle_hidden_dirs()
                self._reload()
                return
            if state.drilled_from_dirs and not state.query:
                state.pop_drill_to_dirs()
                self._reload()
                return
            if state.query:
                state.backspace()
                self._reload()

        @kb.add("c-u")
        def _clear(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open:
                return
            state.clear_query()
            self._reload()

        @kb.add("enter")
        def _enter(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                state.close_delete_confirm(
                    notice="Delete cancelled (marks kept — Esc closes without deleting)."
                )
                return
            if state.search_focused:
                state.blur_search()
                return
            if state.scope == "dirs":
                if state.drill_into_current_dir():
                    self._reload()
                return
            selection = state.selected_action()
            if selection is not None:
                event.app.exit(result=selection)

        @kb.add("escape")
        def _escape(event: KeyPressEvent) -> None:
            if state.confirm_delete_open:
                state.close_delete_confirm(
                    notice="Delete cancelled (marks kept — Esc closes without deleting)."
                )
                return
            if state.action_menu_open:
                state.close_action_menu()
                return
            if state.search_focused:
                state.blur_search()
                return
            if state.marked_for_delete:
                event.app.exit(result=None)
                return
            if state.pop_drill_to_dirs():
                self._reload()
                return
            event.app.exit(result=None)

        @kb.add("c-c")
        def _cancel(event: KeyPressEvent) -> None:
            event.app.exit(result=None)

        @kb.add("space")
        def _space(event: KeyPressEvent) -> None:
            if not state.search_focused or state.confirm_delete_open or state.action_menu_open:
                return
            state.type_text(" ")
            self._reload()

        @kb.add(Keys.BracketedPaste)
        def _paste(event: KeyPressEvent) -> None:
            if state.confirm_delete_open or state.action_menu_open or not event.data:
                return
            cleaned = " ".join(event.data.splitlines()).strip()
            if cleaned:
                if not state.search_focused:
                    state.focus_search()
                state.type_text(cleaned)
                self._reload()

        @kb.add("<any>")
        def _type(event: KeyPressEvent) -> None:
            ch = event.data
            if not ch:
                return
            if state.confirm_delete_open:
                if ch in ("y", "Y"):
                    self._trigger_confirm_delete()
                elif ch in ("n", "N"):
                    state.close_delete_confirm(
                        notice="Delete cancelled (marks kept — Esc closes without deleting)."
                    )
                return
            if state.action_menu_open:
                return
            if state.search_focused:
                if ch.isprintable():
                    state.type_text(ch)
                    self._reload()
                return
            if ch == "/":
                state.focus_search()
            elif ch == "d":
                state.toggle_mark_delete()
            elif ch == "p":
                self._trigger_pin_toggle()
            elif ch in ("x", "D"):
                state.open_delete_confirm()

        return kb

    def _render_header(self) -> StyleAndTextTuples:
        frags: StyleAndTextTuples = []
        if self.state.search_focused:
            frags.append(("class:focus", " Search: "))
            if self.state.drilled_cwd:
                chip = self.state.drilled_label or self.state.drilled_cwd
                frags.append(("class:attention", f"[dir: {chip}] "))
            frags.extend([("", self.state.query), ("class:focus", "▏  ")])
        elif self.state.query:
            frags.append(("class:focus", " Filter: "))
            if self.state.drilled_cwd:
                chip = self.state.drilled_label or self.state.drilled_cwd
                frags.append(("class:attention", f"[dir: {chip}] "))
            frags.extend([("", self.state.query), ("class:muted", " (/ edit)  ")])
        else:
            if self.state.drilled_cwd:
                chip = self.state.drilled_label or self.state.drilled_cwd
                frags.append(("class:attention", f" [dir: {chip}]"))
            frags.append(("class:muted", " / search  "))

        for sc in SCOPES:
            style = "class:selected" if sc == self.state.scope else "class:muted"
            frags.extend([(style, f" {sc} "), ("", " ")])

        if self.state.marked_for_delete:
            total_marked = len(self.state.marked_for_delete)
            visible_uids = {h.card.uid for h in self.state.visible_hits}
            hidden_count = sum(
                1 for uid in self.state.marked_for_delete if uid not in visible_uids
            )
            if hidden_count > 0:
                badge = f"  [✗ {total_marked} marked · {hidden_count} hidden]"
            else:
                badge = f"  [✗ {total_marked} marked]"
            frags.append(("class:marked-delete", badge))

        if self.state.parsed.interpretation:
            frags.append(("class:muted", f" ⟶ {self.state.parsed.interpretation}"))
        if self.state.status_notice:
            frags.append(("class:attention", f"  {self.state.status_notice}"))
        elif self.state.refresh_updated > 0:
            frags.append(("class:active", f"  ↻ {self.state.refresh_updated} updated"))
        return frags

    def _render_rows(self) -> StyleAndTextTuples:
        width = max(self._list_width(), 30)
        now_ms = int(time.time() * 1000)

        if self.state.scope == "dirs":
            dirs = self.state.visible_dirs
            if not dirs:
                return [("class:muted", "  No directories match.")]
            frags: StyleAndTextTuples = []
            for idx, d in enumerate(dirs):
                selected = idx == self.state.cursor
                row_style = "class:selected" if selected else ("class:inactive" if d.hidden else "")
                marker = "❯ " if selected else "  "
                here = "◆" if _same_path(d.directory, self.state.current_cwd) else ""
                age = format_age(d.last_activity_ms, now_ms=now_ms)
                spark = format_sparkline(d.daily_counts_14d[-10:])
                branch = f" ⎇ {d.git_branch}" if d.git_branch else ""
                hidden_tag = " [hidden]" if d.hidden else ""
                right = f" {d.session_count}s {d.total_turns}t {age:>3} {spark}"
                left_budget = max(10, width - get_cwidth(right) - get_cwidth(marker) - 1)
                left = _truncate(f"{here}{d.pretty_path}{branch}{hidden_tag}", left_budget)
                pad = max(1, width - get_cwidth(marker) - get_cwidth(left) - get_cwidth(right))
                frags.append((row_style, f"{marker}{left}{' ' * pad}{right}"))
                if idx + 1 < len(dirs):
                    frags.append(("", "\n"))
            return frags

        hits = self.state.visible_hits
        if not hits:
            return [("class:muted", "  No sessions match. Try clearing filters or `/session sweep`.")]

        rows = self.state.display_rows(now_ms=now_ms)
        use_age = self.state.has_text_query
        frags = []
        for r_idx, row in enumerate(rows):
            if row.kind == "header":
                frags.append(("class:muted", f"  ── {row.label} ──"))
            else:
                assert row.item_index is not None
                hit = hits[row.item_index]
                card = hit.card
                selected = row.item_index == self.state.cursor
                pruned = card.state == "pruned"
                is_marked = self.state.is_marked_for_delete(card)
                if is_marked:
                    base_style = "class:marked-delete-selected" if selected else "class:marked-delete"
                    marker = "❯✗" if selected else " ✗"
                else:
                    base_style = (
                        "class:selected" if selected else ("class:inactive" if pruned else "")
                    )
                    marker = "❯ " if selected else "  "
                when = (
                    format_age(card.last_activity_ms, now_ms=now_ms)
                    if use_age
                    else format_time_short(card.last_activity_ms, now_ms=now_ms)
                )
                here = "◆" if _same_path(card.home_dir, self.state.current_home) else ""
                short_dir = _truncate(f"{here}{card.short_dir}", 16)

                badges: list[tuple[str, str]] = []
                if hit.live_terminal is not None:
                    badges.append(("●", "class:active"))
                if card.pinned:
                    badges.append(("★", "class:attention"))
                if card.forked_from:
                    badges.append(("⑂", "class:focus"))
                if card.worker_count > 0:
                    badges.append(("⚙", "class:muted"))
                if pruned:
                    badges.append(("⊘", "class:inactive"))
                if hit.content_only_match:
                    badges.append(("≈", "class:focus"))
                if hit.suggested_reason:
                    badges.append(("✦", "class:attention"))

                turns_str = f"{card.user_turns}t"
                badge_text = "".join(b for b, _ in badges)
                right_len = get_cwidth(turns_str) + (
                    1 + get_cwidth(badge_text) if badge_text else 0
                ) + 1
                prefix = f"{marker}{when:>5}  {_pad_right(short_dir, 16)}  "
                title_budget = max(8, width - get_cwidth(prefix) - right_len)
                title = _truncate(card.display_title, title_budget)
                pad = max(1, width - get_cwidth(prefix) - get_cwidth(title) - right_len)

                frags.append((base_style, f"{prefix}{title}{' ' * pad}{turns_str}"))
                if badges:
                    frags.append((base_style, " "))
                    for sym, sym_style in badges:
                        frags.append((base_style if (selected or is_marked) else sym_style, sym))

            if r_idx + 1 < len(rows):
                frags.append(("", "\n"))
        return frags

    def _render_snippet(self, snippet: str) -> StyleAndTextTuples:
        frags: StyleAndTextTuples = []
        pos = 0
        while pos < len(snippet):
            start = snippet.find("«", pos)
            if start == -1:
                frags.append(("", snippet[pos:]))
                break
            if start > pos:
                frags.append(("", snippet[pos:start]))
            end = snippet.find("»", start + 1)
            if end == -1:
                frags.append(("", snippet[start:]))
                break
            frags.append(("class:attention", snippet[start + 1 : end]))
            pos = end + 1
        return frags

    def _render_preview(self) -> StyleAndTextTuples:
        if self.state.confirm_delete_open:
            marked = list(self.state.marked_for_delete.values())
            frags: StyleAndTextTuples = [
                (
                    "class:marked-delete",
                    f" Confirm deletion of {len(marked)} marked session(s):\n\n",
                )
            ]
            for card in marked:
                action_tag = "purge from index" if card.state == "pruned" else "delete from disk"
                child_note = (
                    f" (+{card.worker_count} child session{'s' if card.worker_count != 1 else ''})"
                    if card.worker_count > 0
                    else ""
                )
                frags.append(
                    (
                        "class:marked-delete",
                        f"  ✗ {card.session_id}  {_truncate(card.display_title, 44)}\n",
                    )
                )
                frags.append(
                    (
                        "class:muted",
                        f"    {card.pretty_path} · {action_tag}{child_note}\n",
                    )
                )
            frags.append(
                (
                    "class:muted",
                    "\n Press y to confirm, or n / Enter / Esc to cancel without deleting.\n",
                )
            )
            return frags

        if self.state.action_menu_open:
            hit = self.state.current_hit
            frags: StyleAndTextTuples = []
            if hit is not None:
                frags.append(("class:focus", f" {hit.card.display_title}\n"))
                frags.append(("class:muted", f" {hit.card.session_id} · {hit.card.pretty_path}\n\n"))
            for idx, opt in enumerate(self.state.action_options):
                sel = idx == self.state.action_cursor
                style = "class:selected" if sel else ""
                marker = "❯ " if sel else "  "
                frags.append((style, f"{marker}{opt.label}"))
                if opt.detail:
                    frags.append(("class:muted", f"\n    {_truncate(opt.detail, 70)}"))
                frags.append(("", "\n"))
            return frags

        if self.state.scope == "dirs":
            d = self.state.current_dir
            if d is None:
                return [("class:muted", "Select a directory to inspect.")]
            frags = [
                ("class:focus", f" {d.pretty_path}"),
            ]
            if d.git_branch:
                frags.append(("class:attention", f"  ⎇ {d.git_branch}"))
            frags.append(("", "\n"))
            models_str = ", ".join(d.models[:4]) if d.models else "—"
            frags.append(
                (
                    "class:muted",
                    f" {d.session_count} sessions · {d.total_turns} turns · models: {models_str}\n\n",
                )
            )
            frags.append(("class:focus", " Recent sessions:\n"))
            for sess in d.recent_sessions[:5]:
                age = format_age(sess.last_activity_ms)
                frags.append(("", f"  • {_truncate(sess.display_title, 54)} "))
                frags.append(("class:muted", f"({age}, {sess.user_turns}t)\n"))
            return frags

        hit = self.state.current_hit
        if hit is None:
            return [("class:muted", "Select a session to preview.")]

        card = hit.card
        frags = []
        if self.state.is_marked_for_delete(card):
            banner = (
                " ✗ MARKED TO PURGE FROM INDEX — press x to confirm, d to unmark, Esc to close\n"
                if card.state == "pruned"
                else " ✗ MARKED FOR DELETE — press x to confirm, d to unmark, Esc to close\n"
            )
            frags.append(("class:marked-delete", banner))
        frags.append(("class:focus", f" {card.pretty_path}"))
        if card.git_branch:
            frags.append(("class:attention", f"  ⎇ {card.git_branch}"))
        frags.append(("", "\n"))

        t_range = f"{format_timestamp(card.created_ms)} → {format_ago(card.last_activity_ms)}"
        stats_parts = [card.session_id, t_range]
        if card.model:
            stats_parts.append(card.model)
        stats_parts.append(f"{card.user_turns}t")
        if card.total_tokens:
            stats_parts.append(f"{format_tokens(card.total_tokens)} tok")
        if card.cost_usd is not None:
            stats_parts.append(f"${card.cost_usd:.3f}")
        if card.worker_count:
            stats_parts.append(f"⚙{card.worker_count}")
        frags.append(("class:muted", " " + " · ".join(stats_parts) + "\n"))

        if hit.live_terminal is not None:
            where = f" ({hit.live_terminal.where})" if hit.live_terminal.where else ""
            frags.append(
                ("class:active", f" ● Live in Herdr {hit.live_terminal.terminal_id}{where}\n")
            )
        if hit.suggested_reason:
            frags.append(("class:attention", f" ✦ Suggested: {hit.suggested_reason}\n"))

        show_match_top = bool(hit.snippet and self.state.has_text_query)
        if show_match_top:
            frags.append(("", "\n"))
            frags.append(("class:focus", " Match:\n "))
            frags.extend(self._render_snippet(hit.snippet))
            frags.append(("", "\n"))

        if card.first_prompt:
            frags.append(("", "\n"))
            frags.append(("class:focus", " First ask:\n"))
            frags.append(("", f" {_truncate(card.first_prompt, 180)}\n"))

        if card.last_prompt or card.last_reply:
            frags.append(("", "\n"))
            frags.append(("class:focus", " Recent:\n"))
            if card.last_prompt and card.last_prompt.strip() != card.first_prompt.strip():
                frags.append(("class:muted", f" > {_truncate(card.last_prompt, 140)}\n"))
            if card.last_reply:
                frags.append(("", f" {_truncate(card.last_reply, 180)}\n"))

        if card.tools_used or card.files_touched:
            frags.append(("", "\n"))
            frags.append(("class:focus", " Tools / Files:\n"))
            if card.tools_used:
                frags.append(("class:muted", f" Tools: {_truncate(card.tools_used, 120)}\n"))
            if card.files_touched:
                frags.append(("class:muted", f" Files: {_truncate(card.files_touched, 120)}\n"))

        if hit.snippet and not show_match_top:
            frags.append(("", "\n"))
            frags.append(("class:focus", " Match:\n "))
            frags.extend(self._render_snippet(hit.snippet))
            frags.append(("", "\n"))

        return frags

    def _render_footer(self) -> StyleAndTextTuples:
        sort_label = "recency" if self.state.sort_mode == "recency" else "relevance"
        workers_label = "on" if self.state.include_workers else "off"
        line1_style = "class:focus"

        if self.state.confirm_delete_open:
            marked = list(self.state.marked_for_delete.values())
            ghost_count = sum(1 for c in marked if c.state == "pruned")
            disk_count = len(marked) - ghost_count
            if disk_count > 0:
                ghost_part = f", purge {ghost_count} pruned ghost(s)" if ghost_count else ""
                prompt = f" Delete {disk_count} session(s) from disk + index{ghost_part}?"
            else:
                prompt = f" Purge {ghost_count} pruned ghost session(s) from index?"
            line1_style = "class:marked-delete"
            line1 = f"{prompt}  [y] delete · [n/Enter/Esc] cancel"
            line2 = " Only 'y' deletes. Esc closes the browser without deleting."
        elif self.state.action_menu_open:
            line1 = " Enter: run action · ↑/↓ choose · Esc back to sessions"
            line2 = f" Tab scope · ^T workers:{workers_label} · ^S sort:{sort_label} · Esc back"
        elif self.state.search_focused:
            line1 = " Filtering (@dir, model:, 7d, pinned) · Enter/↓ back to list · ^U clear · Esc done"
            line2 = f" Tab scope · ^T workers:{workers_label} · ^S sort:{sort_label}"
        elif self.state.scope == "dirs":
            hidden_label = "on" if self.state.show_hidden_dirs else "off"
            line1 = (
                f" Enter: browse directory sessions · / search · ^X hide/unhide dir · "
                f"^H hidden:{hidden_label}"
            )
            line2 = (
                f" Tab scope · ^T workers:{workers_label} · ^S sort:{sort_label} · Esc quit"
            )
        elif self.state.marked_for_delete:
            options = self.state.current_launch_options()
            primary = options[0].label if options else "No session selected"
            line1_style = "class:marked-delete"
            line1 = (
                f" x: delete {len(self.state.marked_for_delete)} marked · d mark/unmark · "
                f"p pin · / search · Enter: {primary}"
            )
            line2 = (
                f" Esc: close without deleting · Tab scope · ^T workers:{workers_label} "
                f"· ^S sort:{sort_label}"
            )
        else:
            options = self.state.current_launch_options()
            primary = options[0].label if options else "No session selected"
            line1 = f" Enter: {primary} · d mark delete · p pin · / search · ^O actions · ^Y copy"
            line2 = (
                f" Tab scope · ^T workers:{workers_label} · ^S sort:{sort_label} · Esc quit"
            )

        return [
            (line1_style, line1),
            ("", "\n"),
            ("class:muted", line2),
        ]

    async def _run_background_refresh(self) -> None:
        if self._on_background_refresh is None:
            return
        try:
            updated = await self._on_background_refresh()
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        if updated > 0:
            self.state.refresh_updated = updated
            self._reload()
            self.app.invalidate()

    async def run_async(self) -> BrowserSelection | None:
        def _pre_run() -> None:
            if self._on_background_refresh is not None:
                self._refresh_task = asyncio.create_task(self._run_background_refresh())

        try:
            return await self.app.run_async(pre_run=_pre_run)
        finally:
            if self._refresh_stop_event is not None:
                self._refresh_stop_event.set()
            if self._refresh_task is not None and not self._refresh_task.done():
                self._refresh_task.cancel()
                try:
                    await self._refresh_task
                except asyncio.CancelledError:
                    pass


async def run_session_browser(
    state: SessionBrowserState,
    *,
    on_query_change: Callable[[SessionBrowserState], None],
    on_toggle_hide_dir: Callable[[DirSummary], bool] | None = None,
    on_toggle_pin: Callable[[SessionCard, bool], tuple[bool, str]] | None = None,
    on_confirm_delete: Callable[[Sequence[SessionCard]], dict[str, str]] | None = None,
    on_background_refresh: Callable[[], Awaitable[int]] | None = None,
    refresh_stop_event: threading.Event | None = None,
) -> BrowserSelection | None:
    """Launch the inline interactive session browser and return the chosen action."""
    browser = _SessionBrowser(
        state,
        on_query_change=on_query_change,
        on_toggle_hide_dir=on_toggle_hide_dir,
        on_toggle_pin=on_toggle_pin,
        on_confirm_delete=on_confirm_delete,
        on_background_refresh=on_background_refresh,
        refresh_stop_event=refresh_stop_event,
    )
    return await browser.run_async()
