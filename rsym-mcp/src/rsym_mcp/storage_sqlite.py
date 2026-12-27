"""Hardened durable SQLite WAL + FTS5 storage adapter built on Python's stdlib sqlite3."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from typing import Callable, Literal, TypeVar

from .hashing import DEFINITION_BOOST, defines_identifier, query_identifiers, tokenize_query_terms
from .types import CanonicalRecord, SourceFile, StorageIntegrityReport, SymbolicRecord, UsageRow

SQLITE_SCHEMA_VERSION = 3

# rsym_meta key, set to "1" once every symbolic_fts row sits at the rowid of its symbolic_records
# row. Shared with the TypeScript port (FTS_ROWID_KEYED_META in src/storage/sqlite.ts): both ports
# realign on open when it is missing and keep rows aligned on every write, so one database file can
# move between them. It is separate from schema_version, which the two ports number differently.
FTS_ROWID_KEYED_META = "fts_rowid_keyed"

# The index searches use: card text plus the full source text, with porter stemming.
#
# SQL triggers keep it current, not adapter code, because other processes may write to the same file
# with an older Python build or the TypeScript port. They only know symbolic_fts, which is still
# maintained for them. Rows are keyed by record_fts_ids.id rather than a table's implicit rowid,
# which VACUUM may renumber. Bump the version when the layout or triggers change: the index is then
# rebuilt once on the next open.
RECORD_FTS_META = "record_fts_version"
RECORD_FTS_VERSION = "1"
_OPEN_BUSY_TIMEOUT_MS = 60_000
_RECORD_FTS_TRIGGERS = ("record_fts_card_insert", "record_fts_card_update", "record_fts_card_delete", "record_fts_source_update")
_RECORD_FTS_DDL = (
    "CREATE TABLE record_fts_ids (id INTEGER PRIMARY KEY, symbol_id TEXT NOT NULL UNIQUE)",
    """CREATE VIRTUAL TABLE record_fts USING fts5(
         project, source_id, title, source_text, card, tokenize = 'porter unicode61'
       )""",
    """CREATE TRIGGER record_fts_card_insert AFTER INSERT ON symbolic_records BEGIN
         INSERT INTO record_fts_ids (symbol_id) VALUES (NEW.symbol_id);
         INSERT INTO record_fts (rowid, project, source_id, title, source_text, card)
           SELECT i.id, NEW.project, NEW.source_id, c.title, c.canonical_text, NEW.rendered_block
           FROM record_fts_ids i JOIN canonical_records c ON c.id = NEW.canonical_id
           WHERE i.symbol_id = NEW.symbol_id;
       END""",
    """CREATE TRIGGER record_fts_card_update AFTER UPDATE ON symbolic_records
       WHEN OLD.rendered_block IS NOT NEW.rendered_block OR OLD.canonical_id IS NOT NEW.canonical_id
         OR OLD.source_id IS NOT NEW.source_id OR OLD.project IS NOT NEW.project
       BEGIN
         DELETE FROM record_fts WHERE rowid = (SELECT id FROM record_fts_ids WHERE symbol_id = NEW.symbol_id);
         INSERT INTO record_fts (rowid, project, source_id, title, source_text, card)
           SELECT i.id, NEW.project, NEW.source_id, c.title, c.canonical_text, NEW.rendered_block
           FROM record_fts_ids i JOIN canonical_records c ON c.id = NEW.canonical_id
           WHERE i.symbol_id = NEW.symbol_id;
       END""",
    """CREATE TRIGGER record_fts_card_delete AFTER DELETE ON symbolic_records BEGIN
         DELETE FROM record_fts WHERE rowid = (SELECT id FROM record_fts_ids WHERE symbol_id = OLD.symbol_id);
         DELETE FROM record_fts_ids WHERE symbol_id = OLD.symbol_id;
       END""",
    """CREATE TRIGGER record_fts_source_update AFTER UPDATE ON canonical_records
       WHEN OLD.canonical_text IS NOT NEW.canonical_text OR OLD.title IS NOT NEW.title
       BEGIN
         UPDATE record_fts SET title = NEW.title, source_text = NEW.canonical_text
           WHERE rowid IN (SELECT i.id FROM symbolic_records s JOIN record_fts_ids i ON i.symbol_id = s.symbol_id
                           WHERE s.canonical_id = NEW.id);
       END""",
)
_T = TypeVar("_T")


class SqliteStorageAdapter:
    """
    Crash-safe durable SQLite + FTS5 storage adapter (Python stdlib sqlite3, zero C builds).

    Invariants:
      - allows_volatile = False: refuses tier='volatile' writes so sensitive/biometric records never touch disk.
      - WAL journaling, synchronous=NORMAL, busy_timeout, foreign_keys=ON.
      - Explicit BEGIN IMMEDIATE ... COMMIT / ROLLBACK transactions protected by a thread lock.
      - Explicit ON CONFLICT(...) DO UPDATE upserts (never INSERT OR REPLACE on FK parent tables).
      - Versioned schema migrations (v1 -> v2), check_integrity(), and atomic recover_fts_index().
    """

    def __init__(self, db_path: str, busy_timeout_ms: int = 5000) -> None:
        timeout_ms = max(500, min(30_000, int(busy_timeout_ms)))
        self._lock = threading.RLock()
        self._closed = False
        # isolation_level=None puts sqlite3 in explicit transaction control mode
        self._conn = sqlite3.connect(
            db_path,
            timeout=timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = NORMAL;")
        self._conn.execute(f"PRAGMA busy_timeout = {timeout_ms};")
        self._conn.execute("PRAGMA foreign_keys = ON;")
        try:
            # Another server may be rebuilding the search index, which takes seconds on a large
            # memory. Wait for it here rather than fail to open.
            self._conn.execute(f"PRAGMA busy_timeout = {max(timeout_ms, _OPEN_BUSY_TIMEOUT_MS)};")
            self._migrate_schema()
            self._conn.execute(f"PRAGMA busy_timeout = {timeout_ms};")
        except BaseException:
            self.close()
            raise

    @property
    def kind(self) -> Literal["sqlite", "volatile_ram"]:
        return "sqlite"

    @property
    def allows_durable(self) -> bool:
        return True

    @property
    def allows_volatile(self) -> bool:
        return False

    def _run_in_tx(self, fn: Callable[[], _T]) -> _T:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                res = fn()
                self._conn.execute("COMMIT;")
                return res
            except Exception:
                try:
                    self._conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise

    def _get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM rsym_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            """INSERT INTO rsym_meta (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )

    def _migrate_schema(self) -> None:
        def _tx() -> None:
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS rsym_meta (
                     key TEXT PRIMARY KEY,
                     value TEXT NOT NULL
                   )"""
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS canonical_records (
                     id TEXT PRIMARY KEY,
                     source_id TEXT NOT NULL UNIQUE,
                     title TEXT NOT NULL,
                     project TEXT NOT NULL,
                     domain TEXT NOT NULL,
                     tier TEXT NOT NULL CHECK (tier = 'durable'),
                     created_at_iso TEXT NOT NULL,
                     updated_at_iso TEXT NOT NULL,
                     canonical_text TEXT NOT NULL,
                     metadata_json TEXT NOT NULL,
                     constraints_json TEXT NOT NULL,
                     open_tasks_json TEXT NOT NULL,
                     sha256 TEXT NOT NULL
                   )"""
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS symbolic_records (
                     symbol_id TEXT PRIMARY KEY,
                     canonical_id TEXT NOT NULL REFERENCES canonical_records(id) ON DELETE CASCADE,
                     source_id TEXT NOT NULL,
                     project TEXT NOT NULL,
                     tier TEXT NOT NULL CHECK (tier = 'durable'),
                     header_fields_json TEXT NOT NULL,
                     observations_json TEXT NOT NULL,
                     constraints_json TEXT NOT NULL,
                     open_tasks_json TEXT NOT NULL,
                     rendered_block TEXT NOT NULL,
                     verified_canonical_sha256 TEXT NOT NULL,
                     index_terms_json TEXT NOT NULL,
                     derived_by TEXT NOT NULL
                   )"""
            )
            self._conn.execute(
                """CREATE VIRTUAL TABLE IF NOT EXISTS symbolic_fts USING fts5(
                     symbol_id UNINDEXED,
                     project,
                     source_id,
                     title,
                     rendered_block,
                     index_terms
                   )"""
            )
            # Added after v2 without a version bump: IF NOT EXISTS is a no-op on new DBs and gives
            # older DBs the table on open. Freshness tracking lives here, not in record metadata.
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS source_files (
                     project TEXT NOT NULL,
                     rel_path TEXT NOT NULL,
                     abs_path TEXT NOT NULL,
                     size INTEGER NOT NULL,
                     mtime_ns INTEGER NOT NULL,
                     sha256 TEXT NOT NULL,
                     ingested_at_iso TEXT NOT NULL,
                     PRIMARY KEY (project, rel_path)
                   )"""
            )
            # Per-call token log (no query text or content), same IF NOT EXISTS pattern.
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS usage_log (
                     id INTEGER PRIMARY KEY AUTOINCREMENT,
                     ts_iso TEXT NOT NULL,
                     tool TEXT NOT NULL,
                     project TEXT NOT NULL,
                     client TEXT NOT NULL,
                     served_tokens INTEGER NOT NULL,
                     raw_equivalent_tokens INTEGER NOT NULL,
                     records INTEGER NOT NULL,
                     conservative_raw_tokens INTEGER
                   )"""
            )
            usage_columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(usage_log)")}
            if "conservative_raw_tokens" not in usage_columns:
                # Nullable, so older builds' inserts (which name their columns) keep working.
                self._conn.execute("ALTER TABLE usage_log ADD COLUMN conservative_raw_tokens INTEGER")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_log_ts ON usage_log(ts_iso)")
            current_version = int(self._get_meta("schema_version") or "1")
            if current_version < 2:
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_canonical_source_lower ON canonical_records(lower(source_id))"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_symbolic_canonical_id ON symbolic_records(canonical_id)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_symbolic_source_lower ON symbolic_records(lower(source_id))"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_symbolic_symbol_lower ON symbolic_records(lower(symbol_id))"
                )
                self._set_meta("schema_version", "2")
            if current_version < 3:
                # v3 marks DBs that carry source_files and usage_log (created above with IF NOT
                # EXISTS). No data change; older servers only migrate when the version is < 2.
                self._set_meta("schema_version", str(SQLITE_SCHEMA_VERSION))

            # Idempotent and version-independent, as in the TypeScript port: completes the set of
            # lower() indexes so find_symbolic_by_ref's OR lookup uses SQLite's multi-index OR plan
            # instead of a full scan (it runs on every store and expand).
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_symbolic_canonical_lower ON symbolic_records(lower(canonical_id))"
            )

            # One-time realignment. Older layouts let FTS5 pick its own rowids, so removing a card's
            # row scanned the whole table (symbol_id is UNINDEXED). Rebuilding with the
            # symbolic_records rowids turns that delete into a rowid lookup.
            if self._get_meta(FTS_ROWID_KEYED_META) != "1":
                self._rebuild_fts_rows()
                self._set_meta(FTS_ROWID_KEYED_META, "1")

            if self._get_meta(RECORD_FTS_META) != RECORD_FTS_VERSION:
                for trigger in _RECORD_FTS_TRIGGERS:
                    self._conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                self._conn.execute("DROP TABLE IF EXISTS record_fts")
                self._conn.execute("DROP TABLE IF EXISTS record_fts_ids")
                for statement in _RECORD_FTS_DDL:
                    self._conn.execute(statement)
                self._rebuild_record_fts()
                self._set_meta(RECORD_FTS_META, RECORD_FTS_VERSION)

            if self._get_meta("next_seq") is None:
                self._set_meta("next_seq", "0")

        self._run_in_tx(_tx)

    def upsert_source_files(self, rows: list[SourceFile]) -> None:
        if not rows:
            return

        def _tx() -> None:
            self._conn.executemany(
                """INSERT INTO source_files (project, rel_path, abs_path, size, mtime_ns, sha256, ingested_at_iso)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project, rel_path) DO UPDATE SET
                     abs_path = excluded.abs_path, size = excluded.size, mtime_ns = excluded.mtime_ns,
                     sha256 = excluded.sha256, ingested_at_iso = excluded.ingested_at_iso""",
                [(r.project, r.rel_path, r.abs_path, r.size, r.mtime_ns, r.sha256, r.ingested_at_iso) for r in rows],
            )

        self._run_in_tx(_tx)

    def list_source_files(self, project: str | None = None) -> list[SourceFile]:
        with self._lock:
            if project is None:
                cur = self._conn.execute("SELECT * FROM source_files ORDER BY project, rel_path")
            else:
                cur = self._conn.execute(
                    "SELECT * FROM source_files WHERE project = ? ORDER BY rel_path", (project,)
                )
            return [
                SourceFile(
                    project=str(r["project"]),
                    rel_path=str(r["rel_path"]),
                    abs_path=str(r["abs_path"]),
                    size=int(r["size"]),
                    mtime_ns=int(r["mtime_ns"]),
                    sha256=str(r["sha256"]),
                    ingested_at_iso=str(r["ingested_at_iso"]),
                )
                for r in cur.fetchall()
            ]

    def delete_source_files(self, project: str, rel_paths: list[str]) -> int:
        if not rel_paths:
            return 0

        def _tx() -> int:
            n = 0
            for rel in rel_paths:
                n += self._conn.execute(
                    "DELETE FROM source_files WHERE project = ? AND rel_path = ?", (project, rel)
                ).rowcount
            return n

        return self._run_in_tx(_tx)

    def append_usage(self, row: UsageRow) -> None:
        def _tx() -> None:
            self._conn.execute(
                """INSERT INTO usage_log (ts_iso, tool, project, client, served_tokens, raw_equivalent_tokens, records,
                                         conservative_raw_tokens)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row.ts_iso,
                    row.tool,
                    row.project,
                    row.client,
                    row.served_tokens,
                    row.raw_equivalent_tokens,
                    row.records,
                    row.conservative_raw_tokens,
                ),
            )

        self._run_in_tx(_tx)

    def list_usage(self, since_iso: str | None = None) -> list[UsageRow]:
        with self._lock:
            if since_iso is None:
                cur = self._conn.execute("SELECT * FROM usage_log ORDER BY id")
            else:
                cur = self._conn.execute("SELECT * FROM usage_log WHERE ts_iso >= ? ORDER BY id", (since_iso,))
            return [
                UsageRow(
                    ts_iso=str(r["ts_iso"]),
                    tool=str(r["tool"]),
                    project=str(r["project"]),
                    client=str(r["client"]),
                    served_tokens=int(r["served_tokens"]),
                    raw_equivalent_tokens=int(r["raw_equivalent_tokens"]),
                    records=int(r["records"]),
                    conservative_raw_tokens=(
                        None if r["conservative_raw_tokens"] is None else int(r["conservative_raw_tokens"])
                    ),
                )
                for r in cur.fetchall()
            ]

    def get_schema_version(self) -> int:
        with self._lock:
            return int(self._get_meta("schema_version") or "1")

    def next_sequence(self) -> int:
        def _tx() -> int:
            nxt = int(self._get_meta("next_seq") or "0") + 1
            self._set_meta("next_seq", str(nxt))
            return nxt

        return self._run_in_tx(_tx)

    def save_pair(self, canonical: CanonicalRecord, symbolic: SymbolicRecord) -> None:
        if canonical.tier != "durable" or symbolic.tier != "durable":
            raise PermissionError(
                f'SqliteStorageAdapter refused volatile record "{canonical.source_id}". '
                "Route volatile/biometric records to VolatileRamStorageAdapter."
            )
        if symbolic.canonical_id != canonical.id:
            raise ValueError(
                f'Link integrity violation: symbolic.canonical_id ("{symbolic.canonical_id}") != canonical.id ("{canonical.id}").'
            )

        def _tx() -> None:
            existing = self._conn.execute(
                "SELECT id FROM canonical_records WHERE source_id = ?", (canonical.source_id,)
            ).fetchone()
            if existing is not None and existing["id"] != canonical.id:
                old_syms = self._conn.execute(
                    "SELECT rowid, symbol_id FROM symbolic_records WHERE canonical_id = ?",
                    (existing["id"],),
                ).fetchall()
                for s in old_syms:
                    self._delete_fts_row(s["rowid"], s["symbol_id"])
                self._conn.execute("DELETE FROM canonical_records WHERE id = ?", (existing["id"],))

            self._conn.execute(
                """INSERT INTO canonical_records (
                     id, source_id, title, project, domain, tier, created_at_iso, updated_at_iso,
                     canonical_text, metadata_json, constraints_json, open_tasks_json, sha256
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     source_id = excluded.source_id,
                     title = excluded.title,
                     project = excluded.project,
                     domain = excluded.domain,
                     tier = excluded.tier,
                     updated_at_iso = excluded.updated_at_iso,
                     canonical_text = excluded.canonical_text,
                     metadata_json = excluded.metadata_json,
                     constraints_json = excluded.constraints_json,
                     open_tasks_json = excluded.open_tasks_json,
                     sha256 = excluded.sha256""",
                (
                    canonical.id,
                    canonical.source_id,
                    canonical.title,
                    canonical.project,
                    canonical.domain,
                    canonical.tier,
                    canonical.created_at_iso,
                    canonical.updated_at_iso,
                    canonical.canonical_text,
                    json.dumps(canonical.metadata),
                    json.dumps(canonical.constraints),
                    json.dumps(canonical.open_tasks),
                    canonical.sha256,
                ),
            )

            prior = self._conn.execute(
                "SELECT rowid FROM symbolic_records WHERE symbol_id = ?", (symbolic.symbol_id,)
            ).fetchone()

            self._conn.execute(
                """INSERT INTO symbolic_records (
                     symbol_id, canonical_id, source_id, project, tier,
                     header_fields_json, observations_json, constraints_json, open_tasks_json,
                     rendered_block, verified_canonical_sha256, index_terms_json, derived_by
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(symbol_id) DO UPDATE SET
                     canonical_id = excluded.canonical_id,
                     source_id = excluded.source_id,
                     project = excluded.project,
                     tier = excluded.tier,
                     header_fields_json = excluded.header_fields_json,
                     observations_json = excluded.observations_json,
                     constraints_json = excluded.constraints_json,
                     open_tasks_json = excluded.open_tasks_json,
                     rendered_block = excluded.rendered_block,
                     verified_canonical_sha256 = excluded.verified_canonical_sha256,
                     index_terms_json = excluded.index_terms_json,
                     derived_by = excluded.derived_by""",
                (
                    symbolic.symbol_id,
                    symbolic.canonical_id,
                    symbolic.source_id,
                    symbolic.project,
                    symbolic.tier,
                    json.dumps(symbolic.header_fields),
                    json.dumps(symbolic.observations),
                    json.dumps(symbolic.constraints),
                    json.dumps(symbolic.open_tasks),
                    symbolic.rendered_block,
                    symbolic.verified_canonical_sha256,
                    json.dumps(symbolic.index_terms),
                    symbolic.derived_by,
                ),
            )

            # ON CONFLICT DO UPDATE keeps an existing row's rowid, so the card's FTS row is found by it.
            if prior is not None:
                rowid = int(prior["rowid"])
                self._delete_fts_row(rowid, symbolic.symbol_id)
            else:
                rowid = int(
                    self._conn.execute(
                        "SELECT rowid FROM symbolic_records WHERE symbol_id = ?", (symbolic.symbol_id,)
                    ).fetchone()[0]
                )
            self._insert_fts_row(
                rowid,
                (
                    symbolic.symbol_id,
                    symbolic.project,
                    symbolic.source_id,
                    canonical.title,
                    symbolic.rendered_block,
                    " ".join(symbolic.index_terms),
                ),
            )

        self._run_in_tx(_tx)

    def _delete_fts_row(self, rowid: int, symbol_id: str) -> None:
        """Remove a card's FTS row by its symbolic_records rowid. Caller holds the transaction.

        Falls back to the symbol_id scan only when the row is not where expected: a build from
        before the realignment that writes to this database afterwards lets FTS5 pick the rowid.
        """
        cur = self._conn.execute(
            "DELETE FROM symbolic_fts WHERE rowid = ? AND symbol_id = ?", (rowid, symbol_id)
        )
        if cur.rowcount == 0:
            self._conn.execute("DELETE FROM symbolic_fts WHERE symbol_id = ?", (symbol_id,))

    def _insert_fts_row(self, rowid: int, cols: tuple[str, str, str, str, str, str]) -> None:
        """Insert a card's FTS row at its symbolic_records rowid. Caller holds the transaction.

        If another card's row already holds that rowid (written by an older build), let FTS5 pick
        one; _delete_fts_row still finds it.
        """
        taken = self._conn.execute("SELECT 1 FROM symbolic_fts WHERE rowid = ?", (rowid,)).fetchone()
        if taken is not None:
            self._conn.execute(
                """INSERT INTO symbolic_fts (symbol_id, project, source_id, title, rendered_block, index_terms)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                cols,
            )
        else:
            self._conn.execute(
                """INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (rowid, *cols),
            )

    def _rebuild_fts_rows(self) -> int:
        """Clear symbolic_fts and re-insert every card at its symbolic_records rowid. Caller holds the transaction."""
        self._conn.execute("DELETE FROM symbolic_fts;")
        rows = self._conn.execute(
            """SELECT s.rowid AS rid, s.symbol_id, s.project, s.source_id, c.title, s.rendered_block,
                      s.index_terms_json
               FROM symbolic_records s
               JOIN canonical_records c ON c.id = s.canonical_id"""
        ).fetchall()
        self._conn.executemany(
            """INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    r["rid"],
                    r["symbol_id"],
                    r["project"],
                    r["source_id"],
                    r["title"],
                    r["rendered_block"],
                    " ".join(json.loads(r["index_terms_json"])),
                )
                for r in rows
            ],
        )
        return len(rows)

    def _rebuild_record_fts(self) -> None:
        """Clear the search index and re-insert every card. Caller holds the transaction."""
        self._conn.execute("DELETE FROM record_fts")
        self._conn.execute("DELETE FROM record_fts_ids")
        self._conn.execute("INSERT INTO record_fts_ids (symbol_id) SELECT symbol_id FROM symbolic_records ORDER BY rowid")
        self._conn.execute(
            """INSERT INTO record_fts (rowid, project, source_id, title, source_text, card)
               SELECT i.id, s.project, s.source_id, c.title, c.canonical_text, s.rendered_block
               FROM record_fts_ids i
               JOIN symbolic_records s ON s.symbol_id = i.symbol_id
               JOIN canonical_records c ON c.id = s.canonical_id
               ORDER BY i.id"""
        )

    def update_canonical_record(self, canonical: CanonicalRecord) -> None:
        """Atomically update canonical text/digest WITHOUT touching symbolic card (marks STALE_DRIFT)."""
        if canonical.tier != "durable":
            raise PermissionError(f'SqliteStorageAdapter refused volatile update for "{canonical.source_id}".')

        def _tx() -> None:
            cur = self._conn.execute(
                """UPDATE canonical_records
                   SET title = ?,
                       updated_at_iso = ?,
                       canonical_text = ?,
                       metadata_json = ?,
                       constraints_json = ?,
                       open_tasks_json = ?,
                       sha256 = ?
                   WHERE id = ?""",
                (
                    canonical.title,
                    canonical.updated_at_iso,
                    canonical.canonical_text,
                    json.dumps(canonical.metadata),
                    json.dumps(canonical.constraints),
                    json.dumps(canonical.open_tasks),
                    canonical.sha256,
                    canonical.id,
                ),
            )
            if cur.rowcount == 0:
                raise KeyError(f'Canonical record "{canonical.id}" not found in SQLite.')

        self._run_in_tx(_tx)

    def delete_by_canonical_id(self, canonical_id: str) -> bool:
        def _tx() -> bool:
            syms = self._conn.execute(
                "SELECT rowid, symbol_id FROM symbolic_records WHERE canonical_id = ?", (canonical_id,)
            ).fetchall()
            for s in syms:
                self._delete_fts_row(s["rowid"], s["symbol_id"])
            cur = self._conn.execute("DELETE FROM canonical_records WHERE id = ?", (canonical_id,))
            return cur.rowcount > 0

        return self._run_in_tx(_tx)

    def list_canonical(self, project: str | None = None) -> list[CanonicalRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM canonical_records WHERE ?1 IS NULL OR project = ?1 ORDER BY created_at_iso ASC", (project,)
            ).fetchall()
            return [self._row_to_canonical(r) for r in rows]

    def count_canonical(self, project: str | None = None) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM canonical_records WHERE ?1 IS NULL OR project = ?1", (project,)
                ).fetchone()[0]
            )

    def list_symbolic(self, project: str | None = None) -> list[SymbolicRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM symbolic_records WHERE ?1 IS NULL OR project = ?1", (project,)
            ).fetchall()
            return [self._row_to_symbolic(r) for r in rows]

    def get_canonical_by_id(self, record_id: str) -> CanonicalRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM canonical_records WHERE id = ?", (record_id,)
            ).fetchone()
            return self._row_to_canonical(row) if row is not None else None

    def find_symbolic_by_ref(self, ref_id: str) -> SymbolicRecord | None:
        lower = ref_id.lower()
        with self._lock:
            row = self._conn.execute(
                """SELECT * FROM symbolic_records
                   WHERE lower(symbol_id) = ? OR lower(source_id) = ? OR lower(canonical_id) = ?
                   LIMIT 1""",
                (lower, lower, lower),
            ).fetchone()
            return self._row_to_symbolic(row) if row is not None else None

    def search_symbolic(
        self, query: str, limit: int = 24, project: str | None = None
    ) -> list[tuple[SymbolicRecord, float]]:
        terms = tokenize_query_terms(query)
        if not terms:
            return [(sym, 1.0) for sym in self.list_symbolic() if project is None or sym.project == project][:limit]

        lower_query = query.lower()
        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"*' for t in terms)
        with self._lock:
            rows = self._conn.execute(
                """SELECT s.*, hits.rank_score
                   FROM (SELECT i.symbol_id, (-bm25(record_fts, 4.0, 4.0, 3.0, 1.0, 3.0)) AS rank_score
                         FROM record_fts
                         JOIN record_fts_ids i ON i.id = record_fts.rowid
                         WHERE record_fts MATCH ?1
                           AND (?2 IS NULL OR ?2 = (SELECT project FROM symbolic_records WHERE symbol_id = i.symbol_id))
                         ORDER BY rank_score DESC
                         LIMIT ?3) hits
                   JOIN symbolic_records s ON s.symbol_id = hits.symbol_id
                   ORDER BY hits.rank_score DESC""",
                (fts_query, project, max(limit, 32)),
            ).fetchall()

        names = query_identifiers(query)
        defining: set[str] = set()
        if names and rows:
            # A file that defines a name the query asks about outranks the files that only use it.
            ids = [r["canonical_id"] for r in rows]
            with self._lock:
                texts = self._conn.execute(
                    f"SELECT id, canonical_text FROM canonical_records WHERE id IN ({','.join('?' * len(ids))})", ids
                ).fetchall()
            defining = {t["id"] for t in texts if defines_identifier(t["canonical_text"], names)}

        scored: list[tuple[SymbolicRecord, float]] = []
        for r in rows:
            sym = self._row_to_symbolic(r)
            score = max(0.1, float(r["rank_score"] or 1.0))
            if sym.canonical_id in defining:
                score *= DEFINITION_BOOST
            src_lower = sym.source_id.lower()
            sym_lower = sym.symbol_id.lower()
            if (len(src_lower) >= 4 and src_lower in lower_query) or (
                len(sym_lower) >= 4 and sym_lower in lower_query
            ):
                score += 25.0
            scored.append((sym, score))

        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:limit]

    def _sqlite_integrity(self) -> str:
        """First line of PRAGMA integrity_check, run on a new connection. Caller holds self._lock.

        A connection that has run the check before can call an FTS5 table malformed after another
        program writes to it, although the file is fine. A new connection reads the file as it is.
        """
        path = next((r["file"] for r in self._conn.execute("PRAGMA database_list") if r["name"] == "main"), "")
        if not path:  # in-memory: no other connection can see it
            return str(self._conn.execute("PRAGMA integrity_check;").fetchone()[0])
        timeout_ms = int(self._conn.execute("PRAGMA busy_timeout").fetchone()[0])
        conn = sqlite3.connect(path, timeout=timeout_ms / 1000.0)
        try:
            return str(conn.execute("PRAGMA integrity_check;").fetchone()[0])
        finally:
            conn.close()

    def check_integrity(self) -> StorageIntegrityReport:
        with self._lock:
            issues: list[str] = []
            sqlite_integrity = self._sqlite_integrity()
            if sqlite_integrity != "ok":
                issues.append(f"PRAGMA integrity_check reported: {sqlite_integrity}")

            fk_violations = self._conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                issues.append(f"Foreign key check found {len(fk_violations)} violation(s).")

            canonical_count = int(self._conn.execute("SELECT COUNT(*) FROM canonical_records").fetchone()[0])
            symbolic_count = int(self._conn.execute("SELECT COUNT(*) FROM symbolic_records").fetchone()[0])
            fts_count = int(self._conn.execute("SELECT COUNT(*) FROM symbolic_fts").fetchone()[0])
            orphan_count = int(
                self._conn.execute(
                    """SELECT COUNT(*)
                       FROM symbolic_records s
                       LEFT JOIN canonical_records c ON c.id = s.canonical_id
                       WHERE c.id IS NULL"""
                ).fetchone()[0]
            )
            if orphan_count > 0:
                issues.append(f"Found {orphan_count} orphan symbolic record(s).")
            if fts_count != symbolic_count:
                issues.append(
                    f"FTS5 index desync: symbolic_fts has {fts_count} row(s), expected {symbolic_count}. Run recover_fts_index()."
                )
            fts_mismatches = self._count_fts_content_mismatches()
            if fts_mismatches > 0:
                issues.append(
                    f"FTS5 content desync: {fts_mismatches} row(s) differ between symbolic_fts and "
                    "symbolic_records (missing, extra or changed indexed text). Run recover_fts_index()."
                )
            search_mismatches = self._count_record_fts_mismatches()
            if search_mismatches > 0:
                issues.append(
                    f"Search index desync: {search_mismatches} row(s) differ between record_fts and the stored "
                    "records. Run recover_fts_index()."
                )

            stale_count = int(
                self._conn.execute(
                    """SELECT COUNT(*)
                       FROM symbolic_records s
                       JOIN canonical_records c ON c.id = s.canonical_id
                       WHERE s.verified_canonical_sha256 != c.sha256"""
                ).fetchone()[0]
            )
            return StorageIntegrityReport(
                ok=len(issues) == 0,
                kind="sqlite",
                schema_version=self.get_schema_version(),
                sqlite_integrity=sqlite_integrity,
                canonical_count=canonical_count,
                symbolic_count=symbolic_count,
                fts_count=fts_count,
                orphan_symbolic_count=orphan_count,
                stale_drift_count=stale_count,
                issues=issues,
            )

    def _count_fts_content_mismatches(self) -> int:
        """Count symbols whose FTS row is missing or differs, plus FTS rows with no symbolic record.

        symbolic_fts keys on an UNINDEXED symbol_id, so a SQL join would rescan it per row. Instead
        stream each side once and compare per-row digests (memory: one short digest per symbol).
        Caller holds self._lock.
        """
        fts: dict[str, bytes] = {}
        for r in self._conn.execute(
            "SELECT symbol_id, project, source_id, title, rendered_block, index_terms FROM symbolic_fts"
        ):
            fts[r[0]] = self._fts_row_digest(r[1], r[2], r[3], r[4], r[5])

        mismatches = 0
        for r in self._conn.execute(
            """SELECT s.symbol_id, s.project, s.source_id, c.title, s.rendered_block, s.index_terms_json
               FROM symbolic_records s
               JOIN canonical_records c ON c.id = s.canonical_id"""
        ):
            expected = self._fts_row_digest(r[1], r[2], r[3], r[4], " ".join(json.loads(r[5])))
            actual = fts.pop(r[0], None)
            if actual != expected:
                mismatches += 1
        # Whatever is left has no matching symbolic record (orphans without a canonical are
        # reported separately as orphan symbolic records, so count only truly extra FTS rows).
        known = {
            row[0] for row in self._conn.execute("SELECT symbol_id FROM symbolic_records")
        }
        mismatches += sum(1 for sid in fts if sid not in known)
        return mismatches

    def _count_record_fts_mismatches(self) -> int:
        """Count cards whose record_fts row is missing or differs, plus rows with no card. Caller holds self._lock."""
        differing = self._conn.execute(
            """SELECT COUNT(*)
               FROM symbolic_records s
               JOIN canonical_records c ON c.id = s.canonical_id
               LEFT JOIN record_fts_ids i ON i.symbol_id = s.symbol_id
               LEFT JOIN record_fts f ON f.rowid = i.id
               WHERE f.rowid IS NULL OR f.project IS NOT s.project OR f.source_id IS NOT s.source_id
                  OR f.title IS NOT c.title OR f.source_text IS NOT c.canonical_text OR f.card IS NOT s.rendered_block"""
        ).fetchone()[0]
        extra = self._conn.execute(
            """SELECT COUNT(*) FROM record_fts f
               WHERE NOT EXISTS (SELECT 1 FROM record_fts_ids i JOIN symbolic_records s ON s.symbol_id = i.symbol_id
                                 WHERE i.id = f.rowid)"""
        ).fetchone()[0]
        return int(differing) + int(extra)

    @staticmethod
    def _fts_row_digest(*columns: object) -> bytes:
        h = hashlib.sha256()
        for col in columns:
            h.update(str(col if col is not None else "").encode("utf-8"))
            h.update(b"\x00")
        return h.digest()

    def optimize_search_index(self) -> None:
        """Merge each FTS5 index into one segment.

        Every card rewrite leaves old index segments and tombstones behind; on a long-used memory the
        older symbolic_fts index grew to six times its merged size. Takes about a second per 5,000 records.
        """

        def _tx() -> None:
            for table in self._FTS_TABLES:
                self._conn.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
            counts = {t: int(self._conn.execute(f"SELECT COUNT(*) FROM {t}_data").fetchone()[0]) for t in self._FTS_TABLES}
            self._set_meta(self._FTS_BLOCKS_KEY, json.dumps(counts))

        self._run_in_tx(_tx)

    _FTS_TABLES = ("symbolic_fts", "record_fts")
    _FTS_BLOCKS_KEY = "fts_blocks_after_optimize"

    def _fts_blocks(self) -> dict[str, int]:
        with self._lock:
            return {t: int(self._conn.execute(f"SELECT COUNT(*) FROM {t}_data").fetchone()[0]) for t in self._FTS_TABLES}

    def optimize_search_index_if_fragmented(self, growth: float = 2.0, min_blocks: int = 200) -> bool:
        """Merge the search indexes once either has grown `growth` times since the last merge.

        The first call on a database merges, to record a baseline. Below `min_blocks` stored blocks
        nothing is merged. Returns whether it merged.
        """
        blocks = self._fts_blocks()
        try:
            with self._lock:
                stored = self._get_meta(self._FTS_BLOCKS_KEY)
            baseline = json.loads(stored or "null")
        except ValueError:
            baseline = None
        if isinstance(baseline, dict):
            grown = any(n > max(min_blocks, growth * int(baseline.get(t, 0))) for t, n in blocks.items())
            if not grown:
                return False
        elif max(blocks.values()) <= min_blocks:
            return False
        self.optimize_search_index()
        return True

    def compact(self) -> tuple[int, int]:
        """Merge the search indexes, then VACUUM to give free space back. Returns (bytes before, bytes after).

        VACUUM needs the file to itself for a moment, so other servers' writes wait (busy_timeout).
        It may renumber rows of tables without an INTEGER PRIMARY KEY; if the integrity check then finds
        symbolic_fts out of line with symbolic_records, the search indexes are rebuilt.
        """
        path = next((r["file"] for r in self._conn.execute("PRAGMA database_list") if r["name"] == "main"), "")
        before = os.path.getsize(path) if path else 0
        self.optimize_search_index()
        with self._lock:
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if not self.check_integrity().ok:
            self.recover_fts_index()
        return before, (os.path.getsize(path) if path else 0)

    def recover_fts_index(self) -> int:
        """Atomically rebuild both FTS5 indexes from authoritative symbolic_records + canonical_records.
        symbolic_fts is keyed by symbolic_records rowid (which also realigns rows an older build wrote)."""

        def _tx() -> int:
            n = self._rebuild_fts_rows()
            self._set_meta(FTS_ROWID_KEYED_META, "1")
            self._rebuild_record_fts()
            return n

        return self._run_in_tx(_tx)

    def mutate_canonical_text_for_drift_test(self, canonical_id: str, new_text: str) -> None:
        """Test helper simulating raw out-of-band tampering without updating sha256."""
        self._run_in_tx(
            lambda: self._conn.execute(
                "UPDATE canonical_records SET canonical_text = ? WHERE id = ?",
                (new_text, canonical_id),
            )
        )

    def corrupt_fts_for_recovery_test(self) -> None:
        """Test helper wiping FTS5 rows to verify check_integrity() + recover_fts_index()."""

        def _tx() -> None:
            self._conn.execute("DELETE FROM symbolic_fts;")
            self._conn.execute("DELETE FROM record_fts;")

        self._run_in_tx(_tx)

    def purge_volatile(self) -> None:
        # Volatile records are never stored in SQLite by design.
        return

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    @staticmethod
    def _row_to_canonical(r: sqlite3.Row) -> CanonicalRecord:
        return CanonicalRecord(
            id=str(r["id"]),
            source_id=str(r["source_id"]),
            title=str(r["title"]),
            project=str(r["project"]),
            domain=str(r["domain"]),
            tier="durable",
            created_at_iso=str(r["created_at_iso"]),
            updated_at_iso=str(r["updated_at_iso"]),
            canonical_text=str(r["canonical_text"]),
            metadata=json.loads(r["metadata_json"]),
            constraints=json.loads(r["constraints_json"]),
            open_tasks=json.loads(r["open_tasks_json"]),
            sha256=str(r["sha256"]),
        )

    @staticmethod
    def _row_to_symbolic(r: sqlite3.Row) -> SymbolicRecord:
        return SymbolicRecord(
            symbol_id=str(r["symbol_id"]),
            canonical_id=str(r["canonical_id"]),
            source_id=str(r["source_id"]),
            project=str(r["project"]),
            tier="durable",
            header_fields=json.loads(r["header_fields_json"]),
            observations=json.loads(r["observations_json"]),
            constraints=json.loads(r["constraints_json"]),
            open_tasks=json.loads(r["open_tasks_json"]),
            rendered_block=str(r["rendered_block"]),
            verified_canonical_sha256=str(r["verified_canonical_sha256"]),
            index_terms=json.loads(r["index_terms_json"]),
            derived_by=str(r["derived_by"]),
        )
