import {
  estimateBpeTokens,
  renderOpaqueAntipatternBlock,
  renderStructuredSymbolicBlock,
} from './dsl.js';
import { DeterministicExtractor } from './extractors.js';
import { scrubPii, sha256Hex, tokenizeIndexTerms } from './hash.js';
import type {
  CanonicalRecord,
  ExtractedSummary,
  ExtractorAdapter,
  MemoryTier,
  RsymContextRef,
  RsymContextRequest,
  RsymContextResult,
  RsymExpandError,
  RsymExpandResult,
  RsymRefError,
  RsymReindexInput,
  RsymReindexResult,
  RsymStoreError,
  RsymStoreInput,
  RsymStoreResult,
  RsymUpdateCanonicalInput,
  RsymUpdateCanonicalResult,
  StorageAdapter,
  StorageIntegrityReport,
  SymbolicRecord,
  ValidationReport,
} from './types.js';

export interface RsymEngineOptions {
  /** Primary durable storage (e.g. SQLite + FTS5) or volatile RAM store. */
  storage: StorageAdapter;
  /**
   * Optional dedicated volatile RAM store for sensitive/biometric records when
   * `storage` is durable SQLite. Guarantees biometric data never touches disk.
   */
  volatileStorage?: StorageAdapter;
  extractor?: ExtractorAdapter;
}

const SENSITIVE_DOMAINS = new Set(['biometric', 'keystroke', 'pointer', 'ephemeral']);

export function validateSymbolicAgainstCanonical(
  symbolic: SymbolicRecord,
  canonical: CanonicalRecord
): ValidationReport {
  const liveSha = sha256Hex(canonical.canonicalText);
  const canonicalDigestMatch =
    symbolic.verifiedCanonicalSha256 === canonical.sha256 && canonical.sha256 === liveSha;

  const missingConstraints = canonical.constraints.filter(
    (c) => !symbolic.renderedBlock.includes(scrubPii(c).cleaned)
  );
  const constraintsPreserved = missingConstraints.length === 0;
  const sourceLinkPresent =
    symbolic.sourceId === canonical.sourceId &&
    symbolic.canonicalId === canonical.id &&
    symbolic.renderedBlock.includes(`SOURCE: ${canonical.sourceId}`);

  if (!canonicalDigestMatch) {
    return {
      valid: false,
      status: 'STALE_DRIFT',
      canonicalDigestMatch: false,
      constraintsPreserved,
      missingConstraints,
      sourceLinkPresent,
      notes: 'STALE_DRIFT: canonical SHA-256 changed since symbolic summary was derived; re-index required.',
    };
  }

  if (!constraintsPreserved) {
    return {
      valid: false,
      status: 'CONSTRAINT_LOSS',
      canonicalDigestMatch: true,
      constraintsPreserved: false,
      missingConstraints,
      sourceLinkPresent,
      notes: `CONSTRAINT_LOSS: missing constraint(s): ${missingConstraints.join('; ')}`,
    };
  }

  if (!sourceLinkPresent) {
    return {
      valid: false,
      status: 'BROKEN_LINK',
      canonicalDigestMatch: true,
      constraintsPreserved: true,
      missingConstraints: [],
      sourceLinkPresent: false,
      notes: 'BROKEN_LINK: symbolic record lacks canonical source provenance pointer.',
    };
  }

  return {
    valid: true,
    status: 'VERIFIED',
    canonicalDigestMatch: true,
    constraintsPreserved: true,
    missingConstraints: [],
    sourceLinkPresent: true,
    notes: 'Canonical SHA-256 verified; all constraints and source provenance intact.',
  };
}

export class RsymEngine {
  private readonly primaryStorage: StorageAdapter;
  private readonly volatileStorage: StorageAdapter | null;
  private readonly extractor: ExtractorAdapter;

  constructor(options: RsymEngineOptions) {
    this.primaryStorage = options.storage;
    this.volatileStorage = options.volatileStorage ?? null;
    this.extractor = options.extractor ?? new DeterministicExtractor();
  }

