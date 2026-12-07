"""Freshness of ingested files: has a card's source file changed on disk since ingest?

Read-only. Tracking rows live in the `source_files` table (see storage adapters), not in
record metadata, so cards and search terms are unaffected.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .engine import RsymEngine
from .types import CanonicalRecord, SourceFile

FRESH = "fresh"
STALE = "stale"
MISSING = "missing"
UNTRACKED = "untracked"


def _status(sf: SourceFile) -> str:
    path = Path(sf.abs_path)
    try:
        st = path.stat()
    except OSError:
        return MISSING
    if st.st_size == sf.size and st.st_mtime_ns == sf.mtime_ns:
        return FRESH
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return MISSING
    return FRESH if digest == sf.sha256 else STALE


def file_freshness(engine: RsymEngine, project: str | None = None) -> dict[tuple[str, str], str]:
    """Map (project, rel_path) to "fresh" | "stale" | "missing" for every tracked file."""
    return {(sf.project, sf.rel_path): _status(sf) for sf in engine.list_source_files(project)}


def record_file_key(can: CanonicalRecord) -> tuple[str, str]:
    rel = can.metadata.get("FILE")
    if not rel:
        rel = can.source_id.split(":", 1)[-1].split("#", 1)[0]
    return (can.project, rel)


def card_freshness(lookup: dict[tuple[str, str], str], can: CanonicalRecord) -> str:
    """Status of a record's source file; "untracked" when no source_files row exists."""
    return lookup.get(record_file_key(can), UNTRACKED)


def scoped_freshness(engine: RsymEngine, cans: list[CanonicalRecord]) -> dict[tuple[str, str], str]:
    """Like file_freshness, but only checks the files that `cans` belong to."""
    wanted = {record_file_key(c) for c in cans}
    out: dict[tuple[str, str], str] = {}
    for project in {p for p, _r in wanted}:
        for sf in engine.list_source_files(project):
            if (sf.project, sf.rel_path) in wanted:
                out[(sf.project, sf.rel_path)] = _status(sf)
    return out


def record_freshness(engine: RsymEngine, can: CanonicalRecord) -> str:
    """Freshness of one record's file only (hashes at most that one file)."""
    project, rel = record_file_key(can)
    for sf in engine.list_source_files(project):
        if sf.rel_path == rel:
            return _status(sf)
    return UNTRACKED
