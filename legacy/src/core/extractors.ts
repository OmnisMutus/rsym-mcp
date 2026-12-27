import { scrubPii } from './hash.js';
import type { ExtractedSummary, ExtractorAdapter, RsymStoreInput } from './types.js';

const EXPLICIT_CONSTRAINT_PREFIX =
  /^(?:[A-Z][A-Z0-9_-]*\s+){0,2}(?:CONSTRAINT|INVARIANT|EPISTEMIC BOUNDARY|BOUNDARY|WARNING|CAVEAT|SAFETY RULE|POLICY)\s*:\s*(.+)$/i;
const STRONG_CONSTRAINT_REGEX =
  /\b(?:never|must not|do not|cannot|forbid|prohibit|strictly|zero persistence)\b|(?:!=|<=|>=|\b(?:MUST|DO|SHALL|CAN)\s+NOT\b)/i;
const QUANTUM_NOT_GATE_REGEX = /(?:controlled[-\s]*|\b)NOT\s*(?:gates?|,?\s*Hadamard)/i;
const EXPLICIT_TASK_PREFIX = /^(?:OPEN[_\s-]?TASK|TODO|FIXME|NEXT[_\s-]?STEP|ACTION[_\s-]?ITEM)\s*:\s*(.+)$/i;
const COMMENT_OR_BULLET_PREFIX = /^(?:\/\/+|\/\*+|\*+|#+|[-*•])\s*/;
const SIGNAL_LINE_REGEX =
  /(<->|->|correlat|lemma|theorem|shell\s*\d|drift|spike|variance|latency|channel|ch\d|null control|mtu|sla|sha-?256|root cause|decision|p95|throughput|timeout|incident|rollback|invariant)/i;

function dedupeVerbatim(items: string[], maxItems: number): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of items) {
    const clean = raw.replace(/\s+/g, ' ').trim();
    if (clean.length < 8) continue;
    const key = clean.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(clean);
    if (out.length >= maxItems) break;
  }
  return out;
}

/** Deterministically extracts verbatim constraint lines from PII-scrubbed canonical text. */
export function extractConstraintsFromCanonical(cleanedCanonicalText: string, maxItems = 6): string[] {
  const explicit: string[] = [];
  const inferred: string[] = [];

  for (const rawLine of cleanedCanonicalText.split(/\r?\n/)) {
    const stripped = rawLine.trim();
    if (stripped.length < 12) continue;
    const cleanBullet = stripped.replace(COMMENT_OR_BULLET_PREFIX, '').trim();
    const m = EXPLICIT_CONSTRAINT_PREFIX.exec(cleanBullet);
    if (m && m[1].trim().length >= 8) {
      explicit.push(m[1].trim());
      continue;
    }
    if (
      cleanBullet.length <= 280 &&
      STRONG_CONSTRAINT_REGEX.test(cleanBullet) &&
      !QUANTUM_NOT_GATE_REGEX.test(cleanBullet)
    ) {
      inferred.push(cleanBullet);
    }
  }

  return dedupeVerbatim([...explicit, ...inferred], maxItems);
}

/** Deterministically extracts explicit TODO / OPEN_TASK lines. */
export function extractOpenTasksFromCanonical(cleanedCanonicalText: string, maxItems = 4): string[] {
  const tasks: string[] = [];
  for (const rawLine of cleanedCanonicalText.split(/\r?\n/)) {
    const cleanBullet = rawLine.trim().replace(COMMENT_OR_BULLET_PREFIX, '').trim();
    if (cleanBullet.length < 10) continue;
    const m = EXPLICIT_TASK_PREFIX.exec(cleanBullet);
    if (m && m[1].trim().length >= 8) {
      tasks.push(m[1].trim());
    }
  }
  return dedupeVerbatim(tasks, maxItems);
}

/**
 * Default write-time extractor: schema-first & deterministic.
 * Zero LLM cost, zero hallucination. Never trusts callers blindly: caller-supplied
 * constraints and open tasks are merged with ones extracted verbatim from the canonical text.
 */
export class DeterministicExtractor implements ExtractorAdapter {
  readonly name = 'deterministic-v2';

  extract(input: RsymStoreInput, cleanedCanonicalText: string): ExtractedSummary {
    const observations =
      input.observations && input.observations.length > 0
        ? input.observations.map((o) => scrubPii(o.trim()).cleaned).filter(Boolean)
        : this.extractSignalLines(cleanedCanonicalText);

    const callerConstraints = (input.constraints ?? [])
      .map((c) => scrubPii(c.trim()).cleaned)
      .filter(Boolean);
    const constraints = dedupeVerbatim(
      [...callerConstraints, ...extractConstraintsFromCanonical(cleanedCanonicalText)],
      8
    );

    const callerTasks = (input.openTasks ?? [])
      .map((t) => scrubPii(t.trim()).cleaned)
      .filter(Boolean);
    const openTasks = dedupeVerbatim(
      [...callerTasks, ...extractOpenTasksFromCanonical(cleanedCanonicalText)],
      5
    );

    return {
      observations,
      constraints,
      openTasks,
      derivedBy: this.name,
    };
  }

