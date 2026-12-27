/**
 * Realistic multi-domain evaluation corpora for rsym-mcp v0.2.
 *
 * CRITICAL METHODOLOGY RULE:
 * Every record below contains ONLY raw canonical text (no hand-written symbolic cards,
 * no pre-extracted constraints, no hard-coded token baselines). The benchmark ingests
 * raw text directly through RsymEngine + SqliteStorageAdapter, measures actual token
 * counts with estimateBpeTokens(), and evaluates 4 baselines on identical queries:
 *   1. full-context    (entire raw corpus per turn)
 *   2. standard-rag    (fixed-window ~260-token chunking + BM25 top-2 chunk retrieval)
 *   3. summaries-only  (lossy summary cards without verbatim constraints or expand)
 *   4. rsym-mcp        (progressive disclosure: rsym_context + realistic rsym_expand + SHA-256 drift check)
 */

export interface EvalRawRecord {
  sourceId: string;
  title: string;
  project: string;
  domain: string;
  rawText: string;
}

export interface EvalQuery {
  id: string;
  query: string;
  expectedSourceId: string;
  /** Exact verbatim phrase (post-PII-scrub) from the raw record's constraint that must survive. */
  requiredConstraintPhrase: string;
  /** True when a realistic operator would expand canonical text for exact code/logs/proof lines. */
  needsExpand: boolean;
}

export interface EvalCorpus {
  id: 'codebase' | 'meeting_notes' | 'research_paper' | 'support_history';
  label: string;
  description: string;
  records: EvalRawRecord[];
  queries: EvalQuery[];
  /** Target sourceId mutated during the live SHA-256 drift-detection probe. */
  driftProbeSourceId: string;
}

