"""SQLite WAL + FTS5 persistent store for session-finder."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Self
from urllib.parse import quote

from .models import (
    DEFAULT_MACHINE,
    SCHEMA_VERSION,
    DirSummary,
    HomeRecord,
    IndexedSessionBundle,
    ParsedQuery,
    SearchHit,
    SessionCard,
    StoreStatus,
    collapse_home,
    read_git_info,
    short_directory_label,
)
from .query import filter_stopwords, matches_card_instant

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

DB_FILENAME = "finder.sqlite3"
_MS_PER_DAY = 86_400_000
_SAFE_FTS_PIECE_RE = re.compile(r"[^\W_]+", re.UNICODE)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS homes (
    home_dir TEXT NOT NULL,
    machine TEXT NOT NULL DEFAULT 'local',
    workspace_dir TEXT NOT NULL,
    hidden INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'sweep',
    first_seen_ms INTEGER NOT NULL DEFAULT 0,
    last_scan_ms INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (machine, home_dir)
);

CREATE TABLE IF NOT EXISTS sessions (
    uid TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    home_dir TEXT NOT NULL,
    workspace_dir TEXT NOT NULL,
    session_dir TEXT NOT NULL,
    machine TEXT NOT NULL DEFAULT 'local',
    parent_uid TEXT,
    kind TEXT NOT NULL DEFAULT 'human',
    state TEXT NOT NULL DEFAULT 'present',
    cwd TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL DEFAULT '',
    git_branch TEXT NOT NULL DEFAULT '',
    github_repo TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    first_prompt TEXT NOT NULL DEFAULT '',
    last_prompt TEXT NOT NULL DEFAULT '',
    last_reply TEXT NOT NULL DEFAULT '',
    prompts_preview TEXT NOT NULL DEFAULT '[]',
    active_agent TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    models TEXT NOT NULL DEFAULT '',
    shell_enabled INTEGER NOT NULL DEFAULT 0,
    user_turns INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    created_ms INTEGER NOT NULL DEFAULT 0,
    last_activity_ms INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    forked_from TEXT,
    acp_session_id TEXT,
    resumable INTEGER NOT NULL DEFAULT 1,
    terminal_id TEXT,
    terminal_active INTEGER NOT NULL DEFAULT 0,
    tools_used TEXT NOT NULL DEFAULT '',
    files_touched TEXT NOT NULL DEFAULT '',
    worker_count INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL DEFAULT '',
    indexed_ms INTEGER NOT NULL DEFAULT 0,
    source_schema INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sessions_activity ON sessions(last_activity_ms DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_home_state ON sessions(machine, home_dir, state);
CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_uid);
CREATE INDEX IF NOT EXISTS idx_sessions_sid ON sessions(session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_kind_state ON sessions(kind, state);
CREATE INDEX IF NOT EXISTS idx_sessions_dir ON sessions(machine, session_dir);

CREATE VIRTUAL TABLE IF NOT EXISTS session_text USING fts5(
    uid UNINDEXED,
    title,
    prompts,
    replies,
    place,
    tokenize='porter unicode61 remove_diacritics 2',
    prefix='2 3'
);

CREATE TABLE IF NOT EXISTS suggestions (
    uid TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    created_ms INTEGER NOT NULL
);
"""

_SESSION_COLUMNS = (
    "uid",
    "session_id",
    "home_dir",
    "workspace_dir",
    "session_dir",
    "machine",
    "parent_uid",
    "kind",
    "state",
    "cwd",
    "repo_root",
    "git_branch",
    "github_repo",
    "title",
    "label",
    "first_prompt",
    "last_prompt",
    "last_reply",
    "prompts_preview",
    "active_agent",
    "model",
    "models",
    "shell_enabled",
    "user_turns",
    "total_tokens",
    "cost_usd",
    "created_ms",
    "last_activity_ms",
    "pinned",
    "forked_from",
    "acp_session_id",
    "resumable",
    "terminal_id",
    "terminal_active",
    "tools_used",
    "files_touched",
    "worker_count",
    "fingerprint",
    "indexed_ms",
    "source_schema",
)

