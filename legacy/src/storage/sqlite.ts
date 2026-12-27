import { DatabaseSync } from 'node:sqlite';
import { tokenizeIndexTerms } from '../core/hash.js';
import type {
  CanonicalRecord,
  StorageAdapter,
  StorageIntegrityReport,
  SymbolicRecord,
} from '../core/types.js';

/** Current on-disk schema version. v1 -> v2 adds lookup indexes on source/symbol/canonical IDs. */
export const SQLITE_SCHEMA_VERSION = 2;

/**
 * rsym_meta key, set to '1' once every symbolic_fts row sits at the rowid of its symbolic_records
 * row. Shared with the Python port (rsym_mcp.storage_sqlite.FTS_ROWID_KEYED_META): both ports
 * realign on open when it is missing and keep rows aligned on every write, so one database file
 * can move between them. It is separate from schema_version, which the two ports number differently.
 */
export const FTS_ROWID_KEYED_META = 'fts_rowid_keyed';

/**
 * Durable SQLite + FTS5 storage adapter built on Node 22+'s native `node:sqlite`
 * (zero C++ node-gyp compilation required).
 *
 * Security / Persistence Invariant:
 *   `allowsVolatile = false` — strictly refuses `tier === 'volatile'` records so
 *   sensitive edge/biometric timing data can NEVER accidentally persist to disk.
 *
 * Hardening:
 *   - WAL journaling, synchronous=NORMAL, busy_timeout, foreign_keys=ON.
 *   - Every write runs inside an explicit BEGIN IMMEDIATE ... COMMIT / ROLLBACK transaction.
 *   - Explicit ON CONFLICT(...) DO UPDATE upserts (never INSERT OR REPLACE on the FK parent
 *     table, which would cascade-delete the linked symbolic card).
 *   - Versioned schema migrations, checkIntegrity(), and atomic recoverFtsIndex().
 */
export class SqliteStorageAdapter implements StorageAdapter {
  readonly kind = 'sqlite' as const;
  readonly allowsDurable = true;
  readonly allowsVolatile = false;

  private readonly db: DatabaseSync;
  private closed = false;

  constructor(dbPath: string, opts?: { busyTimeoutMs?: number }) {
    const timeoutMs = Math.max(500, Math.min(30_000, Math.trunc(opts?.busyTimeoutMs ?? 5000)));
    this.db = new DatabaseSync(dbPath);
    this.db.exec('PRAGMA journal_mode = WAL;');
    this.db.exec('PRAGMA synchronous = NORMAL;');
    this.db.exec(`PRAGMA busy_timeout = ${timeoutMs};`);
    this.db.exec('PRAGMA foreign_keys = ON;');
    this.migrateSchema();
  }

  private runInTx<T>(fn: () => T): T {
    this.db.exec('BEGIN IMMEDIATE;');
    try {
      const res = fn();
      this.db.exec('COMMIT;');
      return res;
    } catch (err) {
      try {
        this.db.exec('ROLLBACK;');
      } catch {
        // ignore rollback failure; surface the original error
      }
      throw err;
    }
  }

  private getMeta(key: string): string | null {
    const row = this.db.prepare('SELECT value FROM rsym_meta WHERE key = ?').get(key) as
      | { value: string }
      | undefined;
    return row ? String(row.value) : null;
  }

  private setMeta(key: string, value: string): void {
    this.db
      .prepare(
        `INSERT INTO rsym_meta (key, value) VALUES (?, ?)
         ON CONFLICT(key) DO UPDATE SET value = excluded.value`
      )
      .run(key, value);
  }

