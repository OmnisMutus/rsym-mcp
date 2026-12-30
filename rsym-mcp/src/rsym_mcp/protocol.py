"""Shared MCP JSON-RPC 2.0 5-tool dispatcher used by both stdio and Streamable HTTP transports."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from .brief import build_brief, render_brief
from .dsl import estimate_bpe_tokens
from .engine import MAX_ALSO, RsymEngine, card_omitted_constraints
from .freshness import MISSING, STALE, UNTRACKED, card_freshness, file_freshness, record_file_key, record_freshness, scoped_freshness
from .refresh import REFRESHED, auto_refresh_enabled, check_and_refresh, merge_outcomes, notice_lines
from .types import (
    EVIDENCE_CLASSES,
    CanonicalRecord,
    RsymContextRequest,
    RsymReindexInput,
    RsymStoreInput,
    RsymUpdateCanonicalInput,
    UsageRow,
)

SERVER_NAME = "rsym-mcp"
SERVER_VERSION = "0.6.0"
MCP_PROTOCOL_VERSION = "2025-03-26"

CONTEXT_META_KEY = "rsym-mcp/context"  # key of the details in an rsym_context result's _meta

_GROUP_BY = ("tool", "project", "client", "day")

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "rsym_context",
        "description": "Retrieve compact, hash-verified symbolic context relevant to a query instead of stuffing full documents into the prompt. Source files that changed since ingest are re-ingested first (REFRESHED line); any it could not refresh are named on a STALE or MISSING line, and their cards may be out of date.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "also": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": MAX_ALSO,
                    "description": "2-4 other ways the source might word it: synonyms, technical terms, likely function or file names. Search matches words, not meaning, so this helps when the source may use different words. Leave it out when the query already names the exact function, file or term: wrong guesses push good results down.",
                },
                "project": {
                    "type": "string",
                    "description": "Search only this project (names from rsym_projects). Set it when the question is about one project; leave it out to search all of memory.",
                },
                "max_tokens": {"type": "integer", "minimum": 60, "maximum": 4000, "default": 400},
                "include_constraints": {"type": "boolean", "default": True},
                "auto_expand_if_under_tokens": {"type": "integer", "minimum": 0, "maximum": 2000, "default": 0},
            },
            "required": ["query"],
        },
    },
    {
        "name": "rsym_expand",
        "description": "Recover full verbatim canonical evidence, provenance metadata, and live SHA-256 verification for a symbol_id, canonical_id, or source_id. Warns first if the source file changed since ingest.",
        "inputSchema": {
            "type": "object",
            "properties": {"ref_id": {"type": "string", "minLength": 1}},
            "required": ["ref_id"],
        },
    },
    {
        "name": "rsym_store",
        "description": "Store a canonical record (with PII redaction and durable/volatile tier enforcement) and derive its validated symbolic card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1},
                "project": {"type": "string", "minLength": 1},
                "source_id": {"type": "string", "minLength": 1},
                "domain": {"type": "string"},
                "tier": {"type": "string", "enum": ["durable", "volatile"]},
                "canonical_text": {"type": "string", "minLength": 16},
                "observations": {"type": "array", "items": {"type": "string"}},
                "constraints": {"type": "array", "items": {"type": "string"}},
                "open_tasks": {"type": "array", "items": {"type": "string"}},
                "evidence": {
                    "type": "string",
                    "enum": list(EVIDENCE_CLASSES),
                    "description": (
                        "What kind of claim this is: decided (a ruling), measured (real evidence), "
                        "simulated, unresolved (open question), needs_decision (waiting on the owner), "
                        "or source (verbatim source text). Shown on the card as EVIDENCE."
                    ),
                },
            },
            "required": ["title", "project", "source_id", "canonical_text"],
        },
    },
    {
        "name": "rsym_update_canonical",
        "description": "Update canonical text in place without silently rewriting its symbolic card, marking the record STALE_DRIFT until explicit rsym_reindex.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref_id": {"type": "string", "minLength": 1},
                "canonical_text": {"type": "string", "minLength": 16},
                "title": {"type": "string"},
                "constraints": {"type": "array", "items": {"type": "string"}},
                "open_tasks": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["ref_id", "canonical_text"],
        },
    },
    {
        "name": "rsym_reindex",
        "description": "Explicitly re-derive and re-verify a symbolic card from its authoritative canonical record, clearing STALE_DRIFT.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref_id": {"type": "string", "minLength": 1},
                "observations": {"type": "array", "items": {"type": "string"}},
                "constraints": {"type": "array", "items": {"type": "string"}},
                "open_tasks": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["ref_id"],
        },
    },
    {
        "name": "rsym_ingest",
        "description": (
            "Read a local file or folder on the server side and store it as hash-verified records "
            "(one per file, long files split at headings), then return its brief. Use this BEFORE "
            "reading a large document yourself: the server reads it, you read the brief. Re-running "
            "skips unchanged files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "description": "Absolute path to a file or folder."},
                "project": {"type": "string", "description": "Project label (default: folder or file name)."},
                "evidence": {"type": "string", "enum": list(EVIDENCE_CLASSES), "default": "source"},
                "prune": {"type": "boolean", "default": False, "description": "Delete records for files that no longer exist."},
                "exclude": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relative paths or globs to skip, e.g. ['books', 'out/*.json'].",
                },
                "brief_max_tokens": {"type": "integer", "minimum": 0, "maximum": 12000, "default": 1500},
            },
            "required": ["path"],
        },
    },
    {
        "name": "rsym_index",
        "description": (
            "Return the brief for a project or file: every record's card, or one line per record if "
            "that exceeds max_tokens, or for a large project a map of its folders and key files. Read this instead of the raw document, then rsym_expand only what you need. "
            "A STALE/MISSING line means source files changed or vanished since ingest; JSON cards carry a freshness field."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "source_prefix": {"type": "string", "description": "e.g. 'myproj:docs/spec.md' for one file, or 'myproj:docs/' for a folder."},
                "max_tokens": {"type": "integer", "minimum": 100, "maximum": 12000, "default": 2000},
                "format": {
                    "type": "string",
                    "enum": ["text", "json"],
                    "default": "text",
                    "description": "'json' returns one object per card (for app panels) instead of the brief text.",
                },
            },
        },
    },
    {
        "name": "rsym_projects",
        "description": "List the projects in RSYM memory with record and file counts (plus stale, missing and untracked file counts), so you know what has a brief.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "rsym_usage",
        "description": (
            "Report how many tokens RSYM served versus the raw source text those answers covered, from the per-call "
            "usage log (rsym_context, rsym_index, rsym_expand, rsym_projects; no query text or content is stored). "
            "Grouped by tool, project, client or day. Reads by a UI panel are listed but not counted. raw-equivalent is an upper bound on savings: an agent might not have read all of it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string", "description": "ISO date or datetime (UTC if no zone); only calls at or after it."},
                "group_by": {"type": "string", "enum": list(_GROUP_BY), "default": "tool"},
            },
        },
    },
]

# MCP tool annotations: hints a client can use to decide when to ask the user. The usage log is not
# counted as a change. Every tool works on local memory and files only, so none is "open world".
_READS = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
# "Destructive" in MCP means it can replace or delete, not only add: a store with a known source_id
# replaces that record, and an ingest replaces the records of changed files.
_WRITES = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False}
_WRITE_TOOLS = ("rsym_context", "rsym_store", "rsym_update_canonical", "rsym_reindex", "rsym_ingest")

for _tool in TOOL_DEFINITIONS:
    _tool["annotations"] = dict(_WRITES if _tool["name"] in _WRITE_TOOLS else _READS)


def list_tools(engine: RsymEngine) -> list[dict[str, Any]]:
    """TOOL_DEFINITIONS, with rsym_context marked read-only when it may not refresh changed files."""
    if auto_refresh_enabled(engine):
        return TOOL_DEFINITIONS
    return [{**t, "annotations": dict(_READS)} if t["name"] == "rsym_context" else t for t in TOOL_DEFINITIONS]


def _project_summaries(engine: RsymEngine, freshness: bool = True) -> list[dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    lookup = file_freshness(engine) if freshness else {}  # freshness=False skips the file-hash check (counts read as untracked)
    for can, _sym, validation in engine.index():
        row = stats.setdefault(
            can.project,
            {
                "project": can.project, "records": 0, "files": set(), "rawTokens": 0, "notVerified": 0,
                "updatedAt": "", "fileKeys": {},
            },
        )
        row["records"] += 1
        row["files"].add(can.source_id.split("#", 1)[0])
        row["fileKeys"][record_file_key(can)] = card_freshness(lookup, can)
        row["rawTokens"] += len(can.canonical_text) // 4
        row["notVerified"] += 0 if validation.status == "VERIFIED" else 1
        row["updatedAt"] = max(row["updatedAt"], can.updated_at_iso)
    out: list[dict[str, Any]] = []
    for _, row in sorted(stats.items()):
        statuses = list(row.pop("fileKeys").values())
        out.append(
            {
                **row,
                "files": len(row["files"]),
                "staleFiles": statuses.count(STALE),
                "missingFiles": statuses.count(MISSING),
                "untrackedFiles": statuses.count(UNTRACKED),
            }
        )
    return out


def _index_cards(engine: RsymEngine, project: str | None, source_prefix: str | None) -> list[dict[str, Any]]:
    rows = engine.index(project=project, source_prefix=source_prefix)
    lookup = scoped_freshness(engine, [can for can, _s, _v in rows])
    return [
        {
            "symbolId": sym.symbol_id,
            "sourceId": can.source_id,
            "project": can.project,
            "file": can.metadata.get("FILE", can.source_id.split(":", 1)[-1].split("#", 1)[0]),
            "section": can.metadata.get("SECTION", ""),
            "evidence": can.metadata.get("EVIDENCE"),
            "status": validation.status,
            "freshness": card_freshness(lookup, can),
            "observations": list(sym.observations),
            "constraints": list(sym.constraints),
            "constraintsOmitted": card_omitted_constraints(sym, can),
            "rawTokens": len(can.canonical_text) // 4,
        }
        for can, sym, validation in rows
    ]


def _returned_canonicals(engine: RsymEngine, res: Any) -> dict[str, CanonicalRecord]:
    """symbol_id -> source record, for the cards an rsym_context answer returned."""
    out: dict[str, CanonicalRecord] = {}
    for r in res.symbol_refs:
        exp = engine.expand(r.symbol_id)
        if exp.ok and exp.canonical is not None:
            out[r.symbol_id] = exp.canonical
    return out


def _opt_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [str(v) for v in value]


_CAVEAT = (
    "raw-equivalent = source text of the records each answer covered; an agent might not have read all of it, "
    "so ratio is an upper bound on savings. low ratio counts one record per answer instead (the top search result; "
    "for a brief, one average record it shows): a conservative estimate, over the calls logged since it was recorded."
)

# A brief is logged as BRIEF_LABEL and credited with the records it shows. Up to 0.4.0 it was logged as
# OLD_BRIEF_LABEL and credited with every record in the project, shown or not.
BRIEF_LABEL = "rsym_index:brief"
OLD_BRIEF_LABEL = "rsym_index"


def split_usage(rows: list[UsageRow]) -> tuple[list[UsageRow], list[UsageRow], list[UsageRow]]:
    """(agent reads, UI panel reads, briefs logged with whole-project credit). Only the first counts as savings."""
    agent: list[UsageRow] = []
    panel: list[UsageRow] = []
    old_briefs: list[UsageRow] = []
    for r in rows:
        if r.tool.endswith(":json") or r.client.lower().endswith(("-panel", "-ui")):
            panel.append(r)
        elif r.tool == OLD_BRIEF_LABEL:
            old_briefs.append(r)
        else:
            agent.append(r)
    return agent, panel, old_briefs


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _log_usage(engine: RsymEngine, tool_name: str, result: dict[str, Any], usage: dict[str, Any]) -> None:
    """Append one usage row for a successful read call. Never raises: logging must not break a tool call."""
    try:
        if not usage or result.get("isError") or os.environ.get("RSYM_USAGE_LOG", "").strip() == "0":
            return
        text = "\n".join(str(b.get("text", "")) for b in result.get("content", []) if isinstance(b, dict))
        engine.append_usage(
            UsageRow(
                ts_iso=_utc_now_iso(),
                tool=str(usage.get("label") or tool_name),
                project="_".join(str(usage.get("project") or "").strip().upper().split()),  # same form the engine stores
                client=os.environ.get("RSYM_CLIENT", "").strip() or getattr(engine, "client_name", "") or "unknown",
                served_tokens=estimate_bpe_tokens(text).tokens,
                raw_equivalent_tokens=int(usage.get("raw", 0)),
                records=int(usage.get("records", 0)),
                conservative_raw_tokens=int(usage["low"]) if "low" in usage else None,
            )
        )
    except Exception:
        pass


def _since_iso(value: Any) -> str | None:
    """Normalise an ISO date or datetime (naive = UTC) to the stored timestamp format."""
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _usage_stats(rows: list[UsageRow]) -> dict[str, Any]:
    served = sum(r.served_tokens for r in rows)
    raw = sum(r.raw_equivalent_tokens for r in rows)
    # The conservative figure only covers calls logged since it was recorded.
    known = [r for r in rows if r.conservative_raw_tokens is not None]
    known_served = sum(r.served_tokens for r in known)
    low = sum(r.conservative_raw_tokens or 0 for r in known)
    return {
        "calls": len(rows),
        "servedTokens": served,
        "rawEquivalentTokens": raw,
        "savedTokens": raw - served,
        "ratio": round(raw / served, 1) if served else None,
        "conservativeCalls": len(known),
        "conservativeRawTokens": low,
        "conservativeSavedTokens": low - known_served,
        "conservativeRatio": round(low / known_served, 1) if known_served else None,
    }


def _usage_report(engine: RsymEngine, args: dict[str, Any]) -> dict[str, Any]:
    def fail(msg: str) -> dict[str, Any]:
        return {"isError": True, "content": [{"type": "text", "text": msg}]}

    group_by = args.get("group_by") or "tool"
    if group_by not in _GROUP_BY:
        return fail(f"rsym_usage group_by must be one of {', '.join(_GROUP_BY)}.")
    since = None
    if args.get("since"):
        try:
            since = _since_iso(args["since"])
        except ValueError:
            return fail("rsym_usage since must be an ISO date or datetime, e.g. 2026-01-31 or 2026-01-31T09:00:00Z.")
    rows, panel, old_briefs = split_usage(engine.list_usage(since))
    buckets: dict[str, list[UsageRow]] = {}
    for r in rows:
        key = r.ts_iso[:10] if group_by == "day" else str(getattr(r, group_by)) or "(none)"
        buckets.setdefault(key, []).append(r)
    groups = [{"group": k, **_usage_stats(v)} for k, v in sorted(buckets.items())]
    totals = _usage_stats(rows)

    def line(label: str, s: dict[str, Any]) -> str:
        ratio = "n/a" if s["ratio"] is None else f"{s['ratio']}x"
        low = "n/a" if s["conservativeRatio"] is None else f"{s['conservativeRatio']}x"
        return (
            f"{label:<24} {s['calls']:>6} {s['servedTokens']:>10} {s['rawEquivalentTokens']:>10} {s['savedTokens']:>10} "
            f"{ratio:>8} {low:>9}"
        )

    notes = []
    if panel:
        notes.append(f"{len(panel)} read(s) by a UI panel, {sum(r.served_tokens for r in panel)} tokens served.")
    if old_briefs:
        notes.append(
            f"{len(old_briefs)} brief(s) logged by rsym-mcp 0.4.0 or earlier, "
            f"{sum(r.served_tokens for r in old_briefs)} tokens served; they were credited with whole projects."
        )
    text = "\n".join(
        [f"# RSYM_USAGE (by {group_by}{', since ' + since if since else ''})", f"{group_by:<24} {'calls':>6} {'served':>10} {'raw-equiv':>10} {'saved':>10} {'ratio':>8} {'low ratio':>9}"]
        + [line(str(g["group"]), g) for g in groups]
        + [line("TOTAL", totals)]
        + [f"Not counted: {note}" for note in notes]
        + [_CAVEAT]
    )
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": {"groupBy": group_by, "since": since, "totals": totals, "groups": groups, "caveat": _CAVEAT,
                              "notCounted": {"panel": _usage_stats(panel), "oldBriefs": _usage_stats(old_briefs)}},
    }


def dispatch_tool_call(engine: RsymEngine, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Execute one of the RSYM MCP tools and return an MCP tool result dict.

    Successful read-tool calls are logged to the usage table (see `_log_usage`); write tools and rsym_usage are not.
    """
    usage: dict[str, Any] = {}
    result = _dispatch(engine, tool_name, args, usage)
    _log_usage(engine, tool_name, result, usage)
    return result


