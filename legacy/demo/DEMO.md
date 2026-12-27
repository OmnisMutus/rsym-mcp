# Reproducible 20-Turn Demo & Audit Guide

This directory contains a complete, self-contained sample repository (`demo/sample-repo/`) and an executable 20-turn engineering session (`demo/run-demo.ts`) so any reviewer can independently verify every retrieval, constraint-retention, drift-detection, latency, and token-cost measurement reported by `rsym-mcp`.

## Exact Reproduction Commands

```bash
# 1. Install dependencies (requires Node.js >= 22.5)
npm install

# 2. Run the reproducible 20-turn sample repo session
npm run demo

# 3. Export raw per-turn JSON audit artifact for independent analysis
npx tsx demo/run-demo.ts --out /tmp/rsym-demo-audit.json

# 4. Run the 4-corpus multi-baseline benchmark (codebase, meeting notes, research paper, support history)
npm run bench

# 5. Export raw 4-corpus benchmark JSON
npx tsx benchmarks/run-bench.ts --out /tmp/rsym-bench-audit.json

# 6. Run the full test suite (unit + SQLite hardening + concurrent access + Streamable HTTP transport)
npm test
```

## Sample Corpus (`demo/sample-repo/`)

Every file is ingested raw from disk with **no hand-written symbolic cards** and **no pre-extracted constraints**:

| File | Domain | Contents |
|---|---|---|
| `README.md` | documentation | MeshRelay architecture overview & Reticulum/MeshCore/FIPS wire-compatibility constraint |
| `src/router.ts` | codebase | Packet router, LoRa MTU check, 36,000 ms EU868 hourly airtime budget |
| `src/crypto.ts` | codebase | Ephemeral X25519 session keys with mandatory volatile-RAM zero-on-exit guard |
| `src/storage.ts` | codebase | SQLite WAL queue with `ON CONFLICT DO UPDATE` upserts and integrity verification |
| `docs/INCIDENTS.md` | documentation | Production postmortems (`INC-104`, `INC-118`, `INC-129`) containing customer/staff emails & phones (PII-scrubbed on ingest) |
| `docs/MEETING_NOTES.md` | documentation | Architecture sync notes, `us-east-2` release freeze, and `STALE_DRIFT` / `rsym_reindex` policy |

Total raw repository size: **6 files, 3,565 measured tokens** (`6` PII items automatically redacted on ingest).

## 20-Turn Session Structure

- **Turns 1–10**: Engineering architecture, security, incident, and release-gate queries (`7` card-only `rsym_context` turns + `3` selective `rsym_expand` turns where exact source lines are inspected).
- **Turn 11 (`rsym_update_canonical`)**: Appends a new US915 400 ms dwell-time regulatory constraint to `src/router.ts` in canonical memory **without** silently overwriting the symbolic card.
- **Turn 12 (`rsym_context`)**: Queries `src/router.ts` and verifies that `STALE_DRIFT` is explicitly flagged via SHA-256 mismatch rather than trusting the stale card silently.
- **Turn 13 (`rsym_reindex`)**: Explicitly re-indexes `src/router.ts`, updating `verifiedCanonicalSha256` and pulling the new US915 constraint verbatim into the refreshed symbolic card.
- **Turn 14–20**: Verifies the refreshed `src/router.ts` constraint and completes remaining policy/audit checks (`5` card-only turns + `2` selective `rsym_expand` turns).

## Measured 20-Turn Audit Results (`npm run demo`)

| Baseline | 20-Turn Tokens | vs. Full Context | Verbatim Constraints | Mid-Session Drift Detection |
|---|---:|---:|---:|---|
| `full-context` | 71,300 | 0.0% | 18/18 (100%) | N/A (raw re-read every turn) |
| `standard-rag` (top-2 chunks) | 7,760 | -89.1% | 10/18 (55.6%) | 0% (static chunk index) |
| `summaries-only` (lossy cards) | 4,852 | -93.2% | 0/18 (0%) | 0% (no SHA-256 verification) |
| **`rsym-mcp`** (28% expand rate) | **9,617** | **-86.5%** | **18/18 (100%)** | **100% (Turn 12 `STALE_DRIFT` -> Turn 13 `rsym_reindex`)** |

**Key Audit Takeaway:**
Token reduction is **not** a fixed "99%" number—on a small 6-file repo (3,565 raw tokens) with realistic selective expansion (5/18 query turns expanded verbatim), `rsym-mcp` reduces total 20-turn tokens by **-86.5%** (from 71,300 to 9,617 tokens) while preserving **100% verbatim constraints** (vs. 55.6% for fixed-window RAG and 0% for lossy summaries) and **100% mid-session canonical drift detection** at ~4.8 ms median latency. Larger corpora (tens or hundreds of thousands of tokens) yield proportionally larger token reductions because card size stays ~200–350 tokens while full-context scales linearly with corpus size.
