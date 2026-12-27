"""Render a whole-document / whole-project brief (the MCP `rsym_index` tool).

Modelled on the web workbench's "Copy Full AI Index" pack: a header with the protocol,
then one card per record. When full cards exceed the token budget it falls back to one
line per record, then truncates with a note on how to narrow the scope.
"""

from __future__ import annotations

from .dsl import estimate_bpe_tokens, omitted_constraints_field, stored_omitted_constraints
from .engine import RsymEngine, card_omitted_constraints
from .freshness import MISSING, STALE, card_freshness, record_file_key, scoped_freshness
from .prose import shorten

_MAX_LISTED_FILES = 8


def _names(files: list[str]) -> str:
    shown = ", ".join(files[:_MAX_LISTED_FILES])
    return shown + (f", +{len(files) - _MAX_LISTED_FILES} more" if len(files) > _MAX_LISTED_FILES else "")


def _freshness_line(lookup: dict[tuple[str, str], str], rows: list) -> str:
    stale: list[str] = []
    missing: list[str] = []
    seen: set[tuple[str, str]] = set()
    for can, _s, _v in rows:
        key = record_file_key(can)
        if key in seen:
            continue
        seen.add(key)
        status = lookup.get(key)
        if status == STALE:
            stale.append(key[1])
        elif status == MISSING:
            missing.append(key[1])
    parts = []
    if stale:
        parts.append(f"STALE: {len(stale)} file(s) changed since ingest: {_names(stale)} (re-run rsym_ingest).")
    if missing:
        parts.append(f"MISSING: {len(missing)} file(s) gone since ingest: {_names(missing)}.")
    return " ".join(parts)

PROTOCOL_LINE = (
    "PROTOCOL: Reason from these cards; CONSTRAINT lines are verbatim from the source. "
    "Call rsym_expand <SYMBOL_REF> for exact text of one record, or rsym_context <question> to search."
)


def build_brief(
    engine: RsymEngine,
    *,
    project: str | None = None,
    source_prefix: str | None = None,
    max_tokens: int = 2000,
) -> str:
    return render_brief(engine, project=project, source_prefix=source_prefix, max_tokens=max_tokens)[0]


def render_brief(
    engine: RsymEngine,
    *,
    project: str | None = None,
    source_prefix: str | None = None,
    max_tokens: int = 2000,
) -> tuple[str, int, int]:
    """Return (brief text, raw canonical tokens of the records it shows, how many it shows)."""
    rows = engine.index(project=project, source_prefix=source_prefix)
    scope = " ".join(p for p in (f"project={project}" if project else "", f"source={source_prefix}" if source_prefix else "") if p) or "all records"
    if not rows:
        return f"# RSYM_BRIEF\nSCOPE: {scope}\nNo records found. Ingest first with rsym_ingest <path>.", 0, 0

    stale = sum(1 for _c, _s, v in rows if v.status != "VERIFIED")
    lookup = scoped_freshness(engine, [c for c, _s, _v in rows])
    fresh_line = _freshness_line(lookup, rows)

    def raw_of(n: int) -> int:
        return sum(estimate_bpe_tokens(can.canonical_text).tokens for can, _s, _v in rows[:n])

    def header(mode: str, body_tokens: int, shown: int, raw_tokens: int) -> str:
        partial = shown < len(rows)
        lines = [
            f"# RSYM_BRIEF ({mode})",
            f"SCOPE: {scope} · {len(rows)} records{f' ({shown} shown)' if partial else ''} · ~{body_tokens:,} tok here vs ~{raw_tokens:,} tok raw{' for those shown' if partial else ''}",
            PROTOCOL_LINE,
        ]
        if fresh_line:
            lines.append(fresh_line)
        if stale:
            lines.append(f"WARNING: {stale} record(s) not VERIFIED (source changed); rsym_expand them or re-ingest.")
        return "\n".join(lines) + "\n"

    cards = []
    for can, sym, val in rows:
        block = sym.rendered_block
        omitted = card_omitted_constraints(sym, can)
        if omitted and not stored_omitted_constraints(sym.header_fields):
            # Card from an older extractor: it was stored without the notice.
            field = omitted_constraints_field(omitted)
            block += f"\n{field['key']}: {field['value']}"
        if val.status != "VERIFIED":
            block = f"STATUS: {val.status}\n{block}"
        cards.append(block)
    full = "\n\n".join(cards)
    full_tok = estimate_bpe_tokens(full).tokens
    if full_tok <= max_tokens:
        raw_tokens = raw_of(len(rows))
        return header("full cards", full_tok, len(rows), raw_tokens) + "\n" + full, raw_tokens, len(rows)

    lines: list[str] = []
    used = 0
    shown = 0
    for i, (can, sym, val) in enumerate(rows):
        meta = can.metadata
        where = meta.get("FILE", can.source_id)
        if meta.get("SECTION"):
            where += f" › {meta['SECTION']}"
        gist = sym.observations[0] if sym.observations else (sym.constraints[0] if sym.constraints else "")
        flag = "" if val.status == "VERIFIED" else f" [{val.status}]"
        fresh = card_freshness(lookup, can)
        if fresh in (STALE, MISSING):
            flag += f" [{fresh.upper()}]"
        omitted = card_omitted_constraints(sym, can)
        extra = f" · {len(sym.constraints)} constraint(s)" if sym.constraints or omitted else ""
        if omitted:
            extra += f" (+{omitted} omitted)"
        line = f"[{sym.symbol_id}] {shorten(where, 120)}{flag} — {shorten(gist, 110)}{extra}"
        cost = estimate_bpe_tokens(line).tokens
        if used + cost > max_tokens:
            lines.append(
                f"... {len(rows) - i} more record(s) not shown; narrow with project= or source_prefix=, or raise max_tokens."
            )
            break
        lines.append(line)
        used += cost
        shown += 1
    raw_tokens = raw_of(shown)
    return header("one line per record", used, shown, raw_tokens) + "\n" + "\n".join(lines), raw_tokens, shown
