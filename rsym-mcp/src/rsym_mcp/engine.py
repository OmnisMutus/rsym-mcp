"""Core RsymEngine implementing the 5 progressive-disclosure memory operations & invariants."""

from __future__ import annotations

from datetime import datetime, timezone

from .dsl import (
    OMITTED_CONSTRAINTS_KEY,
    estimate_bpe_tokens,
    omitted_constraints_field,
    render_opaque_antipattern_block,
    render_structured_symbolic_block,
    stored_omitted_constraints,
)
from .extractors import CODE_DOMAIN, EXTRACTOR_VERSION, DeterministicExtractor, count_omitted_constraints
from .hashing import scrub_pii, sha256_hex, tokenize_index_terms, tokenize_query_terms
from .types import (
    EVIDENCE_CLASSES,
    CanonicalRecord,
    ExtractedSummary,
    ExtractorAdapter,
    MemoryTier,
    RsymContextRef,
    RsymContextRequest,
    RsymContextResult,
    RsymExpandResult,
    RsymReindexInput,
    RsymReindexResult,
    RsymStoreInput,
    RsymStoreResult,
    RsymUpdateCanonicalInput,
    RsymUpdateCanonicalResult,
    SourceFile,
    UsageRow,
    StorageAdapter,
    StorageIntegrityReport,
    SymbolicRecord,
    ValidationReport,
)

SENSITIVE_DOMAINS = frozenset({"biometric", "keystroke", "pointer", "ephemeral"})


CARD_SEPARATOR = "\n\n---\n\n"
MAX_MORE_MATCHES = 6  # one-line references after the cards, budget permitting
SEARCH_DEPTH = 24  # cards ranked per search
MAX_ALSO = 5  # alternative wordings used per call
QUERY_WEIGHT = 2.0  # the question itself counts as much as two alternative wordings
RANK_OFFSET = 10  # reciprocal-rank fusion: a card at rank r (from 0) adds weight / (RANK_OFFSET + r)


def _project_key(label: str | None) -> str | None:
    """The stored form of a project label ("my repo" -> "MY_REPO"); None when there is no label."""
    return "_".join(label.strip().upper().split()) or None if label else None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _omitted_from_source(canonical: CanonicalRecord, kept: list[str]) -> int:
    return count_omitted_constraints(
        canonical.canonical_text, kept, prose=canonical.domain.lower() != CODE_DOMAIN
    )


def card_omitted_constraints(symbolic: SymbolicRecord, canonical: CanonicalRecord) -> int:
    """How many constraints in the source text are not on this card.

    Cards from the current extractor carry the count. It is measured again when the card is from an
    older extractor or the source text has changed since.
    """
    if symbolic.derived_by.endswith(EXTRACTOR_VERSION) and symbolic.verified_canonical_sha256 == canonical.sha256:
        return stored_omitted_constraints(symbolic.header_fields)
    return _omitted_from_source(canonical, symbolic.constraints)


