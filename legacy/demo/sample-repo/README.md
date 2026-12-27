# MeshRelay Sample Repository

`meshrelay` is a compact, self-contained sample repository included with `rsym-mcp` so anyone can reproduce and independently audit a realistic 20-turn agent engineering session against real files (code, architecture docs, incident postmortems, and meeting notes).

## Architecture Overview
- `src/router.ts` — Deterministic packet router for Reticulum, MeshCore, and FIPS frames with hop-limit enforcement and MTU framing.
- `src/crypto.ts` — Ephemeral X25519/Ed25519 session key lifecycle with mandatory zero-on-exit volatile RAM isolation.
- `src/storage.ts` — Crash-safe SQLite WAL queue using explicit `ON CONFLICT DO UPDATE` upserts and foreign-key integrity checks.
- `docs/INCIDENTS.md` — Production incident postmortems (`INC-104`, `INC-118`, `INC-129`) with root causes, SLA boundaries, and customer contact redaction examples.
- `docs/MEETING_NOTES.md` — Weekly architecture & release-gate sync notes covering canary soak criteria, HTTP bridge hardening, and privacy compliance.

## Core Repository Invariants
- All third-party mesh wire headers must pass through untouched inside an outer application envelope.
- No private session key or biometric timing trace may ever touch disk or SQLite.
- Schema changes require versioned migrations and post-migration integrity verification.

ARCHITECTURE CONSTRAINT: Never break wire-level compatibility with Reticulum, MeshCore, or FIPS peers by mutating upstream transport headers inside the relay router.
TODO: Add automated 20-turn memory regression check to release checklist.
