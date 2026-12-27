import type { SymbolicRecord, TokenEstimate } from './types.js';

/**
 * Optional real BPE encoder hook (wired to `js-tiktoken` o200k_base when installed).
 * Falls back cleanly to a calibrated subword estimator when running zero-dep tests.
 */
type ExternalTokenCounter = (text: string) => number;

let externalEncoder: ExternalTokenCounter | null = null;

export function registerTiktokenEncoder(fn: ExternalTokenCounter | null): void {
  externalEncoder = fn;
}

/**
 * Renders the canonical model-independent RSYM symbolic card in concise,
 * tokenizer-friendly structured English (never opaque invented glyphs).
 */
export function renderStructuredSymbolicBlock(params: {
  symbolId: string;
  headerFields: Array<{ key: string; value: string }>;
  observations: string[];
  constraints: string[];
  openTasks: string[];
  sourceId: string;
  includeConstraints?: boolean;
  driftWarning?: string | null;
}): string {
  const {
    symbolId,
    headerFields,
    observations,
    constraints,
    openTasks,
    sourceId,
    includeConstraints = true,
    driftWarning = null,
  } = params;

  const lines: string[] = [];
  lines.push(`SYMBOL_REF: ${symbolId}`);
  if (driftWarning) {
    lines.push(`WARNING: ${driftWarning}`);
  }
  for (const field of headerFields) {
    lines.push(`${field.key}: ${field.value}`);
  }
  if (observations.length > 0) {
    lines.push('OBSERVATIONS:');
    for (const obs of observations) {
      lines.push(`  ${obs}`);
    }
  }
  if (includeConstraints && constraints.length > 0) {
    lines.push('CONSTRAINT:');
    for (const c of constraints) {
      lines.push(`  ${c}`);
    }
  }
  if (openTasks.length > 0) {
    lines.push('OPEN_TASK:');
    for (const task of openTasks) {
      lines.push(`  ${task}`);
    }
  }
  lines.push(`SOURCE: ${sourceId}`);
  return lines.join('\n');
}

/**
 * Anti-pattern renderer used in benchmarks to prove why opaque custom symbols
 * fragment badly in BPE tokenizers and silently drop constraints.
 */
export function renderOpaqueAntipatternBlock(sym: SymbolicRecord): string {
  const projCode = sym.project.replace(/[^A-Za-z0-9]/g, '').toUpperCase().slice(0, 5) || 'PROJ';
  const obsCodes = sym.observations
    .map((o, idx) => {
      const tag = o
        .replace(/[^A-Za-z0-9]+/g, '_')
        .toUpperCase()
        .slice(0, 18);
      return `OBS${idx + 1}::${tag}`;
    })
    .join('|');
  const cCode = sym.constraints.length > 0 ? `C_LOCK=${sym.constraints.length}` : 'C_LOCK=0';
  return `@RSYM#${sym.symbolId}|P:${projCode}|${obsCodes}|${cCode}|T_OPEN:${sym.openTasks.length}|SRC:${sym.sourceId}`;
}

export function estimateBpeTokens(text: string): TokenEstimate {
  const trimmed = text.trim();
  if (!trimmed) {
    return {
      tokens: 0,
      chars: 0,
      words: 0,
      piecesPerWord: 0,
      tokenizer: externalEncoder ? 'tiktoken-o200k' : 'bpe-heuristic',
      fragmentationWarning: null,
    };
  }

  const chunks = trimmed.split(/\s+/);
  const words = chunks.length;

  let highFragChunks = 0;
  let heuristicTokens = 0;

  for (const chunk of chunks) {
    if (/^[a-zA-Z]{1,10}[.,:;]?$/.test(chunk)) {
      heuristicTokens += /[.,:;]$/.test(chunk) ? 2 : 1;
      continue;
    }

    const subparts = chunk
      .split(/([_\-:/|<>=.,;()[\]{}#@]+|\d+)/)
      .filter((p) => p.length > 0);

    let chunkTokens = 0;
    for (const part of subparts) {
      if (/^[_\-:/|<>=.,;()[\]{}#@]+$/.test(part)) {
        chunkTokens += Math.max(1, Math.ceil(part.length / 2));
      } else if (/^\d+$/.test(part)) {
        chunkTokens += Math.max(1, Math.ceil(part.length / 3));
      } else if (/^[A-Z]{2,}$/.test(part) && part.length > 6) {
        chunkTokens += Math.ceil(part.length / 3.8);
      } else {
        chunkTokens += Math.max(1, Math.ceil(part.length / 4.8));
      }
    }

    if (chunkTokens >= 6) {
      highFragChunks += 1;
    }
    heuristicTokens += Math.max(1, chunkTokens);
  }

  const newlineCount = (trimmed.match(/\n/g) ?? []).length;
  heuristicTokens += Math.floor(newlineCount * 0.35);

  const tokens = externalEncoder ? externalEncoder(trimmed) : heuristicTokens;
  const piecesPerWord = Number((tokens / Math.max(1, words)).toFixed(2));
  const fragmentationWarning =
    piecesPerWord > 2.45 || highFragChunks >= Math.max(2, Math.ceil(words * 0.2))
      ? `High subword fragmentation (${piecesPerWord.toFixed(2)} tok/word): opaque shorthand splits into excess BPE pieces.`
      : null;

  return {
    tokens,
    chars: trimmed.length,
    words,
    piecesPerWord,
    tokenizer: externalEncoder ? 'tiktoken-o200k' : 'bpe-heuristic',
    fragmentationWarning,
  };
}
