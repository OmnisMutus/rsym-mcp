/**
 * Core types for rsym-mcp — Model-Independent Progressive-Disclosure Memory Layer.
 *
 * Canonical Memory holds verbatim original records + cryptographic SHA-256 digests.
 * Symbolic Memory holds compact plain-English structured cards linked back to
 * Canonical Memory (never a destructive replacement).
 */

export type MemoryTier = 'durable' | 'volatile';

export interface CanonicalRecord {
  id: string;
  sourceId: string;
  title: string;
  project: string;
  domain: string;
  /** 'durable' may persist to SQLite; 'volatile' is restricted strictly to zeroable RAM. */
  tier: MemoryTier;
  createdAtIso: string;
  updatedAtIso: string;
  canonicalText: string;
  metadata: Record<string, string>;
  /** Epistemic, scientific, or safety caveats that compression must never drop. */
  constraints: string[];
  openTasks: string[];
  /** SHA-256 hex digest over canonicalText for drift & tamper detection. */
  sha256: string;
}

export interface SymbolicRecord {
  symbolId: string;
  canonicalId: string;
  sourceId: string;
  project: string;
  tier: MemoryTier;
  headerFields: Array<{ key: string; value: string }>;
  observations: string[];
  constraints: string[];
  openTasks: string[];
  renderedBlock: string;
  /** Must match canonical.sha256; mismatch triggers STALE_DRIFT on read. */
  verifiedCanonicalSha256: string;
  indexTerms: string[];
  derivedBy: string;
}

export interface ValidationReport {
  valid: boolean;
  status: 'VERIFIED' | 'STALE_DRIFT' | 'CONSTRAINT_LOSS' | 'BROKEN_LINK';
  canonicalDigestMatch: boolean;
  constraintsPreserved: boolean;
  missingConstraints: string[];
  sourceLinkPresent: boolean;
  notes: string;
}

export interface TokenEstimate {
  tokens: number;
  chars: number;
  words: number;
  piecesPerWord: number;
  tokenizer: 'tiktoken-o200k' | 'bpe-heuristic';
  fragmentationWarning: string | null;
}

export interface RsymStoreInput {
  title: string;
  project: string;
  sourceId: string;
  domain?: string;
  /** Defaults to 'durable'; 'biometric' domain is automatically forced to 'volatile'. */
  tier?: MemoryTier;
  canonicalText: string;
  metadata?: Record<string, string>;
  observations?: string[];
  constraints?: string[];
  openTasks?: string[];
}

export interface RsymStoreResult {
  ok: true;
  canonical: CanonicalRecord;
  symbolic: SymbolicRecord;
  validation: ValidationReport;
  piiRedactions: number;
  storedInTier: MemoryTier;
}

export interface RsymStoreError {
  ok: false;
  error: string;
}

export interface RsymContextRequest {
  query: string;
  maxTokens?: number;
  includeConstraints?: boolean;
  compressionStyle?: 'structured' | 'opaque';
  /**
   * Two-hop tax mitigation: when exactly 1 record matches and its full canonical text
   * fits within this token threshold (and within maxTokens), return canonical detail
   * immediately in 1 hop instead of forcing a follow-up rsym_expand call.
   */
  autoExpandIfUnderTokens?: number;
}

export interface RsymContextRef {
  symbolId: string;
  canonicalId: string;
  sourceId: string;
  project: string;
  tier: MemoryTier;
  score: number;
  autoExpanded: boolean;
  validation: ValidationReport;
}

export interface RsymContextResult {
  query: string;
  matchedCount: number;
  totalRecords: number;
  symbolRefs: RsymContextRef[];
  contextPayload: string;
  canonicalTokens: TokenEstimate;
  symbolicTokens: TokenEstimate;
  tokensSaved: number;
  reductionPct: number;
  constraintRetentionPct: number;
  staleDriftCount: number;
  autoExpandedCount: number;
}

export interface RsymExpandResult {
  ok: true;
  requestedRef: string;
  canonical: CanonicalRecord;
  symbolic: SymbolicRecord;
  validation: ValidationReport;
  expandedTokens: TokenEstimate;
}

export interface RsymExpandError {
  ok: false;
  requestedRef: string;
  error: string;
}

export interface ExtractedSummary {
  observations: string[];
  constraints: string[];
  openTasks: string[];
  derivedBy: string;
}

/**
 * Pluggable write-time extractor interface.
 * Default is DeterministicExtractor (zero LLM cost, zero hallucination).
 * Swap in OllamaExtractor or any structured-JSON model for unstructured transcripts.
 */
export interface ExtractorAdapter {
  readonly name: string;
  extract(input: RsymStoreInput, cleanedCanonicalText: string): Promise<ExtractedSummary> | ExtractedSummary;
}

/**
 * Storage adapter contract separating durable disk memory (SQLite + FTS5)
 * from strictly volatile zeroable RAM (biometrics / ephemeral signals).
 */
export interface StorageAdapter {
  readonly kind: 'sqlite' | 'volatile_ram';
  readonly allowsDurable: boolean;
  readonly allowsVolatile: boolean;
  nextSequence(): number;
  savePair(canonical: CanonicalRecord, symbolic: SymbolicRecord): void;
  listCanonical(): CanonicalRecord[];
  /** Number of canonical records, without loading them. */
  countCanonical(): number;
  listSymbolic(): SymbolicRecord[];
  getCanonicalById(id: string): CanonicalRecord | null;
  findSymbolicByRef(refId: string): SymbolicRecord | null;
  searchSymbolic(query: string, limit?: number): Array<{ symbolic: SymbolicRecord; score: number }>;
  /** Update canonical text/digest in place WITHOUT touching the symbolic card (surfaces STALE_DRIFT). */
  updateCanonicalRecord(canonical: CanonicalRecord): void;
  deleteByCanonicalId(canonicalId: string): boolean;
  checkIntegrity(): StorageIntegrityReport;
  purgeVolatile(): void;
  close?(): void;
}

export interface RsymUpdateCanonicalInput {
  /** symbolId, canonicalId, or sourceId of the record to mutate. */
  refId: string;
  canonicalText: string;
  title?: string;
  constraints?: string[];
  openTasks?: string[];
}

export interface RsymUpdateCanonicalResult {
  ok: true;
  requestedRef: string;
  canonical: CanonicalRecord;
  /** The symbolic card is intentionally left untouched until an explicit `rsym_reindex`. */
  symbolic: SymbolicRecord;
  validation: ValidationReport;
  piiRedactions: number;
  /** True when the canonical digest no longer matches the symbolic card (STALE_DRIFT). */
  markedStale: boolean;
}

export interface RsymReindexInput {
  refId: string;
  observations?: string[];
  constraints?: string[];
  openTasks?: string[];
}

export interface RsymReindexResult {
  ok: true;
  requestedRef: string;
  canonical: CanonicalRecord;
  symbolic: SymbolicRecord;
  validation: ValidationReport;
  previousSha256: string;
  newSha256: string;
}

export interface RsymRefError {
  ok: false;
  requestedRef: string;
  error: string;
}

export interface StorageIntegrityReport {
  ok: boolean;
  kind: 'sqlite' | 'volatile_ram';
  schemaVersion: number;
  sqliteIntegrity: string;
  canonicalCount: number;
  symbolicCount: number;
  ftsCount: number;
  orphanSymbolicCount: number;
  staleDriftCount: number;
  issues: string[];
}