  private migrateSchema(): void {
    this.runInTx(() => {
      this.db.exec(`
        CREATE TABLE IF NOT EXISTS rsym_meta (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS canonical_records (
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
        );

        CREATE TABLE IF NOT EXISTS symbolic_records (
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
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS symbolic_fts USING fts5(
          symbol_id UNINDEXED,
          project,
          source_id,
          title,
          rendered_block,
          index_terms
        );
      `);

      const currentVersion = Number(this.getMeta('schema_version') ?? '1');
      if (currentVersion < 2) {
        this.db.exec(`
          CREATE INDEX IF NOT EXISTS idx_canonical_source_lower ON canonical_records(lower(source_id));
          CREATE INDEX IF NOT EXISTS idx_symbolic_canonical_id ON symbolic_records(canonical_id);
          CREATE INDEX IF NOT EXISTS idx_symbolic_source_lower ON symbolic_records(lower(source_id));
          CREATE INDEX IF NOT EXISTS idx_symbolic_symbol_lower ON symbolic_records(lower(symbol_id));
        `);
        this.setMeta('schema_version', String(SQLITE_SCHEMA_VERSION));
      }

      // Idempotent and version-independent: completes the set of lower() indexes so the
      // findSymbolicByRef OR lookup can use SQLite's multi-index OR plan instead of a full scan.
      this.db.exec(
        'CREATE INDEX IF NOT EXISTS idx_symbolic_canonical_lower ON symbolic_records(lower(canonical_id));'
      );

      // One-time realignment. Older layouts let FTS5 pick its own rowids, so removing a card's row
      // scanned the whole table (symbol_id is UNINDEXED). Rebuilding with the symbolic_records rowids
      // turns that delete into a rowid lookup.
      if (this.getMeta(FTS_ROWID_KEYED_META) !== '1') {
        this.rebuildFtsRows();
        this.setMeta(FTS_ROWID_KEYED_META, '1');
      }

      if (this.getMeta('next_seq') === null) {
        this.setMeta('next_seq', '0');
      }
    });
  }

  getSchemaVersion(): number {
    return Number(this.getMeta('schema_version') ?? '1');
  }

  nextSequence(): number {
    return this.runInTx(() => {
      const next = Number(this.getMeta('next_seq') ?? '0') + 1;
      this.setMeta('next_seq', String(next));
      return next;
    });
  }

  savePair(canonical: CanonicalRecord, symbolic: SymbolicRecord): void {
    if (canonical.tier !== 'durable' || symbolic.tier !== 'durable') {
      throw new Error(
        `SqliteStorageAdapter refused volatile record "${canonical.sourceId}". Route volatile/biometric records to VolatileRamStorageAdapter.`
      );
    }
    if (symbolic.canonicalId !== canonical.id) {
      throw new Error(
        `Link integrity violation: symbolic.canonicalId ("${symbolic.canonicalId}") != canonical.id ("${canonical.id}").`
      );
    }

    this.runInTx(() => {
      // sourceId is UNIQUE: a different canonical ID for the same source replaces the old record
      // (and, via FK cascade, its symbolic card); its FTS rows are removed explicitly.
      const existing = this.db
        .prepare('SELECT id FROM canonical_records WHERE source_id = ?')
        .get(canonical.sourceId) as { id: string } | undefined;
      if (existing && existing.id !== canonical.id) {
        this.deleteCanonicalRows(existing.id);
      }

      this.db
        .prepare(
          `INSERT INTO canonical_records (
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
            sha256 = excluded.sha256`
        )
        .run(
          canonical.id,
          canonical.sourceId,
          canonical.title,
          canonical.project,
          canonical.domain,
          canonical.tier,
          canonical.createdAtIso,
          canonical.updatedAtIso,
          canonical.canonicalText,
          JSON.stringify(canonical.metadata),
          JSON.stringify(canonical.constraints),
          JSON.stringify(canonical.openTasks),
          canonical.sha256
        );

      const prior = this.db
        .prepare('SELECT rowid FROM symbolic_records WHERE symbol_id = ?')
        .get(symbolic.symbolId) as { rowid: number | bigint } | undefined;

      this.db
        .prepare(
          `INSERT INTO symbolic_records (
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
            derived_by = excluded.derived_by`
        )
        .run(
          symbolic.symbolId,
          symbolic.canonicalId,
          symbolic.sourceId,
          symbolic.project,
          symbolic.tier,
          JSON.stringify(symbolic.headerFields),
          JSON.stringify(symbolic.observations),
          JSON.stringify(symbolic.constraints),
          JSON.stringify(symbolic.openTasks),
          symbolic.renderedBlock,
          symbolic.verifiedCanonicalSha256,
          JSON.stringify(symbolic.indexTerms),
          symbolic.derivedBy
        );

      // ON CONFLICT DO UPDATE keeps an existing row's rowid, so the card's FTS row is found by it.
      let rowid: number | bigint;
      if (prior) {
        rowid = prior.rowid;
        this.deleteFtsRow(rowid, symbolic.symbolId);
      } else {
        rowid = (
          this.db.prepare('SELECT rowid FROM symbolic_records WHERE symbol_id = ?').get(symbolic.symbolId) as {
            rowid: number | bigint;
          }
        ).rowid;
      }
      this.insertFtsRow(rowid, [
        symbolic.symbolId,
        symbolic.project,
        symbolic.sourceId,
        canonical.title,
        symbolic.renderedBlock,
        symbolic.indexTerms.join(' '),
      ]);
    });
  }

