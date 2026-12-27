#!/usr/bin/env node
/**
 * Scaling benchmark for `rsym_context` / `rsym_expand` as the memory store grows.
 *
 * Stores N synthetic records (~2.5 KB of canonical text each, with verbatim CONSTRAINT
 * lines) into SQLite + FTS5 and into volatile RAM, then measures per-query latency.
 *
 *   npx tsx benchmarks/scale-bench.ts                 # default sizes 100,1000,5000
 *   npx tsx benchmarks/scale-bench.ts --sizes 100,20000 --queries 100 --json
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { performance } from 'node:perf_hooks';
import { fileURLToPath } from 'node:url';
import { registerTiktokenEncoder } from '../src/core/dsl.js';
import { RsymEngine } from '../src/core/engine.js';
import type { StorageAdapter } from '../src/core/types.js';
import { SqliteStorageAdapter } from '../src/storage/sqlite.js';
import { VolatileRamStorageAdapter } from '../src/storage/volatileRam.js';

export interface ScaleRow {
  adapter: 'sqlite' | 'volatile_ram';
  records: number;
  ingestMs: number;
  contextMedianMs: number;
  contextP95Ms: number;
  expandMedianMs: number;
  top1HitPct: number;
}

const VOCAB = (
  'relay mesh frame header shard telemetry quorum ledger replica cursor checkpoint ' +
  'buffer channel latency window budget rotation lease token cache index segment ' +
  'gateway uplink downlink beacon codec parity backoff retry jitter epoch digest ' +
  'vector cluster region tenant policy audit export import schema migration'
).split(' ');

/** Deterministic PRNG so every run ingests identical text. */
function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function makeRecordText(i: number): string {
  const rand = mulberry32(i + 1);
  const sentence = () =>
    Array.from({ length: 14 }, () => VOCAB[Math.floor(rand() * VOCAB.length)]).join(' ') + '.';
  const paras: string[] = [];
  for (let p = 0; p < 4; p += 1) {
    paras.push(Array.from({ length: 6 }, sentence).join(' '));
  }
  return [
    `# Module unit_${i} operating notes`,
    ...paras,
    `CONSTRAINT: Never rebalance unit_${i} shards while a checkpoint lease is held.`,
    `TODO: Profile unit_${i} replica cursor drift under sustained load.`,
  ].join('\n\n');
}

function percentile(values: number[], p: number): number {
  if (values.length === 0) return 0;
  const s = [...values].sort((a, b) => a - b);
  const idx = Math.min(s.length - 1, Math.max(0, Math.ceil((p / 100) * s.length) - 1));
  return Number(s[idx].toFixed(3));
}

async function runOne(
  adapterKind: ScaleRow['adapter'],
  records: number,
  queries: number
): Promise<ScaleRow> {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rsym-scale-'));
  const storage: StorageAdapter =
    adapterKind === 'sqlite'
      ? new SqliteStorageAdapter(path.join(tmpDir, 'scale.sqlite'))
      : new VolatileRamStorageAdapter({ allowsDurable: true });
  const engine = new RsymEngine({ storage });

  try {
    const t0 = performance.now();
    for (let i = 0; i < records; i += 1) {
      const res = await engine.store({
        title: `Unit ${i} operating notes`,
        project: 'SCALE',
        sourceId: `scale/unit_${i}.md`,
        canonicalText: makeRecordText(i),
      });
      if (!res.ok) throw new Error(`ingest failed at ${i}: ${res.error}`);
    }
    const ingestMs = performance.now() - t0;

    const ctxLat: number[] = [];
    const expLat: number[] = [];
    let hits = 0;
    const rand = mulberry32(records * 7919);
    // Warm-up query (JIT, statement cache) excluded from timings.
    engine.context({ query: 'unit_0 checkpoint lease', maxTokens: 450 });
    for (let q = 0; q < queries; q += 1) {
      const target = Math.floor(rand() * records);
      const q0 = performance.now();
      const ctx = engine.context({
        query: `unit_${target} shard rebalance checkpoint lease`,
        maxTokens: 450,
      });
      ctxLat.push(performance.now() - q0);
      if (ctx.symbolRefs[0]?.sourceId === `scale/unit_${target}.md`) hits += 1;

      const e0 = performance.now();
      engine.expand(`scale/unit_${target}.md`);
      expLat.push(performance.now() - e0);
    }

    return {
      adapter: adapterKind,
      records,
      ingestMs: Number(ingestMs.toFixed(1)),
      contextMedianMs: percentile(ctxLat, 50),
      contextP95Ms: percentile(ctxLat, 95),
      expandMedianMs: percentile(expLat, 50),
      top1HitPct: Number(((hits / queries) * 100).toFixed(1)),
    };
  } finally {
    storage.close?.();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

export async function runScaleBench(sizes: number[], queries: number): Promise<ScaleRow[]> {
  const rows: ScaleRow[] = [];
  for (const n of sizes) {
    for (const kind of ['sqlite', 'volatile_ram'] as const) {
      rows.push(await runOne(kind, n, queries));
    }
  }
  return rows;
}

async function wireTiktoken(): Promise<string> {
  try {
    const modName = 'js-tiktoken';
    const tiktoken = (await import(modName)) as {
      getEncoding: (name: string) => { encode: (s: string) => number[] };
    };
    const enc = tiktoken.getEncoding('o200k_base');
    registerTiktokenEncoder((text: string) => enc.encode(text).length);
    return 'tiktoken (o200k_base)';
  } catch {
    registerTiktokenEncoder(null);
    return 'bpe-heuristic';
  }
}

const isCliEntry =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));

if (isCliEntry) {
  const argv = process.argv.slice(2);
  const arg = (name: string) => {
    const i = argv.indexOf(name);
    return i >= 0 ? argv[i + 1] : undefined;
  };
  const sizes = (arg('--sizes') ?? '100,1000,5000').split(',').map((s) => Number(s.trim()));
  const queries = Number(arg('--queries') ?? '50');

  const tokenizer = await wireTiktoken();
  const rows = await runScaleBench(sizes, queries);
  if (argv.includes('--json')) {
    console.log(JSON.stringify({ tokenizer, queries, rows }, null, 2));
  } else {
    console.log(`rsym_context scaling | tokenizer: ${tokenizer} | ${queries} queries per row`);
    console.log('| Adapter      | Records | Ingest ms | context p50 ms | context p95 ms | expand p50 ms | Top-1 |');
    console.log('|--------------|---------|-----------|----------------|----------------|---------------|-------|');
    for (const r of rows) {
      console.log(
        `| ${r.adapter.padEnd(12)} | ${String(r.records).padStart(7)} | ${String(r.ingestMs).padStart(9)} | ${String(r.contextMedianMs).padStart(14)} | ${String(r.contextP95Ms).padStart(14)} | ${String(r.expandMedianMs).padStart(13)} | ${`${r.top1HitPct}%`.padStart(5)} |`
      );
    }
  }
}
