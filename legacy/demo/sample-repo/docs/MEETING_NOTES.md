# Engineering & Release-Gate Meeting Notes

## Sync 2026-03-01 — Release v0.2 Hardening & Audit Readiness
- **Attendees**: Elena Rostova (elena@meshrelay.example), Marcus Vance (marcus@meshrelay.example), Compliance Ops.
- **Topic 1 — Stopping Blind Caller Trust**:
  Earlier prototypes accepted caller-supplied summary fields verbatim without checking whether canonical text contained additional safety caveats or PII. Starting in v0.2, ingestion must scrub PII symmetrically across canonical text and constraints, automatically extract explicit constraint lines from raw canonical text, and verify exact verbatim constraint presence before persisting.
- **Topic 2 — Explicit Drift & Re-Index Lifecycle**:
  Whenever canonical source files change (via `rsym_update_canonical`), the linked symbolic card must NOT be silently overwritten. Instead, reads must immediately flag `STALE_DRIFT` via SHA-256 mismatch so operators and models know the card is stale until an explicit `rsym_reindex` runs.
- **Topic 3 — Regional Release Freeze**:
  Staging passed 48-hour concurrent WAL stress tests with 500 records and two parallel SQLite writers. Production deployment to `us-east-2` remains frozen until Friday 22:00 UTC after enterprise close batches finish.
- **Topic 4 — Refund & Billing Escalation Rule (Ops Shared Policy)**:
  Automated support tooling remains capped at $250; any credit or refund above $250 requires documented Tier-2 billing manager sign-off.

RELEASE CONSTRAINT: Do not deploy v0.2 to us-east-2 before Friday 22:00 UTC, and never silently overwrite stale symbolic cards without flagging STALE_DRIFT and requiring explicit rsym_reindex.
TODO: Publish reproducible 20-turn demo transcript with raw per-turn token and latency audit logs.