  /**
   * Removes a card's FTS row by its symbolic_records rowid. Falls back to the symbol_id scan only
   * when the row is not where expected: a build from before the realignment that writes to this
   * database afterwards lets FTS5 pick the rowid.
   */
  private deleteFtsRow(rowid: number | bigint, symbolId: string): void {
    const res = this.db
      .prepare('DELETE FROM symbolic_fts WHERE rowid = ? AND symbol_id = ?')
      .run(rowid, symbolId);
    if (Number(res.changes) === 0) {
      this.db.prepare('DELETE FROM symbolic_fts WHERE symbol_id = ?').run(symbolId);
    }
  }

  /**
   * Inserts a card's FTS row at its symbolic_records rowid. If another card's row already holds
   * that rowid (written by an older build), lets FTS5 pick one; deleteFtsRow still finds it.
   */
  private insertFtsRow(rowid: number | bigint, cols: [string, string, string, string, string, string]): void {
    const taken = this.db.prepare('SELECT 1 AS x FROM symbolic_fts WHERE rowid = ?').get(rowid);
    if (taken) {
      this.db
        .prepare(
          `INSERT INTO symbolic_fts (symbol_id, project, source_id, title, rendered_block, index_terms)
           VALUES (?, ?, ?, ?, ?, ?)`
        )
        .run(...cols);
    } else {
      this.db
        .prepare(
          `INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
           VALUES (?, ?, ?, ?, ?, ?, ?)`
        )
        .run(rowid, ...cols);
    }
  }

  /** Clears symbolic_fts and re-inserts every card at its symbolic_records rowid. Caller holds the transaction. */
  private rebuildFtsRows(): number {
    this.db.exec('DELETE FROM symbolic_fts;');
    const rows = this.db
      .prepare(
        `SELECT s.rowid AS rid, s.symbol_id, s.project, s.source_id, c.title, s.rendered_block, s.index_terms_json
         FROM symbolic_records s
         JOIN canonical_records c ON c.id = s.canonical_id`
      )
      .all() as Array<{
      rid: number | bigint;
      symbol_id: string;
      project: string;
      source_id: string;
      title: string;
      rendered_block: string;
      index_terms_json: string;
    }>;
    const insert = this.db.prepare(
      `INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
       VALUES (?, ?, ?, ?, ?, ?, ?)`
    );
    for (const r of rows) {
      const terms = JSON.parse(r.index_terms_json) as string[];
      insert.run(r.rid, r.symbol_id, r.project, r.source_id, r.title, r.rendered_block, terms.join(' '));
    }
    return rows.length;
  }

  /** Atomically update canonical text/digest WITHOUT touching the symbolic card (marks STALE_DRIFT). */
  updateCanonicalRecord(canonical: CanonicalRecord): void {
    if (canonical.tier !== 'durable') {
      throw new Error(`SqliteStorageAdapter refused volatile update for "${canonical.sourceId}".`);
    }
    this.runInTx(() => {
      const res = this.db
        .prepare(
          `UPDATE canonical_records
           SET title = ?, updated_at_iso = ?, canonical_text = ?, metadata_json = ?,
               constraints_json = ?, open_tasks_json = ?, sha256 = ?
           WHERE id = ?`
        )
        .run(
          canonical.title,
          canonical.updatedAtIso,
          canonical.canonicalText,
          JSON.stringify(canonical.metadata),
          JSON.stringify(canonical.constraints),
          JSON.stringify(canonical.openTasks),
          canonical.sha256,
          canonical.id
        );
      if (Number(res.changes) === 0) {
        throw new Error(`Canonical record "${canonical.id}" not found in SQLite.`);
      }
    });
  }

  /** Deletes a canonical record; its symbolic cards follow via FK cascade and FTS rows are purged. */
  deleteByCanonicalId(canonicalId: string): boolean {
    return this.runInTx(() => this.deleteCanonicalRows(canonicalId));
  }

  private deleteCanonicalRows(canonicalId: string): boolean {
    const syms = this.db
      .prepare('SELECT rowid, symbol_id FROM symbolic_records WHERE canonical_id = ?')
      .all(canonicalId) as Array<{ rowid: number | bigint; symbol_id: string }>;
    for (const s of syms) {
      this.deleteFtsRow(s.rowid, s.symbol_id);
    }
    const res = this.db.prepare('DELETE FROM canonical_records WHERE id = ?').run(canonicalId);
    return Number(res.changes) > 0;
  }

  listCanonical(): CanonicalRecord[] {
    const rows = this.db.prepare('SELECT * FROM canonical_records ORDER BY created_at_iso ASC').all() as Array<
      Record<string, string>
    >;
    return rows.map((r) => this.rowToCanonical(r));
  }

