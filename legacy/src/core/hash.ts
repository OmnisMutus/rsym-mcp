import { createHash } from 'node:crypto';

/**
 * Computes a deterministic SHA-256 hex digest over canonical text
 * to guarantee tamper and summary-drift detection across sessions.
 */
export function sha256Hex(text: string): string {
  return createHash('sha256').update(text, 'utf8').digest('hex');
}

const PII_PATTERNS: Array<{ regex: RegExp; replacement: string }> = [
  {
    regex: /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g,
    replacement: '[EMAIL_REDACTED]',
  },
  {
    regex: /\b(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}\b/g,
    replacement: '[PHONE_REDACTED]',
  },
  {
    regex: /\b\d{3}-\d{2}-\d{4}\b/g,
    replacement: '[SSN_REDACTED]',
  },
  {
    regex: /\b(?:sk|pk|ghp|gho|xoxb|AIza)[A-Za-z0-9_-]{16,}\b/g,
    replacement: '[SECRET_REDACTED]',
  },
];

export function scrubPii(raw: string): { cleaned: string; redactionCount: number } {
  let cleaned = raw;
  let redactionCount = 0;

  for (const { regex, replacement } of PII_PATTERNS) {
    cleaned = cleaned.replace(regex, () => {
      redactionCount += 1;
      return replacement;
    });
  }

  return { cleaned, redactionCount };
}

const STOP_WORDS = new Set([
  'the', 'and', 'for', 'with', 'that', 'this', 'from', 'into', 'what', 'when',
  'where', 'which', 'about', 'have', 'been', 'will', 'were', 'they', 'their',
  'there', 'would', 'could', 'should', 'your', 'our', 'are', 'was', 'has',
  'had', 'not', 'but', 'can', 'how', 'why', 'who', 'all', 'any', 'more', 'need',
]);

export function tokenizeIndexTerms(text: string): string[] {
  return Array.from(
    new Set(
      text
        .toLowerCase()
        .split(/[^a-z0-9_]+/)
        .filter((w) => w.length >= 2 && !STOP_WORDS.has(w))
    )
  );
}