  /**
   * MCP Tool 3: `rsym_store`
   * Persists canonical text (scrubbing PII), enforces durable vs. volatile-RAM
   * storage tier isolation, derives the linked symbolic card, and validates SHA-256.
   */
  async store(input: RsymStoreInput): Promise<RsymStoreResult | RsymStoreError> {
    const title = input.title.trim();
    const project = input.project.trim().toUpperCase().replace(/\s+/g, '_');
    const sourceId = input.sourceId.trim();
    const rawCanonical = input.canonicalText.trim();
    const domain = (input.domain?.trim() || 'general').toLowerCase();

    if (!title || !project || !sourceId || rawCanonical.length < 16) {
      return {
        ok: false,
        error:
          'rsym_store requires title, project, sourceId, and canonicalText (>= 16 chars).',
      };
    }

    // Hard persistence boundary: sensitive/biometric records are ALWAYS forced to volatile RAM.
    const tier: MemoryTier =
      input.tier === 'volatile' || SENSITIVE_DOMAINS.has(domain) ? 'volatile' : 'durable';

    const targetStore = this.resolveStoreForTier(tier);
    if (!targetStore) {
      return {
        ok: false,
        error:
          `Persistence policy blocked write: record "${sourceId}" requires tier="${tier}" (domain="${domain}"), ` +
          `which is not permitted by storage adapter "${this.primaryStorage.kind}". Configure a volatileStorage adapter for sensitive data.`,
      };
    }

    const scrubbedCanonical = scrubPii(rawCanonical);
    const scrubbedTitle = scrubPii(title);
    const canonicalText = scrubbedCanonical.cleaned;
    const digest = sha256Hex(canonicalText);
    let piiRedactions = scrubbedCanonical.redactionCount + scrubbedTitle.redactionCount;

    const scrubList = (items: string[] | undefined): string[] | undefined => {
      if (!items) return undefined;
      const out: string[] = [];
      for (const item of items) {
        const s = scrubPii(item.trim());
        piiRedactions += s.redactionCount;
        if (s.cleaned) out.push(s.cleaned);
      }
      return out;
    };
    const scrubbedObservations = scrubList(input.observations);
    const scrubbedConstraints = scrubList(input.constraints);
    const scrubbedOpenTasks = scrubList(input.openTasks);

    const metadata: Record<string, string> = {};
    if (input.metadata) {
      for (const [k, v] of Object.entries(input.metadata)) {
        const cleanK = k.trim().toUpperCase();
        const scrubbedV = scrubPii(v.trim());
        piiRedactions += scrubbedV.redactionCount;
        if (cleanK && scrubbedV.cleaned) metadata[cleanK] = scrubbedV.cleaned;
      }
    }

    // Explicit upsert: re-storing an existing sourceId keeps its canonical/symbol IDs
    // instead of minting new ones (and cascade-wiping the linked card).
    const nowIso = new Date().toISOString();
    const existingSym = targetStore.findSymbolicByRef(sourceId);
    const existingCan = existingSym ? targetStore.getCanonicalById(existingSym.canonicalId) : null;
    let canonicalId: string;
    let symbolId: string;
    let createdAtIso: string;
    if (existingSym && existingCan && existingCan.sourceId === sourceId) {
      canonicalId = existingCan.id;
      symbolId = existingSym.symbolId;
      createdAtIso = existingCan.createdAtIso;
    } else {
      const seq = targetStore.nextSequence();
      const seqPad = String(seq).padStart(2, '0');
      canonicalId = `CAN_${project.slice(0, 10)}_${seqPad}`;
      symbolId = `SYM_${project.slice(0, 10)}_${seqPad}`;
      createdAtIso = nowIso;
    }

    const cleanedInput: RsymStoreInput = {
      title: scrubbedTitle.cleaned,
      project,
      sourceId,
      domain,
      tier,
      canonicalText,
      metadata,
      observations: scrubbedObservations,
      constraints: scrubbedConstraints,
      openTasks: scrubbedOpenTasks,
    };
    const extracted = await this.extractor.extract(cleanedInput, canonicalText);

    const canonical: CanonicalRecord = {
      id: canonicalId,
      sourceId,
      title: scrubbedTitle.cleaned,
      project,
      domain,
      tier,
      createdAtIso,
      updatedAtIso: nowIso,
      canonicalText,
      metadata,
      constraints: extracted.constraints,
      openTasks: extracted.openTasks,
      sha256: digest,
    };

    const symbolic = this.buildSymbolicRecord(canonical, symbolId, extracted);
    const validation = validateSymbolicAgainstCanonical(symbolic, canonical);
    if (!validation.valid) {
      return {
        ok: false,
        error: `Extraction invariant check failed before persistence: ${validation.notes}`,
      };
    }

    targetStore.savePair(canonical, symbolic);

    return {
      ok: true,
      canonical,
      symbolic,
      validation,
      piiRedactions,
      storedInTier: tier,
    };
  }

