# rsym-mcp Protocol & Storage Specification (v0.2 — Pure Python)

## 1. Core Architectural Invariants

1. **Canonical / Symbolic Separation**:
   - Every stored record consists of an immutable-until-explicit-update `CanonicalRecord` (source of truth) and a derived `SymbolicRecord` (compact, human-readable English index card).
   - Symbolic cards NEVER use opaque sigils or proprietary encodings that fragment BPE tokenizers.
2. **Verbatim Constraint Preservation**:
   - `validate_symbolic_against_canonical()` rejects persistence (`CONSTRAINT_LOSS`) if any canonical constraint (after symmetric PII redaction) is missing verbatim from `symbolic.rendered_block`.
   - When callers omit `constraints`, `DeterministicExtractor` automatically extracts explicit constraints (`CONSTRAINT:`, `SECURITY CONSTRAINT:`, `INVARIANT:`, `NEVER`, `MUST NOT`, `DO NOT`, etc.) while ignoring domain-specific false positives (e.g., quantum Pauli-X `NOT` / `CNOT` gates).
   - Labelled (`CONSTRAINT:` etc.) and caller-supplied constraints are always kept. Inferred ones (`never`, `must not`, ...) fill a card up to 6 derived / 8 total. Anything found in the source but left off the card, including inferred statements too long for a card, MUST be counted on it: `CONSTRAINTS_OMITTED: <n> more in the source (rsym_expand to read)`, stored as a header field. Code lines over 1,000 characters are treated as data and not counted.
   - `constraintRetentionPct` is measured against every constraint found in the source text of the returned records, rounded down; `constraintsOmitted` is the number missing from the answer.
   - Cards carry the extractor version in `derived_by`. Cards from an older version get the notice at read time; `rsym_ingest` (files) or `rsym_reindex` (single records) rewrites them.
3. **Cryptographic Drift Detection (`STALE_DRIFT`)**:
   - Each `SymbolicRecord` binds `verified_canonical_sha256` to `sha256(canonical.canonical_text)`.
   - `rsym_update_canonical` mutates `canonical_records` **without** modifying `symbolic_records`, guaranteeing that subsequent `rsym_context` and `rsym_expand` calls detect `STALE_DRIFT` until the caller invokes `rsym_reindex`.
4. **Tier Isolation (Durable vs Volatile)**:
   - `SqliteStorageAdapter` sets `allows_volatile = False` and enforces `CHECK (tier = 'durable')` at the SQLite schema level.
   - Records with `tier="volatile"` or sensitive domains (`biometric`, `keystroke`, `pointer`, `ephemeral`) MUST route to `VolatileRamStorageAdapter` and can be wiped instantly via `purge_volatile_memory()`.
5. **Symmetric PII Scrubbing**:
   - Emails, phone numbers, SSNs, and API key patterns are scrubbed identically across canonical text, title, metadata, observations, constraints, and tasks before hashing or persistence.

---

## 2. SQLite Schema (`SQLITE_SCHEMA_VERSION = 3`)

Powered by Python 3.10+ stdlib `sqlite3` with FTS5 (`isolation_level=None`, explicit `BEGIN IMMEDIATE ... COMMIT / ROLLBACK` protected by `threading.RLock()`):

