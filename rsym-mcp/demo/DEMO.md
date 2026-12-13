# Reproducible 20-Turn Engineering Session Demo (Pure Python)

This walkthrough runs an unmodified, real SQLite-backed `rsym-mcp` engine against the 6-file Python sample repository in [`demo/sample_repo/`](./sample_repo/).

## Run It Yourself

```bash
python demo/run_demo.py
# Or emit machine-readable JSON:
python demo/run_demo.py --json --out demo-report.json
```

No API keys, no external databases, and no third-party Python packages are required (Python 3.10+ stdlib `sqlite3` + FTS5).

## What the Session Executes

1. **Raw-only ingestion**: All 6 files (`README.md`, `src/router.py`, `src/crypto.py`, `src/storage.py`, `docs/INCIDENTS.md`, `docs/MEETING_NOTES.md`) are ingested raw via `RsymEngine.store()` without hand-authored summaries.
2. **Symmetric PII redaction**: Operator emails and phone numbers in incident postmortems and meeting notes are automatically redacted (`5` redactions across canonical and symbolic layers).
3. **Turns 1–10**: Realistic engineering queries across routing, HMAC verification, SQLite transactions, incident postmortems, and Q2 roadmap decisions (`rsym_expand` called selectively on Turn 8 to inspect exact `verify_with_rotation` lines).
4. **Turn 11 (`rsym_update_canonical`)**: Mutates `src/router.py` in place to tighten the rate limit (`120 -> 60 req/min`) and append a new `SECURITY CONSTRAINT` without touching the symbolic card.
5. **Turn 12 (live drift detection)**: Querying `router` automatically flags `STALE_DRIFT` (`stale_drift_count = 1`) so the agent refuses to trust stale cached text.
6. **Turn 13 (`rsym_reindex`)**: Explicitly re-derives and re-verifies the symbolic card from the updated canonical text, restoring `VERIFIED` status and new SHA-256 parity.
7. **Turns 14–20**: Follow-up queries with a second selective `rsym_expand` on Turn 16 (`src/storage.py`).

## Measured Results (`python demo/run_demo.py`)

- **Sample repo**: 6 Python/Markdown files (~2,610 raw tokens after Turn 11 edit)
- **Top-1 retrieval accuracy**: **19/20** (Turn 12 ranks `README.md` above the stale `src/router.py`)
- **PII redactions on ingest**: **5**
- **Turn 11 → 12 `STALE_DRIFT` detected**: **True**
- **Turn 13 `rsym_reindex` restored `VERIFIED`**: **True**
- **Selective `rsym_expand` calls**: **2** (Turns 8 & 16)

| Strategy | Cumulative Input Tokens (20 turns) | Reduction vs Full-Context | Avg Verbatim Constraint Retention |
|---|---:|---:|---:|
| `full-context` | 52,020 | -0.0% | 100.0% |
| `standard-rag` | 9,424 | -81.9% | 100.0% |
| `summaries-only` | 4,545 | -91.3% | 8.6% |
| **`rsym-mcp`** | **4,870** | **-90.6%** | **98.8%** |

Notice the core failure mode that `rsym-mcp` eliminates: `summaries-only` achieves the lowest token count (`4,545`) but loses over **90%** of verbatim constraints (`8.6%` retention), whereas `rsym-mcp` stays within ~350 tokens of summaries-only (`4,870`, **-90.6%** vs full-context) while retaining **98.8%** of them and catching live `STALE_DRIFT`. The missing 1.2% is Turn 11: the source gains a constraint that the stale card lacks until the Turn 13 `rsym_reindex`, and the card reports it as `CONSTRAINTS_OMITTED`.