_SELECT_SESSION_COLS = ", ".join(f"s.{col}" for col in _SESSION_COLUMNS if col != "worker_count")
_WORKER_COUNT_JOIN = (
    "LEFT JOIN ("
    "SELECT parent_uid, COUNT(*) AS computed_worker_count "
    "FROM sessions WHERE parent_uid IS NOT NULL GROUP BY parent_uid"
    ") wc ON wc.parent_uid = s.uid"
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _safe_chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def resolve_data_dir(config: Mapping[str, object] | None = None) -> Path:
    """Resolve the session-finder data directory."""
    if config is not None:
        raw = config.get("data_dir")
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip()).expanduser()
    env_dir = os.environ.get("SESSION_FINDER_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".fast-agent" / "session-finder"


def resolve_db_path(config: Mapping[str, object] | None = None) -> Path:
    """Resolve the session-finder SQLite database file path."""
    if config is not None:
        raw = config.get("db_path")
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip()).expanduser()
    env_path = os.environ.get("SESSION_FINDER_DB_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return resolve_data_dir(config) / DB_FILENAME


def _sanitize_fts_match(terms: Sequence[str], *, operator: str = "AND") -> str:
    """Build a safe FTS5 MATCH expression from arbitrary token strings."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for term in terms:
        for piece in _SAFE_FTS_PIECE_RE.findall(term):
            folded = piece.casefold()
            if folded and folded not in seen:
                seen.add(folded)
                cleaned.append(f'"{folded}"*')
    if not cleaned:
        return ""
    joiner = " OR " if operator == "OR" else " "
    return joiner.join(cleaned)


def _row_to_card(row: sqlite3.Row) -> SessionCard:
    raw_preview = row["prompts_preview"]
    prompts_preview: tuple[str, ...] = ()
    if isinstance(raw_preview, str) and raw_preview:
        try:
            loaded = json.loads(raw_preview)
            if isinstance(loaded, list):
                prompts_preview = tuple(str(item) for item in loaded if isinstance(item, str))
        except json.JSONDecodeError:
            prompts_preview = ()

    worker_count = row["worker_count"]
    row_cols = row.keys()
    if "computed_worker_count" in row_cols and row["computed_worker_count"] is not None:
        worker_count = int(row["computed_worker_count"])

    return SessionCard(
        uid=row["uid"],
        session_id=row["session_id"],
        home_dir=row["home_dir"],
        workspace_dir=row["workspace_dir"],
        session_dir=row["session_dir"],
        machine=row["machine"],
        parent_uid=row["parent_uid"],
        kind=row["kind"],
        state=row["state"],
        cwd=row["cwd"],
        repo_root=row["repo_root"],
        git_branch=row["git_branch"],
        github_repo=row["github_repo"],
        title=row["title"],
        label=row["label"],
        first_prompt=row["first_prompt"],
        last_prompt=row["last_prompt"],
        last_reply=row["last_reply"],
        prompts_preview=prompts_preview,
        active_agent=row["active_agent"],
        model=row["model"],
        models=row["models"],
        shell_enabled=bool(row["shell_enabled"]),
        user_turns=int(row["user_turns"]),
        total_tokens=int(row["total_tokens"]),
        cost_usd=float(row["cost_usd"]) if row["cost_usd"] is not None else None,
        created_ms=int(row["created_ms"]),
        last_activity_ms=int(row["last_activity_ms"]),
        pinned=bool(row["pinned"]),
        forked_from=row["forked_from"],
        acp_session_id=row["acp_session_id"],
        resumable=bool(row["resumable"]),
        terminal_id=row["terminal_id"],
        terminal_active=bool(row["terminal_active"]),
        tools_used=row["tools_used"],
        files_touched=row["files_touched"],
        worker_count=int(worker_count or 0),
        fingerprint=row["fingerprint"],
        indexed_ms=int(row["indexed_ms"]),
        source_schema=int(row["source_schema"]),
    )


def _card_to_params(card: SessionCard) -> tuple[object, ...]:
    return (
        card.uid,
        card.session_id,
        card.home_dir,
        card.workspace_dir,
        card.session_dir,
        card.machine,
        card.parent_uid,
        card.kind,
        card.state,
        card.cwd,
        card.repo_root,
        card.git_branch,
        card.github_repo,
        card.title,
        card.label,
        card.first_prompt,
        card.last_prompt,
        card.last_reply,
        json.dumps(list(card.prompts_preview), ensure_ascii=False),
        card.active_agent,
        card.model,
        card.models,
        1 if card.shell_enabled else 0,
        card.user_turns,
        card.total_tokens,
        card.cost_usd,
        card.created_ms,
        card.last_activity_ms,
        1 if card.pinned else 0,
        card.forked_from,
        card.acp_session_id,
        1 if card.resumable else 0,
        card.terminal_id,
        1 if card.terminal_active else 0,
        card.tools_used,
        card.files_touched,
        card.worker_count,
        card.fingerprint,
        card.indexed_ms,
        card.source_schema,
    )


class IncompatibleIndexError(RuntimeError):
    """Raised when opening an incompatible or uninitialized index in read-only mode."""


class FinderStore:
    """SQLite WAL + FTS5 index of fast-agent sessions across workspaces."""

    def __init__(self, db_path: Path | str, *, read_only: bool = False) -> None:
        is_memory = str(db_path) == ":memory:"
        use_uri = False
        if is_memory:
            self.db_path = Path(":memory:")
            existed_db = False
            connect_target = ":memory:"
        elif read_only:
            self.db_path = Path(db_path).expanduser()
            if not self.db_path.is_file():
                raise FileNotFoundError(str(self.db_path))
            existed_db = True
            connect_target = f"file:{quote(self.db_path.resolve().as_posix(), safe='/:')}?mode=ro"
            use_uri = True
        else:
            self.db_path = Path(db_path).expanduser()
            parent = self.db_path.parent
            existed_parent = parent.exists()
            parent.mkdir(parents=True, exist_ok=True)
            if not existed_parent:
                _safe_chmod(parent, 0o700)
            existed_db = self.db_path.exists()
            connect_target = str(self.db_path)

        self._conn = sqlite3.connect(
            connect_target,
            timeout=5.0,
            check_same_thread=False,
            uri=use_uri,
        )
        self._conn.row_factory = sqlite3.Row
        if not is_memory and not read_only and not existed_db:
            _safe_chmod(self.db_path, 0o600)

        self._conn.execute("PRAGMA busy_timeout=5000")

        needs_init = True
        needs_rebuild = False
        if existed_db:
            try:
                row = self._conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is not None and str(row["value"]) == str(SCHEMA_VERSION):
                    needs_init = False
                elif row is not None:
                    needs_rebuild = True
            except sqlite3.OperationalError:
                needs_init = True

        if read_only and not is_memory:
            if needs_init or needs_rebuild:
                self._conn.close()
                raise IncompatibleIndexError(
                    f"Index at {self.db_path} uses an incompatible or uninitialized schema"
                )
            return

        if needs_init:
            if not is_memory:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
            if needs_rebuild:
                self._conn.executescript(
                    """
                    DROP TABLE IF EXISTS suggestions;
                    DROP TABLE IF EXISTS session_text;
                    DROP TABLE IF EXISTS sessions;
                    DROP TABLE IF EXISTS homes;
                    DROP TABLE IF EXISTS meta;
                    """
                )
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._conn.commit()
            if not is_memory and not existed_db:
                _safe_chmod(self.db_path, 0o600)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ homes

    def upsert_home(self, home: HomeRecord) -> None:
        now = _now_ms()
        first_seen = home.first_seen_ms or now
        last_scan = home.last_scan_ms or now
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO homes (
                    home_dir, machine, workspace_dir, hidden, source, first_seen_ms, last_scan_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(machine, home_dir) DO UPDATE SET
                    workspace_dir = excluded.workspace_dir,
                    hidden = excluded.hidden,
                    source = excluded.source,
                    last_scan_ms = MAX(homes.last_scan_ms, excluded.last_scan_ms)
                """,
                (
                    home.home_dir,
                    home.machine,
                    home.workspace_dir,
                    1 if home.hidden else 0,
                    home.source,
                    first_seen,
                    last_scan,
                ),
            )

    def _upsert_home_preserve_hidden(self, home: HomeRecord) -> None:
        now = _now_ms()
        first_seen = home.first_seen_ms or now
        last_scan = home.last_scan_ms or now
        self._conn.execute(
            """
            INSERT INTO homes (
                home_dir, machine, workspace_dir, hidden, source, first_seen_ms, last_scan_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(machine, home_dir) DO UPDATE SET
                workspace_dir = excluded.workspace_dir,
                source = excluded.source,
                last_scan_ms = MAX(homes.last_scan_ms, excluded.last_scan_ms)
            """,
            (
                home.home_dir,
                home.machine,
                home.workspace_dir,
                1 if home.hidden else 0,
                home.source,
                first_seen,
                last_scan,
            ),
        )

    def list_homes(
        self,
        *,
        include_hidden: bool = False,
        machine: str | None = None,
        oldest_first: bool = False,
    ) -> list[HomeRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if not include_hidden:
            clauses.append("hidden = 0")
        if machine is not None:
            clauses.append("machine = ?")
            params.append(machine)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "last_scan_ms ASC, workspace_dir ASC" if oldest_first else "last_scan_ms DESC, workspace_dir ASC"
        rows = self._conn.execute(
            f"""
            SELECT home_dir, workspace_dir, machine, hidden, source, first_seen_ms, last_scan_ms
            FROM homes
            {where}
            ORDER BY {order}
            """,
            params,
        ).fetchall()
        return [
            HomeRecord(
                home_dir=row["home_dir"],
                workspace_dir=row["workspace_dir"],
                machine=row["machine"],
                hidden=bool(row["hidden"]),
                source=row["source"],
                first_seen_ms=int(row["first_seen_ms"]),
                last_scan_ms=int(row["last_scan_ms"]),
            )
            for row in rows
        ]

    def set_home_hidden(
        self,
        target: str | Path,
        hidden: bool,
        *,
        machine: str = DEFAULT_MACHINE,
    ) -> list[str]:
        raw = str(target).strip()
        if not raw:
            return []
        raw_norm = raw.rstrip("/") or "/"
        expanded = str(Path(raw).expanduser())
        expanded_norm = expanded.rstrip("/") or "/"
        try:
            resolved_norm = str(Path(raw).expanduser().resolve()).rstrip("/") or "/"
        except OSError:
            resolved_norm = expanded_norm
        target_cf = raw_norm.casefold()

        homes = self.list_homes(include_hidden=True, machine=machine)
        exact_matched: list[HomeRecord] = []
        basename_matched: list[HomeRecord] = []
        for rec in homes:
            ws = rec.workspace_dir.rstrip("/") or "/"
            hd = rec.home_dir.rstrip("/") or "/"
            exact_candidates = {
                ws.casefold(),
                hd.casefold(),
                collapse_home(ws).casefold(),
                collapse_home(hd).casefold(),
            }
            if (
                target_cf in exact_candidates
                or expanded_norm.casefold() in exact_candidates
                or resolved_norm.casefold() in exact_candidates
            ):
                exact_matched.append(rec)
            elif target_cf != ".fast-agent" and target_cf == Path(ws).name.casefold():
                basename_matched.append(rec)

        matched = exact_matched or basename_matched

        if matched:
            with self._conn:
                for rec in matched:
                    self._conn.execute(
                        "UPDATE homes SET hidden = ? WHERE machine = ? AND home_dir = ?",
                        (1 if hidden else 0, rec.machine, rec.home_dir),
                    )
            return [rec.workspace_dir or rec.home_dir for rec in matched]

        # If target is an existing directory on disk that is or contains .fast-agent, register it.
        candidate_path = Path(raw).expanduser()
        if candidate_path.is_dir():
            resolved_path = candidate_path.resolve()
            if resolved_path.name == ".fast-agent":
                home_dir = str(resolved_path)
                workspace_dir = str(resolved_path.parent)
            elif (resolved_path / ".fast-agent").is_dir():
                home_dir = str((resolved_path / ".fast-agent").resolve())
                workspace_dir = str(resolved_path)
            else:
                return []
            now = _now_ms()
            self.upsert_home(
                HomeRecord(
                    home_dir=home_dir,
                    workspace_dir=workspace_dir,
                    machine=machine,
                    hidden=hidden,
                    source="manual",
                    first_seen_ms=now,
                    last_scan_ms=now,
                )
            )
            return [workspace_dir]

        return []

    # ------------------------------------------------------------ ingestion

    def get_fingerprints_for_home(
        self,
        home_dir: str,
        *,
        machine: str = DEFAULT_MACHINE,
    ) -> dict[str, str]:
        rows = self._conn.execute(
            """
            SELECT session_dir, fingerprint
            FROM sessions
            WHERE machine = ? AND home_dir = ? AND state = 'present'
            """,
            (machine, home_dir),
        ).fetchall()
        return {row["session_dir"]: row["fingerprint"] for row in rows}

    def upsert_bundles(
        self,
        bundles: Sequence[IndexedSessionBundle],
        *,
        home: HomeRecord | None = None,
    ) -> int:
        if not bundles and home is None:
            return 0

        placeholders = ", ".join("?" for _ in _SESSION_COLUMNS)
        cols_sql = ", ".join(_SESSION_COLUMNS)
        insert_session_sql = f"INSERT OR REPLACE INTO sessions ({cols_sql}) VALUES ({placeholders})"

        affected_parents: set[str] = set()
        with self._conn:
            if home is not None:
                self._upsert_home_preserve_hidden(home)
            for bundle in bundles:
                card = bundle.card
                self._conn.execute(insert_session_sql, _card_to_params(card))
                self._conn.execute("DELETE FROM session_text WHERE uid = ?", (card.uid,))
                if card.kind != "empty":
                    text = bundle.text
                    self._conn.execute(
                        """
                        INSERT INTO session_text (uid, title, prompts, replies, place)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            text.uid,
                            text.title_text,
                            text.prompts_text,
                            text.replies_text,
                            text.place_text,
                        ),
                    )
                if card.parent_uid:
                    affected_parents.add(card.parent_uid)
                affected_parents.add(card.uid)

            for parent_uid in affected_parents:
                self._conn.execute(
                    """
                    UPDATE sessions
                    SET worker_count = (
                        SELECT COUNT(*) FROM sessions c WHERE c.parent_uid = sessions.uid
                    )
                    WHERE uid = ?
                    """,
                    (parent_uid,),
                )
        return len(bundles)

    def mark_pruned(
        self,
        session_dirs: Sequence[str],
        *,
        machine: str = DEFAULT_MACHINE,
    ) -> int:
        dirs = [d for d in session_dirs if d]
        if not dirs:
            return 0
        updated = 0
        with self._conn:
            for session_dir in dirs:
                cur = self._conn.execute(
                    """
                    UPDATE sessions
                    SET state = 'pruned', terminal_active = 0
                    WHERE machine = ? AND session_dir = ? AND state = 'present'
                    """,
                    (machine, session_dir),
                )
                updated += cur.rowcount
        return updated

    def mark_home_pruned(
        self,
        home_dir: str,
        *,
        machine: str = DEFAULT_MACHINE,
    ) -> int:
        if not home_dir:
            return 0
        with self._conn:
            cur = self._conn.execute(
                """
                UPDATE sessions
                SET state = 'pruned', terminal_active = 0
                WHERE machine = ? AND home_dir = ? AND state = 'present'
                """,
                (machine, home_dir),
            )
            return cur.rowcount

    def set_session_pinned(
        self,
        uid: str,
        pinned: bool,
        *,
        fingerprint: str | None = None,
    ) -> bool:
        if not uid:
            return False
        pin_val = 1 if pinned else 0
        with self._conn:
            if fingerprint is not None:
                cur = self._conn.execute(
                    "UPDATE sessions SET pinned = ?, fingerprint = ? WHERE uid = ?",
                    (pin_val, fingerprint, uid),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE sessions SET pinned = ? WHERE uid = ?",
                    (pin_val, uid),
                )
            return cur.rowcount > 0

    def delete_sessions(self, uids: Sequence[str]) -> int:
        """Delete sessions and any descendant child rows from all index tables."""
        raw_uids = [u for u in dict.fromkeys(uids) if u]
        if not raw_uids:
            return 0

        with self._conn:
            to_delete: set[str] = set()
            affected_parents: set[str] = set()
            frontier = list(raw_uids)
            while frontier:
                next_frontier: list[str] = []
                for start in range(0, len(frontier), 400):
                    chunk = frontier[start : start + 400]
                    placeholders = ", ".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT uid, parent_uid FROM sessions "
                        f"WHERE uid IN ({placeholders}) OR parent_uid IN ({placeholders})",
                        (*chunk, *chunk),
                    ).fetchall()
                    for row in rows:
                        uid = row["uid"]
                        parent_uid = row["parent_uid"]
                        if uid not in to_delete:
                            to_delete.add(uid)
                            next_frontier.append(uid)
                        if parent_uid:
                            affected_parents.add(parent_uid)
                frontier = next_frontier

            if not to_delete:
                return 0

            delete_list = sorted(to_delete)
            deleted_count = 0
            for start in range(0, len(delete_list), 400):
                chunk = delete_list[start : start + 400]
                placeholders = ", ".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM suggestions WHERE uid IN ({placeholders})",
                    chunk,
                )
                self._conn.execute(
                    f"DELETE FROM session_text WHERE uid IN ({placeholders})",
                    chunk,
                )
                cur = self._conn.execute(
                    f"DELETE FROM sessions WHERE uid IN ({placeholders})",
                    chunk,
                )
                deleted_count += cur.rowcount

            for parent_uid in affected_parents - to_delete:
                self._conn.execute(
                    """
                    UPDATE sessions
                    SET worker_count = (
                        SELECT COUNT(*) FROM sessions c WHERE c.parent_uid = sessions.uid
                    )
                    WHERE uid = ?
                    """,
                    (parent_uid,),
                )
            return deleted_count

    def record_sweep_timestamp(self, ts_ms: int | None = None) -> None:
        stamp = _now_ms() if ts_ms is None else int(ts_ms)
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_sweep_ms', ?)",
                (str(stamp),),
            )

    # ------------------------------------------------------------ lookups

    def get_session(
        self,
        identifier: str,
        *,
        current_home: str | None = None,
    ) -> SessionCard | None:
        cleaned = identifier.strip()
        if not cleaned:
            return None

        order_one_sql = (
            "ORDER BY CASE WHEN s.home_dir = ? THEN 0 ELSE 1 END, s.last_activity_ms DESC LIMIT 1"
            if current_home
            else "ORDER BY s.last_activity_ms DESC LIMIT 1"
        )
        order_two_sql = (
            "ORDER BY CASE WHEN s.home_dir = ? THEN 0 ELSE 1 END, s.last_activity_ms DESC LIMIT 2"
            if current_home
            else "ORDER BY s.last_activity_ms DESC LIMIT 2"
        )
        home_param: tuple[object, ...] = (current_home,) if current_home else ()
        base_select = (
            f"SELECT {_SELECT_SESSION_COLS}, s.worker_count, wc.computed_worker_count "
            f"FROM sessions s {_WORKER_COUNT_JOIN}"
        )

        exact_queries: list[tuple[str, tuple[object, ...]]] = [
            (f"{base_select} WHERE s.uid = ? {order_one_sql}", (cleaned, *home_param)),
            (f"{base_select} WHERE s.session_id = ? {order_one_sql}", (cleaned, *home_param)),
        ]
        for sql, params in exact_queries:
            row = self._conn.execute(sql, params).fetchone()
            if row is not None:
                return _row_to_card(row)

        if len(cleaned) < 4:
            return None

        escaped = _escape_like(cleaned)
        fuzzy_queries: list[tuple[str, tuple[object, ...]]] = [
            (
                f"{base_select} WHERE s.session_id LIKE ? ESCAPE '\\' {order_two_sql}",
                (f"%-{escaped}", *home_param),
            ),
            (
                f"{base_select} WHERE s.session_id LIKE ? ESCAPE '\\' {order_two_sql}",
                (f"{escaped}%", *home_param),
            ),
            (
                f"{base_select} WHERE s.session_id LIKE ? ESCAPE '\\' {order_two_sql}",
                (f"%{escaped}%", *home_param),
            ),
        ]
        for sql, params in fuzzy_queries:
            rows = self._conn.execute(sql, params).fetchall()
            if len(rows) == 1:
                return _row_to_card(rows[0])
            if len(rows) > 1:
                return None
        return None

    def local_live_candidates(
        self,
        terminal_ids: Collection[str],
        session_ids: Collection[str],
    ) -> list[SessionCard]:
        """Find cards worth checking against a local core snapshot, before search filters."""
        filters: list[str] = []
        params = [DEFAULT_MACHINE]
        if terminal_ids:
            marks = ",".join("?" for _ in terminal_ids)
            filters.append(f"(s.terminal_active = 1 AND s.terminal_id IN ({marks}))")
            params.extend(terminal_ids)
        if session_ids:
            marks = ",".join("?" for _ in session_ids)
            filters.append(f"s.session_id IN ({marks})")
            params.extend(session_ids)
        if not filters:
            return []
        rows = self._conn.execute(
            f"""
            SELECT {_SELECT_SESSION_COLS}, s.worker_count
            FROM sessions s
            WHERE s.machine = ? AND s.state = 'present' AND ({' OR '.join(filters)})
            ORDER BY s.last_activity_ms DESC, s.uid
            """,
            params,
        ).fetchall()
        return [_row_to_card(row) for row in rows]

    def get_children(self, parent_uid: str) -> list[SessionCard]:
        rows = self._conn.execute(
            f"""
            SELECT {_SELECT_SESSION_COLS}, s.worker_count, wc.computed_worker_count
            FROM sessions s
            {_WORKER_COUNT_JOIN}
            WHERE s.parent_uid = ?
            ORDER BY s.created_ms ASC, s.last_activity_ms ASC
            """,
            (parent_uid,),
        ).fetchall()
        return [_row_to_card(row) for row in rows]

    # --------------------------------------------------------- suggestions

    def record_suggestion(self, uid: str, reason: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO suggestions (uid, reason, created_ms)
                VALUES (?, ?, ?)
                """,
                (uid, reason, _now_ms()),
            )

    def recent_suggestions(self, *, max_age_ms: int = 600_000) -> dict[str, str]:
        cutoff = _now_ms() - max(0, int(max_age_ms))
        rows = self._conn.execute(
            "SELECT uid, reason FROM suggestions WHERE created_ms >= ? ORDER BY created_ms DESC",
            (cutoff,),
        ).fetchall()
        return {row["uid"]: row["reason"] for row in rows}

    # ------------------------------------------------------------- search

    def _build_filter_clauses(
        self,
        parsed: ParsedQuery,
        *,
        live_uids: Collection[str] | None = None,
    ) -> tuple[list[str], list[object]]:
        clauses: list[str] = []
        params: list[object] = []

        if not parsed.directory_filter and not parsed.exact_cwd and not parsed.home_filter:
            clauses.append("COALESCE(h.hidden, 0) = 0")

        if parsed.include_all_kinds:
            clauses.append("s.kind IN ('human', 'child', 'worker', 'test')")
        elif parsed.include_workers:
            clauses.append("s.kind IN ('human', 'child', 'worker')")
        else:
            clauses.append("s.kind = 'human'")

        if parsed.home_filter:
            clauses.append("s.home_dir = ?")
            params.append(parsed.home_filter)

        if parsed.exact_cwd:
            norm_cwd = parsed.exact_cwd.rstrip("/") or "/"
            clauses.append(
                "(CASE WHEN COALESCE(NULLIF(s.cwd, ''), s.workspace_dir) = '/' "
                "THEN '/' ELSE RTRIM(COALESCE(NULLIF(s.cwd, ''), s.workspace_dir), '/') END) = ?"
            )
            params.append(norm_cwd)

        if parsed.directory_filter:
            raw_dir = parsed.directory_filter
            if raw_dir == "~" or raw_dir.startswith("~/"):
                raw_dir = str(Path(raw_dir).expanduser())
            like = f"%{_escape_like(raw_dir.casefold())}%"
            clauses.append(
                "(LOWER(s.cwd) LIKE ? ESCAPE '\\' "
                "OR LOWER(s.workspace_dir) LIKE ? ESCAPE '\\' "
                "OR LOWER(s.repo_root) LIKE ? ESCAPE '\\')"
            )
            params.extend((like, like, like))

        if parsed.model_filter:
            like = f"%{_escape_like(parsed.model_filter.casefold())}%"
            clauses.append(
                "(LOWER(s.model) LIKE ? ESCAPE '\\' OR LOWER(s.models) LIKE ? ESCAPE '\\')"
            )
            params.extend((like, like))

        if parsed.machine_filter:
            clauses.append("LOWER(s.machine) = ?")
            params.append(parsed.machine_filter.casefold())

        if parsed.since_ms is not None:
            clauses.append("s.last_activity_ms >= ?")
            params.append(parsed.since_ms)

        if parsed.until_ms is not None:
            clauses.append("s.last_activity_ms < ?")
            params.append(parsed.until_ms)

        if parsed.pinned_only:
            clauses.append("s.pinned = 1")

        if parsed.live_only:
            if live_uids:
                placeholders = ", ".join("?" for _ in live_uids)
                clauses.append(f"s.uid IN ({placeholders})")
                params.extend(live_uids)
            else:
                clauses.append("1 = 0")

        if parsed.forked_only:
            clauses.append("(s.forked_from IS NOT NULL AND s.forked_from != '')")

        return clauses, params

    def _score_hit(
        self,
        card: SessionCard,
        raw_bm25: float,
        *,
        now_ms: int,
        current_home: str | None,
        current_cwd: str | None,
    ) -> float:
        relevance = max(0.05, -raw_bm25) if raw_bm25 < 0 else 1.0 / (1.0 + raw_bm25)
        age_days = max(0.0, (now_ms - card.last_activity_ms) / _MS_PER_DAY)
        recency = 1.0 + 0.5 * math.exp(-age_days / 14.0)
        score = relevance * recency
        if card.pinned:
            score *= 1.2
        if (current_home and card.home_dir == current_home) or (
            current_cwd and card.effective_cwd == current_cwd
        ):
            score *= 1.15
        return score

    def _run_fts_query(
        self,
        match_expr: str,
        filter_clauses: Sequence[str],
        filter_params: Sequence[object],
        *,
        limit: int,
    ) -> list[sqlite3.Row]:
        where_parts = ["session_text MATCH ?", *filter_clauses]
        sql = f"""
            SELECT
                {_SELECT_SESSION_COLS},
                s.worker_count,
                wc.computed_worker_count,
                bm25(session_text, 0.0, 8.0, 4.0, 1.0, 3.0) AS raw_bm25,
                snippet(session_text, -1, '«', '»', '…', 14) AS match_snippet
            FROM session_text
            JOIN sessions s ON s.uid = session_text.uid
            LEFT JOIN homes h ON h.machine = s.machine AND h.home_dir = s.home_dir
            {_WORKER_COUNT_JOIN}
            WHERE {' AND '.join(where_parts)}
            ORDER BY bm25(session_text, 0.0, 8.0, 4.0, 1.0, 3.0)
            LIMIT ?
        """
        try:
            return self._conn.execute(sql, (match_expr, *filter_params, max(limit * 3, 60))).fetchall()
        except sqlite3.OperationalError:
            return []

    def _run_like_supplement(
        self,
        text_query: str,
        filter_clauses: Sequence[str],
        filter_params: Sequence[object],
        *,
        exclude_uids: set[str],
        limit: int,
    ) -> list[sqlite3.Row]:
        like = f"%{_escape_like(text_query.casefold())}%"
        like_clause = (
            "(LOWER(s.cwd) LIKE ? ESCAPE '\\' OR LOWER(s.workspace_dir) LIKE ? ESCAPE '\\' "
            "OR LOWER(s.title) LIKE ? ESCAPE '\\' OR LOWER(s.session_id) LIKE ? ESCAPE '\\' "
            "OR LOWER(s.first_prompt) LIKE ? ESCAPE '\\' OR LOWER(s.files_touched) LIKE ? ESCAPE '\\')"
        )
        where_parts = [like_clause, *filter_clauses]
        sql = f"""
            SELECT
                {_SELECT_SESSION_COLS},
                s.worker_count,
                wc.computed_worker_count
            FROM sessions s
            LEFT JOIN homes h ON h.machine = s.machine AND h.home_dir = s.home_dir
            {_WORKER_COUNT_JOIN}
            WHERE {' AND '.join(where_parts)}
            ORDER BY s.last_activity_ms DESC
            LIMIT ?
        """
        rows = self._conn.execute(
            sql,
            (like, like, like, like, like, like, *filter_params, limit),
        ).fetchall()
        return [row for row in rows if row["uid"] not in exclude_uids]

    def search(
        self,
        parsed: ParsedQuery,
        *,
        current_home: str | None = None,
        current_cwd: str | None = None,
        live_uids: Collection[str] | None = None,
        limit: int = 200,
    ) -> list[SearchHit]:
        hits = self._search_once(
            parsed,
            current_home=current_home,
            current_cwd=current_cwd,
            live_uids=live_uids,
            limit=limit,
        )
        if (
            parsed.soft_time_fallback is not None
            and parsed.since_ms is not None
            and len(hits) < 3
        ):
            widened = replace(
                parsed,
                since_ms=None,
                until_ms=None,
                soft_time_fallback=None,
            )
            widened_hits = self._search_once(
                widened,
                current_home=current_home,
                current_cwd=current_cwd,
                live_uids=live_uids,
                limit=limit,
            )
            if len(widened_hits) > len(hits):
                return widened_hits
        return hits

    def _search_once(
        self,
        parsed: ParsedQuery,
        *,
        current_home: str | None = None,
        current_cwd: str | None = None,
        live_uids: Collection[str] | None = None,
        limit: int = 200,
    ) -> list[SearchHit]:
        filter_clauses, filter_params = self._build_filter_clauses(parsed, live_uids=live_uids)
        suggestions = self.recent_suggestions()
        now_ms = _now_ms()

        if parsed.fts_terms:
            and_expr = _sanitize_fts_match(parsed.fts_terms, operator="AND")
            rows = (
                self._run_fts_query(and_expr, filter_clauses, filter_params, limit=limit)
                if and_expr
                else []
            )
            if not rows and len(parsed.fts_terms) > 1:
                content_terms = filter_stopwords(parsed.fts_terms)
                if content_terms != parsed.fts_terms:
                    stripped_and = _sanitize_fts_match(content_terms, operator="AND")
                    if stripped_and:
                        rows = self._run_fts_query(
                            stripped_and, filter_clauses, filter_params, limit=limit
                        )
                if not rows and len(content_terms) > 1:
                    or_expr = _sanitize_fts_match(content_terms, operator="OR")
                    if or_expr:
                        rows = self._run_fts_query(
                            or_expr, filter_clauses, filter_params, limit=limit
                        )

            hits: list[SearchHit] = []
            seen_uids: set[str] = set()
            for row in rows:
                card = _row_to_card(row)
                seen_uids.add(card.uid)
                raw_bm25 = float(row["raw_bm25"]) if row["raw_bm25"] is not None else 0.0
                score = self._score_hit(
                    card,
                    raw_bm25,
                    now_ms=now_ms,
                    current_home=current_home,
                    current_cwd=current_cwd,
                )
                snippet = str(row["match_snippet"] or "")
                hits.append(
                    SearchHit(
                        card=card,
                        score=score,
                        snippet=snippet,
                        content_only_match=not matches_card_instant(card, parsed.text_query),
                        suggested_reason=suggestions.get(card.uid),
                    )
                )

            # Supplement path-like queries or sparse FTS matches with LIKE.
            is_path_like = any(ch in parsed.text_query for ch in ("/", "-", "_", "."))
            if parsed.text_query and (len(hits) < 3 or is_path_like):
                extra_rows = self._run_like_supplement(
                    parsed.text_query,
                    filter_clauses,
                    filter_params,
                    exclude_uids=seen_uids,
                    limit=max(10, limit - len(hits)),
                )
                for row in extra_rows:
                    card = _row_to_card(row)
                    seen_uids.add(card.uid)
                    score = self._score_hit(
                        card,
                        -1.0,
                        now_ms=now_ms,
                        current_home=current_home,
                        current_cwd=current_cwd,
                    )
                    hits.append(
                        SearchHit(
                            card=card,
                            score=score,
                            snippet="",
                            content_only_match=not matches_card_instant(card, parsed.text_query),
                            suggested_reason=suggestions.get(card.uid),
                        )
                    )

            hits.sort(key=lambda hit: (hit.score, hit.card.last_activity_ms), reverse=True)
            return hits[:limit]

        # Non-empty text_query that had no alphanumeric FTS terms (e.g. punctuation only)
        if parsed.text_query:
            rows = self._run_like_supplement(
                parsed.text_query,
                filter_clauses,
                filter_params,
                exclude_uids=set(),
                limit=limit,
            )
            return [
                SearchHit(
                    card=(card := _row_to_card(row)),
                    score=1.0,
                    snippet="",
                    content_only_match=not matches_card_instant(card, parsed.text_query),
                    suggested_reason=suggestions.get(card.uid),
                )
                for row in rows
            ]

        # Empty text query: browse ordered by last_activity_ms DESC.
        where_sql = f"WHERE {' AND '.join(filter_clauses)}" if filter_clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT
                {_SELECT_SESSION_COLS},
                s.worker_count,
                wc.computed_worker_count
            FROM sessions s
            LEFT JOIN homes h ON h.machine = s.machine AND h.home_dir = s.home_dir
            {_WORKER_COUNT_JOIN}
            {where_sql}
            ORDER BY s.last_activity_ms DESC
            LIMIT ?
            """,
            (*filter_params, limit),
        ).fetchall()
        return [
            SearchHit(
                card=(card := _row_to_card(row)),
                score=0.0,
                snippet="",
                content_only_match=False,
                suggested_reason=suggestions.get(card.uid),
            )
            for row in rows
        ]

    # ------------------------------------------------- summaries & status

    def directory_summaries(
        self,
        *,
        since_ms: int | None = None,
        include_hidden: bool = False,
        include_all_kinds: bool = False,
        now_ms: int | None = None,
    ) -> list[DirSummary]:
        current_ms = _now_ms() if now_ms is None else int(now_ms)
        today_local = datetime.fromtimestamp(current_ms / 1000.0).astimezone().date()

        clauses: list[str] = []
        params: list[object] = []
        if not include_hidden:
            clauses.append("COALESCE(h.hidden, 0) = 0")
        if include_all_kinds:
            clauses.append("s.kind IN ('human', 'child', 'worker', 'test')")
        else:
            clauses.append("s.kind = 'human'")
        if since_ms is not None:
            clauses.append("s.last_activity_ms >= ?")
            params.append(since_ms)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT
                {_SELECT_SESSION_COLS},
                s.worker_count,
                wc.computed_worker_count,
                COALESCE(h.hidden, 0) AS home_hidden
            FROM sessions s
            LEFT JOIN homes h ON h.machine = s.machine AND h.home_dir = s.home_dir
            {_WORKER_COUNT_JOIN}
            {where_sql}
            ORDER BY s.last_activity_ms DESC
            """,
            params,
        ).fetchall()

        grouped: dict[str, list[tuple[SessionCard, bool]]] = defaultdict(list)
        for row in rows:
            card = _row_to_card(row)
            key = card.effective_cwd or card.workspace_dir
            grouped[key].append((card, bool(row["home_hidden"])))

        summaries: list[DirSummary] = []
        for directory, items in grouped.items():
            cards = [card for card, _ in items]
            newest = cards[0]
            hidden = any(is_hidden for _, is_hidden in items)
            counts = [0] * 14
            models_seen: list[str] = []
            models_set: set[str] = set()
            total_turns = 0
            git_branch = ""
            github_repo = ""
            repo_root = ""

            for card in cards:
                total_turns += card.user_turns
                if not git_branch and card.git_branch:
                    git_branch = card.git_branch
                if not github_repo and card.github_repo:
                    github_repo = card.github_repo
                if not repo_root and card.repo_root:
                    repo_root = card.repo_root
                for raw_model in (card.model, *(m.strip() for m in card.models.split(","))):
                    if raw_model and raw_model not in models_set:
                        models_set.add(raw_model)
                        models_seen.append(raw_model)
                if card.last_activity_ms > 0:
                    day = datetime.fromtimestamp(
                        card.last_activity_ms / 1000.0
                    ).astimezone().date()
                    delta = (today_local - day).days
                    if 0 <= delta < 14:
                        counts[13 - delta] += 1

            if not git_branch or not repo_root:
                detected_root, detected_branch = read_git_info(directory)
                if not repo_root and detected_root:
                    repo_root = detected_root
                if not git_branch and detected_branch:
                    git_branch = detected_branch

            summaries.append(
                DirSummary(
                    directory=directory,
                    pretty_path=collapse_home(directory),
                    short_label=short_directory_label(directory, repo_root=repo_root),
                    home_dir=newest.home_dir,
                    hidden=hidden,
                    git_branch=git_branch,
                    github_repo=github_repo,
                    session_count=len(cards),
                    total_turns=total_turns,
                    last_activity_ms=newest.last_activity_ms,
                    models=tuple(models_seen),
                    daily_counts_14d=tuple(counts),
                    recent_sessions=tuple(cards[:5]),
                )
            )

        summaries.sort(key=lambda s: s.last_activity_ms, reverse=True)
        return summaries

    def distinct_models(self) -> list[str]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT model FROM sessions
            WHERE model != '' AND kind = 'human'
            ORDER BY model ASC
            """
        ).fetchall()
        return [str(row["model"]) for row in rows]

    def distinct_short_dirs(self) -> list[str]:
        rows = self._conn.execute(
            """
            SELECT s.cwd, s.workspace_dir, s.repo_root, MAX(s.last_activity_ms) AS latest
            FROM sessions s
            LEFT JOIN homes h ON h.machine = s.machine AND h.home_dir = s.home_dir
            WHERE COALESCE(h.hidden, 0) = 0 AND s.kind = 'human'
            GROUP BY s.cwd, s.workspace_dir, s.repo_root
            ORDER BY latest DESC
            """
        ).fetchall()
        seen: set[str] = set()
        out: list[str] = []
        for row in rows:
            effective = row["cwd"] or row["workspace_dir"]
            label = short_directory_label(effective, repo_root=row["repo_root"])
            if label and label not in seen:
                seen.add(label)
                out.append(label)
        return out

    def status(self) -> StoreStatus:
        try:
            db_size = self.db_path.stat().st_size
        except OSError:
            db_size = 0

        homes_total = int(self._conn.execute("SELECT COUNT(*) FROM homes").fetchone()[0])
        homes_hidden = int(
            self._conn.execute("SELECT COUNT(*) FROM homes WHERE hidden = 1").fetchone()[0]
        )
        sessions_total = int(self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        pruned_count = int(
            self._conn.execute("SELECT COUNT(*) FROM sessions WHERE state = 'pruned'").fetchone()[0]
        )
        by_kind_rows = self._conn.execute(
            "SELECT kind, COUNT(*) AS cnt FROM sessions GROUP BY kind"
        ).fetchall()
        by_kind = {str(row["kind"]): int(row["cnt"]) for row in by_kind_rows}

        sweep_row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'last_sweep_ms'"
        ).fetchone()
        last_sweep_ms = int(sweep_row["value"]) if sweep_row is not None else None

        return StoreStatus(
            db_path=str(self.db_path),
            db_size_bytes=db_size,
            homes_total=homes_total,
            homes_hidden=homes_hidden,
            sessions_total=sessions_total,
            by_kind=by_kind,
            pruned_count=pruned_count,
            last_sweep_ms=last_sweep_ms,
        )