- Pragmas: `journal_mode = WAL`, `synchronous = NORMAL`, `foreign_keys = ON`, `busy_timeout = 5000` (clamped `500..30000`).
- Tables:
  - `rsym_meta(key PRIMARY KEY, value)` — stores `schema_version` (`3`), monotonic `next_seq`, and `fts_rowid_keyed` (`1` once `symbolic_fts` rows are keyed by rowid, see below).
  - `canonical_records(id PRIMARY KEY, source_id UNIQUE, ..., tier CHECK (tier = 'durable'), sha256)`
  - `symbolic_records(symbol_id PRIMARY KEY, canonical_id REFERENCES canonical_records(id) ON DELETE CASCADE, ..., verified_canonical_sha256)`
  - `symbolic_fts USING fts5(symbol_id UNINDEXED, project, source_id, title, rendered_block, index_terms)`. Each row's rowid is the rowid of its `symbolic_records` row (kept stable by the `ON CONFLICT DO UPDATE` upsert), so a card's search row is removed by rowid instead of a scan of the UNINDEXED `symbol_id`. A database without the `fts_rowid_keyed` marker is realigned once on open. Rows an older build writes afterwards are still found by a `symbol_id` fallback, and `recover_fts_index()` realigns them. The TypeScript port uses the same marker and layout. The Python port no longer searches this table; it keeps it current for older builds and the TypeScript port sharing the file.
  - `record_fts USING fts5(project, source_id, title, source_text, card, tokenize='porter unicode61')` — the index Python searches. It covers the full source text as well as the card, and stemming matches word forms (`rotate` / `rotation`). Rows are keyed by `record_fts_ids(id INTEGER PRIMARY KEY, symbol_id UNIQUE)`. SQL triggers on `symbolic_records` and `canonical_records` keep it current, so writes from older builds and the TypeScript port are indexed too. It is built once on open when the `record_fts_version` marker is missing or different. A record whose source text defines a code name in the query (`def`/`class`/`function`/`const`/... `name`, or `name =` at the start of a line) has its score multiplied by 3, so the defining file ranks above files that only import or call it. The RAM store does the same.
- Upserts: Strictly `INSERT ... ON CONFLICT(...) DO UPDATE` (never `INSERT OR REPLACE` on FK parent tables).
- Self-healing: `check_integrity()` runs `PRAGMA integrity_check`, `PRAGMA foreign_key_check`, orphan checks, FTS5 row and content parity, and stale-drift counts; `recover_fts_index()` atomically rebuilds `symbolic_fts` and `record_fts` from authoritative tables. `optimize_search_index()` merges both FTS5 indexes into one segment and records their block counts in `rsym_meta` (`fts_blocks_after_optimize`); `ingest_path` calls `optimize_search_index_if_fragmented()` after it changes records, which merges once either index has doubled since that baseline (the first call merges). `compact()` (`rsym-mcp --compact`) merges, runs `VACUUM`, and rebuilds the indexes if the integrity check then finds them out of line.

---

## 3. MCP JSON-RPC 2.0 Wire Contract

Protocol version: `2025-03-26`. Shared dispatcher in `rsym_mcp/protocol.py` powers both transports:

- **Methods**: `initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`.
- **Tools**:
  1. `rsym_context(query, project=None, max_tokens=400, include_constraints=True, auto_expand_if_under_tokens=0)`; `project` limits the search to one project
  2. `rsym_expand(ref_id)`
  3. `rsym_store(title, project, source_id, canonical_text, domain="general", tier=None, observations=None, constraints=None, open_tasks=None)`
  4. `rsym_update_canonical(ref_id, canonical_text, title=None, constraints=None, open_tasks=None)`
  5. `rsym_reindex(ref_id, observations=None, constraints=None, open_tasks=None)`

### Tool annotations

`tools/list` gives every tool all four MCP hints, so a client can decide when to ask the user.

| Tools | `readOnlyHint` | `destructiveHint` | `idempotentHint` | `openWorldHint` |
|---|---|---|---|---|
| `rsym_expand`, `rsym_index`, `rsym_projects`, `rsym_usage` | true | false | true | false |
| `rsym_store`, `rsym_update_canonical`, `rsym_reindex`, `rsym_ingest` | false | true | true | false |
| `rsym_context` | false | true | true | false |
| `rsym_context` when it may not refresh files | true | false | true | false |

- "Destructive" in MCP means a tool can replace or delete, not only add. `rsym_context` counts because it re-ingests changed source files. With `RSYM_AUTO_REFRESH=0`, or over HTTP without `RSYM_HTTP_ALLOW_INGEST=1`, it only reads.
- Read tools still add a row to the usage log (`RSYM_USAGE_LOG=0` turns that off).

### Alternative wordings (`also`)

Search matches words, not meaning. The caller, usually a language model, can pass up to 5 other wordings of its question in `also`. Each is searched on its own and the rankings are merged by reciprocal rank: a card at rank r (from 0) adds `weight / (10 + r)`, with weight 2 for `query` and 1 for each wording. Blank wordings and repeats are ignored. Without `also`, ranking is unchanged.

