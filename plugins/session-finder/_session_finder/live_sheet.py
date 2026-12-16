"""Native Live session browser. The plugin owns the data; Live owns the terminal."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from rich.text import Text

from fast_agent.ui.live.markdown import _wrap_cell_text
from fast_agent.ui.live.sheet_host import (
    InputEvent,
    KeyEvent,
    PasteEvent,
    SheetDetail,
    SheetFrame,
    SheetRow,
    SheetStep,
    SheetTab,
    TextEvent,
    detail_scroll_delta,
    step_list_cursor,
    step_tab_index,
)
from fast_agent.ui.live.styles import resolve_style, sanitize_display_text
from fast_agent.ui.sheet_hints import (
    PRIO_ACTION,
    action_hint,
    detail_hint,
    enter_hint,
    esc_hint,
    esc_step_hint,
    move_hint,
    scroll_hint,
)

from .picker import SCOPES, BrowserSelection, SessionBrowserState
from .render import format_age, format_ago, format_sparkline, format_tokens

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .models import DirSummary, SearchHit, SessionCard

_TABS = tuple(SheetTab(scope.title(), key=scope) for scope in SCOPES)
_VERBS = {
    "noop_current": "current",
    "focus_herdr": "focus",
    "prefill_resume": "resume here",
    "open_herdr_pane": "open pane",
    "open_tmux_window": "open window",
    "copy_command": "copy command",
    "show_summary": "summary",
    "insert_reference": "insert",
}


def _clean(value: str) -> str:
    return sanitize_display_text(value, preserve_newlines=False)


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _line(value: str, slot: str = "text") -> Text:
    return Text(_clean(value), style=resolve_style(slot))


def _snippet(value: str) -> Text:
    line = Text()
    for i, part in enumerate(re.split("«([^»]+)»", _clean(value))):
        line.append(part, style=resolve_style("state.attention" if i % 2 else "text"))
    return line


def _session_row(hit: SearchHit, state: SessionBrowserState) -> SheetRow:
    card = hit.card
    glyph, slot = "", "muted"
    if state.is_marked_for_delete(card):
        glyph, slot = "✗", "state.fail"
    elif hit.live_terminal:
        glyph, slot = "●", "state.pulse"
    elif card.pinned:
        glyph, slot = "★", "state.attention"
    elif card.parent_uid:
        glyph = "↳"
    elif card.forked_from:
        glyph = "⑂"
    return SheetRow(
        key=card.uid,
        state_glyph=glyph,
        state_slot=slot,
        label=_clean(card.display_title),
        meta=_clean(card.short_dir) if state.scope == "all" and not state.drilled_cwd else "",
        trail=format_age(card.last_activity_ms),
        trail_slot="state.pulse" if hit.live_terminal else "muted",
        dim=card.state == "pruned",
    )


def _directory_row(d: DirSummary) -> SheetRow:
    return SheetRow(
        key=d.directory,
        label=_clean(d.short_label),
        meta=format_sparkline(d.daily_counts_14d),
        meta_slot="role.peer",
        trail=f"{d.session_count} · {format_age(d.last_activity_ms)}",
        badge="hidden" if d.hidden else "",
        dim=d.hidden,
    )


def _session_lines(hit: SearchHit) -> list[Text]:
    c = hit.card
    path = " · ".join(filter(None, [c.pretty_path, c.git_branch]))
    lines = [_line(c.display_title, "strong"), _line(path, "role.peer")]
    if hit.live_terminal:
        live = hit.live_terminal
        lines.append(
            _line(
                " · ".join(filter(None, [f"● {live.terminal_id}", live.where, live.status])),
                "state.pulse",
            )
        )
    stats = [c.model, _count(c.user_turns, "turn"), f"{format_tokens(c.total_tokens)} tokens"]
    if c.cost_usd is not None:
        stats.append(f"${c.cost_usd:.2f}")
    lines.append(_line(" · ".join(filter(None, stats)), "muted"))
    if hit.snippet:
        lines.extend([Text(), _line("Match", "focus"), _snippet(hit.snippet)])
    for label, value, slot in (
        ("First prompt", c.first_prompt, "role.user_strong"),
        ("Latest prompt", c.last_prompt, "role.user_strong"),
        ("Last reply", c.last_reply, "role.assistant_strong"),
    ):
        if (
            not value
            or value == c.display_title
            or (label == "First prompt" and value == c.last_prompt)
        ):
            continue
        lines.extend([Text(), _line(label, slot), _line(value)])
    flags = [
        c.session_id,
        "pinned" if c.pinned else "",
        c.kind if c.kind != "human" else "",
        "pruned" if c.state == "pruned" else "",
        f"fork of {c.forked_from}" if c.forked_from else "",
    ]
    lines.extend([Text(), _line(" · ".join(filter(None, flags)), "muted")])
    return lines


def _directory_lines(d: DirSummary) -> list[Text]:
    lines = [
        _line(d.pretty_path, "strong"),
        _line(" · ".join(filter(None, [d.github_repo, d.git_branch])), "role.peer"),
        _line(
            f"{_count(d.session_count, 'session')} · {_count(d.total_turns, 'turn')} · {format_ago(d.last_activity_ms)}"
        ),
        _line(f"{format_sparkline(d.daily_counts_14d)}  last 14 days", "focus"),
        _line(" · ".join(d.models), "muted"),
    ]
    if d.recent_sessions:
        lines.extend([Text(), _line("Recent sessions", "strong")])
        lines.extend(
            _line(f"{format_age(c.last_activity_ms):>4}  {c.display_title}")
            for c in d.recent_sessions
        )
    return lines


class SessionFinderSheet:
    def __init__(
        self,
        state: SessionBrowserState,
        *,
        prepare: Callable[[], Awaitable[None]],
        read: Callable[[SessionBrowserState], None],
        refresh: Callable[[], Awaitable[int]],
        toggle_hide: Callable[[DirSummary], bool],
        toggle_pin: Callable[[SessionCard, bool], tuple[bool, str]],
        confirm_delete: Callable[[list[SessionCard]], dict[str, str]],
    ) -> None:
        self.state = state
        self._prepare = prepare
        self._read = read
        self._refresh = refresh
        self._toggle_hide = toggle_hide
        self._toggle_pin = toggle_pin
        self._confirm_delete = confirm_delete
        self._redraw: Callable[[], None] = lambda: None
        self._busy = ""
        self._delete_ready_at: float | None = None
        self._ready = False
        self._loading = True
        self._revision = 0
        self._scroll = 0
        self._detail = True
        self._error = ""

    def set_redraw_callback(self, callback: Callable[[], None]) -> None:
        self._redraw = callback

    def initial_effect(self) -> Callable[[], Awaitable[None]]:
        return self._start

    async def _start(self) -> None:
        try:
            await self._prepare()
        finally:
            self._ready = True
        await self._load(self._revision)
        self._redraw()
        updated = await self._refresh()
        if updated and not self._loading and not self._busy:
            await self._load(self._revision, background=True)

    async def _load(self, revision: int, *, background: bool = False) -> None:
        # Never publish a stale query or shift the user's selection during a refresh.
        s = self.state
        request = replace(s)
        try:
            await asyncio.to_thread(self._read, request)
        except Exception:
            if revision != self._revision or background:
                return
            raise
        if revision != self._revision:
            return
        if background:
            request.sort_mode = s.sort_mode
            if s.action_menu_open or s.confirm_delete_open:
                return
            if s.current_dir:
                keys = [d.directory for d in request.visible_dirs]
                key = s.current_dir.directory
            elif s.current_hit:
                keys = [h.card.uid for h in request.visible_hits]
                key = s.current_hit.card.uid
            else:
                keys, key = [], ""
            if key in keys:
                s.cursor = keys.index(key)
            elif key:
                # The old item disappeared; clamp to its nearest neighbour.
                self._scroll = 0
        s.hits, s.dirs, s.parsed = request.hits, request.dirs, request.parsed
        s.clamp_cursor()
        self._loading = False

    def _reload(self, *, typing: bool = False) -> SheetStep[BrowserSelection]:
        self._revision += 1
        self._scroll = 0
        self._loading = True
        self._error = ""
        self.state.hits = []
        self.state.dirs = []
        revision = self._revision

        async def search() -> None:
            if typing:
                await asyncio.sleep(0.09)
            if revision == self._revision:
                await self._load(revision)

        return SheetStep(effect=search if self._ready else None)

    def on_effect_error(self, exc: Exception) -> None:
        self._loading = False
        self._error = _clean(str(exc))

    def _preview(
        self, lines: list[Text], cols: int, *, title: str = "", meta: str = ""
    ) -> SheetDetail:
        width = cols - 4 if cols < 96 else cols - int((cols - 1) * 0.44) - 5
        wrapped = [part for line in lines for part in _wrap_cell_text(line, max(8, width))]
        self._scroll = min(self._scroll, max(0, len(wrapped) - 1))
        return SheetDetail(
            lines=wrapped, title=_clean(title), meta=_clean(meta), scroll=self._scroll
        )

    def _delete_frame(self) -> SheetFrame:
        # A single terminal read can contain mark, review and confirm. Arm only
        # after the host has requested the warning frame, never on the opener.
        if self._delete_ready_at is None:
            self._delete_ready_at = time.monotonic() + 0.35
        cards = list(self.state.marked_for_delete.values())
        rows = []
        for c in cards:
            action = "purge index" if c.state == "pruned" else "delete from disk"
            if c.worker_count:
                action += f" + {c.worker_count} children"
            rows.append(
                SheetRow(
                    key=c.uid,
                    label=_clean(f"{c.session_id} · {c.display_title}"),
                    meta=_clean(c.pretty_path),
                    trail=action,
                    trail_slot="state.fail",
                )
            )
        return SheetFrame(
            title=f"Delete {_count(len(cards), 'marked session')}?",
            rows=rows,
            cursor=self._scroll,
            tall=True,
            fill_height=True,
            status=self.state.status_notice
            or "Permanently deletes files and children. Pruned sessions leave the index only.",
            status_kind="warning",
            hints=(
                move_hint("review"),
                action_hint("y", "delete", priority=PRIO_ACTION),
                esc_hint("cancel"),
            ),
        )

    def _action_frame(self, cols: int) -> SheetFrame:
        s = self.state
        hit = s.current_hit
        assert hit is not None
        option = s.action_options[s.action_cursor]
        lines = [
            _line(hit.card.display_title, "strong"),
            _line(hit.card.pretty_path, "role.peer"),
            Text(),
            _line(option.label, "focus"),
            _line(option.detail),
        ]
        return SheetFrame(
            title="sessions · actions",
            rows=tuple(SheetRow(key=o.action, label=_clean(o.label)) for o in s.action_options),
            cursor=s.action_cursor,
            detail=self._preview(lines, cols) if self._detail else None,
            hints=(move_hint(), enter_hint(_VERBS[option.action]), detail_hint(), esc_hint("back")),
            tall=True,
            fill_height=True,
        )

    def frame(self, *, cols: int = 100) -> SheetFrame:
        s = self.state
        if s.confirm_delete_open:
            return self._delete_frame()
        if s.action_menu_open:
            return self._action_frame(cols)

        dirs = s.scope == "dirs"
        detail = None
        verb = "open"
        if dirs:
            rows = [_directory_row(d) for d in s.visible_dirs]
            directory = s.current_dir
            if directory and self._detail:
                detail = self._preview(_directory_lines(directory), cols)
        else:
            rows = [_session_row(hit, s) for hit in s.visible_hits]
            selection = s.selected_action()
            if selection:
                verb = _VERBS[selection.option.action]
            hit = s.current_hit
            if hit and self._detail:
                detail = self._preview(
                    _session_lines(hit),
                    cols,
                    title="★ pinned" if hit.card.pinned else "session",
                    meta=format_ago(hit.card.last_activity_ms),
                )

        summary = [
            ("1 directory" if len(rows) == 1 else f"{len(rows)} directories")
            if dirs
            else _count(len(rows), "session")
        ]
        if dirs:
            if s.dirs_window_label:
                summary.append(s.dirs_window_label)
            if s.show_hidden_dirs:
                summary.append("hidden included")
        else:
            summary.append(s.sort_mode if s.has_text_query else "recent")
        if s.include_workers:
            summary.append("workers")
        if s.marked_for_delete:
            summary.append(f"{len(s.marked_for_delete)} marked")

        hints = [move_hint(), action_hint("tab", "scope", priority=PRIO_ACTION)]
        if not s.search_focused:
            hints.append(action_hint("/", "search", priority=PRIO_ACTION))
        if rows:
            hints.append(enter_hint("results" if s.search_focused else verb))
            if dirs:
                hints.extend(
                    [action_hint("ctrl+x", "restore" if directory and directory.hidden else "hide")]
                )
            else:
                hints.append(action_hint("ctrl+o", "actions", priority=PRIO_ACTION))
                if not s.search_focused:
                    hints.extend([action_hint("p", "pin"), action_hint("d", "mark")])
                hints.extend([action_hint("ctrl+y", "copy"), action_hint("ctrl+s", "sort")])
            hints.extend([detail_hint(), scroll_hint()])
        if dirs and not s.search_focused:
            hints.append(action_hint("h", "hidden", priority=PRIO_ACTION))
        if s.marked_for_delete and not s.search_focused:
            hints.append(action_hint("x", "review", priority=PRIO_ACTION))
        hints.extend(
            [
                action_hint("ctrl+t", "workers"),
                esc_step_hint(
                    has_query=bool(s.query), in_subview=s.drilled_from_dirs or s.search_focused
                ),
            ]
        )
        empty = {
            "live": "No live panes found.",
            "dirs": "No matching directories.",
            "here": "No sessions here. Try All.",
        }.get(s.scope, "No matching sessions.")
        if self._loading:
            empty = "Searching sessions…" if self._ready else "Checking workspaces and live panes…"
        return SheetFrame(
            title="sessions" + (f" · {_clean(s.drilled_label)}" if s.drilled_label else ""),
            summary="searching…" if self._loading else " · ".join(summary),
            tabs=_TABS,
            active_tab=SCOPES.index(s.scope),
            query=_clean(s.query),
            query_label="search" if s.search_focused else "filter",
            query_placeholder="name, path or branch…"
            if dirs
            else "text, @workspace, model:…, since:7d, is:pinned",
            rows=rows,
            cursor=s.cursor if rows else -1,
            detail=detail,
            status=self._busy or self._error or _clean(s.status_notice),
            status_kind="error" if self._error else "info",
            empty_message=empty,
            hints=(esc_hint("close"),) if self._busy else tuple(hints),
            tall=True,
            fill_height=True,
        )

    def _write(
        self, label: str, operation: Callable[[], Awaitable[None]]
    ) -> SheetStep[BrowserSelection]:
        self._revision += 1
        self._busy = label
        self._error = ""

        async def run() -> None:
            try:
                await operation()
                await self._load(self._revision)
            finally:
                self._busy = ""

        return SheetStep(effect=run)

    def _pin(self) -> SheetStep[BrowserSelection]:
        s = self.state
        allowed, card, notice = s.can_toggle_pin()
        if not allowed or not card:
            s.status_notice = notice
            return SheetStep()

        async def pin() -> None:
            ok, message = await asyncio.to_thread(self._toggle_pin, card, not card.pinned)
            if ok:
                s.apply_pin_result(card.uid, not card.pinned)
            s.status_notice = message

        return self._write("Updating pin…", pin)

    def handle(self, event: InputEvent) -> SheetStep[BrowserSelection]:
        s = self.state
        key = event.name if isinstance(event, KeyEvent) else ""
        index = event.row_index if isinstance(event, KeyEvent) else None
        ch = event.text if isinstance(event, TextEvent) else ""
        if key == "ctrl_c" or (self._busy and key == "escape"):
            return SheetStep(done=True)
        if self._busy:
            return SheetStep()

        if s.confirm_delete_open:
            target = step_list_cursor(self._scroll, len(s.marked_for_delete), key, row_index=index)
            if target is not None:
                self._scroll = target
            elif ch in ("y", "Y"):
                if self._delete_ready_at is None or time.monotonic() < self._delete_ready_at:
                    s.status_notice = "Not deleted. Review the selection, then press y again to delete permanently."
                    return SheetStep()
                cards = list(s.marked_for_delete.values())
                s.close_delete_confirm()
                self._scroll = 0

                async def delete() -> None:
                    outcomes = await asyncio.to_thread(self._confirm_delete, cards)
                    s.apply_delete_outcomes(outcomes)

                return self._write("Deleting marked sessions…", delete)
            elif key in ("escape", "enter") or ch in ("n", "N"):
                self._scroll = 0
                s.close_delete_confirm(notice="Delete cancelled · marks kept")
            return SheetStep()

        delta = detail_scroll_delta(event)
        if delta:
            self._scroll = max(0, self._scroll + delta)
            return SheetStep()

        menu = s.action_menu_open
        target = step_list_cursor(
            s.action_cursor if menu else s.cursor,
            len(s.action_options) if menu else s.visible_count,
            key,
            row_index=index,
        )
        if target is not None:
            s.move_to(target)
            s.blur_search()
            s.status_notice = ""
            self._scroll = 0
            return SheetStep()
        if menu:
            if key in ("escape", "ctrl_o"):
                s.close_action_menu()
                self._scroll = 0
            elif key == "enter":
                return SheetStep(done=True, result=s.selected_action())
            elif ch == "?" or key == "f1":
                self._detail = not self._detail
            return SheetStep()

        s.status_notice = ""
        if key == "escape":
            if s.query:
                s.query = ""
                s.cursor = 0
                s.blur_search()
                return self._reload()
            if s.search_focused:
                s.blur_search()
                return SheetStep()
            if s.pop_drill_to_dirs():
                return self._reload()
            return SheetStep(done=True)

        tab = SCOPES.index(s.scope)
        next_tab = step_tab_index(tab, len(SCOPES), key)
        if next_tab is not None:
            s.cycle_scope(next_tab - tab)
            s.blur_search()
            return self._reload()
        if key == "ctrl_t":
            s.toggle_workers()
            return self._reload()
        if key == "ctrl_s" and s.scope != "dirs":
            s.toggle_sort()
            self._scroll = 0
        elif key == "ctrl_f" or (ch == "/" and not s.search_focused):
            s.focus_search()
        elif key in ("ctrl_h", "backspace") and s.search_focused and not s.query:
            return SheetStep()
        elif key == "backspace" and (s.query or s.drilled_from_dirs):
            s.backspace()
            return self._reload(typing=bool(s.query))
        elif (
            s.scope == "dirs"
            and not s.search_focused
            and (ch == "h" or (not s.query and key in ("ctrl_h", "backspace")))
        ):
            s.toggle_hidden_dirs()
            return self._reload()
        elif key in ("ctrl_u", "ctrl_w"):
            if key == "ctrl_u":
                s.query = ""
                s.cursor = 0
            else:
                s.delete_word()
            return self._reload(typing=bool(s.query))
        elif key == "enter":
            if s.search_focused:
                s.blur_search()
            elif s.drill_into_current_dir():
                return self._reload()
            elif selection := s.selected_action():
                return SheetStep(done=True, result=selection)
        elif key == "ctrl_o":
            s.blur_search()
            s.open_action_menu()
            self._scroll = 0
        elif key == "ctrl_y":
            if selection := s.copy_action():
                return SheetStep(done=True, result=selection)
            s.status_notice = "No resume command for this selection."
        elif key == "ctrl_x" and (directory := s.current_dir):

            async def hide() -> None:
                if await asyncio.to_thread(self._toggle_hide, directory):
                    verb = "Restored" if directory.hidden else "Hidden"
                    s.status_notice = f"{verb}: {directory.short_label}"
                else:
                    s.status_notice = "No matching workspace."

            return self._write("Updating directory…", hide)
        elif key == "f1" or (ch == "?" and not s.search_focused):
            self._detail = not self._detail
        elif not s.search_focused and ch == "p":
            return self._pin()
        elif not s.search_focused and ch == "d":
            s.toggle_mark_delete()
        elif not s.search_focused and (key == "delete" or ch in ("x", "D")):
            self._scroll = 0
            if not self._loading:
                self._delete_ready_at = None
                s.open_delete_confirm()
        else:
            if isinstance(event, PasteEvent):
                ch = _clean(event.text).strip()
            if key == "space":
                ch = " "
            if ch and ch.isprintable():
                s.focus_search()
                s.type_text(ch)
                return self._reload(typing=True)
        return SheetStep()
