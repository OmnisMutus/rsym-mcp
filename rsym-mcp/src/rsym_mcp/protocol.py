"""Shared MCP JSON-RPC 2.0 5-tool dispatcher used by both stdio and Streamable HTTP transports."""

from __future__ import annotations

import json
from typing import Any

from .brief import build_brief
from .engine import RsymEngine
from .freshness import MISSING, STALE, UNTRACKED, card_freshness, file_freshness, record_file_key, record_freshness, scoped_freshness
from .types import (
    EVIDENCE_CLASSES,
    RsymContextRequest,
    RsymReindexInput,
    RsymStoreInput,
    RsymUpdateCanonicalInput,
)

SERVER_NAME = "rsym-mcp"
SERVER_VERSION = "0.2.0"
MCP_PROTOCOL_VERSION = "2025-03-26"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "rsym_context",
        "description": "Retrieve compact, hash-verified symbolic context relevant to a query instead of stuffing full documents into the prompt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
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
            "Return the brief for a project or file: every record's card (or one line per record if "
            "that exceeds max_tokens). Read this instead of the raw document, then rsym_expand only what you need. "
            "A STALE/MISSING line means source files changed or vanished since ingest; JSON cards carry a freshness field."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "source_prefix": {"type": "string", "description": "e.g. 'myproj:docs/spec.md' for one file."},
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
]


def _project_summaries(engine: RsymEngine) -> list[dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    lookup = file_freshness(engine)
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
            "rawTokens": len(can.canonical_text) // 4,
        }
        for can, sym, validation in rows
    ]


def _opt_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [str(v) for v in value]


def dispatch_tool_call(engine: RsymEngine, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Execute one of the RSYM MCP tools and return an MCP tool result dict."""
    if tool_name == "rsym_context":
        query = args.get("query", "")
        if not isinstance(query, str) or not query.strip():
            return {"isError": True, "content": [{"type": "text", "text": "rsym_context requires a non-empty query string."}]}
        res = engine.context(
            RsymContextRequest(
                query=query,
                max_tokens=int(args.get("max_tokens", 400)),
                include_constraints=bool(args.get("include_constraints", True)),
                auto_expand_if_under_tokens=int(args.get("auto_expand_if_under_tokens", 0)),
            )
        )
        meta = {
            "matchedCount": res.matched_count,
            "totalRecords": res.total_records,
            "symbolicTokens": res.symbolic_tokens.tokens,
            "canonicalTokens": res.canonical_tokens.tokens,
            "reductionPct": res.reduction_pct,
            "constraintRetentionPct": res.constraint_retention_pct,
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
                }
                for r in res.symbol_refs
            ],
        }
        return {
            "content": [{"type": "text", "text": f"{res.context_payload}\n\n# RSYM_META\n{json.dumps(meta, indent=2)}"}]
        }

    if tool_name == "rsym_projects":
        projects = _project_summaries(engine)
        return {"content": [{"type": "text", "text": json.dumps(projects, indent=2)}], "structuredContent": {"projects": projects}}

    if tool_name == "rsym_index":
        project = str(args["project"]) if args.get("project") else None
        source_prefix = str(args["source_prefix"]) if args.get("source_prefix") else None
        if args.get("format") == "json":
            cards = _index_cards(engine, project, source_prefix)
            return {"content": [{"type": "text", "text": json.dumps(cards, ensure_ascii=False)}], "structuredContent": {"cards": cards}}
        text = build_brief(engine, project=project, source_prefix=source_prefix, max_tokens=int(args.get("max_tokens") or 2000))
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

    if method == "notifications/initialized":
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
        return (200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}})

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
