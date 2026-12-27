/**
 * src/storage.ts — Hardened SQLite WAL Store-and-Forward Queue
 *
 * Persists encrypted outbound frames for intermittently connected radio peers.
 * Uses WAL journaling, busy_timeout, foreign keys, explicit transactions, and
 * ON CONFLICT DO UPDATE upserts to prevent cascade-delete data loss.
 */

import { DatabaseSync } from 'node:sqlite';

export interface QueuedFrame {
  frameId: string;
  peerId: string;
  envelopeHex: string;
  attempts: number;
  nextRetryMs: number;
}

export class RelayStorage {
  private readonly db: DatabaseSync;

  constructor(dbPath: string) {
    this.db = new DatabaseSync(dbPath);
    this.db.exec('PRAGMA journal_mode = WAL;');
    this.db.exec('PRAGMA synchronous = NORMAL;');
    this.db.exec('PRAGMA busy_timeout = 5000;');
    this.db.exec('PRAGMA foreign_keys = ON;');
    this.migrate();
  }

  private migrate(): void {
    this.db.exec('BEGIN IMMEDIATE;');
    try {
      this.db.exec(`
        CREATE TABLE IF NOT EXISTS peers (
          peer_id TEXT PRIMARY KEY,
          region TEXT NOT NULL,
          last_seen_ms INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS queued_frames (
          frame_id TEXT PRIMARY KEY,
          peer_id TEXT NOT NULL REFERENCES peers(peer_id) ON DELETE CASCADE,
          envelope_hex TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          next_retry_ms INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_queued_frames_peer ON queued_frames(peer_id);
        CREATE INDEX IF NOT EXISTS idx_queued_frames_retry ON queued_frames(next_retry_ms);
      `);
      this.db.exec('COMMIT;');
    } catch (err) {
      this.db.exec('ROLLBACK;');
      throw err;
    }
  }

  upsertPeerHeartbeat(peerId: string, region: string, lastSeenMs: number): void {
    this.db.exec('BEGIN IMMEDIATE;');
    try {
      this.db
        .prepare(
          `INSERT INTO peers (peer_id, region, last_seen_ms) VALUES (?, ?, ?)
           ON CONFLICT(peer_id) DO UPDATE SET
             region = excluded.region,
             last_seen_ms = excluded.last_seen_ms`
        )
        .run(peerId, region, lastSeenMs);
      this.db.exec('COMMIT;');
    } catch (err) {
      this.db.exec('ROLLBACK;');
      throw err;
    }
  }

  verifyIntegrity(): { ok: boolean; fkViolations: number } {
    const check = this.db.prepare('PRAGMA integrity_check;').get() as { integrity_check: string };
    const fk = this.db.prepare('PRAGMA foreign_key_check;').all();
    return { ok: check.integrity_check === 'ok' && fk.length === 0, fkViolations: fk.length };
  }

  close(): void {
    this.db.close();
  }
}

// STORAGE CONSTRAINT: Never use INSERT OR REPLACE on foreign-keyed SQLite parent tables; always execute explicit ON CONFLICT DO UPDATE upserts inside BEGIN IMMEDIATE transactions.
// TODO: Add automated WAL checkpoint truncation when journal size exceeds 32 MB.