  private extractSignalLines(text: string): string[] {
    const candidates: string[] = [];
    for (const raw of text.split(/\r?\n/)) {
      const clean = raw.trim().replace(COMMENT_OR_BULLET_PREFIX, '').trim();
      if (clean.length < 16 || EXPLICIT_CONSTRAINT_PREFIX.test(clean)) continue;
      candidates.push(clean);
    }

    const signal = candidates.filter((l) => SIGNAL_LINE_REGEX.test(l));
    const chosen = (signal.length > 0 ? signal : candidates).slice(0, 4);
    return chosen.map((line) => (line.length > 160 ? line.slice(0, 157).trimEnd() + '...' : line));
  }
}

/**
 * Optional local-LLM write-time extractor (e.g. Ollama qwen2.5:7b / llama3.2)
 * for messy 50k-token unstructured transcripts when callers don't supply
 * pre-structured observations. Always merges caller-supplied constraints verbatim
 * so an extractor model can never drop explicit invariants.
 */
export class OllamaExtractor implements ExtractorAdapter {
  readonly name: string;
  private readonly baseUrl: string;
  private readonly model: string;
  private readonly fallback = new DeterministicExtractor();

  constructor(opts?: { baseUrl?: string; model?: string }) {
    this.baseUrl = (opts?.baseUrl ?? process.env.OLLAMA_HOST ?? 'http://127.0.0.1:11434').replace(
      /\/$/,
      ''
    );
    this.model = opts?.model ?? process.env.RSYM_EXTRACTOR_MODEL ?? 'qwen2.5:7b';
    this.name = `ollama:${this.model}`;
  }

  async extract(input: RsymStoreInput, cleanedCanonicalText: string): Promise<ExtractedSummary> {
    // If caller already supplied structured observations, skip LLM extraction entirely.
    if (input.observations && input.observations.length > 0) {
      return this.fallback.extract(input, cleanedCanonicalText);
    }

    try {
      const prompt = [
        'Extract compact structured memory JSON from the canonical record below.',
        'Return ONLY valid JSON with keys: "observations" (max 4 short factual strings), "constraints" (epistemic caveats/boundaries), "openTasks" (next unresolved tasks).',
        'Never invent facts not present in the canonical text.',
        '',
        cleanedCanonicalText.slice(0, 12000),
      ].join('\n');

      const res = await fetch(`${this.baseUrl}/api/generate`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          model: this.model,
          prompt,
          format: 'json',
          stream: false,
          options: { temperature: 0 },
        }),
      });

      if (!res.ok) {
        return this.fallback.extract(input, cleanedCanonicalText);
      }

      const data = (await res.json()) as { response?: string };
      const parsed = JSON.parse(data.response ?? '{}') as {
        observations?: unknown;
        constraints?: unknown;
        openTasks?: unknown;
      };

      const toCleanStrings = (val: unknown): string[] =>
        Array.isArray(val)
          ? val
              .filter((x): x is string => typeof x === 'string')
              .map((s) => scrubPii(s.trim()).cleaned)
              .filter(Boolean)
              .slice(0, 5)
          : [];

      const extractedObs = toCleanStrings(parsed.observations);
      const callerConstraints = (input.constraints ?? []).map((c) => scrubPii(c.trim()).cleaned);
      const extractedConstraints = toCleanStrings(parsed.constraints);
      // Deterministic verbatim constraints always survive, whatever the model returns.
      const mergedConstraints = dedupeVerbatim(
        [
          ...callerConstraints,
          ...extractConstraintsFromCanonical(cleanedCanonicalText),
          ...extractedConstraints,
        ],
        8
      );

      const callerTasks = (input.openTasks ?? []).map((t) => scrubPii(t.trim()).cleaned);
      const extractedTasks = toCleanStrings(parsed.openTasks);
      const mergedTasks = Array.from(new Set([...callerTasks, ...extractedTasks]));

      if (extractedObs.length === 0) {
        return this.fallback.extract(input, cleanedCanonicalText);
      }

      return {
        observations: extractedObs,
        constraints: mergedConstraints,
        openTasks: mergedTasks,
        derivedBy: this.name,
      };
    } catch {
      return this.fallback.extract(input, cleanedCanonicalText);
    }
  }
}
