import { tokenizeIndexTerms } from '../core/hash.js';
import type {
  CanonicalRecord,
  StorageAdapter,
  StorageIntegrityReport,
  SymbolicRecord,
} from '../core/types.js';

/**
 * Zero-persistence in-memory storage adapter.
 * Safe for sensitive edge/biometric streams and fast unit benchmarks.
 * Supports explicit purgeVolatile() zeroing.
 */
export class VolatileRamStorageAdapter implements StorageAdapter {
  readonly kind = 'volatile_ram' as const;
  readonly allowsDurable: boolean;
  readonly allowsVolatile = true;

  private canonical = new Map<string, CanonicalRecord>();
  private symbolic = new Map<string, SymbolicRecord>();
  private seq = 0;
  /** O(1) ref lookup: `sym:` / `src:` / `can:` + lowercased ID -> symbolId. Kept in step with `symbolic`. */
  private refIndex = new Map<string, string>();
  /** Per-card index-term set, built once per card instead of on every search. */
  private termSets = new WeakMap<SymbolicRecord, Set<string>>();

  private refKeys(sym: SymbolicRecord): string[] {
    return [
      `sym:${sym.symbolId.toLowerCase()}`,
      `src:${sym.sourceId.toLowerCase()}`,
      `can:${sym.canonicalId.toLowerCase()}`,
    ];
  }

  private putSymbolic(sym: SymbolicRecord): void {
    const previous = this.symbolic.get(sym.symbolId);
    if (previous) this.dropSymbolic(previous);
    this.symbolic.set(sym.symbolId, sym);
    for (const key of this.refKeys(sym)) this.refIndex.set(key, sym.symbolId);
  }

  private dropSymbolic(sym: SymbolicRecord): void {
    this.symbolic.delete(sym.symbolId);
    for (const key of this.refKeys(sym)) {
      if (this.refIndex.get(key) === sym.symbolId) this.refIndex.delete(key);
    }
  }

  private termSetFor(sym: SymbolicRecord): Set<string> {
    let set = this.termSets.get(sym);
    if (!set) {
      set = new Set(sym.indexTerms);
      this.termSets.set(sym, set);
    }
    return set;
  }

  constructor(opts?: { allowsDurable?: boolean }) {
    this.allowsDurable = opts?.allowsDurable ?? true;
  }

  nextSequence(): number {
    this.seq += 1;
    return this.seq;
  }

  savePair(canonical: CanonicalRecord, symbolic: SymbolicRecord): void {
    // Keep sourceId unique: drop any older canonical record (and its cards) for the same source.
    for (const [oldId, rec] of this.canonical.entries()) {
      if (rec.sourceId === canonical.sourceId && oldId !== canonical.id) {
        this.deleteByCanonicalId(oldId);
      }
    }
    this.canonical.set(canonical.id, canonical);
    this.putSymbolic(symbolic);
  }

  updateCanonicalRecord(canonical: CanonicalRecord): void {
    if (!this.canonical.has(canonical.id)) {
      throw new Error(`Canonical record "${canonical.id}" not found in volatile RAM.`);
    }
    this.canonical.set(canonical.id, canonical);
  }

  deleteByCanonicalId(canonicalId: string): boolean {
    const existed = this.canonical.delete(canonicalId);
    for (const sym of [...this.symbolic.values()]) {
      if (sym.canonicalId === canonicalId) {
        this.dropSymbolic(sym);
      }
    }
    return existed;
  }

  checkIntegrity(): StorageIntegrityReport {
    const issues: string[] = [];
    let orphans = 0;
    let stale = 0;
    for (const sym of this.symbolic.values()) {
      const can = this.canonical.get(sym.canonicalId);
      if (!can) {
        orphans += 1;
        issues.push(`Orphan symbolic "${sym.symbolId}" missing canonical "${sym.canonicalId}".`);
      } else if (sym.verifiedCanonicalSha256 !== can.sha256) {
        stale += 1;
      }
    }
    return {
      ok: orphans === 0,
      kind: 'volatile_ram',
      schemaVersion: 2,
      sqliteIntegrity: 'n/a (volatile_ram)',
      canonicalCount: this.canonical.size,
      symbolicCount: this.symbolic.size,
      ftsCount: this.symbolic.size,
      orphanSymbolicCount: orphans,
      staleDriftCount: stale,
      issues,
    };
  }

  listCanonical(): CanonicalRecord[] {
    return Array.from(this.canonical.values());
  }

  listSymbolic(): SymbolicRecord[] {
    return Array.from(this.symbolic.values());
  }

  getCanonicalById(id: string): CanonicalRecord | null {
    return this.canonical.get(id) ?? null;
  }

  countCanonical(): number {
    return this.canonical.size;
  }

  findSymbolicByRef(refId: string): SymbolicRecord | null {
    const lower = refId.toLowerCase();
    for (const prefix of ['sym:', 'src:', 'can:']) {
      const symbolId = this.refIndex.get(prefix + lower);
      if (symbolId !== undefined) return this.symbolic.get(symbolId) ?? null;
    }
    return null;
  }

  searchSymbolic(query: string, limit = 24): Array<{ symbolic: SymbolicRecord; score: number }> {
    const queryTerms = tokenizeIndexTerms(query);
    const results: Array<{ symbolic: SymbolicRecord; score: number }> = [];

    for (const sym of this.symbolic.values()) {
      const can = this.canonical.get(sym.canonicalId);
      if (!can) continue;

      let score = 0;
      if (queryTerms.length === 0) {
        score = 1;
      } else {
        const lowerTitle = can.title.toLowerCase();
        const lowerProj = sym.project.toLowerCase();
        const lowerSource = sym.sourceId.toLowerCase();
        const termSet = this.termSetFor(sym);

        for (const qt of queryTerms) {
          if (lowerProj.includes(qt) || lowerSource.includes(qt)) {
            score += 4;
          } else if (lowerTitle.includes(qt)) {
            score += 3;
          } else if (termSet.has(qt)) {
            score += 2;
          } else if (sym.indexTerms.some((t) => t.startsWith(qt) || qt.startsWith(t))) {
            score += 1;
          }
        }
      }

      if (score > 0) {
        results.push({ symbolic: sym, score });
      }
    }

    return results.sort((a, b) => b.score - a.score).slice(0, limit);
  }

  purgeVolatile(): void {
    for (const [id, rec] of this.canonical.entries()) {
      if (rec.tier === 'volatile') {
        this.canonical.delete(id);
      }
    }
    for (const sym of [...this.symbolic.values()]) {
      if (sym.tier === 'volatile') {
        this.dropSymbolic(sym);
      }
    }
  }
}
