"""CLI entry point for `rsym-ingest` / `python -m rsym_mcp.ingest_cli`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .engine import RsymEngine
from .ingest import DEFAULT_MAX_FILE_BYTES, DEFAULT_MAX_SECTION_CHARS, format_report, ingest_path
from .storage_sqlite import SqliteStorageAdapter
from .types import EVIDENCE_CLASSES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rsym-ingest",
        description=(
            "Load a file or folder into durable RSYM memory (one record per file, large files "
            "split into sections). Re-running updates changed files and skips unchanged ones."
        ),
    )
    parser.add_argument("target", help="File or directory to ingest.")
    parser.add_argument(
        "--db",
        default=os.environ.get("RSYM_DB_PATH", str(Path.home() / ".rsym" / "memory.db")),
        help="SQLite memory file; use the same --db as the MCP server (default: $RSYM_DB_PATH or ~/.rsym/memory.db).",
    )
    parser.add_argument("--project", help="Project label (default: the folder or file name).")
    parser.add_argument(
        "--evidence",
        default="source",
        choices=EVIDENCE_CLASSES,
        help="Evidence class stamped on every record (default: source).",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_SECTION_CHARS,
        help=f"Split files longer than this into sections (default: {DEFAULT_MAX_SECTION_CHARS}).",
    )
    parser.add_argument(
        "--max-file-bytes",
        type=int,
        default=DEFAULT_MAX_FILE_BYTES,
        help=f"Skip files larger than this (default: {DEFAULT_MAX_FILE_BYTES}).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Skip a relative path or glob (repeatable), e.g. --exclude books --exclude 'out/*.json'.",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Delete this project's records for files or sections that no longer exist.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show what would change without writing.")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON.")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorageAdapter(str(db_path))
    try:
        engine = RsymEngine(storage=storage)
        try:
            report = ingest_path(
                engine,
                args.target,
                project=args.project,
                evidence=args.evidence,
                max_section_chars=args.max_chars,
                max_file_bytes=args.max_file_bytes,
                exclude=args.exclude,
                dry_run=args.dry_run,
                prune=args.prune,
                storage=storage,
            )
        except (FileNotFoundError, ValueError) as exc:
            sys.stderr.write(f"[rsym-ingest] {exc}\n")
            return 2
    finally:
        storage.close()

    if args.json:
        payload = asdict(report)
        payload["db"] = str(db_path)
        payload["redactions"] = report.redactions
        payload["redacted_files"] = report.redacted_files
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        sys.stdout.write(format_report(report) + f"\n  db: {db_path}\n")
    return 1 if report.count("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