  /**
   * MCP Tool 4: `rsym_update_canonical`
   * Mutates canonical text in place (PII-scrubbed, new SHA-256) WITHOUT rewriting the
   * symbolic card, so the record surfaces as `STALE_DRIFT` until an explicit `rsym_reindex`.
   */
  updateCanonical(input: RsymUpdateCanonicalInput): RsymUpdateCanonicalResult | RsymRefError {
    const cleanRef = input.refId.trim();
    const rawText = input.canonicalText.trim();
    if (!cleanRef || rawText.length < 16) {
      return {
        ok: false,
        requestedRef: input.refId,
        error: 'rsym_update_canonical requires ref_id and canonical_text (>= 16 chars).',
      };
    }

    for (const store of this.getActiveStores()) {
      const symbolic = store.findSymbolicByRef(cleanRef);
      if (!symbolic) continue;

      const can = store.getCanonicalById(symbolic.canonicalId);
      if (!can) {
        return {
          ok: false,
          requestedRef: cleanRef,
          error: `Canonical record "${symbolic.canonicalId}" missing for symbol "${symbolic.symbolId}".`,
        };
      }

      const scrubbedText = scrubPii(rawText);
      let piiRedactions = scrubbedText.redactionCount;

      let nextTitle = can.title;
      if (input.title?.trim()) {
        const t = scrubPii(input.title.trim());
        piiRedactions += t.redactionCount;
        nextTitle = t.cleaned;
      }

      const scrubList = (items: string[]): string[] => {
        const out: string[] = [];
        for (const item of items) {
          const s = scrubPii(item.trim());
          piiRedactions += s.redactionCount;
          if (s.cleaned) out.push(s.cleaned);
        }
        return out;
      };

      const updated: CanonicalRecord = {
        ...can,
        title: nextTitle,
        updatedAtIso: new Date().toISOString(),
        canonicalText: scrubbedText.cleaned,
        constraints: input.constraints ? scrubList(input.constraints) : can.constraints,
        openTasks: input.openTasks ? scrubList(input.openTasks) : can.openTasks,
        sha256: sha256Hex(scrubbedText.cleaned),
      };

      store.updateCanonicalRecord(updated);
      const validation = validateSymbolicAgainstCanonical(symbolic, updated);
      return {
        ok: true,
        requestedRef: cleanRef,
        canonical: updated,
        symbolic,
        validation,
        piiRedactions,
        markedStale: validation.status === 'STALE_DRIFT',
      };
    }

    return {
      ok: false,
      requestedRef: cleanRef,
      error: `Reference "${cleanRef}" not found in RSYM memory.`,
    };
  }

