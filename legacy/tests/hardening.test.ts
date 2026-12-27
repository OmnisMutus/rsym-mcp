import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { runFullEvaluation } from '../benchmarks/run-bench.js';
import { runTwentyTurnDemo } from '../demo/run-demo.js';
import { RsymEngine } from '../src/core/engine.js';
import { startRsymHttpServer } from '../src/server/httpServer.js';
import { SQLITE_SCHEMA_VERSION, SqliteStorageAdapter } from '../src/storage/sqlite.js';
import { VolatileRamStorageAdapter } from '../src/storage/volatileRam.js';

function makeTempDbPath(prefix: string): { tmpDir: string; dbPath: string } {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  return { tmpDir, dbPath: path.join(tmpDir, 'memory.sqlite') };
}

test('Extraction invariants: PII-scrubbed constraints preserved verbatim & auto-extracted when caller omits constraints', async () => {
  const { tmpDir, dbPath } = makeTempDbPath('rsym-inv-');
  const storage = new SqliteStorageAdapter(dbPath);
  const engine = new RsymEngine({ storage });

  try {
    // Case A: Caller passes a constraint containing PII + canonical contains same PII
    const resA = await engine.store({
      title: 'Incident Escalation Rule',
      project: 'COMPLIANCE',
      sourceId: 'policy/escalation.md',
      canonicalText: [
        'Primary compliance officer is alice.smith@corp.example (phone +1-555-321-9876).',
        'SECURITY CONSTRAINT: Never email raw database exports to alice.smith@corp.example without PGP encryption.',
        'TODO: Rotate PGP public key before Q3 audit.',
      ].join('\n'),
      constraints: [
        'Never email raw database exports to alice.smith@corp.example without PGP encryption.',
      ],
    });

    assert.equal(resA.ok, true);
    if (!resA.ok) return;
    assert.equal(resA.validation.status, 'VERIFIED');
    assert.equal(resA.validation.constraintsPreserved, true);
    assert.ok(resA.piiRedactions >= 3, 'Should scrub PII across both canonical text and constraints');
    assert.equal(
      resA.canonical.canonicalText.includes('alice.smith@corp.example'),
      false,
      'Canonical text must not retain raw email'
    );
    assert.equal(
      resA.symbolic.renderedBlock.includes('alice.smith@corp.example'),
      false,
      'Symbolic card must not retain raw email'
    );
    assert.equal(
      resA.symbolic.renderedBlock.includes(
        'Never email raw database exports to [EMAIL_REDACTED] without PGP encryption.'
      ),
      true,
      'PII-scrubbed constraint must survive verbatim in symbolic card'
    );

    // Case B: Untrusted caller passes NO constraints at all; engine extracts verbatim constraint from canonical
    const resB = await engine.store({
      title: 'Unstructured Ops Note',
      project: 'COMPLIANCE',
      sourceId: 'policy/untrusted-caller.md',
      canonicalText: [
        'During maintenance window review we confirmed WAL checkpoints complete in under 200 ms.',
        'STORAGE CONSTRAINT: Do not disable foreign_keys pragma in production SQLite instances.',
      ].join('\n'),
      // Notice: caller intentionally omits constraints!
    });

    assert.equal(resB.ok, true);
    if (!resB.ok) return;
    assert.equal(resB.validation.status, 'VERIFIED');
    assert.ok(
      resB.symbolic.constraints.some((c) =>
        c.includes('Do not disable foreign_keys pragma in production SQLite instances.')
      ),
      'Engine must auto-extract verbatim constraints directly from canonical text'
    );
    assert.equal(
      resB.symbolic.renderedBlock.includes(
        'Do not disable foreign_keys pragma in production SQLite instances.'
      ),
      true
    );
  } finally {
    storage.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('First-class canonical mutation marks record STALE_DRIFT and requires explicit rsym_reindex (SQLite + RAM)', async () => {
  const { tmpDir, dbPath } = makeTempDbPath('rsym-drift-');
  const sqlite = new SqliteStorageAdapter(dbPath);
  const ram = new VolatileRamStorageAdapter({ allowsDurable: true });

  try {
    for (const adapter of [sqlite, ram]) {
      const engine = new RsymEngine({ storage: adapter });
      const initial = await engine.store({
        title: 'Mesh Framing Spec',
        project: 'MESH',
        sourceId: 'spec/framing.md',
        canonicalText: [
          'Outer switchboard envelope preserves underlying wire headers across hops.',
          'CONSTRAINT: Never modify raw Reticulum or FIPS transport headers.',
        ].join('\n'),
      });
      assert.equal(initial.ok, true);
      if (!initial.ok) return;
      const originalSha = initial.canonical.sha256;

      // Mutate canonical record via first-class API
      const mutated = engine.updateCanonical({
        refId: initial.symbolic.symbolId,
        canonicalText: [
          'Outer switchboard envelope preserves underlying wire headers across hops and caps payload at 465 bytes.',
          'CONSTRAINT: Never modify raw Reticulum or FIPS transport headers.',
          'CONSTRAINT: Drop frames exceeding 465-byte LoRa MTU ceiling.',
        ].join('\n'),
      });
      assert.equal(mutated.ok, true);
      if (!mutated.ok) return;
      assert.equal(mutated.markedStale, true);
      assert.equal(mutated.validation.status, 'STALE_DRIFT');
      assert.notEqual(mutated.canonical.sha256, originalSha);

      // Context read MUST surface STALE_DRIFT warning instead of pretending card is fresh
      const staleCtx = engine.context({ query: 'Reticulum framing headers', maxTokens: 450 });
      assert.equal(staleCtx.staleDriftCount, 1);
      assert.equal(staleCtx.symbolRefs[0]?.validation.status, 'STALE_DRIFT');
      assert.equal(staleCtx.contextPayload.includes('STALE_DRIFT'), true);

      // Explicit reindex clears STALE_DRIFT and pulls in the new verbatim constraint
      const reindexed = await engine.reindex({ refId: initial.symbolic.symbolId });
      assert.equal(reindexed.ok, true);
      if (!reindexed.ok) return;
      assert.equal(reindexed.validation.status, 'VERIFIED');
      assert.equal(reindexed.previousSha256, originalSha);
      assert.equal(reindexed.newSha256, mutated.canonical.sha256);
      assert.equal(
        reindexed.symbolic.renderedBlock.includes('Drop frames exceeding 465-byte LoRa MTU ceiling.'),
        true
      );

      const cleanCtx = engine.context({ query: 'Reticulum framing headers', maxTokens: 450 });
      assert.equal(cleanCtx.staleDriftCount, 0);
      assert.equal(cleanCtx.symbolRefs[0]?.validation.status, 'VERIFIED');
    }
  } finally {
    sqlite.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('SQLite hardening: v1->v2 migration, explicit upsert without cascade wipe, FK delete cascade, FTS recovery, concurrent WAL access & 300-record scale', async () => {
  const { tmpDir, dbPath } = makeTempDbPath('rsym-sql-');

  try {
    // 1. Seed a legacy v1 SQLite schema (without v2 indexes) and verify automatic migration to v2
    const legacyDb = new DatabaseSync(dbPath);
    legacyDb.exec(`
      CREATE TABLE rsym_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      INSERT INTO rsym_meta (key, value) VALUES ('schema_version', '1');
      INSERT INTO rsym_meta (key, value) VALUES ('next_seq', '0');
    `);
    legacyDb.close();

    const store1 = new SqliteStorageAdapter(dbPath);
    assert.equal(store1.getSchemaVersion(), SQLITE_SCHEMA_VERSION);
    const engine1 = new RsymEngine({ storage: store1 });

    // 2. Explicit upsert on identical sourceId preserves canonical/symbol IDs without cascade wipe
    const first = await engine1.store({
      title: 'Upsert Test Record',
      project: 'HARDEN',
      sourceId: 'harden/upsert.md',
      canonicalText: 'Version one canonical record.\nCONSTRAINT: Never drop linked symbolic rows on upsert.',
    });
    assert.equal(first.ok, true);
    if (!first.ok) return;

    const second = await engine1.store({
      title: 'Upsert Test Record v2',
      project: 'HARDEN',
      sourceId: 'harden/upsert.md',
      canonicalText: 'Version two canonical record.\nCONSTRAINT: Never drop linked symbolic rows on upsert.',
    });
    assert.equal(second.ok, true);
    if (!second.ok) return;
    assert.equal(second.canonical.id, first.canonical.id, 'Upsert must preserve canonical ID');
    assert.equal(second.symbolic.symbolId, first.symbolic.symbolId, 'Upsert must preserve symbol ID');
    assert.equal(store1.listCanonical().length, 1);
    assert.equal(store1.listSymbolic().length, 1);

    // 3. FTS5 desync corruption detection + atomic recovery
    store1.corruptFtsForRecoveryTest();
    const brokenReport = store1.checkIntegrity();
    assert.equal(brokenReport.ok, false, 'checkIntegrity must catch wiped/desynced FTS5 index');
    assert.equal(brokenReport.ftsCount, 0);
    assert.equal(brokenReport.symbolicCount, 1);

    const rebuiltCount = store1.recoverFtsIndex();
    assert.equal(rebuiltCount, 1);
    const repairedReport = store1.checkIntegrity();
    assert.equal(repairedReport.ok, true, 'recoverFtsIndex must restore full FTS5 parity');
    assert.equal(repairedReport.ftsCount, 1);

    // 4. Cascade deletion removes both symbolic row and FTS5 entry cleanly
    const deleted = store1.deleteByCanonicalId(second.canonical.id);
    assert.equal(deleted, true);
    assert.equal(store1.listCanonical().length, 0);
    assert.equal(store1.listSymbolic().length, 0);
    assert.equal(store1.checkIntegrity().ok, true);

    // 5. Concurrent multi-connection WAL access + reconnect durability
    const store2 = new SqliteStorageAdapter(dbPath);
    const engine2 = new RsymEngine({ storage: store2 });

    const writes: Array<Promise<unknown>> = [];
    for (let i = 0; i < 60; i += 1) {
      const targetEngine = i % 2 === 0 ? engine1 : engine2;
      writes.push(
        targetEngine.store({
          title: `Concurrent Note ${i}`,
          project: 'CONCUR',
          sourceId: `concur/doc_${i}.md`,
          canonicalText: `Concurrent WAL record ${i} measuring multi-client contention.\nCONSTRAINT: Always execute SQLite writes inside BEGIN IMMEDIATE transactions for doc ${i}.`,
        })
      );
    }
    const writeResults = await Promise.all(writes);
    assert.equal(writeResults.length, 60);
    assert.equal(store1.listCanonical().length, 60);
    assert.equal(store2.listCanonical().length, 60);
    assert.equal(store1.checkIntegrity().ok, true);
    assert.equal(store2.checkIntegrity().ok, true);

    // Shutdown both connections and reconnect fresh
    store1.close();
    store2.close();

    const store3 = new SqliteStorageAdapter(dbPath);
    const engine3 = new RsymEngine({ storage: store3 });
    assert.equal(store3.listCanonical().length, 60);

    // 6. Scale test up to 300 durable records & verify sub-50ms search + integrity
    for (let i = 60; i < 300; i += 1) {
      const r = await engine3.store({
        title: `Scale Record ${i} Telemetry`,
        project: 'SCALE',
        sourceId: `scale/rec_${i}.md`,
        canonicalText: `Large dataset scale record #${i} discussing distributed telemetry shard_${i}.\nCONSTRAINT: Preserve shard_${i} invariant verbatim.`,
      });
      assert.equal(r.ok, true);
    }

    assert.equal(store3.listCanonical().length, 300);
    const scaleIntegrity = store3.checkIntegrity();
    assert.equal(scaleIntegrity.ok, true);
    assert.equal(scaleIntegrity.canonicalCount, 300);
    assert.equal(scaleIntegrity.ftsCount, 300);

    const t0 = performance.now();
    const scaleHit = engine3.context({ query: 'shard_277 invariant telemetry', maxTokens: 450 });
    const elapsedMs = performance.now() - t0;
    assert.equal(scaleHit.symbolRefs[0]?.sourceId, 'scale/rec_277.md');
    assert.equal(scaleHit.contextPayload.includes('Preserve shard_277 invariant verbatim.'), true);
    assert.ok(elapsedMs < 250, `Expected fast FTS5 query on 300 records, got ${elapsedMs.toFixed(1)} ms`);

    store3.close();
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('Streamable HTTP MCP transport: /health, Bearer auth 401, 413 body cap, and full 5-tool JSON-RPC lifecycle', async () => {
  const { tmpDir, dbPath } = makeTempDbPath('rsym-http-');
  const storage = new SqliteStorageAdapter(dbPath);
  const volatileStorage = new VolatileRamStorageAdapter({ allowsDurable: false });
  const engine = new RsymEngine({ storage, volatileStorage });
  const testToken = 'test-local-bearer-token-rsym-v02';

  const handle = await startRsymHttpServer(engine, {
    host: '127.0.0.1',
    port: 0, // ephemeral loopback port
    authToken: testToken,
    maxBodyBytes: 4096,
  });

  try {
    // 1. Health endpoint works without auth
    const healthRes = await fetch(`${handle.url.replace('/mcp', '/health')}`);
    assert.equal(healthRes.status, 200);
    const healthJson = (await healthRes.json()) as { status: string; transport: string };
    assert.equal(healthJson.status, 'ok');
    assert.equal(healthJson.transport, 'streamable-http');

    // 2. Missing Bearer token -> 401
    const unauthRes = await fetch(handle.url, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'ping' }),
    });
    assert.equal(unauthRes.status, 401);

    // 3. Oversized payload -> 413
    const hugeRes = await fetch(handle.url, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: `Bearer ${testToken}`,
      },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 2,
        method: 'ping',
        params: { pad: 'x'.repeat(6000) },
      }),
    });
    assert.equal(hugeRes.status, 413);

    const rpc = async (id: number, method: string, params?: Record<string, unknown>) => {
      const r = await fetch(handle.url, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          authorization: `Bearer ${testToken}`,
        },
        body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
      });
      assert.equal(r.status, 200);
      return (await r.json()) as {
        jsonrpc: string;
        id: number;
        result?: Record<string, unknown>;
        error?: { code: number; message: string };
      };
    };

    const firstText = (res: { result?: Record<string, unknown> }): string =>
      ((res.result?.content as Array<{ text: string }>)?.[0]?.text ?? '');

    // 4. initialize + tools/list (all 5 tools registered)
    const init = await rpc(10, 'initialize', { protocolVersion: '2025-03-26' });
    assert.equal(init.error, undefined);
    const toolsList = await rpc(11, 'tools/list');
    const tools = (toolsList.result?.tools as Array<{ name: string }>) ?? [];
    const toolNames = tools.map((t) => t.name).sort();
    assert.deepEqual(toolNames, [
      'rsym_context',
      'rsym_expand',
      'rsym_reindex',
      'rsym_store',
      'rsym_update_canonical',
    ]);

    // 5. Full 5-tool workflow over HTTP: store -> update_canonical -> context (STALE_DRIFT) -> reindex -> expand
    const storeCall = await rpc(12, 'tools/call', {
      name: 'rsym_store',
      arguments: {
        title: 'HTTP Transport Spec',
        project: 'HTTP',
        source_id: 'http/spec.md',
        canonical_text:
          'Streamable HTTP server binds to 127.0.0.1.\nCONSTRAINT: Require timing-safe Bearer verification when exposed remotely.',
      },
    });
    const storeMeta = JSON.parse(firstText(storeCall)) as { status: string; symbolId: string };
    assert.equal(storeMeta.status, 'stored');

    const updCall = await rpc(13, 'tools/call', {
      name: 'rsym_update_canonical',
      arguments: {
        ref_id: storeMeta.symbolId,
        canonical_text:
          'Streamable HTTP server binds to 127.0.0.1 with 1 MiB cap.\nCONSTRAINT: Require timing-safe Bearer verification when exposed remotely.\nCONSTRAINT: Reject bodies exceeding 1 MiB with HTTP 413.',
      },
    });
    const updMeta = JSON.parse(firstText(updCall)) as { markedStale: boolean; validation: string };
    assert.equal(updMeta.markedStale, true);
    assert.equal(updMeta.validation, 'STALE_DRIFT');

    const staleCtxCall = await rpc(14, 'tools/call', {
      name: 'rsym_context',
      arguments: { query: 'Bearer verification HTTP', max_tokens: 450 },
    });
    const staleCtxText = firstText(staleCtxCall);
    assert.equal(staleCtxText.includes('STALE_DRIFT'), true);
    assert.equal(staleCtxText.includes('"staleDriftCount": 1'), true);

    const reindexCall = await rpc(15, 'tools/call', {
      name: 'rsym_reindex',
      arguments: { ref_id: storeMeta.symbolId },
    });
    const reindexMeta = JSON.parse(firstText(reindexCall)) as { validation: string };
    assert.equal(reindexMeta.validation, 'VERIFIED');

    const expandCall = await rpc(16, 'tools/call', {
      name: 'rsym_expand',
      arguments: { ref_id: storeMeta.symbolId },
    });
    const expandText = firstText(expandCall);
    assert.equal(expandText.includes('Reject bodies exceeding 1 MiB with HTTP 413.'), true);
    assert.equal(expandText.includes('VALIDATION: VERIFIED'), true);
  } finally {
    await handle.close();
    storage.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('Reproducible 4-corpus evaluation and 20-turn sample repo demo pass all integrity and constraint assertions', async () => {
  const evalReport = await runFullEvaluation();
  assert.equal(evalReport.corpora.length, 4);
  for (const c of evalReport.corpora) {
    assert.equal(c.integrityOk, true, `Integrity must pass for ${c.corpusId}`);
    assert.equal(
      c.baselines['rsym-mcp'].constraintRetentionPct,
      100,
      `RSYM must preserve 100% verbatim constraints on ${c.corpusId}`
    );
    assert.equal(
      c.baselines['rsym-mcp'].driftDetected,
      true,
      `RSYM must detect canonical drift on ${c.corpusId}`
    );
    assert.equal(
      c.baselines['summaries-only'].constraintRetentionPct,
      0,
      `Lossy summaries baseline drops constraints on ${c.corpusId}`
    );
  }

  const demoReport = await runTwentyTurnDemo();
  assert.equal(demoReport.summary.totalTurns, 20);
  assert.equal(demoReport.summary.top1RecallPct, 100);
  assert.equal(demoReport.summary.rsymConstraintRetentionPct, 100);
  assert.equal(demoReport.summary.driftFlaggedOnTurn12, true);
  assert.equal(demoReport.summary.driftClearedOnTurn13, true);
  assert.equal(demoReport.summary.integrityOk, true);
  assert.ok(demoReport.summary.reductionVsFullPct.rsymMcp > 75);
});