  countCanonical(): number {
    return Number((this.db.prepare('SELECT COUNT(*) AS n FROM canonical_records').get() as { n: number }).n);
  }

  listSymbolic(): SymbolicRecord[] {
    const rows = this.db.prepare('SELECT * FROM symbolic_records').all() as Array<Record<string, string>>;
    return rows.map((r) => this.rowToSymbolic(r));
  }

  getCanonicalById(id: string): CanonicalRecord | null {
    const row = this.db.prepare('SELECT * FROM canonical_records WHERE id = ?').get(id) as
      | Record<string, string>
      | undefined;
    return row ? this.rowToCanonical(row) : null;
  }

  findSymbolicByRef(refId: string): SymbolicRecord | null {
    const lower = refId.toLowerCase();
    const row = this.db
      .prepare(
        `SELECT * FROM symbolic_records
         WHERE lower(symbol_id) = ? OR lower(source_id) = ? OR lower(canonical_id) = ?
         LIMIT 1`
      )
      .get(lower, lower, lower) as Record<string, string> | undefined;
    return row ? this.rowToSymbolic(row) : null;
  }

  searchSymbolic(query: string, limit = 24): Array<{ symbolic: SymbolicRecord; score: number }> {
    const terms = tokenizeIndexTerms(query);
    if (terms.length === 0) {
      return this.listSymbolic()
        .slice(0, limit)
        .map((symbolic) => ({ symbolic, score: 1 }));
    }

    // FTS5 OR query with prefix matching for fast BM25 ranking.
    // Column weights: symbol_id (UNINDEXED) 0, project 4, source_id 4, title 3, rendered_block 2, index_terms 1.
    const lowerQuery = query.toLowerCase();
    const ftsQuery = terms.map((t) => `"${t.replace(/"/g, '')}"*`).join(' OR ');
    const rows = this.db
      .prepare(
        `SELECT s.*, (-bm25(symbolic_fts, 0.0, 4.0, 4.0, 3.0, 2.0, 1.0)) AS rank_score
         FROM symbolic_fts
         JOIN symbolic_records s ON s.symbol_id = symbolic_fts.symbol_id
         WHERE symbolic_fts MATCH ?
         ORDER BY rank_score DESC
         LIMIT ?`
      )
      .all(ftsQuery, Math.max(limit, 32)) as Array<Record<string, string | number>>;

    return rows
      .map((r) => {
        const symbolic = this.rowToSymbolic(r as Record<string, string>);
        let score = Math.max(0.1, Number(r.rank_score ?? 1));
        // Exact provenance mention (e.g. "docs/INCIDENTS.md" or "SYM_MESH_01") outranks term overlap.
        const src = symbolic.sourceId.toLowerCase();
        const sym = symbolic.symbolId.toLowerCase();
        if ((src.length >= 4 && lowerQuery.includes(src)) || (sym.length >= 4 && lowerQuery.includes(sym))) {
          score += 25;
        }
        return { symbolic, score };
      })
      .sort((a, b) => b.score - a.score)
      .slice(0, limit);
  }

  /**
   * First line of PRAGMA integrity_check, run on a new connection. A connection that has run the
   * check before can call an FTS5 table malformed after another program writes to the file,
   * although the file is fine. A new connection reads the file as it is.
   */
  private sqliteIntegrity(): string {
    const first = (db: DatabaseSync): string => {
      const row = db.prepare('PRAGMA integrity_check;').get() as Record<string, string> | undefined;
      return row ? String(Object.values(row)[0]) : 'unknown';
    };
    const main = (this.db.prepare('PRAGMA database_list;').all() as Array<{ name: string; file: string }>).find(
      (r) => r.name === 'main',
    );
    if (!main?.file) return first(this.db); // in-memory: no other connection can see it
    const timeout = Number(Object.values(this.db.prepare('PRAGMA busy_timeout;').get() as Record<string, number>)[0]);
    const conn = new DatabaseSync(main.file);
    try {
      conn.exec(`PRAGMA busy_timeout = ${Math.trunc(timeout) || 5000};`);
      return first(conn);
    } finally {
      conn.close();
    }
  }

