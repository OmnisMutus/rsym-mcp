"""CLI entry point for `rsym-reminder` / `python -m rsym_mcp.reminder_cli`.

Prints a short reminder of what RSYM memory holds, for a Claude Code SessionStart hook (or any agent).
It never fails: any problem results in empty output and exit code 0.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .engine import RsymEngine
from .protocol import _project_summaries, _since_iso, _usage_stats, split_usage
from .storage_sqlite import SqliteStorageAdapter

MAX_PROJECTS = 12
USAGE_DAYS = 7
RULE = (
    "RSYM memory is available. Before reading a file or doc over ~2k tokens, call rsym_context (search) "
    "or rsym_index (project brief) first; rsym_expand only the refs you need."
)


def _counts(rows: list[tuple[str, int]], noun: str = "file") -> str:
    return ", ".join(f"{p} {n} {noun}{'' if n == 1 else 's'}" for p, n in rows)


def build_reminder(engine: RsymEngine, freshness: bool = True) -> str:
    """Return the reminder text, or "" when memory is empty."""
    summaries = _project_summaries(engine, freshness=freshness)
    if not summaries:
        return ""
    ranked = sorted(summaries, key=lambda s: (-s["records"], s["project"]))
    shown = ", ".join(f"{s['project']} {s['records']}" for s in ranked[:MAX_PROJECTS])
    more = f" (+{len(ranked) - MAX_PROJECTS} more)" if len(ranked) > MAX_PROJECTS else ""
    lines = [RULE, f"Projects: {shown}{more}"]

    if freshness:
        stale = [(s["project"], s["staleFiles"]) for s in ranked if s["staleFiles"]]
        missing = [(s["project"], s["missingFiles"]) for s in ranked if s["missingFiles"]]
        if stale:
            lines.append(f"Stale since ingest: {_counts(stale)}. Re-run rsym_ingest on them before trusting their cards.")
        if missing:
            lines.append(f"Missing since ingest: {_counts(missing)}.")

    since = _since_iso((datetime.now(timezone.utc) - timedelta(days=USAGE_DAYS)).isoformat())
    rows = split_usage(engine.list_usage(since))[0]  # agent reads only
    if rows:
        s = _usage_stats(rows)
        ratio = f" ({s['ratio']}x, upper bound" if s["ratio"] is not None else " (upper bound"
        if s["conservativeRatio"] is not None:
            ratio += f"; {s['conservativeRatio']}x counting one file per answer"
        ratio += ")"
        lines.append(
            f"Last {USAGE_DAYS} days: {s['calls']} agent calls, served {s['servedTokens']} tokens "
            f"vs {s['rawEquivalentTokens']} raw-equivalent{ratio}."
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rsym-reminder",
        description=(
            "Print a short reminder of what RSYM memory holds, for a Claude Code SessionStart hook. "
            "Always exits 0; prints nothing if memory is missing or empty."
        ),
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("RSYM_DB_PATH", str(Path.home() / ".rsym" / "memory.db")),
        help="SQLite memory file; use the same --db as the MCP server (default: $RSYM_DB_PATH or ~/.rsym/memory.db).",
    )
    parser.add_argument(
        "--format",
        choices=("hook", "text"),
        default="hook",
        help="hook: one JSON object for a Claude Code SessionStart hook (default); text: plain text.",
    )
    parser.add_argument("--no-freshness", action="store_true", help="Skip the stale-file check (faster).")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0  # a hook must never fail, even on bad arguments

    text = ""
    try:
        db_path = Path(args.db)
        if db_path.is_file():  # never create a DB from a reminder
            storage = SqliteStorageAdapter(str(db_path))
            try:
                text = build_reminder(RsymEngine(storage=storage), freshness=not args.no_freshness)
            finally:
                storage.close()
    except Exception:
        text = ""

    try:
        if args.format == "text":
            sys.stdout.write((text or "RSYM memory: nothing to report.") + "\n")
        elif text:
            payload = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
            sys.stdout.write(json.dumps(payload) + "\n")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