def validate_symbolic_against_canonical(
    symbolic: SymbolicRecord, canonical: CanonicalRecord
) -> ValidationReport:
    """Verify SHA-256 parity, exact verbatim constraint retention (post-PII-scrub), and provenance linkage."""
    live_sha = sha256_hex(canonical.canonical_text)
    digest_match = (
        symbolic.verified_canonical_sha256 == canonical.sha256 and canonical.sha256 == live_sha
    )

    missing_constraints = [
        c for c in canonical.constraints if scrub_pii(c)[0] not in symbolic.rendered_block
    ]
    constraints_preserved = len(missing_constraints) == 0

    source_link_present = (
        symbolic.source_id == canonical.source_id
        and symbolic.canonical_id == canonical.id
        and f"SOURCE: {canonical.source_id}" in symbolic.rendered_block
    )

    if not digest_match:
        return ValidationReport(
            valid=False,
            status="STALE_DRIFT",
            canonical_digest_match=False,
            constraints_preserved=constraints_preserved,
            missing_constraints=missing_constraints,
            source_link_present=source_link_present,
            notes="STALE_DRIFT: canonical SHA-256 changed since symbolic summary was derived; explicit rsym_reindex required.",
        )

    if not constraints_preserved:
        return ValidationReport(
            valid=False,
            status="CONSTRAINT_LOSS",
            canonical_digest_match=True,
            constraints_preserved=False,
            missing_constraints=missing_constraints,
            source_link_present=source_link_present,
            notes=f"CONSTRAINT_LOSS: missing verbatim constraint(s): {'; '.join(missing_constraints)}",
        )

    if not source_link_present:
        return ValidationReport(
            valid=False,
            status="BROKEN_LINK",
            canonical_digest_match=True,
            constraints_preserved=True,
            missing_constraints=[],
            source_link_present=False,
            notes="BROKEN_LINK: symbolic record lacks canonical source provenance pointer.",
        )

    return ValidationReport(
        valid=True,
        status="VERIFIED",
        canonical_digest_match=True,
        constraints_preserved=True,
        missing_constraints=[],
        source_link_present=True,
        notes="Canonical SHA-256 verified; all recorded constraints preserved verbatim and provenance intact.",
    )