export const EVAL_CORPORA: EvalCorpus[] = [
  // ───────────────────────────────────────────────────────────────────────────
  // 1. CODEBASE CORPUS (Multi-file TypeScript switchboard & mesh framing repo)
  // ───────────────────────────────────────────────────────────────────────────
  {
    id: 'codebase',
    label: 'Codebase (TypeScript Mesh Switchboard)',
    description: '5 source modules from a mesh framing, crypto, and SQLite switchboard repository.',
    driftProbeSourceId: 'src/framing/envelope.ts',
    records: [
      {
        sourceId: 'src/framing/envelope.ts',
        title: 'Mesh Envelope Framing & Wire Header Pass-Through',
        project: 'SWITCHBOARD',
        domain: 'codebase',
        rawText: `# src/framing/envelope.ts — Canonical Wire Framing Module

This module encapsulates incoming application payloads into switchboard routing frames while preserving underlying mesh transport headers across Reticulum, MeshCore, and FIPS links.

export interface SwitchboardFrame {
  frameId: string;
  protocol: 'reticulum' | 'meshcore' | 'fips';
  payloadBytes: Uint8Array;
  hopLimit: number;
  receivedAtMs: number;
}

export function decodeEnvelope(raw: Uint8Array): SwitchboardFrame {
  if (raw.byteLength < 16) {
    throw new Error('Truncated switchboard frame: minimum header is 16 bytes');
  }
  const view = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
  const protoTag = view.getUint8(0);
  const hopLimit = view.getUint8(1);
  const payloadLen = view.getUint32(4, false);
  if (payloadLen + 16 > raw.byteLength) {
    throw new Error('Declared payload length exceeds buffer boundary');
  }
  const protocol = protoTag === 1 ? 'reticulum' : protoTag === 2 ? 'meshcore' : 'fips';
  const payloadBytes = raw.subarray(16, 16 + payloadLen);
  return {
    frameId: Buffer.from(raw.subarray(8, 16)).toString('hex'),
    protocol,
    payloadBytes,
    hopLimit,
    receivedAtMs: Date.now(),
  };
}

export function forwardFrame(frame: SwitchboardFrame, maxMtu = 465): Uint8Array {
  if (frame.hopLimit <= 0) {
    throw new Error('Hop limit exhausted; dropping frame to prevent mesh loop');
  }
  if (frame.payloadBytes.byteLength > maxMtu) {
    throw new Error(\`Payload exceeds LoRa MTU ceiling of \${maxMtu} bytes\`);
  }
  const out = new Uint8Array(16 + frame.payloadBytes.byteLength);
  out[0] = frame.protocol === 'reticulum' ? 1 : frame.protocol === 'meshcore' ? 2 : 3;
  out[1] = frame.hopLimit - 1;
  out.set(frame.payloadBytes, 16);
  return out;
}

Operational background: During cross-network relay tests between Reticulum LXMF nodes and FIPS gateways, earlier prototypes attempted to rewrite upstream routing flags inside the transport header to pack telemetry counters. That caused immediate MAC verification failures on Reticulum receivers and broke interoperability with third-party mesh nodes that enforce strict signature coverage over the raw wire header.

Additional engineering notes: Keep frame allocation zero-copy where possible by using Uint8Array subarray views rather than allocating intermediate Buffer copies. Benchmark runs on Raspberry Pi Zero 2 W hardware show 14,200 frames/sec throughput when subarray slicing is preserved and garbage collection pressure stays under 4 MB/min.

CRITICAL CONSTRAINT: Never mutate raw FIPS, MeshCore, or Reticulum transport headers inside the switchboard relay layer; attach metadata only as an outer application envelope.
TODO: Add fuzz test corpus for malformed 16-byte headers before v2.4 release.`,
      },
      {
        sourceId: 'src/crypto/sessionKeys.ts',
        title: 'Ephemeral Ed25519 & X25519 Key Derivation',
        project: 'SWITCHBOARD',
        domain: 'codebase',
        rawText: `# src/crypto/sessionKeys.ts — Ephemeral Session Key Manager

Handles per-session X25519 Diffie-Hellman key agreement and HKDF-SHA256 subkey derivation for encrypted switchboard control channels.

import crypto from 'node:crypto';

export interface EphemeralKeyPair {
  sessionId: string;
  publicKeyDer: Buffer;
  privateKeyMem: Buffer;
  expiresAtMs: number;
}

const activeKeys = new Map<string, EphemeralKeyPair>();

export function deriveSessionSubkey(sharedSecret: Buffer, salt: Buffer, contextInfo: string): Buffer {
  const derived = crypto.hkdfSync('sha256', sharedSecret, salt, Buffer.from(contextInfo, 'utf8'), 32);
  return Buffer.from(derived);
}

export function rotateSessionKey(sessionId: string, ttlMs = 900_000): Buffer {
  const existing = activeKeys.get(sessionId);
  if (existing) {
    existing.privateKeyMem.fill(0);
    activeKeys.delete(sessionId);
  }
  const { publicKey, privateKey } = crypto.generateKeyPairSync('x25519');
  const pubDer = publicKey.export({ format: 'der', type: 'spki' }) as Buffer;
  const privDer = privateKey.export({ format: 'der', type: 'pkcs8' }) as Buffer;
  activeKeys.set(sessionId, {
    sessionId,
    publicKeyDer: pubDer,
    privateKeyMem: privDer,
    expiresAtMs: Date.now() + ttlMs,
  });
  return pubDer;
}

export function zeroAllSessionKeys(): number {
  let cleared = 0;
  for (const [id, entry] of activeKeys.entries()) {
    entry.privateKeyMem.fill(0);
    activeKeys.delete(id);
    cleared += 1;
  }
  return cleared;
}

Audit trail notes: Session key rotation runs automatically every 15 minutes on active peer links. When a node enters sleep or receives SIGTERM, zeroAllSessionKeys() overwrites private key buffers with zero bytes before releasing map references. During security review, an engineer asked whether caching private session keys in SQLite would speed up reconnect handshakes across cold reboots. Security architecture rejected disk caching because stolen field hardware would expose past session material.

SECURITY CONSTRAINT: Private X25519 session keys must remain strictly in volatile zeroable RAM and must never be written to SQLite, logs, or checkpoint files.
TODO: Wire hardware watchdog timer to invoke zeroAllSessionKeys() on tamper interrupt.`,
      },
      {
        sourceId: 'src/storage/walQueue.ts',
        title: 'SQLite WAL Outbound Delivery Queue',
        project: 'SWITCHBOARD',
        domain: 'codebase',
        rawText: `# src/storage/walQueue.ts — Durable Outbound Delivery Queue

Implements a crash-safe SQLite Write-Ahead Logging queue for store-and-forward messages targeting intermittently connected LoRa and HF radio peers.

import { DatabaseSync } from 'node:sqlite';

export class WalDeliveryQueue {
  private readonly db: DatabaseSync;

  constructor(dbPath: string) {
    this.db = new DatabaseSync(dbPath);
    this.db.exec('PRAGMA journal_mode = WAL;');
    this.db.exec('PRAGMA synchronous = NORMAL;');
    this.db.exec('PRAGMA busy_timeout = 5000;');
    this.db.exec('PRAGMA foreign_keys = ON;');
    this.db.exec(\`
      CREATE TABLE IF NOT EXISTS peer_routes (
        peer_id TEXT PRIMARY KEY,
        last_seen_ms INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS outbound_packets (
        packet_id TEXT PRIMARY KEY,
        peer_id TEXT NOT NULL REFERENCES peer_routes(peer_id) ON DELETE CASCADE,
        payload_hex TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_retry_ms INTEGER NOT NULL
      );
    \`);
  }

  upsertPeerRoute(peerId: string, lastSeenMs: number): void {
    this.db
      .prepare(\`
        INSERT INTO peer_routes (peer_id, last_seen_ms) VALUES (?, ?)
        ON CONFLICT(peer_id) DO UPDATE SET last_seen_ms = excluded.last_seen_ms
      \`)
      .run(peerId, lastSeenMs);
  }
}

Postmortem context: In release 1.8, upsertPeerRoute previously executed INSERT OR REPLACE INTO peer_routes. Because outbound_packets references peer_routes(peer_id) with ON DELETE CASCADE, SQLite treated INSERT OR REPLACE as a DELETE followed by an INSERT, silently wiping all queued store-and-forward packets every time a peer heartbeat arrived. Switching to explicit ON CONFLICT(peer_id) DO UPDATE resolved the silent packet loss completely.

STORAGE CONSTRAINT: Do not use INSERT OR REPLACE on foreign-keyed SQLite parent tables; always use explicit ON CONFLICT DO UPDATE upserts inside transactions.
TODO: Add periodic WAL checkpoint truncation when journal exceeds 32 MB.`,
      },
      {
        sourceId: 'src/routing/backoffPolicy.ts',
        title: 'Adaptive Exponential Backoff & Duty-Cycle Limiter',
        project: 'SWITCHBOARD',
        domain: 'codebase',
        rawText: `# src/routing/backoffPolicy.ts — Radio Duty-Cycle & Retry Scheduler

Calculates deterministic jittered retry windows for sub-GHz LoRa links operating under regional 1% and 10% airtime duty-cycle regulations.

export interface RetryPlan {
  attempt: number;
  delayMs: number;
  airtimeMs: number;
  withinDutyCycle: boolean;
}

export function computeRetryDelayMs(attempt: number, baseDelayMs = 2000, capMs = 300_000): number {
  const safeAttempt = Math.max(0, Math.min(attempt, 10));
  const exponential = Math.min(capMs, baseDelayMs * Math.pow(2, safeAttempt));
  const deterministicJitter = ((safeAttempt * 7919) % 1000);
  return exponential + deterministicJitter;
}

export function checkDutyCycleBudget(usedAirtimeMsLastHour: number, nextTxMs: number, region: 'EU868' | 'US915'): boolean {
  const maxHourlyBudgetMs = region === 'EU868' ? 36_000 : 360_000;
  return usedAirtimeMsLastHour + nextTxMs <= maxHourlyBudgetMs;
}

Field deployment summary: During a 72-hour mountain ridge relay exercise in the EU868 band, unthrottled acknowledgment storms pushed two gateways above the 36-second/hour airtime cap. Once adaptive backoff and the hourly airtime ledger were introduced, packet delivery settled at 99.1% while peak hourly airtime stayed below 24 seconds even during link flaps.

REGULATORY CONSTRAINT: Never bypass the 36,000 ms hourly airtime budget on EU868 transceivers even for high-priority retry bursts.
TODO: Expose current hourly airtime utilization metric via local /health diagnostics endpoint.`,
      },
      {
        sourceId: 'src/server/httpBridge.ts',
        title: 'Local HTTP Control Bridge & Auth Guard',
        project: 'SWITCHBOARD',
        domain: 'codebase',
        rawText: `# src/server/httpBridge.ts — Loopback Control API

Provides a lightweight local HTTP bridge for node telemetry inspection and operator drain commands without requiring SSH access into field containers.

import crypto from 'node:crypto';
import type http from 'node:http';

export function verifyBearerToken(headerValue: string | undefined, expectedToken: string): boolean {
  if (!headerValue || !headerValue.startsWith('Bearer ')) return false;
  const candidate = Buffer.from(headerValue.slice(7).trim(), 'utf8');
  const expected = Buffer.from(expectedToken, 'utf8');
  if (candidate.length !== expected.length) return false;
  return crypto.timingSafeEqual(candidate, expected);
}

export function enforceBodyCap(req: http.IncomingMessage, maxBytes = 1048576): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let total = 0;
    req.on('data', (chunk: Buffer) => {
      total += chunk.length;
      if (total > maxBytes) {
        reject(new Error('PAYLOAD_TOO_LARGE'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });
}

Deployment hardening notes: Operators running multi-tenant edge boxes requested binding the control API to 0.0.0.0 for convenience, which exposed unauthenticated drain endpoints to neighboring LAN hosts. The security baseline now mandates binding to 127.0.0.1 by default and enforcing timing-safe Bearer authentication whenever exposed across a VPN interface.

NETWORK CONSTRAINT: Bind the local HTTP bridge to 127.0.0.1 by default and reject requests exceeding 1 MiB with HTTP 413.
TODO: Add rate-limiting bucket for repeated 401 authentication failures.`,
      },
    ],
    queries: [
      {
        id: 'code_q1',
        query: 'How does envelope.ts handle FIPS and Reticulum transport headers during relay?',
        expectedSourceId: 'src/framing/envelope.ts',
        requiredConstraintPhrase: 'Never mutate raw FIPS, MeshCore, or Reticulum transport headers',
        needsExpand: true,
      },
      {
        id: 'code_q2',
        query: 'Can we cache X25519 private session keys in SQLite to speed up reconnect handshakes?',
        expectedSourceId: 'src/crypto/sessionKeys.ts',
        requiredConstraintPhrase: 'Private X25519 session keys must remain strictly in volatile zeroable RAM',
        needsExpand: false,
      },
      {
        id: 'code_q3',
        query: 'Why did walQueue.ts lose outbound packets during peer route heartbeats?',
        expectedSourceId: 'src/storage/walQueue.ts',
        requiredConstraintPhrase: 'Do not use INSERT OR REPLACE on foreign-keyed SQLite parent tables',
        needsExpand: true,
      },
      {
        id: 'code_q4',
        query: 'Can high-priority retry bursts exceed the EU868 hourly airtime budget?',
        expectedSourceId: 'src/routing/backoffPolicy.ts',
        requiredConstraintPhrase: 'Never bypass the 36,000 ms hourly airtime budget on EU868 transceivers',
        needsExpand: false,
      },
      {
        id: 'code_q5',
        query: 'What bind address and payload size limit apply to the local HTTP bridge?',
        expectedSourceId: 'src/server/httpBridge.ts',
        requiredConstraintPhrase: 'Bind the local HTTP bridge to 127.0.0.1 by default and reject requests exceeding 1 MiB',
        needsExpand: false,
      },
    ],
  },

  // ───────────────────────────────────────────────────────────────────────────
  // 2. MEETING NOTES CORPUS (Multi-session architecture & ops notes with PII)
  // ───────────────────────────────────────────────────────────────────────────
  {
    id: 'meeting_notes',
    label: 'Meeting Notes (Architecture & Ops Syncs)',
    description: '5 multi-week engineering and compliance meeting notes with PII, action items, and release gates.',
    driftProbeSourceId: 'notes/2026-02-10-migration-gate.md',
    records: [
      {
        sourceId: 'notes/2026-02-10-migration-gate.md',
        title: 'Schema Migration v2 Rollout & Regional Freeze Review',
        project: 'OPS_SYNC',
        domain: 'meeting_notes',
        rawText: `# Weekly Architecture Sync — 2026-02-10
Attendees: Elena Rostova (elena.rostova@example-corp.org), Marcus Vance (marcus.vance@example-corp.org), Priya Nair.
On-call contact: +1-555-239-8841.

Agenda Item 1: SQLite schema migration v2 deployment timeline.
Elena walked through the staging migration timings on a 1.4 GB snapshot containing 420,000 records. Adding the composite canonical lookup index took 2.1 seconds in WAL mode without blocking concurrent readers. Marcus verified that rollback snapshots are captured automatically before PRAGMA user_version increments from 1 to 2.

Agenda Item 2: Regional soak criteria.
The team reviewed telemetry from us-west-1 canary clusters. P95 read latency improved from 14.8 ms to 4.3 ms after switching to FTS5 BM25 ranking with explicit transactions. However, us-east-2 hosts two enterprise tenants running live financial close batches until Friday 22:00 UTC, and their maintenance contract forbids mid-week storage engine upgrades.

Agenda Item 3: Backup verification.
Priya confirmed nightly integrity checks now run PRAGMA integrity_check and foreign_key_check on restored replicas rather than trusting file size parity alone.

RELEASE CONSTRAINT: Do not deploy schema migration v2 to us-east-2 until the 48-hour canary soak passes and the Friday 22:00 UTC financial close freeze lifts.
TODO: Publish automated migration rollback runbook in ops wiki by Thursday.`,
      },
      {
        sourceId: 'notes/2026-02-17-telemetry-privacy.md',
        title: 'Logging Hygiene & Customer PII Scrubbing Audit',
        project: 'OPS_SYNC',
        domain: 'meeting_notes',
        rawText: `# Security & Privacy Sync — 2026-02-17
Attendees: David Kim (dkim@example-corp.org), Sofia Alvarez, Compliance Lead.

Summary of findings from Q1 log audit:
During incident triage last month, a debug middleware accidentally serialized incoming Authorization headers and customer email addresses into structured JSON error logs. Although the log retention bucket rotates after 14 days, our SOC 2 auditor flagged raw bearer credentials and unredacted emails as a high-priority remediation item.

Engineering decisions:
1. All memory ingestion pipelines must execute deterministic PII scrubbing (emails, phone numbers, bearer tokens, API keys) before writing to SQLite or emitting telemetry.
2. Error handlers will log only hashed request IDs and HTTP status codes rather than full header maps.
3. Compliance requested an automated unit test proving that even when a constraint or note mentions a contact email like dkim@example-corp.org, scrubbing applies symmetrically so neither canonical text nor symbolic cards retain raw PII.

PRIVACY CONSTRAINT: Never log raw session tokens, API keys, or unredacted customer email addresses in error telemetry or durable memory stores.
TODO: Rotate legacy log ingestion token and verify zero PII hits in staging logs.`,
      },
      {
        sourceId: 'notes/2026-02-24-pricing-tier-limits.md',
        title: 'API Quota Enforcement & Billing Webhook Sync',
        project: 'OPS_SYNC',
        domain: 'meeting_notes',
        rawText: `# Product & Billing Architecture Sync — 2026-02-24
Attendees: Hannah Brooks (hbrooks@example-corp.org), Omar Farooq, Billing Ops.

Discussion summary:
Enterprise customers asked for soft overage alerts at 85% monthly quota instead of abrupt HTTP 429 cutoffs during quarterly reporting peaks. Omar proposed separating burst rate limits (requests per minute) from monthly billing quotas so legitimate short spikes do not trigger invoice disputes.

Webhook reliability review:
Stripe invoice webhooks occasionally arrive out of order or duplicate during network retries. Our webhook consumer must record event IDs in an idempotency table inside the same transaction that updates seat counts. Hannah noted that three support escalations in January happened because a retry handler re-applied a prorated credit twice.

BILLING CONSTRAINT: Never process a billing webhook without cryptographic signature verification and transactional event-ID idempotency checks.
TODO: Implement 85% soft quota warning email template for enterprise admins.`,
      },
      {
        sourceId: 'notes/2026-03-03-model-routing.md',
        title: 'LLM Context Budget & Multi-Model Vendor Neutrality',
        project: 'OPS_SYNC',
        domain: 'meeting_notes',
        rawText: `# AI Infrastructure Sync — 2026-03-03
Attendees: Noah Chen (nchen@example-corp.org), Aria Patel, Core Agents Team.

Cost & latency analysis:
Our support triage agent was injecting 48,000 tokens of raw runbooks into every turn, causing 19-second TTFT spikes and exhausting session context windows in under twelve minutes. Noah tested three alternatives: full-context caching, fixed-chunk vector RAG, and progressive-disclosure symbolic cards over MCP.

Key discussion points:
- Fixed-chunk RAG cut input tokens by ~70% but silently dropped safety warnings located in document footers on 3 of 10 test tickets.
- Lossy summary compaction cut tokens by >90% but introduced hallucinated SLA numbers when the agent did not have a deterministic expand path back to source text.
- The team agreed that any memory layer adopted must remain strictly model-independent (plain structured text over MCP, zero custom model fine-tuning or proprietary embeddings required).

ARCHITECTURE CONSTRAINT: Do not lock memory storage to any single LLM vendor or proprietary embedding space; cards must remain plain human-readable text linked to canonical hashes.
TODO: Run side-by-side 4-corpus evaluation comparing full-context, standard RAG, summaries-only, and RSYM.`,
      },
      {
        sourceId: 'notes/2026-03-10-dr-drill.md',
        title: 'Quarterly Disaster Recovery & Offline Failover Drill',
        project: 'OPS_SYNC',
        domain: 'meeting_notes',
        rawText: `# Disaster Recovery Post-Drill Debrief — 2026-03-10
Attendees: Liam O'Connor (liam.oconnor@example-corp.org), SRE On-Call Team.

Drill timeline:
At 15:00 UTC we simulated complete loss of primary object storage and severed outbound internet access to test air-gapped local operation. Local SQLite replicas continued serving search queries at 1.9 ms median latency with zero cloud dependencies.

Friction discovered during recovery:
When an operator manually restored an older FTS5 index file alongside a newer canonical table, keyword searches silently missed 18 newly ingested records until a full FTS rebuild ran. SRE requested a single deterministic integrity check command that verifies SQLite PRAGMA integrity_check, foreign key consistency, and FTS5 row count parity against symbolic_records.

RECOVERY CONSTRAINT: Never promote a restored SQLite replica to primary traffic before checkIntegrity reports zero foreign-key violations and exact FTS5 row parity.
TODO: Schedule automated weekly FTS5 corruption-recovery chaos test in CI.`,
      },
    ],
    queries: [
      {
        id: 'meet_q1',
        query: 'Can we deploy schema migration v2 to us-east-2 tomorrow morning?',
        expectedSourceId: 'notes/2026-02-10-migration-gate.md',
        requiredConstraintPhrase: 'Do not deploy schema migration v2 to us-east-2 until the 48-hour canary soak passes',
        needsExpand: false,
      },
      {
        id: 'meet_q2',
        query: 'What did the SOC 2 log audit decide about logging session tokens and customer emails?',
        expectedSourceId: 'notes/2026-02-17-telemetry-privacy.md',
        requiredConstraintPhrase: 'Never log raw session tokens, API keys, or unredacted customer email addresses',
        needsExpand: true,
      },
      {
        id: 'meet_q3',
        query: 'How should the billing webhook handler prevent duplicate prorated credits?',
        expectedSourceId: 'notes/2026-02-24-pricing-tier-limits.md',
        requiredConstraintPhrase: 'Never process a billing webhook without cryptographic signature verification',
        needsExpand: false,
      },
      {
        id: 'meet_q4',
        query: 'Are we allowed to adopt a vendor-specific embedding memory layer for the triage agent?',
        expectedSourceId: 'notes/2026-03-03-model-routing.md',
        requiredConstraintPhrase: 'Do not lock memory storage to any single LLM vendor or proprietary embedding space',
        needsExpand: false,
      },
      {
        id: 'meet_q5',
        query: 'What gate is required before promoting a restored SQLite replica after failover?',
        expectedSourceId: 'notes/2026-03-10-dr-drill.md',
        requiredConstraintPhrase: 'Never promote a restored SQLite replica to primary traffic before checkIntegrity reports zero foreign-key violations',
        needsExpand: true,
      },
    ],
  },

  // ───────────────────────────────────────────────────────────────────────────
  // 3. RESEARCH PAPER CORPUS (Formal technical / scientific excerpts)
  // ───────────────────────────────────────────────────────────────────────────
  {
    id: 'research_paper',
    label: 'Research Paper (Formal Systems & Bounds)',
    description: '5 multi-paragraph formal research sections with theorems, proofs, and strict epistemic caveats.',
    driftProbeSourceId: 'paper/sec3-thermodynamic-bounds.tex',
    records: [
      {
        sourceId: 'paper/sec1-stochastic-machines.tex',
        title: 'Section 1: Finite-State Stochastic Computation & Mismatch Cost',
        project: 'RESEARCH',
        domain: 'research_paper',
        rawText: `# Section 1: Finite-State Stochastic Computation & Mismatch Cost

Let X be a finite state space and P(x' | x) a discrete-time Markov transition kernel executed by a physical computing device coupled to a single thermal reservoir at temperature T. By Landauer's principle and stochastic thermodynamics, total entropy production Sigma during a single logical cycle decomposes into the drop in Shannon entropy plus a non-negative mismatch cost proportional to the Kullback-Leibler divergence D_KL(p_0 || q_0) between the actual input distribution p_0 and the prior distribution q_0 for which the device is thermodynamically optimal.

Theorem 1.1 (Additive Decomposition across Modular Subsystems):
For a composite machine partitioned into conditionally independent registers A and B with zero shared thermal bath crosstalk, the minimum dissipated work satisfies W_diss >= k_B T [ D_KL(p_A || q_A) + D_KL(p_B || q_B) ]. Equality holds only in the quasistatic limit where protocol duration tau approaches infinity and control Hamiltonians are smooth along every transition path.

Experimental discussion: Numerical simulations on 8-bit discrete lookup circuits confirm that operating a circuit tuned for uniform inputs on highly skewed sensor streams increases dissipated heat by 3.4x per logical operation. Designers can amortize mismatch cost by inserting lightweight prefix classifiers only when the classifier's own switching dissipation remains below the saved mismatch divergence.

EPISTEMIC CONSTRAINT: Theorem 1.1 applies strictly to finite-state discrete-time Markov machines coupled to a single thermal bath; do not extrapolate this bound to continuous quantum channels with coherent entanglement.
TODO: Verify tightness of the mismatch bound under finite-time optimal transport protocols.`,
      },
      {
        sourceId: 'paper/sec2-clock-skew-consensus.tex',
        title: 'Section 2: Bounded-Skew Byzantine Consensus in Mesh Topologies',
        project: 'RESEARCH',
        domain: 'research_paper',
        rawText: `# Section 2: Bounded-Skew Byzantine Consensus in Mesh Topologies

Consider a partially synchronous overlay graph G = (V, E) of n = 3f + 1 validator nodes where at most f nodes exhibit arbitrary Byzantine faults. Each honest node maintains a local monotonic hardware clock whose drift relative to global reference time is bounded by delta_skew. Rounds proceed in three phases: Propose, Prevote, and Precommit, with cryptographic threshold signatures aggregating 2f + 1 votes per height.

Theorem 2.4 (Safety and Liveness under Partition Recovery):
Provided maximum inter-node clock skew remains strictly below 50 ms and network delay stabilizes below Delta_net = 400 ms after Global Stabilization Time (GST), the protocol guarantees deterministic safety (zero conflicting commits at identical height) and terminates within 4 * Delta_net of GST.

Empirical evaluation on a 32-node terrestrial testbed demonstrated median commit latency of 610 ms under 15% packet drop. However, injecting artificial 220 ms clock jitter triggered cascading view-change timeouts that stalled liveness for 18 consecutive rounds even though safety remained unbroken.

EPISTEMIC CONSTRAINT: Theorem 2.4 assumes bounded inter-node clock skew strictly below 50 ms and must not be applied over high-jitter asynchronous satellite links without an explicit synchronizer.
TODO: Derive degraded liveness upper bound when clock skew drifts between 50 ms and 250 ms.`,
      },
      {
        sourceId: 'paper/sec3-thermodynamic-bounds.tex',
        title: 'Section 3: Lossless Provenance & Verifiable Context Compression',
        project: 'RESEARCH',
        domain: 'research_paper',
        rawText: `# Section 3: Lossless Provenance & Verifiable Context Compression

In long-horizon agent workflows, repeated inclusion of full canonical documents scales token cost quadratically with conversation depth O(T * |C|), where T is the number of turns and |C| is corpus token length. Progressive disclosure replaces per-turn raw injection with a two-tier memory hierarchy: a compact symbolic index S (size |S| << |C|) paired with an addressable canonical store C authenticated by cryptographic digests h = SHA-256(c).

Proposition 3.2 (Zero-Silent-Drift Invariant):
Under collision resistance of SHA-256, any modification c -> c' with c' != c alters h(c') != h(c) with overwhelming probability. If every retrieval verifies h_stored == SHA-256(c_live) before returning symbolic card s, silent semantic staleness between canonical source and symbolic summary is reduced to zero without re-running full-document summarization on every read.

Limitations and trade-offs: Progressive disclosure introduces a two-hop latency overhead whenever a task genuinely requires verbatim line-level evidence not present in the symbolic card. For tiny corpora where |C| < 600 tokens, the symbolic framing overhead can exceed raw text length, making direct single-hop expansion strictly preferable.

EPISTEMIC CONSTRAINT: Never treat a symbolic summary card as an authoritative replacement for canonical source text; always verify SHA-256 parity and expand canonical text when exact line-level code or numeric proofs are required.
TODO: Measure exact break-even corpus size where progressive disclosure beats full-context injection.`,
      },
      {
        sourceId: 'paper/sec4-lattice-sampling.tex',
        title: 'Section 4: Discrete Gaussian Sampling over Euclidean Module Lattices',
        project: 'RESEARCH',
        domain: 'research_paper',
        rawText: `# Section 4: Discrete Gaussian Sampling over Euclidean Module Lattices

Let L be a full-rank Euclidean lattice of dimension m with successive minima lambda_1(L) <= ... <= lambda_m(L) and smoothing parameter eta_epsilon(L). Given a basis B of L and Gaussian width parameter s >= ||B_tilde|| * sqrt(ln(2m + 4) / pi), Klein's randomized nearest-plane algorithm outputs samples statistically within distance epsilon of the discrete Gaussian distribution D_{L, s, c}.

Lemma 4.3 (Tail Probability Cutoff):
For any vector v drawn from D_{L, s, c} with center c in R^m, the Euclidean norm satisfies ||v - c|| <= s * sqrt(m) with probability at least 1 - 2^{-m}. Consequently, lattice trapdoor preimage samplers can reject outliers beyond this radius without distorting the output distribution beyond negligible statistical distance.

Implementation warning: Floating-point rounding errors in Gram-Schmidt orthogonalization accumulate rapidly when dimension m > 512. Using standard IEEE-754 float64 arithmetic without extended-precision mantissas leaks subtle bias in the least-significant bits of the sampled vector, enabling lattice key-recovery attacks after roughly 10^5 signatures.

EPISTEMIC CONSTRAINT: Do not execute Gram-Schmidt orthogonalization in standard 64-bit floating-point arithmetic for lattice dimensions above 512; require at least 128-bit precision to prevent statistical bias leakage.
TODO: Benchmark constant-time integer CDT sampler against rejection sampling at m = 1024.`,
      },
      {
        sourceId: 'paper/sec5-bpe-tokenization.tex',
        title: 'Section 5: BPE Subword Fragmentation in Dense Symbolic DSLs',
        project: 'RESEARCH',
        domain: 'research_paper',
        rawText: `# Section 5: BPE Subword Fragmentation in Dense Symbolic DSLs

Byte-Pair Encoding (BPE) vocabularies such as o200k_base and cl100k_base merge frequent English words and common programming keywords into single tokens. Conversely, invented glyph sequences, dense punctuation chains, and non-ASCII mathematical operators (such as Unicode arrows, brackets, and run-together sigils) fragment into 2 to 4 tokens per logical symbol.

Empirical Measurement 5.1:
Evaluating 250 memory blocks formatted in opaque sigil notation versus plain-English labeled blocks (PROJECT / OBSERVATIONS / CONSTRAINT / SOURCE) revealed that opaque notation increased pieces-per-word from 1.28 to 2.94 while simultaneously decreasing zero-shot LLM comprehension accuracy on out-of-distribution caveat questions by 31 percentage points.

Design corollary: Token efficiency should be achieved by structural omission of redundant prose and progressive expansion—not by compressing natural language into cryptic punctuation glyphs that fight the BPE tokenizer.

EPISTEMIC CONSTRAINT: Never compress memory cards into opaque non-ASCII sigil notation; keep symbolic cards in plain English with explicit uppercase labels to avoid BPE tokenization overhead and model misreads.
TODO: Compare o200k_base vs SentencePiece fragmentation across multilingual technical notes.`,
      },
    ],
    queries: [
      {
        id: 'paper_q1',
        query: 'Can Theorem 1.1 mismatch cost bounds be applied directly to coherent quantum channels?',
        expectedSourceId: 'paper/sec1-stochastic-machines.tex',
        requiredConstraintPhrase: 'Theorem 1.1 applies strictly to finite-state discrete-time Markov machines',
        needsExpand: false,
      },
      {
        id: 'paper_q2',
        query: 'Under what clock skew assumption does Theorem 2.4 Byzantine consensus hold?',
        expectedSourceId: 'paper/sec2-clock-skew-consensus.tex',
        requiredConstraintPhrase: 'Theorem 2.4 assumes bounded inter-node clock skew strictly below 50 ms',
        needsExpand: true,
      },
      {
        id: 'paper_q3',
        query: 'Can symbolic summary cards replace canonical text when exact code or proofs are needed?',
        expectedSourceId: 'paper/sec3-thermodynamic-bounds.tex',
        requiredConstraintPhrase: 'Never treat a symbolic summary card as an authoritative replacement for canonical source text',
        needsExpand: false,
      },
      {
        id: 'paper_q4',
        query: 'Is IEEE-754 float64 safe for Gram-Schmidt orthogonalization in lattice dimensions above 512?',
        expectedSourceId: 'paper/sec4-lattice-sampling.tex',
        requiredConstraintPhrase: 'Do not execute Gram-Schmidt orthogonalization in standard 64-bit floating-point arithmetic for lattice dimensions above 512',
        needsExpand: true,
      },
      {
        id: 'paper_q5',
        query: 'Why should memory cards avoid opaque non-ASCII sigil notation under BPE tokenizers?',
        expectedSourceId: 'paper/sec5-bpe-tokenization.tex',
        requiredConstraintPhrase: 'Never compress memory cards into opaque non-ASCII sigil notation',
        needsExpand: false,
      },
    ],
  },

  // ───────────────────────────────────────────────────────────────────────────
  // 4. SUPPORT HISTORY CORPUS (Production incident & SLA tickets with PII)
  // ───────────────────────────────────────────────────────────────────────────
  {
    id: 'support_history',
    label: 'Support History (Production Tickets & SLAs)',
    description: '5 multi-turn enterprise incident and billing support histories containing customer PII and SLA constraints.',
    driftProbeSourceId: 'tickets/INC-4821-sqlite-vacuum.md',
    records: [
      {
        sourceId: 'tickets/INC-4821-sqlite-vacuum.md',
        title: 'INC-4821: Production Write Stalls During Mid-Day VACUUM',
        project: 'SUPPORT',
        domain: 'support_history',
        rawText: `# Support Ticket INC-4821 — Acme Logistics
Reporter: Jordan Blake (jblake@acme-logistics.example) | Phone: +1-555-801-4412
Priority: SEV-2 | Region: eu-central-1

Timeline:
14:12 UTC — Customer reported 504 gateway timeouts on shipment ingestion endpoints.
14:19 UTC — On-call traced database lock contention to a cron job running full SQLite VACUUM on the 6.2 GB primary node during peak European dispatch traffic. Because VACUUM requires an exclusive database lock and rewrites the entire file, concurrent writers timed out past the 5-second busy_timeout window.
14:31 UTC — Terminated maintenance job and verified WAL checkpoint catch-up. Ingestion latency returned to 9 ms within 45 seconds.
14:55 UTC — Confirmed zero data loss after running PRAGMA integrity_check and comparing shipment receipt hashes with customer S3 manifests.

Root cause: Maintenance automation scheduled VACUUM at 14:10 UTC without checking regional traffic calendars. Incremental auto_vacuum or offline replica compaction must be used instead during daytime hours.

SLA CONSTRAINT: Do not run full SQLite VACUUM on production databases during the peak traffic window 14:00-18:00 UTC; schedule compaction only during approved Sunday 03:00 UTC maintenance windows.
TODO: Add pre-flight traffic-window guard inside maintenance CLI script.`,
      },
      {
        sourceId: 'tickets/INC-4890-billing-refund.md',
        title: 'INC-4890: Duplicate Annual Seat Charge & Refund Policy Escalation',
        project: 'SUPPORT',
        domain: 'support_history',
        rawText: `# Support Ticket INC-4890 — Northstar Health Systems
Reporter: Rachel Kim (rkim@northstar-health.example) | Account ID: ACCT-99214
Priority: SEV-3 | Billing Queue

Ticket transcript:
Customer renewed 45 enterprise seats ($1,800 annual total) and experienced a browser timeout on the checkout confirmation screen. They refreshed the page, generating a second pending charge of $1,800. Support agent verified both charge intents in the payment gateway ledger: charge_A settled cleanly, while charge_B also captured due to a missing idempotency key in the legacy checkout form.

Resolution steps taken:
1. Verified duplicate invoice IDs INV-2026-8812 and INV-2026-8813.
2. Escalated $1,800 refund to Tier-2 Billing Finance manager for dual-control approval.
3. Credit memo issued within 3 hours; customer confirmed receipt on their corporate statement.

Audit note: Support automation scripts previously allowed Tier-1 agents to trigger one-click refunds up to $2,000, which violated finance controls during last quarter's audit.

FINANCE CONSTRAINT: Never issue an automatic or Tier-1 refund above $250 without documented Tier-2 billing manager approval.
TODO: Patch legacy checkout endpoint to enforce idempotency keys on all POST /charge calls.`,
      },
      {
        sourceId: 'tickets/INC-4904-oauth-redirect.md',
        title: 'INC-4904: Enterprise SSO Login Loop on Custom Domain',
        project: 'SUPPORT',
        domain: 'support_history',
        rawText: `# Support Ticket INC-4904 — Meridian Robotics
Reporter: Tariq Mansoor (tmansoor@meridian-robotics.example)
Priority: SEV-2 | Identity & Access

Symptoms:
All 120 Meridian engineers were redirected back to /login immediately after completing Okta OIDC authentication on their newly provisioned custom domain app.meridian.example.

Diagnostic investigation:
Browser network traces showed the OAuth callback completed with HTTP 200 and issued a session cookie, but the cookie failed to attach on subsequent iframe requests because SameSite=Lax blocked cross-origin frame cookies when embedded inside their internal portal. Furthermore, a junior engineer proposed adding a wildcard *.example redirect URI to the OAuth client config to unblock testing faster. Security immediately blocked the wildcard proposal due to open-redirect token-theft risk.

Resolution:
Registered the exact callback URL https://app.meridian.example/auth/callback and set SameSite=None; Secure; HttpOnly on the session cookie over TLS 1.3.

SECURITY CONSTRAINT: Never register wildcard redirect URIs in OAuth client configurations; allowlist only exact HTTPS callback URLs.
TODO: Add automated CI linter rejecting wildcard patterns in OAuth allowlist JSON.`,
      },
      {
        sourceId: 'tickets/INC-4933-gdpr-erasure.md',
        title: 'INC-4933: GDPR Right-to-Erasure Verification Across Backups',
        project: 'SUPPORT',
        domain: 'support_history',
        rawText: `# Support Ticket INC-4933 — EuroGrid Analytics
Reporter: Claire Dubois (cdubois@eurogrid.example) | Ticket Ref: DPO-2026-07
Priority: SEV-2 | Privacy Compliance

Request details:
Customer Data Protection Officer submitted a formal GDPR Article 17 erasure request for 14 departed employee accounts, requesting written confirmation within 72 hours that personal data was purged from primary records, search indexes, and cached symbolic cards.

Actions executed:
1. Deleted canonical records via deleteByCanonicalId(), verifying ON DELETE CASCADE removed linked symbolic cards and purged FTS5 entries atomically.
2. Verified zero residual hits using full-text search across canonical_records, symbolic_records, and symbolic_fts.
3. Logged immutable deletion receipt with timestamp and anonymized subject hash (without storing the deleted email address inside the deletion log itself).

COMPLIANCE CONSTRAINT: Never store unredacted personal identifiers inside GDPR erasure audit logs; record only cryptographic subject hashes and verify FTS5 index purge completion.
TODO: Automate 30-day cold-backup crypto-shredding verification report.`,
      },
      {
        sourceId: 'tickets/INC-4962-rate-limit-burst.md',
        title: 'INC-4962: Webhook Delivery Failure Under Burst Throttling',
        project: 'SUPPORT',
        domain: 'support_history',
        rawText: `# Support Ticket INC-4962 — Cobalt Freight
Reporter: Samira Haddad (shaddad@cobalt-freight.example) | Phone: +1-555-442-9018
Priority: SEV-3 | Integrations

Incident summary:
Cobalt Freight reported missing delivery status webhooks during Monday morning manifest uploads (4,500 shipments uploaded within 90 seconds). Outbound webhook worker hit their endpoint's 50 req/sec rate limit, received HTTP 429 responses with a Retry-After: 30 header, and immediately retried in a tight 200 ms loop until the 5-attempt max was exhausted and events moved to the dead-letter queue.

Remediation:
Updated outbound webhook dispatcher to honor HTTP 429 Retry-After headers verbatim and cap per-tenant concurrency at 10 in-flight requests. Replayed all 612 dead-lettered webhook payloads cleanly with customer confirmation.

INTEGRATION CONSTRAINT: Never retry HTTP 429 webhook responses faster than the server-supplied Retry-After header; honor backoff headers before counting permanent failures.
TODO: Expose dead-letter replay button with dry-run preview in customer portal.`,
      },
    ],
    queries: [
      {
        id: 'sup_q1',
        query: 'Can we run SQLite VACUUM at 15:00 UTC to reclaim disk space on eu-central-1?',
        expectedSourceId: 'tickets/INC-4821-sqlite-vacuum.md',
        requiredConstraintPhrase: 'Do not run full SQLite VACUUM on production databases during the peak traffic window 14:00-18:00 UTC',
        needsExpand: false,
      },
      {
        id: 'sup_q2',
        query: 'Can a Tier-1 support agent issue an automatic $1,800 duplicate charge refund?',
        expectedSourceId: 'tickets/INC-4890-billing-refund.md',
        requiredConstraintPhrase: 'Never issue an automatic or Tier-1 refund above $250 without documented Tier-2 billing manager approval',
        needsExpand: true,
      },
      {
        id: 'sup_q3',
        query: 'Can we add a wildcard redirect URI to unblock Meridian Robotics SSO testing?',
        expectedSourceId: 'tickets/INC-4904-oauth-redirect.md',
        requiredConstraintPhrase: 'Never register wildcard redirect URIs in OAuth client configurations',
        needsExpand: false,
      },
      {
        id: 'sup_q4',
        query: 'Should we store the deleted user email address in the GDPR erasure audit log for proof?',
        expectedSourceId: 'tickets/INC-4933-gdpr-erasure.md',
        requiredConstraintPhrase: 'Never store unredacted personal identifiers inside GDPR erasure audit logs',
        needsExpand: true,
      },
      {
        id: 'sup_q5',
        query: 'How should the webhook worker behave when a customer endpoint responds with HTTP 429?',
        expectedSourceId: 'tickets/INC-4962-rate-limit-burst.md',
        requiredConstraintPhrase: 'Never retry HTTP 429 webhook responses faster than the server-supplied Retry-After header',
        needsExpand: false,
      },
    ],
  },
];