  /**
   * MCP Tool 5: `rsym_reindex`
   * Explicitly re-derives the symbolic card from the authoritative canonical record,
   * re-verifies it, and clears `STALE_DRIFT`.
   */
  async reindex(input: RsymReindexInput): Promise<RsymReindexResult | RsymRefError> {
    const cleanRef = input.refId.trim();
    if (!cleanRef) {
      return {
        ok: false,
        requestedRef: input.refId,
        error: 'Provide a symbolId, canonicalId, or sourceId to reindex.',
      };
    }

    for (const store of this.getActiveStores()) {
      const symbolic = store.findSymbolicByRef(cleanRef);
      if (!symbolic) continue;

      const can = store.getCanonicalById(symbolic.canonicalId);
      if (!can) {
        return {
          ok: false,
          requestedRef: cleanRef,
          error: `Canonical record "${symbolic.canonicalId}" missing for symbol "${symbolic.symbolId}".`,
        };
      }

      const previousSha256 = symbolic.verifiedCanonicalSha256;
      const liveSha = sha256Hex(can.canonicalText);
      const scrubAll = (items: string[]): string[] => items.map((s) => scrubPii(s.trim()).cleaned);

      const reInput: RsymStoreInput = {
        title: can.title,
        project: can.project,
        sourceId: can.sourceId,
        domain: can.domain,
        tier: can.tier,
        canonicalText: can.canonicalText,
        metadata: can.metadata,
        observations: input.observations ? scrubAll(input.observations) : undefined,
        constraints: scrubAll(input.constraints ?? can.constraints),
        openTasks: scrubAll(input.openTasks ?? can.openTasks),
      };
      const extracted = await this.extractor.extract(reInput, can.canonicalText);

      const synced: CanonicalRecord = {
        ...can,
        updatedAtIso: new Date().toISOString(),
        constraints: extracted.constraints,
        openTasks: extracted.openTasks,
        sha256: liveSha,
      };
      const refreshed = this.buildSymbolicRecord(synced, symbolic.symbolId, extracted);
      const validation = validateSymbolicAgainstCanonical(refreshed, synced);
      if (!validation.valid) {
        return {
          ok: false,
          requestedRef: cleanRef,
          error: `Reindex failed invariant verification: ${validation.notes}`,
        };
      }

      store.savePair(synced, refreshed);
      return {
        ok: true,
        requestedRef: cleanRef,
        canonical: synced,
        symbolic: refreshed,
        validation,
        previousSha256,
        newSha256: liveSha,
      };
    }

    return {
      ok: false,
      requestedRef: cleanRef,
      error: `Reference "${cleanRef}" not found in RSYM memory.`,
    };
  }

  /** Per-storage integrity reports (primary first, then the dedicated volatile store if any). */
  checkIntegrity(): StorageIntegrityReport[] {
    return this.getActiveStores().map((s) => s.checkIntegrity());
  }

  private buildSymbolicRecord(
    canonical: CanonicalRecord,
    symbolId: string,
    extracted: ExtractedSummary
  ): SymbolicRecord {
    const headerFields: Array<{ key: string; value: string }> = [
      { key: 'PROJECT', value: canonical.project },
      ...Object.entries(canonical.metadata).map(([key, value]) => ({ key, value })),
    ];

    const renderedBlock = renderStructuredSymbolicBlock({
      symbolId,
      headerFields,
      observations: extracted.observations,
      constraints: extracted.constraints,
      openTasks: extracted.openTasks,
      sourceId: canonical.sourceId,
      includeConstraints: true,
    });

    const indexTerms = tokenizeIndexTerms(
      [
        canonical.project,
        canonical.sourceId,
        canonical.title,
        canonical.domain,
        ...Object.values(canonical.metadata),
        ...extracted.observations,
        ...extracted.constraints,
        ...extracted.openTasks,
        canonical.canonicalText,
      ].join(' ')
    );

    return {
      symbolId,
      canonicalId: canonical.id,
      sourceId: canonical.sourceId,
      project: canonical.project,
      tier: canonical.tier,
      headerFields,
      observations: extracted.observations,
      constraints: extracted.constraints,
      openTasks: extracted.openTasks,
      renderedBlock,
      verifiedCanonicalSha256: canonical.sha256,
      indexTerms,
      derivedBy: extracted.derivedBy,
    };
  }