class RsymEngine:
    """Model-independent progressive-disclosure memory engine."""

    def __init__(
        self,
        storage: StorageAdapter,
        volatile_storage: StorageAdapter | None = None,
        extractor: ExtractorAdapter | None = None,
    ) -> None:
        self._primary_storage = storage
        self._volatile_storage = volatile_storage
        self._extractor: ExtractorAdapter = extractor or DeterministicExtractor()
        # rsym_ingest reads server-side paths; transports exposed beyond stdio may switch it off.
        self.allow_path_ingest = True
        # Name the connected MCP client gave in `initialize` (stdio only: one client per server).
        self.client_name = ""

    @property
    def extractor_name(self) -> str:
        return self._extractor.name

    @property
    def primary_storage(self) -> StorageAdapter:
        return self._primary_storage

    def upsert_source_files(self, rows: list[SourceFile]) -> None:
        self._primary_storage.upsert_source_files(rows)

    def list_source_files(self, project: str | None = None) -> list[SourceFile]:
        return self._primary_storage.list_source_files(project)

    def delete_source_files(self, project: str, rel_paths: list[str]) -> int:
        return self._primary_storage.delete_source_files(project, rel_paths)

    def append_usage(self, row: UsageRow) -> None:
        self._primary_storage.append_usage(row)

    def list_usage(self, since_iso: str | None = None) -> list[UsageRow]:
        return self._primary_storage.list_usage(since_iso)

    def store(self, inp: RsymStoreInput) -> RsymStoreResult:
        """MCP tool `rsym_store`: PII-scrub, enforce durable/volatile boundary, auto-extract constraints & verify."""
        title = inp.title.strip()
        project = "_".join(inp.project.strip().upper().split())
        source_id = inp.source_id.strip()
        raw_canonical = inp.canonical_text.strip()
        domain = (inp.domain.strip() or "general").lower()

        evidence = (inp.evidence or "").strip().lower() or None
        if evidence is not None and evidence not in EVIDENCE_CLASSES:
            return RsymStoreResult(
                ok=False,
                error=f"evidence must be one of {', '.join(EVIDENCE_CLASSES)} (got {inp.evidence!r}).",
            )

        if not title or not project or not source_id or len(raw_canonical) < 16:
            return RsymStoreResult(
                ok=False,
                error="rsym_store requires title, project, source_id, and canonical_text (>= 16 chars).",
            )

        tier: MemoryTier = (
            "volatile" if (inp.tier == "volatile" or domain in SENSITIVE_DOMAINS) else "durable"
        )
        target_store = self._resolve_store_for_tier(tier)
        if target_store is None:
            return RsymStoreResult(
                ok=False,
                error=(
                    f'Persistence policy blocked write: record "{source_id}" requires tier="{tier}" '
                    f'(domain="{domain}"), which is not permitted by storage adapter "{self._primary_storage.kind}". '
                    "Configure a volatile_storage adapter for sensitive data."
                ),
            )

        canonical_text, pii_count = scrub_pii(raw_canonical)
        clean_title, title_pii = scrub_pii(title)
        pii_count += title_pii

        scrubbed_constraints: list[str] = []
        for c in inp.constraints or []:
            cl, n = scrub_pii(c.strip())
            pii_count += n
            if cl:
                scrubbed_constraints.append(cl)

        scrubbed_obs: list[str] | None = None
        if inp.observations is not None:
            scrubbed_obs = []
            for o in inp.observations:
                cl, n = scrub_pii(o.strip())
                pii_count += n
                if cl:
                    scrubbed_obs.append(cl)

        scrubbed_tasks: list[str] | None = None
        if inp.open_tasks is not None:
            scrubbed_tasks = []
            for t in inp.open_tasks:
                cl, n = scrub_pii(t.strip())
                pii_count += n
                if cl:
                    scrubbed_tasks.append(cl)

        metadata: dict[str, str] = {}
        for k, v in (inp.metadata or {}).items():
            ck = k.strip().upper()
            cv, n = scrub_pii(v.strip())
            pii_count += n
            if ck and cv:
                metadata[ck] = cv
        if evidence is not None:
            metadata["EVIDENCE"] = evidence

        existing_sym = target_store.find_symbolic_by_ref(source_id)
        existing_can = (
            target_store.get_canonical_by_id(existing_sym.canonical_id)
            if existing_sym is not None
            else None
        )
        now_iso = _utc_now_iso()
        if existing_can is not None and existing_sym is not None and existing_can.source_id == source_id:
            canonical_id = existing_can.id
            symbol_id = existing_sym.symbol_id
            created_at_iso = existing_can.created_at_iso
        else:
            seq = target_store.next_sequence()
            seq_pad = f"{seq:02d}"
            canonical_id = f"CAN_{project[:10]}_{seq_pad}"
            symbol_id = f"SYM_{project[:10]}_{seq_pad}"
            created_at_iso = now_iso

        cleaned_input = RsymStoreInput(
            title=clean_title,
            project=project,
            source_id=source_id,
            domain=domain,
            tier=tier,
            canonical_text=canonical_text,
            metadata=metadata,
            observations=scrubbed_obs,
            constraints=scrubbed_constraints,
            open_tasks=scrubbed_tasks,
        )
        extracted = self._extractor.extract(cleaned_input, canonical_text)
        digest = sha256_hex(canonical_text)

        canonical = CanonicalRecord(
            id=canonical_id,
            source_id=source_id,
            title=clean_title,
            project=project,
            domain=domain,
            tier=tier,
            created_at_iso=created_at_iso,
            updated_at_iso=now_iso,
            canonical_text=canonical_text,
            metadata=metadata,
            constraints=extracted.constraints,
            open_tasks=extracted.open_tasks,
            sha256=digest,
        )
        symbolic = self._build_symbolic_record(canonical, symbol_id, extracted)
        validation = validate_symbolic_against_canonical(symbolic, canonical)
        if not validation.valid:
            return RsymStoreResult(
                ok=False,
                error=f"Extraction invariant check failed before persistence: {validation.notes}",
            )

        target_store.save_pair(canonical, symbolic)
        return RsymStoreResult(
            ok=True,
            canonical=canonical,
            symbolic=symbolic,
            validation=validation,
            pii_redactions=pii_count,
            stored_in_tier=tier,
        )

    def update_canonical(self, inp: RsymUpdateCanonicalInput) -> RsymUpdateCanonicalResult:
        """MCP tool `rsym_update_canonical`: mutate canonical text without touching symbolic card (marks STALE_DRIFT)."""
        clean_ref = inp.ref_id.strip()
        raw_text = inp.canonical_text.strip()
        if not clean_ref or len(raw_text) < 16:
            return RsymUpdateCanonicalResult(
                ok=False,
                requested_ref=inp.ref_id,
                error="rsym_update_canonical requires ref_id and canonical_text (>= 16 chars).",
            )

        for store in self._get_active_stores():
            sym = store.find_symbolic_by_ref(clean_ref)
            if sym is None:
                continue
            can = store.get_canonical_by_id(sym.canonical_id)
            if can is None:
                return RsymUpdateCanonicalResult(
                    ok=False,
                    requested_ref=clean_ref,
                    error=f'Canonical record "{sym.canonical_id}" missing for symbol "{sym.symbol_id}".',
                )

            cleaned_text, pii_count = scrub_pii(raw_text)
            next_title = can.title
            if inp.title:
                next_title, tn = scrub_pii(inp.title.strip())
                pii_count += tn

            next_constraints = can.constraints
            if inp.constraints is not None:
                next_constraints = []
                for c in inp.constraints:
                    cl, n = scrub_pii(c.strip())
                    pii_count += n
                    if cl:
                        next_constraints.append(cl)

            next_tasks = can.open_tasks
            if inp.open_tasks is not None:
                next_tasks = []
                for t in inp.open_tasks:
                    cl, n = scrub_pii(t.strip())
                    pii_count += n
                    if cl:
                        next_tasks.append(cl)

            updated = CanonicalRecord(
                id=can.id,
                source_id=can.source_id,
                title=next_title,
                project=can.project,
                domain=can.domain,
                tier=can.tier,
                created_at_iso=can.created_at_iso,
                updated_at_iso=_utc_now_iso(),
                canonical_text=cleaned_text,
                metadata=can.metadata,
                constraints=next_constraints,
                open_tasks=next_tasks,
                sha256=sha256_hex(cleaned_text),
            )
            store.update_canonical_record(updated)
            validation = validate_symbolic_against_canonical(sym, updated)
            return RsymUpdateCanonicalResult(
                ok=True,
                requested_ref=clean_ref,
                canonical=updated,
                symbolic=sym,
                validation=validation,
                pii_redactions=pii_count,
                marked_stale=(validation.status == "STALE_DRIFT"),
            )

        return RsymUpdateCanonicalResult(
            ok=False,
            requested_ref=clean_ref,
            error=f'Reference "{clean_ref}" not found in RSYM memory.',
        )

    def reindex(self, inp: RsymReindexInput) -> RsymReindexResult:
        """MCP tool `rsym_reindex`: explicitly refresh symbolic card from canonical text & clear STALE_DRIFT."""
        clean_ref = inp.ref_id.strip()
        if not clean_ref:
            return RsymReindexResult(
                ok=False,
                requested_ref=inp.ref_id,
                error="Provide a symbol_id, canonical_id, or source_id to reindex.",
            )

        for store in self._get_active_stores():
            sym = store.find_symbolic_by_ref(clean_ref)
            if sym is None:
                continue
            can = store.get_canonical_by_id(sym.canonical_id)
            if can is None:
                return RsymReindexResult(
                    ok=False,
                    requested_ref=clean_ref,
                    error=f'Canonical record "{sym.canonical_id}" missing for symbol "{sym.symbol_id}".',
                )

            prev_sha = sym.verified_canonical_sha256
            live_sha = sha256_hex(can.canonical_text)
            re_input = RsymStoreInput(
                title=can.title,
                project=can.project,
                source_id=can.source_id,
                domain=can.domain,
                tier=can.tier,
                canonical_text=can.canonical_text,
                metadata=can.metadata,
                observations=[scrub_pii(o.strip())[0] for o in inp.observations]
                if inp.observations is not None
                else None,
                constraints=[
                    scrub_pii(c.strip())[0]
                    for c in (inp.constraints if inp.constraints is not None else can.constraints)
                ],
                open_tasks=[
                    scrub_pii(t.strip())[0]
                    for t in (inp.open_tasks if inp.open_tasks is not None else can.open_tasks)
                ],
            )
            extracted = self._extractor.extract(re_input, can.canonical_text)
            synced = CanonicalRecord(
                id=can.id,
                source_id=can.source_id,
                title=can.title,
                project=can.project,
                domain=can.domain,
                tier=can.tier,
                created_at_iso=can.created_at_iso,
                updated_at_iso=_utc_now_iso(),
                canonical_text=can.canonical_text,
                metadata=can.metadata,
                constraints=extracted.constraints,
                open_tasks=extracted.open_tasks,
                sha256=live_sha,
            )
            refreshed = self._build_symbolic_record(synced, sym.symbol_id, extracted)
            validation = validate_symbolic_against_canonical(refreshed, synced)
            if not validation.valid:
                return RsymReindexResult(
                    ok=False,
                    requested_ref=clean_ref,
                    error=f"Reindex failed invariant verification: {validation.notes}",
                )

            store.save_pair(synced, refreshed)
            return RsymReindexResult(
                ok=True,
                requested_ref=clean_ref,
                canonical=synced,
                symbolic=refreshed,
                validation=validation,
                previous_sha256=prev_sha,
                new_sha256=live_sha,
            )

        return RsymReindexResult(
            ok=False,
            requested_ref=clean_ref,
            error=f'Reference "{clean_ref}" not found in RSYM memory.',
        )

    def context(self, request: RsymContextRequest) -> RsymContextResult:
        """MCP tool `rsym_context`: retrieve compact verified symbolic cards within max_tokens."""
        query = request.query.strip()
        max_tokens = max(60, request.max_tokens)
        include_constraints = request.include_constraints
        compression_style = request.compression_style
        auto_expand_threshold = request.auto_expand_if_under_tokens

        stores = self._get_active_stores()
        total_records = sum(s.count_canonical() for s in stores)
        project = _project_key(request.project)

        ranked = self._ranked_cards(query, request.also or [], project)

        # Load source text only for the ranked cards, each from the store its card is in.
        seen: set[str] = set()
        scored: list[tuple[SymbolicRecord, CanonicalRecord, float]] = []
        for s, sym, score in ranked:
            if sym.symbol_id in seen:
                continue
            ranked_can = s.get_canonical_by_id(sym.canonical_id)
            if ranked_can is None:
                continue
            seen.add(sym.symbol_id)
            scored.append((sym, ranked_can, score))

        selected_blocks: list[str] = []
        symbol_refs: list[RsymContextRef] = []
        returned_canonical: list[CanonicalRecord] = []
        total_constraints = 0
        preserved_constraints = 0
        omitted_constraints = 0
        stale_drift_count = 0
        auto_expanded_count = 0
        shown_text: dict[tuple[tuple[str, ...], tuple[str, ...]], str] = {}  # card text -> symbol_id shown
        more: list[tuple[SymbolicRecord, CanonicalRecord, float, str]] = []  # rank order, with a note

        for sym, can, score in scored:
            text_key = (tuple(sym.observations), tuple(sym.constraints))
            if (sym.observations or sym.constraints) and text_key in shown_text:
                # The same file ingested under two projects: name it instead of repeating the card.
                more.append((sym, can, score, f"same text as {shown_text[text_key]}"))
                continue
            validation = validate_symbolic_against_canonical(sym, can)
            # A line shown under CONSTRAINT need not be repeated under OBSERVATIONS.
            shown_constraints = set(sym.constraints) if include_constraints else set()
            observations = [o for o in sym.observations if o not in shown_constraints]
            if validation.status == "STALE_DRIFT":
                stale_drift_count += 1

            drift_warning = (
                "STALE_DRIFT detected — canonical record modified; call rsym_expand for authoritative text or rsym_reindex to refresh."
                if validation.status == "STALE_DRIFT"
                else (None if validation.valid else validation.notes)
            )

            omitted = card_omitted_constraints(sym, can)
            should_auto_expand = False
            if auto_expand_threshold > 0 and len(scored) == 1 and compression_style == "structured":
                can_tokens = estimate_bpe_tokens(can.canonical_text).tokens
                should_auto_expand = can_tokens <= auto_expand_threshold and can_tokens + 40 <= max_tokens

            if should_auto_expand:
                block = "\n".join(
                    [
                        render_structured_symbolic_block(
                            symbol_id=sym.symbol_id,
                            header_fields=sym.header_fields,
                            observations=observations,
                            constraints=sym.constraints,
                            open_tasks=sym.open_tasks,
                            source_id=sym.source_id,
                            include_constraints=include_constraints,
                            drift_warning=drift_warning,
                            omitted_constraints=0,  # the full text follows
                        ),
                        f"AUTO_EXPANDED_CANONICAL ({can.id}):",
                        can.canonical_text,
                    ]
                )
            elif compression_style == "opaque":
                block = render_opaque_antipattern_block(sym)
            else:
                block = render_structured_symbolic_block(
                    symbol_id=sym.symbol_id,
                    header_fields=sym.header_fields,
                    observations=observations,
                    constraints=sym.constraints,
                    open_tasks=sym.open_tasks,
                    source_id=sym.source_id,
                    include_constraints=include_constraints,
                    drift_warning=drift_warning,
                    omitted_constraints=omitted,
                )

            # Measured on the joined answer: the separators between cards count too.
            if selected_blocks and estimate_bpe_tokens(CARD_SEPARATOR.join([*selected_blocks, block])).tokens > max_tokens:
                more.append((sym, can, score, ""))
                continue

            if should_auto_expand:
                auto_expanded_count += 1

            shown_text[text_key] = sym.symbol_id
            selected_blocks.append(block)
            returned_canonical.append(can)
            symbol_refs.append(
                RsymContextRef(
                    symbol_id=sym.symbol_id,
                    canonical_id=can.id,
                    source_id=can.source_id,
                    project=sym.project,
                    tier=can.tier,
                    score=score,
                    auto_expanded=should_auto_expand,
                    validation=validation,
                    evidence=can.metadata.get("EVIDENCE"),
                )
            )

            for c in can.constraints:
                total_constraints += 1
                if c in block:
                    preserved_constraints += 1
            total_constraints += omitted
            if should_auto_expand:
                preserved_constraints += omitted
            else:
                omitted_constraints += omitted

        # Budget left after the cards: name further matches on one line each, so an answer
        # with room for two cards can still point at the right file.
        more_refs: list[RsymContextRef] = []
        if selected_blocks and more:
            header = "MORE MATCHES (rsym_expand to read):"
            used = estimate_bpe_tokens(CARD_SEPARATOR.join([*selected_blocks, header])).tokens
            lines: list[str] = []
            for sym, can, score, note in more:
                if len(lines) >= MAX_MORE_MATCHES:
                    break
                line = f"  {sym.symbol_id}  {can.source_id}" + (f"  ({note})" if note else "")
                line_tokens = estimate_bpe_tokens(line).tokens
                if used + line_tokens > max_tokens:
                    continue
                used += line_tokens
                lines.append(line)
                more_refs.append(
                    RsymContextRef(
                        symbol_id=sym.symbol_id,
                        canonical_id=can.id,
                        source_id=can.source_id,
                        project=sym.project,
                        tier=can.tier,
                        score=score,
                        auto_expanded=False,
                        validation=validate_symbolic_against_canonical(sym, can),
                        evidence=can.metadata.get("EVIDENCE"),
                        note=note,
                    )
                )
            # Token estimates of parts don't add up exactly; trim until the whole answer fits.
            while lines and estimate_bpe_tokens(CARD_SEPARATOR.join([*selected_blocks, header, *lines])).tokens > max_tokens:
                lines.pop()
                more_refs.pop()
            if lines:
                selected_blocks.append("\n".join([header, *lines]))

        if selected_blocks:
            context_payload = CARD_SEPARATOR.join(selected_blocks)
        else:
            context_payload = f"# RSYM_CONTEXT_EMPTY\nQUERY: {query or '(empty)'}\nMATCHED: 0 records"
            if project is not None:
                known = any(s.count_canonical(project) for s in stores)
                context_payload += f"\nPROJECT: {project}" + (
                    " (retry without project to search all of memory)"
                    if known
                    else " is not in memory; rsym_projects lists the projects that are"
                )
        # Baseline = source text of the records actually returned in this answer
        # (what the agent would have read by opening those records), NOT all memory.
        full_canonical_payload = (
            "\n\n".join(f"=== CANONICAL {c.id} ({c.source_id}) ===\n{c.canonical_text}" for c in returned_canonical)
            if selected_blocks
            else ""
        )

        canonical_tokens = estimate_bpe_tokens(full_canonical_payload)
        symbolic_tokens = estimate_bpe_tokens(context_payload)
        tokens_saved = max(0, canonical_tokens.tokens - symbolic_tokens.tokens)
        reduction_pct = (
            round((tokens_saved / canonical_tokens.tokens) * 100, 1)
            if canonical_tokens.tokens > 0
            else 0.0
        )
        constraint_retention_pct = (
            preserved_constraints * 100 // total_constraints  # floor: 100 only when nothing is missing
            if total_constraints > 0
            else 100
        )

        return RsymContextResult(
            query=query,
            matched_count=len(symbol_refs),
            total_records=total_records,
            symbol_refs=symbol_refs,
            context_payload=context_payload,
            canonical_tokens=canonical_tokens,
            symbolic_tokens=symbolic_tokens,
            tokens_saved=tokens_saved,
            reduction_pct=reduction_pct,
            constraint_retention_pct=constraint_retention_pct,
            constraints_omitted=omitted_constraints,
            stale_drift_count=stale_drift_count,
            auto_expanded_count=auto_expanded_count,
            more_refs=more_refs,
        )

    def _ranked_cards(
        self, query: str, also: list[str], project: str | None
    ) -> list[tuple[StorageAdapter, SymbolicRecord, float]]:
        """Cards for the query, best first; with other wordings, the rankings are merged by rank."""

        def search(text: str) -> list[tuple[StorageAdapter, SymbolicRecord, float]]:
            hits = [
                (s, sym, score)
                for s in self._get_active_stores()
                for sym, score in s.search_symbolic(text, SEARCH_DEPTH, project=project)
            ]
            return sorted(hits, key=lambda hit: hit[2], reverse=True)

        wordings: list[str] = []
        for text in (a.strip() for a in also):
            # A wording with no searchable words would match everything.
            if tokenize_query_terms(text) and text.lower() != query.lower() and text not in wordings:
                wordings.append(text)
        if not wordings:
            return search(query)

        first = search(query) if tokenize_query_terms(query) else []
        fused: dict[str, float] = {}
        cards: dict[str, tuple[StorageAdapter, SymbolicRecord]] = {}
        for weight, hits in [(QUERY_WEIGHT, first), *((1.0, search(w)) for w in wordings[:MAX_ALSO])]:
            for rank, (s, sym, _score) in enumerate(hits):
                fused[sym.symbol_id] = fused.get(sym.symbol_id, 0.0) + weight / (RANK_OFFSET + rank)
                cards.setdefault(sym.symbol_id, (s, sym))
        best = sorted(fused, key=lambda sid: fused[sid], reverse=True)[:SEARCH_DEPTH]
        return [(*cards[sid], fused[sid]) for sid in best]

    def expand(self, ref_id: str) -> RsymExpandResult:
        """MCP tool `rsym_expand`: recover full verbatim canonical text + live SHA-256 verification."""
        clean_ref = ref_id.strip()
        if not clean_ref:
            return RsymExpandResult(
                ok=False,
                requested_ref=ref_id,
                error="Provide a symbol_id (e.g. SYM_ENOKI_01) or source_id.",
            )

        for store in self._get_active_stores():
            sym = store.find_symbolic_by_ref(clean_ref)
            if sym is None:
                continue
            can = store.get_canonical_by_id(sym.canonical_id)
            if can is None:
                return RsymExpandResult(
                    ok=False,
                    requested_ref=clean_ref,
                    error=f'Canonical record "{sym.canonical_id}" missing for symbol "{sym.symbol_id}".',
                )
            validation = validate_symbolic_against_canonical(sym, can)
            return RsymExpandResult(
                ok=True,
                requested_ref=clean_ref,
                canonical=can,
                symbolic=sym,
                validation=validation,
                expanded_tokens=estimate_bpe_tokens(can.canonical_text),
            )

        return RsymExpandResult(
            ok=False,
            requested_ref=clean_ref,
            error=f'Reference "{clean_ref}" not found in RSYM memory.',
        )

    def index(
        self, project: str | None = None, source_prefix: str | None = None
    ) -> list[tuple[CanonicalRecord, SymbolicRecord, ValidationReport]]:
        """List records (optionally one project / source_id prefix) in file and part order."""
        proj = _project_key(project)
        prefix = source_prefix.lower() if source_prefix else None
        rows: list[tuple[CanonicalRecord, SymbolicRecord, ValidationReport]] = []
        for store in self._get_active_stores():
            cans = {c.id: c for c in store.list_canonical(project=proj)}
            for sym in store.list_symbolic(project=proj):
                can = cans.get(sym.canonical_id)
                if can is None or (proj and can.project != proj):
                    continue
                if prefix and not can.source_id.lower().startswith(prefix):
                    continue
                rows.append((can, sym, validate_symbolic_against_canonical(sym, can)))

        def order(row: tuple[CanonicalRecord, SymbolicRecord, ValidationReport]) -> tuple[str, int]:
            base, _, part = row[0].source_id.partition("#")
            return (base.lower(), int(part) if part.isdigit() else 0)

        return sorted(rows, key=order)

    def check_integrity(self) -> list[StorageIntegrityReport]:
        return [s.check_integrity() for s in self._get_active_stores()]

    def purge_volatile_memory(self) -> None:
        self._primary_storage.purge_volatile()
        if self._volatile_storage is not None:
            self._volatile_storage.purge_volatile()

    def _build_symbolic_record(
        self, canonical: CanonicalRecord, symbol_id: str, extracted: ExtractedSummary
    ) -> SymbolicRecord:
        header_fields = [{"key": "PROJECT", "value": canonical.project}] + [
            {"key": k, "value": v} for k, v in canonical.metadata.items() if k != OMITTED_CONSTRAINTS_KEY
        ]
        omitted = _omitted_from_source(canonical, extracted.constraints)
        if omitted:
            header_fields.append(omitted_constraints_field(omitted))
        rendered_block = render_structured_symbolic_block(
            symbol_id=symbol_id,
            header_fields=header_fields,
            observations=extracted.observations,
            constraints=extracted.constraints,
            open_tasks=extracted.open_tasks,
            source_id=canonical.source_id,
            include_constraints=True,
        )
        index_terms = tokenize_index_terms(
            " ".join(
                [
                    canonical.project,
                    canonical.source_id,
                    canonical.title,
                    canonical.domain,
                    *canonical.metadata.values(),
                    *extracted.observations,
                    *extracted.constraints,
                    *extracted.open_tasks,
                    canonical.canonical_text,
                ]
            )
        )
        return SymbolicRecord(
            symbol_id=symbol_id,
            canonical_id=canonical.id,
            source_id=canonical.source_id,
            project=canonical.project,
            tier=canonical.tier,
            header_fields=header_fields,
            observations=extracted.observations,
            constraints=extracted.constraints,
            open_tasks=extracted.open_tasks,
            rendered_block=rendered_block,
            verified_canonical_sha256=canonical.sha256,
            index_terms=index_terms,
            derived_by=extracted.derived_by,
        )

    def _resolve_store_for_tier(self, tier: MemoryTier) -> StorageAdapter | None:
        if tier == "volatile":
            if self._volatile_storage is not None and self._volatile_storage.allows_volatile:
                return self._volatile_storage
            if self._primary_storage.allows_volatile:
                return self._primary_storage
            return None
        return self._primary_storage if self._primary_storage.allows_durable else None

    def _get_active_stores(self) -> list[StorageAdapter]:
        if self._volatile_storage is not None and self._volatile_storage is not self._primary_storage:
            return [self._primary_storage, self._volatile_storage]
        return [self._primary_storage]
