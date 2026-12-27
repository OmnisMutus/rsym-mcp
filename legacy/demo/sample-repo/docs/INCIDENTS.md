# Production Incident Postmortems — MeshRelay Operations

## INC-104: Silent Store-and-Forward Packet Loss on Peer Heartbeat
- **Date**: 2026-01-19 | **Severity**: SEV-1
- **On-Call Reporter**: Maya Lin (maya.lin@meshrelay.example) | Phone: +1-555-309-1142
- **Summary**: Whenever a field node sent a periodic heartbeat, all queued store-and-forward packets destined for that peer disappeared from `queued_frames`.
- **Root Cause**: `upsertPeerHeartbeat()` previously ran `INSERT OR REPLACE INTO peers`. Under `PRAGMA foreign_keys = ON`, SQLite executed `DELETE` + `INSERT`, firing `ON DELETE CASCADE` on `queued_frames`.
- **Fix**: Replaced with explicit `ON CONFLICT(peer_id) DO UPDATE` inside a `BEGIN IMMEDIATE` transaction and added regression test coverage.

## INC-118: Daytime SQLite VACUUM Caused 504 Gateway Timeouts
- **Date**: 2026-02-04 | **Severity**: SEV-2
- **Customer Contact**: Daniel Ortiz (dortiz@alpine-grid.example)
- **Summary**: Telemetry ingestion stalled for 19 minutes on eu-central-1 relays at 15:10 UTC when a scheduled maintenance script invoked full `VACUUM` during peak dispatch traffic.
- **Root Cause**: `VACUUM` holds an exclusive lock while rewriting the entire database file, causing concurrent MCP and relay writers to exceed the 5-second `busy_timeout`.
- **Fix**: Moved compaction strictly to Sunday 03:00 UTC maintenance windows with an automated traffic-window guard.

## INC-129: Unauthenticated HTTP Control Bridge Exposed on LAN
- **Date**: 2026-02-22 | **Severity**: SEV-2
- **Security Contact**: Priya Menon (pmenon@meshrelay.example)
- **Summary**: A field gateway configured with `--host 0.0.0.0` allowed a neighboring LAN scanner to query `/health` and send oversized JSON bodies to `/mcp`.
- **Fix**: Defaulted `--host` strictly to `127.0.0.1`, added optional timing-safe `RSYM_HTTP_TOKEN` Bearer authentication, and enforced a 1 MiB request body ceiling (`HTTP 413`).

INCIDENT CONSTRAINT: Do not run full SQLite VACUUM during the peak window 14:00-18:00 UTC, and never bind the HTTP control server to 0.0.0.0 without an active Bearer token.
TODO: Add weekly chaos drill testing FTS5 index rebuild recovery under concurrent readers.
