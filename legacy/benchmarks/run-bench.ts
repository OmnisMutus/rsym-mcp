import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { performance } from 'node:perf_hooks';
import { fileURLToPath } from 'node:url';
import { estimateBpeTokens, registerTiktokenEncoder } from '../src/core/dsl.js';
import { RsymEngine } from '../src/core/engine.js';
import { scrubPii, tokenizeIndexTerms } from '../src/core/hash.js';
import { SqliteStorageAdapter } from '../src/storage/sqlite.js';
import { VolatileRamStorageAdapter } from '../src/storage/volatileRam.js';
import { EVAL_CORPORA, type EvalCorpus } from './eval-corpora.js';
import {
  ENOKI_BENCHMARK_DATASET,
  WOLPERT_2025_BENCHMARK_DATASET,
  type BenchmarkDataset,
} from './datasets.js';

async function tryWireRealTiktoken(): Promise<string> {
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
    return 'bpe-heuristic (install js-tiktoken for exact o200k_base counts)';
  }
}

async function runDatasetBenchmark(dataset: BenchmarkDataset): Promise<void> {
  const engine = new RsymEngine({ storage: new VolatileRamStorageAdapter() });
  for (const rec of dataset.records) {
    const res = await engine.store(rec);
    if (!res.ok) {
      throw new Error(`Failed to store benchmark record ${rec.sourceId}: ${res.error}`);
    }
  }

  console.log(`\n=== ${dataset.label} ===`);
  console.log(`Full Raw Source Baseline: ${dataset.fullRawSourceTokens.toLocaleString()} tokens`);

  let hits = 0;
  let totalRsymContextTokens = 0;
  let totalWithRealisticExpands = 0;
  let expandCalls = 0;
  let structuredWarnings = 0;
  let opaqueWarnings = 0;
  let opaqueConstraintDrop = 0;

  for (const q of dataset.queries) {
    const ctx = engine.context({
      query: q.query,
      maxTokens: 260,
      includeConstraints: true,
      compressionStyle: 'structured',
    });
    const opaque = engine.context({
      query: q.query,
      maxTokens: 260,
      includeConstraints: true,
      compressionStyle: 'opaque',
    });

    const top1 = ctx.symbolRefs[0];
    const hit = top1?.sourceId === q.expectedSourceId;
    if (hit) hits += 1;
    if (ctx.symbolicTokens.fragmentationWarning) structuredWarnings += 1;
    if (opaque.symbolicTokens.fragmentationWarning) opaqueWarnings += 1;
    if (opaque.constraintRetentionPct < 100) opaqueConstraintDrop += 1;

    totalRsymContextTokens += ctx.symbolicTokens.tokens;
    let turnTokens = ctx.symbolicTokens.tokens;

    if (q.needsExpandInPractice && top1) {
      const exp = engine.expand(top1.symbolId);
      if (exp.ok) {
        expandCalls += 1;
        turnTokens += exp.expandedTokens.tokens;
      }
    }
    totalWithRealisticExpands += turnTokens;

    const vsRawPct = (
      ((dataset.fullRawSourceTokens - ctx.symbolicTokens.tokens) / dataset.fullRawSourceTokens) *
      100
    ).toFixed(2);

    console.log(
      `  [${hit ? 'HIT ' : 'MISS'}] ${q.label.padEnd(26)} | rsym=${String(ctx.symbolicTokens.tokens).padStart(3)} tok (${ctx.symbolicTokens.piecesPerWord} tok/w) | vs_canon=-${ctx.reductionPct}% | vs_raw=-${vsRawPct}% | constraints=${ctx.constraintRetentionPct}%${q.needsExpandInPractice ? ' (+expand)' : ''}`
    );
  }

  const turns = dataset.queries.length;
  const naiveSessionTokens = dataset.fullRawSourceTokens * turns;
  const expandRatePct = ((expandCalls / turns) * 100).toFixed(1);
  const netSessionReduction = (
    ((naiveSessionTokens - totalWithRealisticExpands) / naiveSessionTokens) *
    100
  ).toFixed(2);

  console.log(
    `  Summary: top1=${hits}/${turns} | expand_rate=${expandRatePct}% (${expandCalls}/${turns} turns) | naive_session=${naiveSessionTokens.toLocaleString()} tok | rsym_context_only=${totalRsymContextTokens.toLocaleString()} tok | rsym_with_expands=${totalWithRealisticExpands.toLocaleString()} tok (-${netSessionReduction}%)`
  );
  console.log(
    `  Tokenizer Hygiene: structured_warnings=${structuredWarnings}/${turns} | opaque_warnings=${opaqueWarnings}/${turns} | opaque_dropped_constraints=${opaqueConstraintDrop}/${turns}`
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Reproducible 4-corpus x 4-baseline evaluation (raw-only ingestion into SQLite + FTS5)
// ─────────────────────────────────────────────────────────────────────────────

export const EVAL_BASELINES = ['full-context', 'standard-rag', 'summaries-only', 'rsym-mcp'] as const;
export type EvalBaselineName = (typeof EVAL_BASELINES)[number];

export interface BaselineMetrics {
  baseline: EvalBaselineName;
  queries: number;
  top1Hits: number;
  retrievalRecallPct: number;
  constraintsPreserved: number;
  constraintRetentionPct: number;
  /** true/false for live SHA-256 drift detection; 'raw-reread' when the baseline rereads raw text every turn. */
  driftDetected: boolean | 'raw-reread';
  expandCount: number;
  expandRatePct: number;
  totalSessionTokens: number;
  avgTokensPerTurn: number;
  tokenReductionVsFullPct: number;
  medianLatencyMs: number;
  p95LatencyMs: number;
}

export interface CorpusEvalReport {
  corpusId: EvalCorpus['id'];
  label: string;
  recordCount: number;
  rawCorpusTokens: number;
  piiRedactions: number;
  integrityOk: boolean;
  baselines: Record<EvalBaselineName, BaselineMetrics>;
}

export interface FullEvalReport {
  generatedAtIso: string;
  tokenizer: string;
  corpora: CorpusEvalReport[];
  aggregate: Record<EvalBaselineName, BaselineMetrics>;
}

interface RagChunk {
  sourceId: string;
  chunkIndex: number;
  text: string;
  terms: string[];
  tf: Map<string, number>;
}

const round1 = (n: number): number => Math.round(n * 10) / 10;

function percentile(values: number[], p: number): number {
  if (values.length === 0) return 0;
  const s = [...values].sort((a, b) => a - b);
  const idx = Math.min(s.length - 1, Math.max(0, Math.ceil((p / 100) * s.length) - 1));
  return Number(s[idx].toFixed(3));
}

/** Fixed-window (~125-word, 20-word overlap) chunking for the standard-RAG baseline. */
function buildRagChunks(corpus: EvalCorpus): RagChunk[] {
  const chunks: RagChunk[] = [];
  for (const rec of corpus.records) {
    const words = scrubPii(rec.rawText).cleaned.split(/\s+/).filter(Boolean);
    let idx = 0;
    for (let start = 0; start < words.length; start += 105) {
      const slice = words.slice(start, start + 125);
      if (slice.length === 0) break;
      const text = slice.join(' ');
      const terms = tokenizeIndexTerms(text);
      const tf = new Map<string, number>();
      for (const t of terms) tf.set(t, (tf.get(t) ?? 0) + 1);
      chunks.push({ sourceId: rec.sourceId, chunkIndex: idx, text, terms, tf });
      idx += 1;
      if (start + 125 >= words.length) break;
    }
  }
  return chunks;
}

/** BM25 top-k chunk retrieval for the standard-RAG baseline. */
function retrieveRagTopK(chunks: RagChunk[], query: string, k = 2): RagChunk[] {
  const qTerms = tokenizeIndexTerms(query);
  if (qTerms.length === 0) return chunks.slice(0, k);
  const avgLen = chunks.reduce((sum, c) => sum + c.terms.length, 0) / Math.max(1, chunks.length);
  const df = new Map(qTerms.map((t) => [t, chunks.filter((c) => c.tf.has(t)).length]));
  const scored = chunks.map((c) => {
    let score = 0;
    const dl = c.terms.length || 1;
    for (const t of qTerms) {
      const tf = c.tf.get(t) ?? 0;
      if (!tf) continue;
      const d = df.get(t) ?? 0;
      const idf = Math.log(1 + (chunks.length - d + 0.5) / (d + 0.5));
      score += idf * ((tf * 2.5) / (tf + 1.5 * (0.25 + 0.75 * (dl / avgLen))));
    }
    return { c, score };
  });
  scored.sort((a, b) => b.score - a.score);
  return scored.slice(0, k).map((s) => s.c);
}

export async function evaluateCorpus(corpus: EvalCorpus): Promise<CorpusEvalReport> {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), `rsym-eval-${corpus.id}-`));
  const storage = new SqliteStorageAdapter(path.join(tmpDir, 'eval.sqlite'));
  const engine = new RsymEngine({ storage });
  try {
    let totalPii = 0;
    for (const rec of corpus.records) {
      const res = await engine.store({
        title: rec.title,
        project: rec.project,
        sourceId: rec.sourceId,
        domain: rec.domain,
        tier: 'durable',
        canonicalText: rec.rawText,
      });
      if (!res.ok) throw new Error(`Failed to ingest ${rec.sourceId}: ${res.error}`);
      totalPii += res.piiRedactions;
    }

    const fullPayload = corpus.records
      .map((r) => `=== ${r.sourceId} ===\n${scrubPii(r.rawText).cleaned}`)
      .join('\n\n');
    const rawTokens = estimateBpeTokens(fullPayload).tokens;
    const ragChunks = buildRagChunks(corpus);

    // 1. full-context
    const fullLat: number[] = [];
    let fullTok = 0;
    let fullC = 0;
    for (const q of corpus.queries) {
      const t0 = performance.now();
      const tok = estimateBpeTokens(fullPayload).tokens;
      fullLat.push(performance.now() - t0);
      fullTok += tok;
      if (fullPayload.includes(q.requiredConstraintPhrase)) fullC += 1;
    }

    // 2. standard-rag
    const ragLat: number[] = [];
    let ragTok = 0;
    let ragHit = 0;
    let ragC = 0;
    for (const q of corpus.queries) {
      const t0 = performance.now();
      const top = retrieveRagTopK(ragChunks, q.query, 2);
      const payload = top.map((c) => `[${c.sourceId}#${c.chunkIndex}]\n${c.text}`).join('\n\n');
      ragLat.push(performance.now() - t0);
      ragTok += estimateBpeTokens(payload).tokens;
      if (top[0]?.sourceId === q.expectedSourceId) ragHit += 1;
      if (payload.includes(q.requiredConstraintPhrase)) ragC += 1;
    }

    // 3. summaries-only (lossy cards: no verbatim constraints, no expand)
    const sumLat: number[] = [];
    let sumTok = 0;
    let sumHit = 0;
    let sumC = 0;
    for (const q of corpus.queries) {
      const t0 = performance.now();
      const res = engine.context({ query: q.query, maxTokens: 320, includeConstraints: false });
      sumLat.push(performance.now() - t0);
      sumTok += res.symbolicTokens.tokens;
      if (res.symbolRefs[0]?.sourceId === q.expectedSourceId) sumHit += 1;
      if (res.contextPayload.includes(q.requiredConstraintPhrase)) sumC += 1;
    }

    // 4. rsym-mcp (context + realistic expand)
    const rsymLat: number[] = [];
    let rsymTok = 0;
    let rsymHit = 0;
    let rsymC = 0;
    let rsymExp = 0;
    for (const q of corpus.queries) {
      const t0 = performance.now();
      const res = engine.context({ query: q.query, maxTokens: 420, includeConstraints: true });
      let combined = res.contextPayload;
      let turnTok = res.symbolicTokens.tokens;
      if (q.needsExpand && res.symbolRefs[0]) {
        const exp = engine.expand(res.symbolRefs[0].symbolId);
        if (exp.ok) {
          rsymExp += 1;
          turnTok += exp.expandedTokens.tokens;
          combined += `\n\n${exp.canonical.canonicalText}`;
        }
      }
      rsymLat.push(performance.now() - t0);
      rsymTok += turnTok;
      if (res.symbolRefs[0]?.sourceId === q.expectedSourceId) rsymHit += 1;
      if (combined.includes(q.requiredConstraintPhrase)) rsymC += 1;
    }

    // Live SHA-256 drift detection probe: update canonical -> context must flag STALE_DRIFT -> reindex
    const probeRec = corpus.records.find((r) => r.sourceId === corpus.driftProbeSourceId);
    if (!probeRec) throw new Error(`Drift probe source "${corpus.driftProbeSourceId}" missing from ${corpus.id}.`);
    const mut = engine.updateCanonical({
      refId: corpus.driftProbeSourceId,
      canonicalText: `${probeRec.rawText}\n\nAMENDMENT: Live canonical edit appended during evaluation.`,
    });
    const probeCtx = engine.context({ query: probeRec.title, maxTokens: 500 });
    const driftDetected =
      mut.ok &&
      mut.markedStale &&
      probeCtx.staleDriftCount >= 1 &&
      probeCtx.contextPayload.includes('STALE_DRIFT');
    const re = await engine.reindex({ refId: corpus.driftProbeSourceId });
    const integrity = storage.checkIntegrity();
    const integrityOk = re.ok && re.validation.status === 'VERIFIED' && integrity.ok;

    const n = corpus.queries.length;
    const mk = (
      baseline: EvalBaselineName,
      hits: number,
      cHits: number,
      drift: boolean | 'raw-reread',
      expCnt: number,
      totTok: number,
      lats: number[]
    ): BaselineMetrics => ({
      baseline,
      queries: n,
      top1Hits: hits,
      retrievalRecallPct: round1((hits / n) * 100),
      constraintsPreserved: cHits,
      constraintRetentionPct: round1((cHits / n) * 100),
      driftDetected: drift,
      expandCount: expCnt,
      expandRatePct: round1((expCnt / n) * 100),
      totalSessionTokens: totTok,
      avgTokensPerTurn: Math.round(totTok / n),
      tokenReductionVsFullPct: fullTok ? round1(((fullTok - totTok) / fullTok) * 100) : 0,
      medianLatencyMs: percentile(lats, 50),
      p95LatencyMs: percentile(lats, 95),
    });

    return {
      corpusId: corpus.id,
      label: corpus.label,
      recordCount: corpus.records.length,
      rawCorpusTokens: rawTokens,
      piiRedactions: totalPii,
      integrityOk,
      baselines: {
        'full-context': mk('full-context', n, fullC, 'raw-reread', n, fullTok, fullLat),
        'standard-rag': mk('standard-rag', ragHit, ragC, false, 0, ragTok, ragLat),
        'summaries-only': mk('summaries-only', sumHit, sumC, false, 0, sumTok, sumLat),
        'rsym-mcp': mk('rsym-mcp', rsymHit, rsymC, driftDetected, rsymExp, rsymTok, rsymLat),
      },
    };
  } finally {
    storage.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

export async function runFullEvaluation(): Promise<FullEvalReport> {
  const corpora: CorpusEvalReport[] = [];
  for (const c of EVAL_CORPORA) {
    corpora.push(await evaluateCorpus(c));
  }

  const fullTotal = corpora.reduce((s, r) => s + r.baselines['full-context'].totalSessionTokens, 0);
  const aggregate = {} as Record<EvalBaselineName, BaselineMetrics>;
  for (const name of EVAL_BASELINES) {
    const sum = (pick: (m: BaselineMetrics) => number) =>
      corpora.reduce((s, r) => s + pick(r.baselines[name]), 0);
    const q = sum((m) => m.queries);
    const hits = sum((m) => m.top1Hits);
    const cHits = sum((m) => m.constraintsPreserved);
    const exp = sum((m) => m.expandCount);
    const tok = sum((m) => m.totalSessionTokens);
    aggregate[name] = {
      baseline: name,
      queries: q,
      top1Hits: hits,
      retrievalRecallPct: round1((hits / q) * 100),
      constraintsPreserved: cHits,
      constraintRetentionPct: round1((cHits / q) * 100),
      driftDetected:
        name === 'full-context'
          ? 'raw-reread'
          : corpora.every((r) => r.baselines[name].driftDetected === true),
      expandCount: exp,
      expandRatePct: round1((exp / q) * 100),
      totalSessionTokens: tok,
      avgTokensPerTurn: Math.round(tok / q),
      tokenReductionVsFullPct: fullTotal ? round1(((fullTotal - tok) / fullTotal) * 100) : 0,
      medianLatencyMs: percentile(
        corpora.map((r) => r.baselines[name].medianLatencyMs),
        50
      ),
      p95LatencyMs: percentile(
        corpora.map((r) => r.baselines[name].p95LatencyMs),
        95
      ),
    };
  }

  return {
    generatedAtIso: new Date().toISOString(),
    tokenizer: estimateBpeTokens('probe').tokenizer,
    corpora,
    aggregate,
  };
}

function fmtDrift(d: boolean | 'raw-reread'): string {
  if (d === 'raw-reread') return 'n/a (rereads raw)';
  return d ? 'YES (SHA-256)' : 'no';
}

export function printEvalReport(report: FullEvalReport): void {
  console.log(`\n=== 4-Corpus Evaluation (raw-only ingestion) | Tokenizer: ${report.tokenizer} ===`);
  const header = '| Baseline       | Top-1 Recall | Constraints | Drift Detection   | Session Tokens | vs Full | Expand Rate |';
  const rule = '|----------------|--------------|-------------|-------------------|----------------|---------|-------------|';
  const row = (m: BaselineMetrics) =>
    `| ${m.baseline.padEnd(14)} | ${`${m.retrievalRecallPct}%`.padStart(12)} | ${`${m.constraintRetentionPct}%`.padStart(11)} | ${fmtDrift(m.driftDetected).padEnd(17)} | ${m.totalSessionTokens.toLocaleString().padStart(14)} | ${`-${m.tokenReductionVsFullPct}%`.padStart(7)} | ${`${m.expandRatePct}%`.padStart(11)} |`;

  for (const c of report.corpora) {
    console.log(
      `\n## ${c.label} — ${c.recordCount} records, ${c.rawCorpusTokens.toLocaleString()} raw tokens, ${c.piiRedactions} PII redactions, integrity ${c.integrityOk ? 'OK' : 'FAIL'}`
    );
    console.log(header);
    console.log(rule);
    for (const name of EVAL_BASELINES) console.log(row(c.baselines[name]));
  }

  console.log('\n## Aggregate (all corpora)');
  console.log(header);
  console.log(rule);
  for (const name of EVAL_BASELINES) console.log(row(report.aggregate[name]));
  console.log('');
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  const jsonFlag = argv.includes('--json');
  const outIdx = argv.indexOf('--out');
  const outPath = outIdx >= 0 ? argv[outIdx + 1] : null;

  const tokenizerLabel = await tryWireRealTiktoken();
  const report = await runFullEvaluation();
  if (outPath) {
    fs.writeFileSync(outPath, JSON.stringify(report, null, 2), 'utf8');
  }
  if (jsonFlag) {
    console.log(JSON.stringify(report, null, 2));
    return;
  }

  console.log(`RSYM-MCP Reproducible Benchmark Runner | Tokenizer: ${tokenizerLabel}`);
  await runDatasetBenchmark(ENOKI_BENCHMARK_DATASET);
  await runDatasetBenchmark(WOLPERT_2025_BENCHMARK_DATASET);
  printEvalReport(report);
}

const isCliEntry =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));

if (isCliEntry) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