  /**
   * MCP Tool 1: `rsym_context`
   * Retrieves compact symbolic context within `maxTokens`, flags any `STALE_DRIFT`,
   * supports 1-hop `autoExpandIfUnderTokens` mitigation for small single-match queries,
   * and returns exact token reduction + constraint retention telemetry.
   */
  context(request: RsymContextRequest): RsymContextResult {
    const query = request.query.trim();
    const maxTokens = Math.max(60, request.maxTokens ?? 400);
    const includeConstraints = request.includeConstraints ?? true;
    const compressionStyle = request.compressionStyle ?? 'structured';
    const autoExpandThreshold = request.autoExpandIfUnderTokens ?? 0;

    const allStores = this.getActiveStores();

    const ranked = allStores
      .flatMap((store) => store.searchSymbolic(query, 24).map((item) => ({ ...item, store })))
      .sort((a, b) => b.score - a.score);

    // Load canonical records only for ranked candidates (never the whole corpus),
    // from the store that holds the card.
    const canonicalById = new Map<string, CanonicalRecord>();
    const seen = new Set<string>();
    const scored = ranked.filter((item) => {
      // Deduplicate by symbolId across primary + volatile stores
      if (seen.has(item.symbolic.symbolId)) return false;
      seen.add(item.symbolic.symbolId);
      const canId = item.symbolic.canonicalId;
      if (!canonicalById.has(canId)) {
        const can = item.store.getCanonicalById(canId);
        if (!can) return false; // orphan card: skip, as before
        canonicalById.set(canId, can);
      }
      return true;
    });

    const selectedBlocks: string[] = [];
    const symbolRefs: RsymContextRef[] = [];
    let runningTokens = 0;
    let totalConstraints = 0;
    let preservedConstraints = 0;
    let staleDriftCount = 0;
    let autoExpandedCount = 0;

    for (const item of scored) {
      const can = canonicalById.get(item.symbolic.canonicalId);
      if (!can) continue;

      const validation = validateSymbolicAgainstCanonical(item.symbolic, can);
      if (validation.status === 'STALE_DRIFT') {
        staleDriftCount += 1;
      }

      const driftWarning =
        validation.status === 'STALE_DRIFT'
          ? 'STALE_DRIFT detected — canonical record modified; call rsym_expand for authoritative text.'
          : null;

      // Two-hop mitigation: if this is the top-1 single match and canonical text fits under threshold.
      // Tokenize the full canonical text only when auto-expansion is actually possible.
      const autoExpandEligible =
        autoExpandThreshold > 0 && scored.length === 1 && compressionStyle === 'structured';
      const canTokens = autoExpandEligible ? estimateBpeTokens(can.canonicalText).tokens : Infinity;
      const shouldAutoExpand =
        autoExpandEligible && canTokens <= autoExpandThreshold && canTokens + 40 <= maxTokens;

      const block = shouldAutoExpand
        ? [
            renderStructuredSymbolicBlock({
              symbolId: item.symbolic.symbolId,
              headerFields: item.symbolic.headerFields,
              observations: item.symbolic.observations,
              constraints: item.symbolic.constraints,
              openTasks: item.symbolic.openTasks,
              sourceId: item.symbolic.sourceId,
              includeConstraints,
              driftWarning,
            }),
            `AUTO_EXPANDED_CANONICAL (${can.id}):`,
            can.canonicalText,
          ].join('\n')
        : compressionStyle === 'opaque'
          ? renderOpaqueAntipatternBlock(item.symbolic)
          : renderStructuredSymbolicBlock({
              symbolId: item.symbolic.symbolId,
              headerFields: item.symbolic.headerFields,
              observations: item.symbolic.observations,
              constraints: item.symbolic.constraints,
              openTasks: item.symbolic.openTasks,
              sourceId: item.symbolic.sourceId,
              includeConstraints,
              driftWarning,
            });

      const blockTokens = estimateBpeTokens(block).tokens;
      if (selectedBlocks.length > 0 && runningTokens + blockTokens > maxTokens) {
        continue;
      }

      if (shouldAutoExpand) {
        autoExpandedCount += 1;
      }

      selectedBlocks.push(block);
      symbolRefs.push({
        symbolId: item.symbolic.symbolId,
        canonicalId: can.id,
        sourceId: can.sourceId,
        project: item.symbolic.project,
        tier: can.tier,
        score: item.score,
        autoExpanded: shouldAutoExpand,
        validation,
      });
      runningTokens += blockTokens;

      for (const c of can.constraints) {
        totalConstraints += 1;
        if (block.includes(c)) {
          preservedConstraints += 1;
        }
      }
    }

    const contextPayload =
      selectedBlocks.length > 0
        ? selectedBlocks.join('\n\n---\n\n')
        : `# RSYM_CONTEXT_EMPTY\nQUERY: ${query || '(empty)'}\nMATCHED: 0 records`;

    const fullCanonicalPayload =
      selectedBlocks.length > 0
        ? [...new Set(symbolRefs.map((r) => r.canonicalId))]
            .map((id) => canonicalById.get(id)!)
            .map((c) => `=== CANONICAL ${c.id} (${c.sourceId}) ===\n${c.canonicalText}`)
            .join('\n\n')
        : '';

    const canonicalTokens = estimateBpeTokens(fullCanonicalPayload);
    const symbolicTokens = estimateBpeTokens(contextPayload);
    const tokensSaved = Math.max(0, canonicalTokens.tokens - symbolicTokens.tokens);
    const reductionPct =
      canonicalTokens.tokens > 0
        ? Number(((tokensSaved / canonicalTokens.tokens) * 100).toFixed(1))
        : 0;
    const constraintRetentionPct =
      totalConstraints > 0 ? Math.round((preservedConstraints / totalConstraints) * 100) : 100;

    return {
      query,
      matchedCount: symbolRefs.length,
      totalRecords: allStores.reduce((sum, s) => sum + s.countCanonical(), 0),
      symbolRefs,
      contextPayload,
      canonicalTokens,
      symbolicTokens,
      tokensSaved,
      reductionPct,
      constraintRetentionPct,
      staleDriftCount,
      autoExpandedCount,
    };
  }