def _dispatch(engine: RsymEngine, tool_name: str, args: dict[str, Any], usage: dict[str, Any]) -> dict[str, Any]:
    if tool_name == "rsym_usage":
        return _usage_report(engine, args)

    if tool_name == "rsym_context":
        query = args.get("query", "")
        if not isinstance(query, str) or not query.strip():
            return {"isError": True, "content": [{"type": "text", "text": "rsym_context requires a non-empty query string."}]}
        project = str(args["project"]) if args.get("project") else None
        request = RsymContextRequest(
            query=query,
            also=_opt_str_list(args.get("also")),
            project=project,
            max_tokens=int(args.get("max_tokens", 400)),
            include_constraints=bool(args.get("include_constraints", True)),
            auto_expand_if_under_tokens=int(args.get("auto_expand_if_under_tokens", 0)),
        )
        res = engine.context(request)
        cans = _returned_canonicals(engine, res)
        outcome = check_and_refresh(engine, list(cans.values()), refresh=auto_refresh_enabled(engine))
        if outcome.files(REFRESHED):
            # The refreshed files' cards changed, so rank again and check what the new answer returns.
            res = engine.context(request)
            cans = _returned_canonicals(engine, res)
            outcome = merge_outcomes(outcome, check_and_refresh(engine, list(cans.values()), refresh=False))
        notices = notice_lines(outcome)
        # canonicalTokens / reductionPct: baseline is the source text of the returned
        # records (symbolRefs); totalRecords is the size of memory.
        meta = {
            "matchedCount": res.matched_count,
            "totalRecords": res.total_records,
            "symbolicTokens": res.symbolic_tokens.tokens,
            "canonicalTokens": res.canonical_tokens.tokens,
            "reductionPct": res.reduction_pct,
            "constraintRetentionPct": res.constraint_retention_pct,
            "constraintsOmitted": res.constraints_omitted,
            "staleDriftCount": res.stale_drift_count,
            "autoExpandedCount": res.auto_expanded_count,
            "symbolRefs": [
                {
                    "symbolId": r.symbol_id,
                    "sourceId": r.source_id,
                    "tier": r.tier,
                    "autoExpanded": r.auto_expanded,
                    "status": r.validation.status,
                    "evidence": r.evidence,
                    "freshness": outcome.of(cans[r.symbol_id]) if r.symbol_id in cans else UNTRACKED,
                }
                for r in res.symbol_refs
            ],
            "moreRefs": [
                {"symbolId": r.symbol_id, "sourceId": r.source_id, **({"note": r.note} if r.note else {})}
                for r in res.more_refs
            ],
            "refreshedFiles": outcome.files(REFRESHED),
            "staleFiles": [
                {"file": rel, "reason": outcome.reasons.get((p, rel), "changed since ingest")}
                for (p, rel), s in sorted(outcome.status.items())
                if s == STALE
            ],
            "missingFiles": outcome.files(MISSING),
        }
        # Raw-equivalent = source text of the records this answer returned. Not
        # res.canonical_tokens: that covers every record in memory, not the matches.
        raw = sum(estimate_bpe_tokens(c.canonical_text).tokens for c in cans.values())
        top = cans.get(res.symbol_refs[0].symbol_id) if res.symbol_refs else None
        low = estimate_bpe_tokens(top.canonical_text).tokens if top is not None else 0  # the top result only
        usage.update(project=project, raw=raw, low=low, records=res.matched_count)
        payload = "\n".join(notices + [res.context_payload]) if notices else res.context_payload
        # Details for programs go in _meta, which clients don't put in front of the model. Everything
        # the model needs to act on (stale files, drift, omitted constraints) is in the text.
        return {"content": [{"type": "text", "text": payload}], "_meta": {CONTEXT_META_KEY: meta}}

    if tool_name == "rsym_projects":
        projects = _project_summaries(engine)
        usage.update(raw=0, low=0, records=len(projects))  # pure overhead: counts against the savings
        return {"content": [{"type": "text", "text": json.dumps(projects, indent=2)}], "structuredContent": {"projects": projects}}

    if tool_name == "rsym_index":
        project = str(args["project"]) if args.get("project") else None
        source_prefix = str(args["source_prefix"]) if args.get("source_prefix") else None
        if args.get("format") == "json":
            cards = _index_cards(engine, project, source_prefix)
            scoped = engine.index(project=project, source_prefix=source_prefix)
            scoped_raw = sum(estimate_bpe_tokens(can.canonical_text).tokens for can, _s, _v in scoped)
            usage.update(
                label="rsym_index:json",  # UI data (Workbench tab), kept apart from agent reads
                project=project,
                raw=scoped_raw,
                low=scoped_raw // len(scoped) if scoped else 0,
                records=len(scoped),
            )
            return {"content": [{"type": "text", "text": json.dumps(cards, ensure_ascii=False)}], "structuredContent": {"cards": cards}}
        text, raw_tokens, n_records = render_brief(
            engine, project=project, source_prefix=source_prefix, max_tokens=int(args.get("max_tokens") or 2000)
        )
        # Conservative: one average-sized record of those the brief shows.
        usage.update(label=BRIEF_LABEL, project=project, raw=raw_tokens, low=raw_tokens // n_records if n_records else 0, records=n_records)
        return {"content": [{"type": "text", "text": text}]}

    if tool_name == "rsym_ingest":
        if not getattr(engine, "allow_path_ingest", True):
            return {"isError": True, "content": [{"type": "text", "text": "rsym_ingest is disabled on this transport (set RSYM_HTTP_ALLOW_INGEST=1 to enable over HTTP)."}]}
        from .ingest import format_report, ingest_path  # local import: ingest depends on engine

        try:
            report = ingest_path(
                engine,
                str(args.get("path", "")),
                project=str(args["project"]) if args.get("project") else None,
                evidence=str(args.get("evidence") or "source"),
                prune=bool(args.get("prune")),
                exclude=_opt_str_list(args.get("exclude")),
                storage=engine.primary_storage,
            )
        except (FileNotFoundError, ValueError) as exc:
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        text = format_report(report)
        budget = int(args.get("brief_max_tokens", 1500) or 0)
        if budget > 0:
            single = report.records and len({r.rel_path for r in report.records}) == 1
            prefix = report.records[0].source_id.split("#", 1)[0] if single else None
            text += "\n\n" + build_brief(engine, project=report.project, source_prefix=prefix, max_tokens=budget)
        return {"content": [{"type": "text", "text": text}]}

    if tool_name == "rsym_expand":
        res = engine.expand(str(args.get("ref_id", "")))
        if not res.ok or res.canonical is None or res.symbolic is None or res.validation is None or res.expanded_tokens is None:
            return {"isError": True, "content": [{"type": "text", "text": res.error or "Expand failed."}]}
        warning = (
            ["WARNING: source file changed since ingest; this text may be out of date. Re-run rsym_ingest."]
            if record_freshness(engine, res.canonical) in (STALE, MISSING)
            else []
        )
        expanded = estimate_bpe_tokens(res.canonical.canonical_text).tokens
        usage.update(project=res.canonical.project, raw=expanded, low=expanded, records=1)
        text = "\n".join(
            warning
            + [
                f"CANONICAL_ID: {res.canonical.id}",
                f"SYMBOL_ID: {res.symbolic.symbol_id}",
                f"SOURCE: {res.canonical.source_id}",
                f"TIER: {res.canonical.tier}",
                f"SHA256: {res.canonical.sha256}",
                f"VALIDATION: {res.validation.status} ({res.validation.notes})",
                f"EXPANDED_TOKENS: {res.expanded_tokens.tokens}",
                "",
                "--- CANONICAL EVIDENCE ---",
                res.canonical.canonical_text,
            ]
        )
        return {"content": [{"type": "text", "text": text}]}

    if tool_name == "rsym_store":
        tier_raw = args.get("tier")
        tier = tier_raw if tier_raw in ("durable", "volatile") else None
        res = engine.store(
            RsymStoreInput(
                title=str(args.get("title", "")),
                project=str(args.get("project", "")),
                source_id=str(args.get("source_id", "")),
                domain=str(args.get("domain", "general")),
                tier=tier,
                canonical_text=str(args.get("canonical_text", "")),
                observations=_opt_str_list(args.get("observations")),
                constraints=_opt_str_list(args.get("constraints")),
                open_tasks=_opt_str_list(args.get("open_tasks")),
                evidence=str(args["evidence"]) if args.get("evidence") else None,
            )
        )
        if not res.ok or res.canonical is None or res.symbolic is None or res.validation is None:
            return {"isError": True, "content": [{"type": "text", "text": res.error or "Store failed."}]}
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "status": "stored",
                            "canonicalId": res.canonical.id,
                            "symbolId": res.symbolic.symbol_id,
                            "sourceId": res.canonical.source_id,
                            "tier": res.stored_in_tier,
                            "sha256": res.canonical.sha256,
                            "validation": res.validation.status,
                            "evidence": res.canonical.metadata.get("EVIDENCE"),
                            "constraintsCount": len(res.canonical.constraints),
                            "piiRedactions": res.pii_redactions,
                        },
                        indent=2,
                    ),
                }
            ]
        }

    if tool_name == "rsym_update_canonical":
        res = engine.update_canonical(
            RsymUpdateCanonicalInput(
                ref_id=str(args.get("ref_id", "")),
                canonical_text=str(args.get("canonical_text", "")),
                title=args.get("title") if isinstance(args.get("title"), str) else None,
                constraints=_opt_str_list(args.get("constraints")),
                open_tasks=_opt_str_list(args.get("open_tasks")),
            )
        )
        if not res.ok or res.canonical is None or res.symbolic is None or res.validation is None:
            return {"isError": True, "content": [{"type": "text", "text": res.error or "Update failed."}]}
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "status": "updated_stale" if res.marked_stale else "updated_unchanged",
                            "canonicalId": res.canonical.id,
                            "symbolId": res.symbolic.symbol_id,
                            "sha256": res.canonical.sha256,
                            "validation": res.validation.status,
                            "markedStale": res.marked_stale,
                            "piiRedactions": res.pii_redactions,
                        },
                        indent=2,
                    ),
                }
            ]
        }

    if tool_name == "rsym_reindex":
        res = engine.reindex(
            RsymReindexInput(
                ref_id=str(args.get("ref_id", "")),
                observations=_opt_str_list(args.get("observations")),
                constraints=_opt_str_list(args.get("constraints")),
                open_tasks=_opt_str_list(args.get("open_tasks")),
            )
        )
        if not res.ok or res.canonical is None or res.symbolic is None or res.validation is None:
            return {"isError": True, "content": [{"type": "text", "text": res.error or "Reindex failed."}]}
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "status": "reindexed",
                            "canonicalId": res.canonical.id,
                            "symbolId": res.symbolic.symbol_id,
                            "previousSha256": res.previous_sha256,
                            "newSha256": res.new_sha256,
                            "validation": res.validation.status,
                        },
                        indent=2,
                    ),
                }
            ]
        }

    return {"isError": True, "content": [{"type": "text", "text": f'Unknown MCP tool "{tool_name}".'}]}


def handle_jsonrpc_message(engine: RsymEngine, rpc: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
    """
    Process a single JSON-RPC 2.0 MCP message.
    Returns (http_status_code, response_dict_or_None_for_notifications).
    """
    if rpc.get("jsonrpc") != "2.0" or not isinstance(rpc.get("method"), str):
        return (
            400,
            {
                "jsonrpc": "2.0",
                "id": rpc.get("id"),
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
            },
        )

    method = rpc["method"]
    req_id = rpc.get("id")

    if "id" not in rpc:
        # A notification (initialized, cancelled, ...) never gets a reply, not even an error.
        return (202, None)

    if method == "initialize":
        return (
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            },
        )

    if method == "ping":
        return (200, {"jsonrpc": "2.0", "id": req_id, "result": {}})

    if method == "tools/list":
        return (200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list_tools(engine)}})

    if method == "tools/call":
        params = rpc.get("params") if isinstance(rpc.get("params"), dict) else {}
        tool_name = params.get("name", "") if isinstance(params.get("name"), str) else ""
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            result = dispatch_tool_call(engine, tool_name, tool_args)
            return (200, {"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as exc:
            return (
                500,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": str(exc)},
                },
            )

    return (
        404,
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        },
    )