### Filling the `rsym_context` budget

Cards are added in rank order while they fit in `max_tokens`. A card is skipped, rather than repeated, when another card in the answer has exactly the same observations and constraints (typically the same file ingested under two projects). A card also does not repeat a constraint line under OBSERVATIONS.

The budget left after the cards names up to 6 further matches, one line each, under `MORE MATCHES (rsym_expand to read):`. Skipped duplicates appear there marked `(same text as SYM_…)`. The cards and these lines stay within `max_tokens`, except that the top card is always shown, even if it is larger. REFRESHED, STALE and MISSING lines come on top. `moreRefs` in the result's `_meta` lists them (`symbolId`, `sourceId`, optional `note`). They are not counted in `matchedCount` or `symbolRefs`, or in the raw-equivalent baseline.

### Result details (`_meta`)

Counts and per-card details (`matchedCount`, `symbolRefs`, `moreRefs`, `reductionPct`, `constraintsOmitted`, file lists and so on) are in the tool result under `_meta["rsym-mcp/context"]`, for programs. They are not in the text, so they cost the model nothing. Up to 0.5.0 they were appended to the text as a `# RSYM_META` JSON block.

### Briefs (`rsym_index`)

The brief uses the most detailed form that fits in `max_tokens`:

1. **Full cards** for every record.
2. **One line per record.** A single document that doesn't fit is cut off, with a note.
3. **A map**, for several files: folders two levels deep with their file and record counts (up to 40% of the budget, skipped when there is only one folder), then one line per key file. If every file fits, the room left lists sections of the long ones.

Key files are chosen from names, not content: overviews such as `README` and entry points such as `main` or `cli` come first, files with more constraints rank higher, and tests, fixtures, results, generated files and licenses rank lower. Each pick makes the next one from the same folder less likely.

Only the requested project's records are loaded. `StorageAdapter.list_canonical` and `list_symbolic` therefore take an optional `project`.

### Source-file freshness in `rsym_context`

Before answering, `rsym_context` checks the source files of the cards it returns (rows in `source_files`; records stored directly are `untracked`). A file whose size and mtime match is fresh. Otherwise its SHA-256 is compared.

- A changed file is re-ingested in place, under the project, path and evidence class it was ingested with and the default section size. Records for parts the file no longer has are deleted. The search then runs again, and the answer starts with `REFRESHED: ... <files>`.
- At most 5 files are refreshed per call, and none are started after 2 seconds. A changed file that is not refreshed is named on a `STALE:` line with the reason: over the limit, unreadable or binary now, too large, refresh off, or found only after the re-ranking.
- A file that no longer exists is named on a `MISSING:` line. Its records are kept.
- The result's `_meta` adds `freshness` to each `symbolRefs` entry (`fresh`, `refreshed`, `stale`, `missing`, `untracked`), plus `refreshedFiles`, `staleFiles` (`{file, reason}`) and `missingFiles`.
- `RSYM_AUTO_REFRESH=0` turns refreshing off; changed files are then only flagged. The HTTP transport refreshes only when path ingest is allowed (`RSYM_HTTP_ALLOW_INGEST=1`).

### Transports

- **`stdio` (`rsym_mcp/stdio_server.py`)**: Newline-delimited JSON-RPC 2.0 over `stdin`/`stdout`. No non-JSON logging is written to `stdout`.
- **`Streamable HTTP` (`rsym_mcp/http_server.py`)**:
  - `GET /health` → `200` (`status: "ok"`) or `503` (`status: "degraded"`) with live `StorageIntegrityReport` list.
  - `POST /mcp` → JSON-RPC 2.0 with `Mcp-Session-Id` header.
  - Default bind address: `127.0.0.1:3847`.
  - Optional Bearer token auth via `RSYM_HTTP_TOKEN` checked in constant time with `hmac.compare_digest` (`401` on failure).
  - Request body limit: default `1 MiB` (`1_048_576` bytes), returning `413 Payload too large` (`-32013`).
  - CORS headers emitted only when request `Origin` matches explicit `allowed_origins`.