  /**
   * MCP Tool 2: `rsym_expand`
   * Recovers full verbatim canonical evidence + live SHA-256 validation proof.
   */
  expand(refId: string): RsymExpandResult | RsymExpandError {
    const cleanRef = refId.trim();
    if (!cleanRef) {
      return {
        ok: false,
        requestedRef: refId,
        error: 'Provide a symbolId (e.g. SYM_ENOKI_01) or sourceId (e.g. dataset_001).',
      };
    }

    for (const store of this.getActiveStores()) {
      const symbolic = store.findSymbolicByRef(cleanRef);
      if (!symbolic) continue;

      const canonical = store.getCanonicalById(symbolic.canonicalId);
      if (!canonical) {
        return {
          ok: false,
          requestedRef: cleanRef,
          error: `Canonical record "${symbolic.canonicalId}" missing for symbol "${symbolic.symbolId}".`,
        };
      }

      const validation = validateSymbolicAgainstCanonical(symbolic, canonical);
      return {
        ok: true,
        requestedRef: cleanRef,
        canonical,
        symbolic,
        validation,
        expandedTokens: estimateBpeTokens(canonical.canonicalText),
      };
    }

    return {
      ok: false,
      requestedRef: cleanRef,
      error: `Reference "${cleanRef}" not found in RSYM memory.`,
    };
  }

  purgeVolatileMemory(): void {
    this.primaryStorage.purgeVolatile();
    this.volatileStorage?.purgeVolatile();
  }

  private resolveStoreForTier(tier: MemoryTier): StorageAdapter | null {
    if (tier === 'volatile') {
      if (this.volatileStorage?.allowsVolatile) return this.volatileStorage;
      if (this.primaryStorage.allowsVolatile) return this.primaryStorage;
      return null;
    }
    return this.primaryStorage.allowsDurable ? this.primaryStorage : null;
  }

  private getActiveStores(): StorageAdapter[] {
    return this.volatileStorage && this.volatileStorage !== this.primaryStorage
      ? [this.primaryStorage, this.volatileStorage]
      : [this.primaryStorage];
  }
}
