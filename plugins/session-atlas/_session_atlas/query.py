"""Facet parsing, time-window resolution, and instant card matching."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from .models import ParsedQuery, SessionCard

if TYPE_CHECKING:
    from collections.abc import Sequence

_RELATIVE_WINDOW_RE = re.compile(r"^(?P<count>\d+)(?P<unit>[hdw])$")
_WORD_SPLIT_RE = re.compile(r"[\s_/.-]+")
_FTS_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

STOPWORDS: frozenset[str] = frozenset(
    {
        "can",
        "you",
        "find",
        "me",
        "the",
        "session",
        "sessions",
        "where",
        "we",
        "when",
        "what",
        "did",
        "in",
        "on",
        "about",
        "with",
        "for",
        "a",
        "an",
        "to",
        "of",
        "was",
        "is",
        "it",
        "that",
        "this",
        "talked",
        "worked",
        "built",
        "show",
    }
)

_MS_PER_HOUR = 3_600_000
_MS_PER_DAY = 86_400_000


def _local_midnight_ms(now_ms: int) -> int:
    local_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=UTC).astimezone()
    midnight = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp() * 1000)


def parse_window_ms(
    token: str,
    *,
    now_ms: int | None = None,
) -> tuple[int | None, str | None]:
    """Parse a time-window token into ``(since_ms, normalized_label)``.

    Supports ``today``, ``yesterday``, ``this week``, ``last week``, ``last month``,
    ``all``, and relative durations like ``24h``, ``3d``, ``7d``, ``14d``, ``30d``,
    ``90d``, or ``2w``. Raises ``ValueError`` for unrecognized windows.
    """
    current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    cleaned = " ".join(token.strip().casefold().split())
    if not cleaned:
        raise ValueError("Time window cannot be empty")

    if cleaned == "all":
        return None, "all"
    if cleaned == "today":
        return _local_midnight_ms(current_ms), "today"
    if cleaned == "yesterday":
        return _local_midnight_ms(current_ms) - _MS_PER_DAY, "yesterday"
    if cleaned == "this week":
        local_dt = datetime.fromtimestamp(current_ms / 1000.0, tz=UTC).astimezone()
        monday = (local_dt - timedelta(days=local_dt.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return int(monday.timestamp() * 1000), "this week"
    if cleaned == "last week":
        return current_ms - 7 * _MS_PER_DAY, "last week"
    if cleaned == "last month":
        return current_ms - 30 * _MS_PER_DAY, "last month"

    match = _RELATIVE_WINDOW_RE.match(cleaned)
    if match:
        count = int(match.group("count"))
        unit = match.group("unit")
        if count <= 0:
            raise ValueError(f"Window count must be positive: {token!r}")
        if unit == "h":
            return current_ms - count * _MS_PER_HOUR, f"{count}h"
        if unit == "d":
            return current_ms - count * _MS_PER_DAY, f"{count}d"
        if unit == "w":
            return current_ms - count * 7 * _MS_PER_DAY, f"{count}w"

    raise ValueError(f"Unsupported time window: {token!r}")


def _sanitize_fts_terms(tokens: Sequence[str]) -> tuple[str, ...]:
    """Extract safe Unicode word FTS5 terms from arbitrary user tokens."""
    out: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        for piece in _FTS_TOKEN_RE.findall(token):
            folded = piece.casefold()
            if folded and folded not in seen:
                seen.add(folded)
                out.append(folded)
    return tuple(out)


def filter_stopwords(terms: Sequence[str]) -> tuple[str, ...]:
    """Remove conversational stopwords while keeping all terms if none remain."""
    filtered = tuple(term for term in terms if term.casefold() not in STOPWORDS)
    return filtered if filtered else tuple(terms)


def _split_query_tokens(raw: str) -> list[tuple[str, bool]]:
    """Split query into ``(token, was_quoted)`` pairs without crashing on unclosed quotes."""
    stripped = raw.strip()
    if not stripped:
        return []
    tokens: list[tuple[str, bool]] = []
    buf: list[str] = []
    quote: str | None = None
    quoted = False
    i = 0
    n = len(stripped)
    while i < n:
        ch = stripped[i]
        if quote is not None:
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < n and stripped[i + 1] in {'"', "\\"}:
                buf.append(stripped[i + 1])
                i += 1
            else:
                buf.append(ch)
        else:
            if ch in {"'", '"'}:
                quote = ch
                quoted = True
            elif ch.isspace():
                if buf or quoted:
                    tokens.append(("".join(buf), quoted))
                    buf = []
                    quoted = False
            else:
                buf.append(ch)
        i += 1
    if buf or quoted:
        tokens.append(("".join(buf), quoted))
    return tokens


def _try_parse_natural_phrase(
    tokens: list[tuple[str, bool]],
    index: int,
    *,
    now_ms: int,
) -> tuple[int, int | None, int | None, str | None] | None:
    """Match unquoted multi-word natural time phrases at ``tokens[index:]``.

    Returns ``(consumed_count, since_ms, until_ms, label)`` or ``None``.
    """
    word_raw, word_quoted = tokens[index]
    if word_quoted:
        return None
    word = word_raw.casefold()
    remaining = len(tokens) - index

    if remaining >= 2 and word == "this":
        nxt_raw, nxt_quoted = tokens[index + 1]
        if not nxt_quoted and nxt_raw.casefold() == "week":
            since_ms, label = parse_window_ms("this week", now_ms=now_ms)
            return 2, since_ms, None, label

    if remaining >= 2 and word == "last":
        nxt_raw, nxt_quoted = tokens[index + 1]
        if nxt_quoted:
            return None
        nxt = nxt_raw.casefold()
        if nxt == "week":
            since_ms, label = parse_window_ms("last week", now_ms=now_ms)
            return 2, since_ms, None, label
        if nxt == "month":
            since_ms, label = parse_window_ms("last month", now_ms=now_ms)
            return 2, since_ms, None, label
        if remaining >= 3 and nxt.isdigit():
            unit_raw, unit_quoted = tokens[index + 2]
            if unit_quoted:
                return None
            unit_word = unit_raw.casefold()
            unit_map = {
                "h": "h",
                "hr": "h",
                "hrs": "h",
                "hour": "h",
                "hours": "h",
                "d": "d",
                "day": "d",
                "days": "d",
                "w": "w",
                "wk": "w",
                "wks": "w",
                "week": "w",
                "weeks": "w",
            }
            unit = unit_map.get(unit_word)
            if unit is not None and int(nxt) > 0:
                since_ms, label = parse_window_ms(f"{nxt}{unit}", now_ms=now_ms)
                return 3, since_ms, None, label

    return None


def _build_interpretation(
    *,
    text_query: str,
    directory_filter: str | None,
    model_filter: str | None,
    machine_filter: str | None,
    since_label: str | None,
    pinned_only: bool,
    live_only: bool,
    forked_only: bool,
    include_workers: bool,
    include_all_kinds: bool,
) -> str:
    parts: list[str] = []
    if text_query:
        parts.append(f'text "{text_query}"')
    if directory_filter:
        parts.append(f"@{directory_filter}")
    if model_filter:
        parts.append(f"model:{model_filter}")
    if machine_filter:
        parts.append(f"machine:{machine_filter}")
    if since_label and since_label != "all":
        parts.append(f"since {since_label}")
    if pinned_only:
        parts.append("pinned")
    if live_only:
        parts.append("live")
    if forked_only:
        parts.append("forked")
    if include_all_kinds:
        parts.append("all kinds")
    elif include_workers:
        parts.append("+workers")
    return " · ".join(parts)


def parse_query(
    raw: str,
    *,
    known_dirs: Sequence[str] = (),
    known_models: Sequence[str] = (),
    now_ms: int | None = None,
    natural_time: bool = True,
) -> ParsedQuery:
    """Parse free-text search input into structured facets and sanitized FTS5 terms."""
    del known_dirs, known_models  # Reserved for future disambiguation hints.
    current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    tokens = _split_query_tokens(raw)

    free_tokens: list[str] = []
    directory_filter: str | None = None
    model_filter: str | None = None
    machine_filter: str | None = None
    since_ms: int | None = None
    until_ms: int | None = None
    since_label: str | None = None
    soft_time_fallback: str | None = None
    pinned_only = False
    live_only = False
    forked_only = False
    include_workers = False
    include_all_kinds = False

    standalone = len(tokens) == 1
    index = 0
    while index < len(tokens):
        token, was_quoted = tokens[index]
        if was_quoted:
            free_tokens.append(token)
            index += 1
            continue

        lowered = token.casefold()
        prev_is_time_prep = (
            index > 0
            and not tokens[index - 1][1]
            and tokens[index - 1][0].casefold() in {"since", "from"}
            and bool(free_tokens)
            and free_tokens[-1].casefold() in {"since", "from"}
        )

        # Multi-word natural time phrases (this week, last week, last month, last 3 days)
        # Only allowed when standalone, at the very end, or preceded by since/from.
        if natural_time and since_label is None:
            phrase = _try_parse_natural_phrase(tokens, index, now_ms=current_ms)
            if phrase is not None:
                consumed, p_since, p_until, p_label = phrase
                is_standalone_phrase = index == 0 and consumed == len(tokens)
                is_trailing_phrase = index + consumed == len(tokens)
                if is_standalone_phrase or is_trailing_phrase or prev_is_time_prep:
                    if prev_is_time_prep:
                        free_tokens.pop()
                    elif not is_standalone_phrase:
                        soft_time_fallback = p_label
                    since_ms, until_ms, since_label = p_since, p_until, p_label
                    index += consumed
                    continue

        if token.startswith("@") and len(token) > 1:
            directory_filter = token[1:].strip() or directory_filter
            index += 1
            continue

        if lowered.startswith("dir:") and len(token) > 4:
            directory_filter = token[4:].strip() or directory_filter
            index += 1
            continue

        if lowered.startswith("model:") and len(token) > 6:
            model_filter = token[6:].strip() or model_filter
            index += 1
            continue

        if lowered.startswith("machine:") and len(token) > 8:
            machine_filter = token[8:].strip() or machine_filter
            index += 1
            continue

        if lowered.startswith("since:") and len(token) > 6:
            raw_window = token[6:].strip()
            try:
                since_ms, since_label = parse_window_ms(raw_window, now_ms=current_ms)
                until_ms = (
                    _local_midnight_ms(current_ms) if since_label == "yesterday" else None
                )
                soft_time_fallback = None
            except ValueError:
                free_tokens.append(token)
            index += 1
            continue

        if lowered in {"is:pinned", "is:pin"} or (standalone and lowered == "pinned"):
            pinned_only = True
            index += 1
            continue

        if lowered == "is:live" or (standalone and lowered == "live"):
            live_only = True
            index += 1
            continue

        if lowered in {"is:fork", "is:forked"} or (standalone and lowered == "forked"):
            forked_only = True
            index += 1
            continue

        if lowered in {"is:workers", "is:worker", "is:children"}:
            include_workers = True
            index += 1
            continue

        if lowered in {"is:all", "--all"}:
            include_all_kinds = True
            index += 1
            continue

        # Single-word natural time tokens (today, yesterday, 24h, 7d, 30d, ...)
        # Only allowed when standalone, at the very end, or preceded by since/from.
        if (
            natural_time
            and since_label is None
            and (standalone or index == len(tokens) - 1 or prev_is_time_prep)
            and (lowered in {"today", "yesterday"} or _RELATIVE_WINDOW_RE.match(lowered))
        ):
            try:
                since_ms, since_label = parse_window_ms(lowered, now_ms=current_ms)
                until_ms = (
                    _local_midnight_ms(current_ms) if since_label == "yesterday" else None
                )
                if prev_is_time_prep:
                    free_tokens.pop()
                elif not standalone:
                    soft_time_fallback = since_label
                index += 1
                continue
            except ValueError:
                pass

        free_tokens.append(token)
        index += 1

    text_query = " ".join(free_tokens).strip()
    fts_terms = _sanitize_fts_terms(free_tokens)
    interpretation = _build_interpretation(
        text_query=text_query,
        directory_filter=directory_filter,
        model_filter=model_filter,
        machine_filter=machine_filter,
        since_label=since_label,
        pinned_only=pinned_only,
        live_only=live_only,
        forked_only=forked_only,
        include_workers=include_workers,
        include_all_kinds=include_all_kinds,
    )
    return ParsedQuery(
        raw=raw,
        fts_terms=fts_terms,
        text_query=text_query,
        directory_filter=directory_filter,
        model_filter=model_filter,
        machine_filter=machine_filter,
        since_ms=since_ms,
        until_ms=until_ms,
        since_label=since_label,
        soft_time_fallback=soft_time_fallback,
        pinned_only=pinned_only,
        live_only=live_only,
        forked_only=forked_only,
        include_workers=include_workers,
        include_all_kinds=include_all_kinds,
        interpretation=interpretation,
    )


def matches_card_instant(card: SessionCard, text_query: str) -> bool:
    """Fast substring + word-prefix matcher over visible card metadata."""
    cleaned = text_query.strip().casefold()
    if not cleaned:
        return True

    haystack = " ".join(
        part
        for part in (
            card.display_title,
            card.title,
            card.label,
            card.first_prompt,
            card.last_prompt,
            card.short_dir,
            card.effective_cwd,
            card.pretty_path,
            card.git_branch,
            card.github_repo,
            card.model,
            card.models,
            card.active_agent,
            card.session_id,
            card.tools_used,
            card.files_touched,
        )
        if part
    ).casefold()
    if not haystack:
        return False

    words = [word for word in _WORD_SPLIT_RE.split(haystack) if word]
    for token in cleaned.split():
        if token in haystack:
            continue
        if any(word.startswith(token) for word in words):
            continue
        return False
    return True
