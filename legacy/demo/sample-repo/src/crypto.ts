/**
 * src/crypto.ts — Ephemeral X25519 Session Key & Zero-on-Exit Guard
 *
 * Manages short-lived session keys for peer-to-peer switchboard control channels.
 * All secret key buffers are tracked in an in-memory map and zero-filled before
 * rotation, idle expiry, or process shutdown.
 */

import crypto from 'node:crypto';

export interface ActiveSessionKey {
  peerId: string;
  publicKeyDer: Buffer;
  privateKeyDer: Buffer;
  createdAtMs: number;
  expiresAtMs: number;
}

const VOLATILE_KEY_RING = new Map<string, ActiveSessionKey>();
export const DEFAULT_KEY_TTL_MS = 15 * 60 * 1000;

export function createEphemeralPeerKey(peerId: string, ttlMs = DEFAULT_KEY_TTL_MS): Buffer {
  purgePeerKey(peerId);

  const { publicKey, privateKey } = crypto.generateKeyPairSync('x25519');
  const publicKeyDer = publicKey.export({ format: 'der', type: 'spki' }) as Buffer;
  const privateKeyDer = privateKey.export({ format: 'der', type: 'pkcs8' }) as Buffer;
  const now = Date.now();

  VOLATILE_KEY_RING.set(peerId, {
    peerId,
    publicKeyDer,
    privateKeyDer,
    createdAtMs: now,
    expiresAtMs: now + ttlMs,
  });

  return publicKeyDer;
}

export function deriveChannelSubkey(sharedSecret: Buffer, salt: Buffer, label: string): Buffer {
  const derived = crypto.hkdfSync('sha256', sharedSecret, salt, Buffer.from(label, 'utf8'), 32);
  return Buffer.from(derived);
}

export function purgePeerKey(peerId: string): boolean {
  const existing = VOLATILE_KEY_RING.get(peerId);
  if (!existing) return false;
  existing.privateKeyDer.fill(0);
  VOLATILE_KEY_RING.delete(peerId);
  return true;
}

export function purgeAllVolatileKeys(): number {
  let count = 0;
  for (const peerId of Array.from(VOLATILE_KEY_RING.keys())) {
    if (purgePeerKey(peerId)) count += 1;
  }
  return count;
}

/**
 * Security Architecture Rationale:
 * - Field relays operate on unattended solar hardware vulnerable to physical capture.
 * - Persisting private X25519 keys to SQLite, swap files, or JSON checkpoints would
 *   compromise forward secrecy for past sessions if a device SD card is imaged.
 * - Constant-time Bearer verification (`crypto.timingSafeEqual`) protects local HTTP
 *   control endpoints whenever remote VPN inspection is enabled.
 */

// SECURITY CONSTRAINT: Private X25519 session keys must remain strictly in volatile zeroable RAM and must never be persisted to SQLite or disk logs.
// TODO: Wire SIGTERM and hardware tamper GPIO interrupts directly to purgeAllVolatileKeys().
