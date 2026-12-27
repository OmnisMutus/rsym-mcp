import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { RsymEngine, validateSymbolicAgainstCanonical } from '../src/core/engine.js';
import { estimateBpeTokens } from '../src/core/dsl.js';
import { SqliteStorageAdapter } from '../src/storage/sqlite.js';
import { VolatileRamStorageAdapter } from '../src/storage/volatileRam.js';
import { WOLPERT_2025_BENCHMARK_DATASET } from '../benchmarks/datasets.js';

test('SQLite durable storage persists across restarts and strictly blocks volatile/biometric records', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'rsym-mcp-test-'));
  const dbPath = join(dir, 'memory.db');

  try {
    const sqlite = new SqliteStorageAdapter(dbPath);
    const ram = new VolatileRamStorageAdapter({ allowsDurable: false });
    const engine = new RsymEngine({ storage: sqlite, volatileStorage: ram });

    // 1. Durable research record persists to SQLite
    const durableRes = await engine.store({
      title: 'Project ENOKI — 7-Channel Extracellular Voltage',
      project: 'ENOKI',
      sourceId: 'dataset_001',
      domain: 'bioelectric',
      tier: 'durable',
      observations: ['CH5_6 <-> CH7_8: positive correlation'],
      constraints: ['electrical activity != proof of awareness'],
      canonicalText:
        'Canonical lab record for Flammulina velutipes extracellular differential voltage recording across 7 channels.',
    });
    assert.equal(durableRes.ok, true);
    if (!durableRes.ok) return;
    assert.equal(durableRes.storedInTier, 'durable');

    // 2. Biometric record is automatically routed to volatile RAM (never SQLite)
    const bioRes = await engine.store({
      title: 'Operator Keystroke Cadence Window',
      project: 'EDGE_BIO',
      sourceId: 'cadence_001',
      domain: 'biometric',
      canonicalText:
        'Inter-keystroke timing burst detected at 42ms variance; behavioral biometric must stay strictly in RAM.',
    });
    assert.equal(bioRes.ok, true);
    if (!bioRes.ok) return;
    assert.equal(bioRes.storedInTier, 'volatile');
    assert.equal(sqlite.listCanonical().length, 1);
    assert.equal(ram.listCanonical().length, 1);

    // 3. Direct SQLite-only engine MUST refuse volatile writes instead of silently persisting
    const sqliteOnlyEngine = new RsymEngine({ storage: sqlite });
    const blocked = await sqliteOnlyEngine.store({
      title: 'Blocked Biometric Record',
      project: 'BLOCK_TEST',
      sourceId: 'cadence_002',
      domain: 'biometric',
      canonicalText: 'Sensitive behavioral timing stream that must never land in SQLite.',
    });
    assert.equal(blocked.ok, false);

    // 4. Purge RAM deletes biometric record while durable SQLite record survives reconnect
    engine.purgeVolatileMemory();
    assert.equal(ram.listCanonical().length, 0);
    sqlite.close();

    const reopened = new SqliteStorageAdapter(dbPath);
    const engine2 = new RsymEngine({ storage: reopened });
    const expanded = engine2.expand('dataset_001');
    assert.equal(expanded.ok, true);
    if (expanded.ok) {
      assert.equal(expanded.validation.status, 'VERIFIED');
      assert.equal(expanded.canonical.sourceId, 'dataset_001');
    }

    // 5. External canonical mutation triggers STALE_DRIFT on read
    reopened.mutateCanonicalTextForDriftTest(
      durableRes.canonical.id,
      'Externally modified canonical record without re-indexing symbolic summary.'
    );
    const drifted = engine2.context({ query: 'ENOKI dataset_001' });
    assert.equal(drifted.staleDriftCount, 1);
    assert.equal(drifted.symbolRefs[0].validation.status, 'STALE_DRIFT');
    assert.ok(drifted.contextPayload.includes('STALE_DRIFT'));
    reopened.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('Two-hop mitigation: autoExpandIfUnderTokens returns canonical evidence in 1 hop for single small match', async () => {
  const engine = new RsymEngine({ storage: new VolatileRamStorageAdapter() });
  await engine.store({
    title: 'Compact Decision Record',
    project: 'ARCH',
    sourceId: 'adr_007',
    observations: ['Use SQLite WAL + FTS5 for local canonical store'],
    constraints: ['never persist biometric timing streams to disk'],
    canonicalText:
      'ADR-007: Local AgentBase MCP servers use SQLite WAL mode with FTS5 for durable research memory while enforcing a separate volatile RAM tier for behavioral timing signals.',
  });

  const oneHop = engine.context({
    query: 'ADR-007 SQLite WAL',
    maxTokens: 350,
    autoExpandIfUnderTokens: 200,
  });

  assert.equal(oneHop.matchedCount, 1);
  assert.equal(oneHop.autoExpandedCount, 1);
  assert.equal(oneHop.symbolRefs[0].autoExpanded, true);
  assert.ok(oneHop.contextPayload.includes('AUTO_EXPANDED_CANONICAL'));
});

test('context() canonical baseline covers only the returned records, not the whole store', async () => {
  const canonicalText =
    'Zephyr quorum protocol notes: the zephyr quorum requires five replicas before commit and logs every election round for later audit.';
  const engine = new RsymEngine({ storage: new VolatileRamStorageAdapter() });
  const first = await engine.store({
    title: 'Zephyr Quorum Record',
    project: 'ARCH',
    sourceId: 'zephyr_1',
    observations: ['zephyr quorum needs five replicas'],
    constraints: ['never commit with fewer than five replicas'],
    canonicalText,
  });
  assert.ok(first.ok);
  const request = { query: 'zephyr quorum', maxTokens: 400 };
  const before = engine.context(request);
  assert.equal(before.matchedCount, 1);
  const expected = `=== CANONICAL ${first.canonical.id} (${first.canonical.sourceId}) ===\n${first.canonical.canonicalText}`;
  assert.equal(before.canonicalTokens.tokens, estimateBpeTokens(expected).tokens);

  for (let i = 0; i < 5; i += 1) {
    await engine.store({
      title: `Unrelated Record ${i}`,
      project: 'OTHER',
      sourceId: `unrelated_${i}`,
      observations: [`unrelated gardening note number ${i}`],
      canonicalText: `Unrelated gardening text ${i}: `.repeat(40),
    });
  }
  const after = engine.context(request);
  assert.equal(after.matchedCount, 1);
  assert.equal(after.totalRecords, 6);
  assert.equal(after.canonicalTokens.tokens, before.canonicalTokens.tokens);
  assert.equal(after.reductionPct, before.reductionPct);
});

test('constraint matching is case-sensitive against the rendered block', async () => {
  const engine = new RsymEngine({ storage: new VolatileRamStorageAdapter() });
  const stored = await engine.store({
    title: 'Case Record',
    project: 'ARCH',
    sourceId: 'case_1',
    observations: ['case sensitivity check'],
    constraints: ['never persist biometric timing streams to disk'],
    canonicalText: 'Case sensitivity check record that forbids persisting biometric timing streams to disk.',
  });
  assert.ok(stored.ok);
  assert.equal(validateSymbolicAgainstCanonical(stored.symbolic, stored.canonical).valid, true);

  const altered = {
    ...stored.symbolic,
    renderedBlock: stored.symbolic.renderedBlock.replace(
      'never persist biometric timing streams to disk',
      'NEVER PERSIST BIOMETRIC TIMING STREAMS TO DISK'
    ),
  };
  assert.notEqual(altered.renderedBlock, stored.symbolic.renderedBlock);
  const report = validateSymbolicAgainstCanonical(altered, stored.canonical);
  assert.equal(report.valid, false);
  assert.equal(report.constraintsPreserved, false);
});

test('Wolpert (2025) 37-page paper benchmark achieves 5/5 top-1 hits, 100% constraints, and >99% full-PDF reduction', async () => {
  const engine = new RsymEngine({ storage: new VolatileRamStorageAdapter() });
  for (const rec of WOLPERT_2025_BENCHMARK_DATASET.records) {
    const res = await engine.store(rec);
    assert.equal(res.ok, true);
  }

  for (const q of WOLPERT_2025_BENCHMARK_DATASET.queries) {
    const ctx = engine.context({
      query: q.query,
      maxTokens: 260,
      includeConstraints: true,
      compressionStyle: 'structured',
    });

    assert.ok(ctx.matchedCount >= 1);
    assert.equal(ctx.symbolRefs[0].sourceId, q.expectedSourceId);
    assert.equal(ctx.constraintRetentionPct, 100);
    assert.equal(ctx.staleDriftCount, 0);
    assert.equal(ctx.symbolicTokens.fragmentationWarning, null);

    const vsFullPdf =
      ((WOLPERT_2025_BENCHMARK_DATASET.fullRawSourceTokens - ctx.symbolicTokens.tokens) /
        WOLPERT_2025_BENCHMARK_DATASET.fullRawSourceTokens) *
      100;
    assert.ok(vsFullPdf > 99, `Expected >99% reduction vs 37-page PDF, got ${vsFullPdf.toFixed(2)}%`);

    const opaque = engine.context({
      query: q.query,
      maxTokens: 260,
      compressionStyle: 'opaque',
    });
    assert.ok(opaque.symbolicTokens.fragmentationWarning !== null);
    assert.equal(opaque.constraintRetentionPct, 0);
  }
});
