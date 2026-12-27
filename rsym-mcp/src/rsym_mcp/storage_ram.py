"""Zero-persistence volatile RAM storage adapter for sensitive/ephemeral records."""

from __future__ import annotations

from typing import Literal

from .hashing import DEFINITION_BOOST, defines_identifier, query_identifiers, tokenize_query_terms
from .types import CanonicalRecord, SourceFile, StorageIntegrityReport, SymbolicRecord, UsageRow


class VolatileRamStorageAdapter:
    """In-memory adapter safe for sensitive biometric/ephemeral data with explicit zeroing."""

    def __init__(self, allows_durable: bool = True) -> None:
        self._allows_durable = allows_durable
        self._canonical: dict[str, CanonicalRecord] = {}
        self._symbolic: dict[str, SymbolicRecord] = {}
        self._source_files: dict[tuple[str, str], SourceFile] = {}
        self._usage: list[UsageRow] = []
        self._seq = 0

    @property
    def kind(self) -> Literal["sqlite", "volatile_ram"]:
        return "volatile_ram"

    @property
    def allows_durable(self) -> bool:
        return self._allows_durable

    @property
    def allows_volatile(self) -> bool:
        return True

    def next_sequence(self) -> int:
        self._seq += 1
        return self._seq

    def save_pair(self, canonical: CanonicalRecord, symbolic: SymbolicRecord) -> None:
        for old_id, rec in list(self._canonical.items()):
            if rec.source_id == canonical.source_id and old_id != canonical.id:
                del self._canonical[old_id]
                for sym_id, sym in list(self._symbolic.items()):
                    if sym.canonical_id == old_id:
                        del self._symbolic[sym_id]
        self._canonical[canonical.id] = canonical
        self._symbolic[symbolic.symbol_id] = symbolic

    def update_canonical_record(self, canonical: CanonicalRecord) -> None:
        if canonical.id not in self._canonical:
            raise KeyError(f'Canonical record "{canonical.id}" not found in volatile RAM.')
        self._canonical[canonical.id] = canonical

    def delete_by_canonical_id(self, canonical_id: str) -> bool:
        existed = canonical_id in self._canonical
        self._canonical.pop(canonical_id, None)
        for sym_id, sym in list(self._symbolic.items()):
            if sym.canonical_id == canonical_id:
                del self._symbolic[sym_id]
        return existed

    def list_canonical(self, project: str | None = None) -> list[CanonicalRecord]:
        return [c for c in self._canonical.values() if project is None or c.project == project]

    def count_canonical(self, project: str | None = None) -> int:
        return sum(1 for c in self._canonical.values() if project is None or c.project == project)

    def list_symbolic(self, project: str | None = None) -> list[SymbolicRecord]:
        return [s for s in self._symbolic.values() if project is None or s.project == project]

    def get_canonical_by_id(self, record_id: str) -> CanonicalRecord | None:
        return self._canonical.get(record_id)

    def find_symbolic_by_ref(self, ref_id: str) -> SymbolicRecord | None:
        lower = ref_id.lower()
        for sym in self._symbolic.values():
            if (
                sym.symbol_id.lower() == lower
                or sym.source_id.lower() == lower
                or sym.canonical_id.lower() == lower
            ):
                return sym
        return None

    def search_symbolic(
        self, query: str, limit: int = 24, project: str | None = None
    ) -> list[tuple[SymbolicRecord, float]]:
        query_terms = tokenize_query_terms(query)
        names = query_identifiers(query)
        lower_query = query.lower()
        results: list[tuple[SymbolicRecord, float]] = []

        for sym in self._symbolic.values():
            can = self._canonical.get(sym.canonical_id)
            if not can or (project is not None and sym.project != project):
                continue
            score = 0.0
            if not query_terms:
                score = 1.0
            else:
                lower_title = can.title.lower()
                lower_proj = sym.project.lower()
                lower_src = sym.source_id.lower()
                lower_sym = sym.symbol_id.lower()
                term_set = set(sym.index_terms)

                if (len(lower_src) >= 4 and lower_src in lower_query) or (
                    len(lower_sym) >= 4 and lower_sym in lower_query
                ):
                    score += 25.0

                for qt in query_terms:
                    if qt in lower_proj or qt in lower_src:
                        score += 4.0
                    elif qt in lower_title:
                        score += 3.0
                    elif qt in term_set:
                        score += 2.0
                    elif any(t.startswith(qt) or qt.startswith(t) for t in sym.index_terms):
                        score += 1.0

            if score > 0 and names and defines_identifier(can.canonical_text, names):
                score *= DEFINITION_BOOST
            if score > 0:
                results.append((sym, score))

        results.sort(key=lambda pair: pair[1], reverse=True)
        return results[:limit]

    def check_integrity(self) -> StorageIntegrityReport:
        issues: list[str] = []
        orphans = 0
        stale = 0
        for sym in self._symbolic.values():
            can = self._canonical.get(sym.canonical_id)
            if can is None:
                orphans += 1
                issues.append(f'Orphan symbolic "{sym.symbol_id}" missing canonical "{sym.canonical_id}".')
            elif sym.verified_canonical_sha256 != can.sha256:
                stale += 1
        return StorageIntegrityReport(
            ok=orphans == 0,
            kind="volatile_ram",
            schema_version=2,
            sqlite_integrity="n/a (volatile_ram)",
            canonical_count=len(self._canonical),
            symbolic_count=len(self._symbolic),
            fts_count=len(self._symbolic),
            orphan_symbolic_count=orphans,
            stale_drift_count=stale,
            issues=issues,
        )

    def upsert_source_files(self, rows: list[SourceFile]) -> None:
        for r in rows:
            self._source_files[(r.project, r.rel_path)] = r

    def list_source_files(self, project: str | None = None) -> list[SourceFile]:
        rows = [r for r in self._source_files.values() if project is None or r.project == project]
        return sorted(rows, key=lambda r: (r.project, r.rel_path))

    def delete_source_files(self, project: str, rel_paths: list[str]) -> int:
        return sum(1 for rel in rel_paths if self._source_files.pop((project, rel), None) is not None)

    def append_usage(self, row: UsageRow) -> None:
        self._usage.append(row)

    def list_usage(self, since_iso: str | None = None) -> list[UsageRow]:
        return [r for r in self._usage if since_iso is None or r.ts_iso >= since_iso]

    def purge_volatile(self) -> None:
        for cid in [k for k, v in self._canonical.items() if v.tier == "volatile"]:
            del self._canonical[cid]
        for sid in [k for k, v in self._symbolic.items() if v.tier == "volatile"]:
            del self._symbolic[sid]

    def close(self) -> None:
        self.purge_volatile()
