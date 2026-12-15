"""Keep rsym_context answers current: refresh changed source files, flag the ones that could not be.

Before answering, rsym_context checks the files its cards came from. A file that changed since
ingest is re-ingested in place and the search runs again, so the answer reflects the file as it is
now. A file that could not be refreshed (missing, too large, over the time budget, refresh turned
off) is named in the answer so the agent knows those cards may be out of date.

Set RSYM_AUTO_REFRESH=0 to only flag changed files, never re-ingest them.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from .engine import RsymEngine
from .freshness import FRESH, MISSING, STALE, UNTRACKED, _status, record_file_key
from .types import CanonicalRecord, SourceFile

REFRESHED = "refreshed"
MAX_FILES_PER_CALL = 5
TIME_BUDGET_S = 2.0

FileKey = tuple[str, str]


@dataclass
class FreshnessOutcome:
    """Status of each source file behind an answer's cards, plus why changed files were not refreshed."""

    status: dict[FileKey, str] = field(default_factory=dict)
    reasons: dict[FileKey, str] = field(default_factory=dict)

    def files(self, status: str) -> list[str]:
        return sorted(rel for (_p, rel), s in self.status.items() if s == status)

    def of(self, can: CanonicalRecord) -> str:
        return self.status.get(record_file_key(can), UNTRACKED)


def auto_refresh_enabled(engine: RsymEngine) -> bool:
    if os.environ.get("RSYM_AUTO_REFRESH", "").strip() == "0":
        return False
    return bool(getattr(engine, "allow_path_ingest", True))


def _tracked(engine: RsymEngine, keys: set[FileKey]) -> dict[FileKey, SourceFile]:
    out: dict[FileKey, SourceFile] = {}
    for project in {p for p, _r in keys}:
        for sf in engine.list_source_files(project):
            k = (sf.project, sf.rel_path)
            if k in keys:
                out[k] = sf
    return out


def check_and_refresh(
    engine: RsymEngine,
    cans: list[CanonicalRecord],
    *,
    refresh: bool,
    max_files: int = MAX_FILES_PER_CALL,
    time_budget_s: float = TIME_BUDGET_S,
) -> FreshnessOutcome:
    """Check the files behind `cans`; with `refresh`, re-ingest changed ones within the limits."""
    from .ingest import refresh_file  # local import: ingest depends on engine

    keys = {record_file_key(c) for c in cans}
    tracked = _tracked(engine, keys)
    evidence = {record_file_key(c): c.metadata.get("EVIDENCE") or "source" for c in cans}
    outcome = FreshnessOutcome()
    started = time.monotonic()
    done = 0
    for k in sorted(tracked):
        status = _status(tracked[k])
        outcome.status[k] = status
        if status != STALE:
            continue
        if not refresh:
            outcome.reasons[k] = "automatic refresh is off"
            continue
        if done >= max_files or time.monotonic() - started > time_budget_s:
            outcome.reasons[k] = "over this call's refresh limit"
            continue
        done += 1
        try:
            reason = refresh_file(engine, tracked[k], evidence=evidence.get(k, "source"), storage=engine.primary_storage)
        except Exception as exc:  # a refresh must never break the search
            reason = f"refresh failed ({type(exc).__name__})"
        if reason is None:
            outcome.status[k] = REFRESHED
        elif reason == "file is missing":
            outcome.status[k] = MISSING
        else:
            outcome.reasons[k] = reason
    return outcome


def merge_outcomes(first: FreshnessOutcome, second: FreshnessOutcome) -> FreshnessOutcome:
    """Statuses for the final answer (`second`, checked without refreshing).

    A file refreshed in the first pass stays marked refreshed. A still-stale file keeps the first
    pass's reason; one that only entered the answer after re-ranking was never tried this call.
    """
    merged = FreshnessOutcome(dict(second.status))
    for k, s in second.status.items():
        if s == STALE:
            merged.reasons[k] = first.reasons.get(k, "entered this answer after the refresh; the next call refreshes it")
    for k, s in first.status.items():
        if s == REFRESHED and merged.status.get(k) in (FRESH, None):
            merged.status[k] = REFRESHED
    return merged


def notice_lines(outcome: FreshnessOutcome, limit: int = 6) -> list[str]:
    """Lines to put above the cards; empty when every file behind the answer is current."""

    def names(rels: list[str]) -> str:
        shown = ", ".join(rels[:limit])
        return shown + (f" (+{len(rels) - limit} more)" if len(rels) > limit else "")

    lines: list[str] = []
    refreshed = outcome.files(REFRESHED)
    if refreshed:
        lines.append(f"REFRESHED: {len(refreshed)} file(s) changed since ingest and were re-ingested before this answer: {names(refreshed)}.")
    stale = outcome.files(STALE)
    if stale:
        detail = ", ".join(f"{rel} ({outcome.reasons.get((p, rel), 'changed since ingest')})" for (p, rel), s in sorted(outcome.status.items()) if s == STALE)
        lines.append(
            f"STALE: {len(stale)} file(s) changed since ingest and were NOT refreshed: {detail}. "
            "Their cards below may be out of date; read the file itself or re-run rsym_ingest."
        )
    missing = outcome.files(MISSING)
    if missing:
        lines.append(f"MISSING: {len(missing)} file(s) no longer exist where they were ingested: {names(missing)}. Their cards describe a moved or deleted file.")
    return lines