  /**
   * Verifies PRAGMA integrity_check, foreign-key consistency, orphan symbolic rows,
   * and exact FTS5 row parity against symbolic_records. Also counts STALE_DRIFT cards.
   */
  checkIntegrity(): StorageIntegrityReport {
    const issues: string[] = [];
    const sqliteIntegrity = this.sqliteIntegrity();
    if (sqliteIntegrity !== 'ok') {
      issues.push(`PRAGMA integrity_check reported: ${sqliteIntegrity}`);
    }

    const fkViolations = this.db.prepare('PRAGMA foreign_key_check;').all();
    if (fkViolations.length > 0) {
      issues.push(`Foreign key check found ${fkViolations.length} violation(s).`);
    }

    const count = (sql: string): number =>
      Number((this.db.prepare(sql).get() as { n: number | bigint }).n);
    const canonicalCount = count('SELECT COUNT(*) AS n FROM canonical_records');
    const symbolicCount = count('SELECT COUNT(*) AS n FROM symbolic_records');
    const ftsCount = count('SELECT COUNT(*) AS n FROM symbolic_fts');
    const orphanSymbolicCount = count(
      `SELECT COUNT(*) AS n
       FROM symbolic_records s
       LEFT JOIN canonical_records c ON c.id = s.canonical_id
       WHERE c.id IS NULL`
    );
    if (orphanSymbolicCount > 0) {
      issues.push(`Found ${orphanSymbolicCount} orphan symbolic record(s).`);
    }
    if (ftsCount !== symbolicCount) {
      issues.push(
        `FTS5 index desync: symbolic_fts has ${ftsCount} row(s), expected ${symbolicCount}. Run recoverFtsIndex().`
      );
    }
    const staleDriftCount = count(
      `SELECT COUNT(*) AS n
       FROM symbolic_records s
       JOIN canonical_records c ON c.id = s.canonical_id
       WHERE s.verified_canonical_sha256 != c.sha256`
    );

    return {
      ok: issues.length === 0,
      kind: 'sqlite',
      schemaVersion: this.getSchemaVersion(),
      sqliteIntegrity,
      canonicalCount,
      symbolicCount,
      ftsCount,
      orphanSymbolicCount,
      staleDriftCount,
      issues,
    };
  }

  /**
   * Atomically rebuilds the FTS5 index from authoritative symbolic + canonical rows, keyed by
   * symbolic_records rowid (which also realigns rows an older build wrote). Returns rows indexed.
   */
  recoverFtsIndex(): number {
    return this.runInTx(() => {
      const n = this.rebuildFtsRows();
      this.setMeta(FTS_ROWID_KEYED_META, '1');
      return n;
    });
  }

  /** Helper used in tests to simulate external canonical edit & verify STALE_DRIFT detection. */
  mutateCanonicalTextForDriftTest(canonicalId: string, newText: string): void {
    this.runInTx(() => {
      this.db
        .prepare('UPDATE canonical_records SET canonical_text = ? WHERE id = ?')
        .run(newText, canonicalId);
    });
  }

  /** Test helper wiping FTS5 rows to verify checkIntegrity() + recoverFtsIndex(). */
  corruptFtsForRecoveryTest(): void {
    this.runInTx(() => {
      this.db.exec('DELETE FROM symbolic_fts;');
    });
  }

  purgeVolatile(): void {
    // No-op: volatile records are never persisted to SQLite by design.
  }

  close(): void {
    if (!this.closed) {
      this.closed = true;
      this.db.close();
    }
  }

  private rowToCanonical(r: Record<string, string>): CanonicalRecord {
    return {
      id: r.id,
      sourceId: r.source_id,
      title: r.title,
      project: r.project,
      domain: r.domain,
      tier: 'durable',
      createdAtIso: r.created_at_iso,
      updatedAtIso: r.updated_at_iso,
      canonicalText: r.canonical_text,
      metadata: JSON.parse(r.metadata_json) as Record<string, string>,
      constraints: JSON.parse(r.constraints_json) as string[],
      openTasks: JSON.parse(r.open_tasks_json) as string[],
      sha256: r.sha256,
    };
  }

  private rowToSymbolic(r: Record<string, string>): SymbolicRecord {
    return {
      symbolId: r.symbol_id,
      canonicalId: r.canonical_id,
      sourceId: r.source_id,
      project: r.project,
      tier: 'durable',
      headerFields: JSON.parse(r.header_fields_json) as Array<{ key: string; value: string }>,
      observations: JSON.parse(r.observations_json) as string[],
      constraints: JSON.parse(r.constraints_json) as string[],
      openTasks: JSON.parse(r.open_tasks_json) as string[],
      renderedBlock: r.rendered_block,
      verifiedCanonicalSha256: r.verified_canonical_sha256,
      indexTerms: JSON.parse(r.index_terms_json) as string[],
      derivedBy: r.derived_by,
    };
  }
}
