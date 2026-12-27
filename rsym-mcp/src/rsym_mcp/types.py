"""Core dataclasses and protocol contracts for rsym-mcp (pure Python)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

MemoryTier = Literal["durable", "volatile"]
ValidationStatus = Literal["VERIFIED", "STALE_DRIFT", "CONSTRAINT_LOSS", "BROKEN_LINK"]

# What kind of claim a record holds (separate from hash validation), so recall can tell a
# decision apart from a measurement, a simulation, an open question, or plain source text.
EvidenceClass = Literal["decided", "measured", "simulated", "unresolved", "needs_decision", "source"]
EVIDENCE_CLASSES: tuple[str, ...] = (
    "decided",
    "measured",
    "simulated",
    "unresolved",
    "needs_decision",
    "source",
)


@dataclass(frozen=True)
class SourceFile:
    """Where an ingested file came from, kept out of record metadata so cards stay small."""

    project: str
    rel_path: str
    abs_path: str
    size: int
    mtime_ns: int
    sha256: str
    ingested_at_iso: str


@dataclass(frozen=True)
class UsageRow:
    """One logged read-tool call: tokens served vs the raw source text it covered. No query text or content."""

    ts_iso: str
    tool: str
    project: str
    client: str
    served_tokens: int
    raw_equivalent_tokens: int
    records: int
    # Conservative raw-equivalent: one file per answer (the top result; for a brief, one average file).
    # None for rows logged before it was recorded.
    conservative_raw_tokens: int | None = None


@dataclass
class CanonicalRecord:
    id: str
    source_id: str
    title: str
    project: str
    domain: str
    tier: MemoryTier
    created_at_iso: str
    updated_at_iso: str
    canonical_text: str
    metadata: dict[str, str]
    constraints: list[str]
    open_tasks: list[str]
    sha256: str


@dataclass
class SymbolicRecord:
    symbol_id: str
    canonical_id: str
    source_id: str
    project: str
    tier: MemoryTier
    header_fields: list[dict[str, str]]
    observations: list[str]
    constraints: list[str]
    open_tasks: list[str]
    rendered_block: str
    verified_canonical_sha256: str
    index_terms: list[str]
    derived_by: str


@dataclass
class ValidationReport:
    valid: bool
    status: ValidationStatus
    canonical_digest_match: bool
    constraints_preserved: bool
    missing_constraints: list[str]
    source_link_present: bool
    notes: str


@dataclass
class TokenEstimate:
    tokens: int
    chars: int
    words: int
    pieces_per_word: float
    tokenizer: Literal["tiktoken-o200k", "bpe-heuristic"]
    fragmentation_warning: str | None


@dataclass
class RsymStoreInput:
    title: str
    project: str
    source_id: str
    canonical_text: str
    domain: str = "general"
    tier: MemoryTier | None = None
    metadata: dict[str, str] | None = None
    observations: list[str] | None = None
    constraints: list[str] | None = None
    open_tasks: list[str] | None = None
    evidence: str | None = None


@dataclass
class RsymStoreResult:
    ok: bool
    canonical: CanonicalRecord | None = None
    symbolic: SymbolicRecord | None = None
    validation: ValidationReport | None = None
    pii_redactions: int = 0
    stored_in_tier: MemoryTier | None = None
    error: str | None = None


@dataclass
class RsymUpdateCanonicalInput:
    ref_id: str
    canonical_text: str
    title: str | None = None
    constraints: list[str] | None = None
    open_tasks: list[str] | None = None


@dataclass
class RsymUpdateCanonicalResult:
    ok: bool
    requested_ref: str
    canonical: CanonicalRecord | None = None
    symbolic: SymbolicRecord | None = None
    validation: ValidationReport | None = None
    pii_redactions: int = 0
    marked_stale: bool = False
    error: str | None = None


@dataclass
class RsymReindexInput:
    ref_id: str
    observations: list[str] | None = None
    constraints: list[str] | None = None
    open_tasks: list[str] | None = None


@dataclass
class RsymReindexResult:
    ok: bool
    requested_ref: str
    canonical: CanonicalRecord | None = None
    symbolic: SymbolicRecord | None = None
    validation: ValidationReport | None = None
    previous_sha256: str | None = None
    new_sha256: str | None = None
    error: str | None = None


@dataclass
class RsymContextRequest:
    query: str
    max_tokens: int = 400
    include_constraints: bool = True
    compression_style: Literal["structured", "opaque"] = "structured"
    auto_expand_if_under_tokens: int = 0
    project: str | None = None  # search only this project; None searches all of memory
    also: list[str] | None = None  # other wordings of the query; results are merged by rank


@dataclass
class RsymContextRef:
    symbol_id: str
    canonical_id: str
    source_id: str
    project: str
    tier: MemoryTier
    score: float
    auto_expanded: bool
    validation: ValidationReport
    evidence: str | None = None
    note: str = ""  # for more_refs: e.g. "same text as SYM_X"


@dataclass
class RsymContextResult:
    query: str
    matched_count: int
    total_records: int  # records in memory (all stores), not just those returned
    symbol_refs: list[RsymContextRef]
    context_payload: str
    # canonical_tokens / tokens_saved / reduction_pct use the source text of the
    # returned records (symbol_refs) as the baseline, not the whole memory.
    canonical_tokens: TokenEstimate
    symbolic_tokens: TokenEstimate
    tokens_saved: int
    reduction_pct: float
    constraint_retention_pct: int  # of every constraint found in the returned records' source text
    stale_drift_count: int
    auto_expanded_count: int
    constraints_omitted: int = 0  # found in the source but not on the returned cards
    # Further matches named on one line each (no card) in the budget left after the cards,
    # including cards whose text is the same as a card already shown. Not in symbol_refs.
    more_refs: list[RsymContextRef] = field(default_factory=list)


@dataclass
class RsymExpandResult:
    ok: bool
    requested_ref: str
    canonical: CanonicalRecord | None = None
    symbolic: SymbolicRecord | None = None
    validation: ValidationReport | None = None
    expanded_tokens: TokenEstimate | None = None
    error: str | None = None


@dataclass
class ExtractedSummary:
    observations: list[str]
    constraints: list[str]
    open_tasks: list[str]
    derived_by: str


@dataclass
class StorageIntegrityReport:
    ok: bool
    kind: Literal["sqlite", "volatile_ram"]
    schema_version: int
    sqlite_integrity: str
    canonical_count: int
    symbolic_count: int
    fts_count: int
    orphan_symbolic_count: int
    stale_drift_count: int
    issues: list[str] = field(default_factory=list)


class ExtractorAdapter(Protocol):
    @property
    def name(self) -> str: ...

    def extract(self, inp: RsymStoreInput, cleaned_canonical_text: str) -> ExtractedSummary: ...


class StorageAdapter(Protocol):
    @property
    def kind(self) -> Literal["sqlite", "volatile_ram"]: ...

    @property
    def allows_durable(self) -> bool: ...

    @property
    def allows_volatile(self) -> bool: ...

    def next_sequence(self) -> int: ...

    def save_pair(self, canonical: CanonicalRecord, symbolic: SymbolicRecord) -> None: ...

    def update_canonical_record(self, canonical: CanonicalRecord) -> None: ...

    def delete_by_canonical_id(self, canonical_id: str) -> bool: ...

    def list_canonical(self, project: str | None = None) -> list[CanonicalRecord]: ...

    def count_canonical(self, project: str | None = None) -> int: ...

    def list_symbolic(self, project: str | None = None) -> list[SymbolicRecord]: ...

    def get_canonical_by_id(self, record_id: str) -> CanonicalRecord | None: ...

    def find_symbolic_by_ref(self, ref_id: str) -> SymbolicRecord | None: ...

    def search_symbolic(
        self, query: str, limit: int = 24, project: str | None = None
    ) -> list[tuple[SymbolicRecord, float]]: ...

    def check_integrity(self) -> StorageIntegrityReport: ...

    def upsert_source_files(self, rows: list[SourceFile]) -> None: ...

    def list_source_files(self, project: str | None = None) -> list[SourceFile]: ...

    def delete_source_files(self, project: str, rel_paths: list[str]) -> int: ...

    def append_usage(self, row: UsageRow) -> None: ...

    def list_usage(self, since_iso: str | None = None) -> list[UsageRow]: ...

    def purge_volatile(self) -> None: ...

    def close(self) -> None: ...
