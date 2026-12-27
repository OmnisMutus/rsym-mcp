"""Render a whole-document / whole-project brief (the MCP `rsym_index` tool).

Modelled on the web workbench's "Copy Full AI Index" pack: a header with the protocol,
then one card per record. When full cards exceed the token budget it falls back to one
line per record. When those don't fit either and there are several files, it draws a map:
the folders with their sizes, then the files most likely to explain the project.
"""

from __future__ import annotations

import re
from collections import Counter

from .dsl import estimate_bpe_tokens, omitted_constraints_field, stored_omitted_constraints
from .engine import RsymEngine, card_omitted_constraints
from .freshness import MISSING, STALE, card_freshness, record_file_key, scoped_freshness
from .prose import shorten
from .types import CanonicalRecord, SymbolicRecord, ValidationReport

_MAX_LISTED_FILES = 8
_MAP_SHARE = 0.4  # of the budget, at most, for the folder list
_FOLDER_NAMES = 3  # file names shown per folder

Row = tuple[CanonicalRecord, SymbolicRecord, ValidationReport]

# Files that tend to explain a project, and folders that rarely do.
_OVERVIEW = re.compile(r"^(readme|context|architecture|overview|design|spec|plan|roadmap|claude|agents)\b", re.IGNORECASE)
_ENTRY = re.compile(r"^(main|app|index|server|cli|engine|core|lib|mod|api)\.\w+$", re.IGNORECASE)
_SIDE = re.compile(
    r"(^|[/_.-])(tests?|specs?|fixtures?|examples?|samples?|results?|renders?|generated|gen|vendor|third_party|dist|build|archive|old|delete|tmp|fonts?)([/_.-]|$)",
    re.IGNORECASE,
)


_BOILERPLATE = re.compile(r"^(licen[cs]e|copying|notice|__main__|__init__)\b", re.IGNORECASE)


def _folder(rel: str) -> str:
    """The first two folder levels of a path; "." for files at the top."""
    return "/".join(rel.replace("\\", "/").split("/")[:-1][:2]) or "."


def _weight(rel: str, constraints: int) -> float:
    """How likely a file is to explain the project, from its name, place and number of rules."""
    rel = rel.replace("\\", "/")
    name = rel.rsplit("/", 1)[-1]
    score = min(constraints, 6) * 0.3 - rel.count("/") * 0.4
    if _OVERVIEW.search(name):
        score += 3
    elif _ENTRY.match(name):
        score += 2
    if _SIDE.search(rel) or _BOILERPLATE.search(name):
        score -= 4
    return score


def _key_order(files: dict[str, list[Row]]) -> list[str]:
    """Files by weight; each pick makes the next from the same folder less likely, so folders share the list."""
    weights = {rel: _weight(rel, sum(len(s.constraints) for _c, s, _v in rows)) for rel, rows in files.items()}
    queues: dict[str, list[str]] = {}
    for rel in sorted(files, key=lambda r: (-weights[r], r.lower())):
        queues.setdefault(_folder(rel), []).append(rel)
    taken: Counter[str] = Counter()
    order: list[str] = []
    while queues:
        best = max(queues, key=lambda d: (weights[queues[d][0]] - 0.5 * taken[d], -taken[d]))
        order.append(queues[best].pop(0))
        taken[best] += 1
        if not queues[best]:
            del queues[best]
    return order


def _folder_lines(files: dict[str, list[Row]], order: list[str], budget: int) -> list[str]:
    """One line per folder, largest first, naming its most telling files; [] when there is only one folder."""
    folders: dict[str, list[str]] = {}
    for rel in order:
        folders.setdefault(_folder(rel), []).append(rel)
    if len(folders) < 2:
        return []
    ranked = sorted(folders.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    lines: list[str] = []
    used = 0
    for i, (folder, rels) in enumerate(ranked):
        names = ", ".join(shorten(r.replace("\\", "/").rsplit("/", 1)[-1], 40) for r in rels[:_FOLDER_NAMES])
        more = ", ..." if len(rels) > _FOLDER_NAMES else ""
        records = sum(len(files[r]) for r in rels)
        size = f"{len(rels)} file{'s' if len(rels) != 1 else ''}" + (f", {records} records" if records != len(rels) else "")
        line = f"  {folder}/ ({size}): {names}{more}"
        cost = estimate_bpe_tokens(line).tokens
        if used + cost > budget:
            rest = ranked[i:]
            lines.append(f"  ... {len(rest)} more folder(s), {sum(len(r) for _f, r in rest)} file(s)")
            break
        lines.append(line)
        used += cost
    return ["FOLDERS:", *lines, "KEY FILES:"]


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

    def raw_of(shown: list[Row]) -> int:
        return sum(estimate_bpe_tokens(can.canonical_text).tokens for can, _s, _v in shown)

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

    cards: list[str] = []
    size = 0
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
        size += estimate_bpe_tokens(block).tokens
        if size > max_tokens * 1.2:  # clearly too big: don't render the rest
            break
    if len(cards) == len(rows):
        full = "\n\n".join(cards)
        full_tok = estimate_bpe_tokens(full).tokens
        if full_tok <= max_tokens:
            raw_tokens = raw_of(rows)
            return header("full cards", full_tok, len(rows), raw_tokens) + "\n" + full, raw_tokens, len(rows)

    def line_of(parts: list[Row], section: bool) -> str:
        """One line for a record, or for a file (its first record, with the rules of all its parts)."""
        can, sym, _val = parts[0]
        where = can.metadata.get("FILE", can.source_id)
        if section and can.metadata.get("SECTION"):
            where += f" › {can.metadata['SECTION']}"
        gist = sym.observations[0] if sym.observations else (sym.constraints[0] if sym.constraints else "")
        flag = "".join(f" [{s}]" for s in sorted({v.status for _c, _s, v in parts} - {"VERIFIED"}))
        fresh = card_freshness(lookup, can)
        if fresh in (STALE, MISSING):
            flag += f" [{fresh.upper()}]"
        if len(parts) > 1:
            flag += f" ({len(parts)} parts)"
        kept = sum(len(s.constraints) for _c, s, _v in parts)
        omitted = sum(card_omitted_constraints(s, c) for c, s, _v in parts)
        extra = f" · {kept} constraint(s)" if kept or omitted else ""
        if omitted:
            extra += f" (+{omitted} omitted)"
        return f"[{sym.symbol_id}] {shorten(where, 120)}{flag} — {shorten(gist, 110)}{extra}"

    def fill(groups: list[list[Row]], section: bool, budget: int) -> tuple[list[str], int]:
        lines: list[str] = []
        used = 0
        for parts in groups:
            line = line_of(parts, section)
            cost = estimate_bpe_tokens(line).tokens
            if used + cost > budget:
                break
            lines.append(line)
            used += cost
        return lines, used

    files: dict[str, list[Row]] = {}
    for row in rows:
        files.setdefault(row[0].metadata.get("FILE") or row[0].source_id.split("#", 1)[0], []).append(row)

    lines, used = fill([[row] for row in rows], True, max_tokens)
    if len(lines) == len(rows) or len(files) == 1:
        shown = rows[: len(lines)]
        if len(shown) < len(rows):
            lines.append(
                f"... {len(rows) - len(shown)} more record(s) not shown; narrow with project= or source_prefix=, or raise max_tokens."
            )
        raw_tokens = raw_of(shown)
        return header("one line per record", used, len(shown), raw_tokens) + "\n" + "\n".join(lines), raw_tokens, len(shown)

    order = _key_order(files)
    top = _folder_lines(files, order, int(max_tokens * _MAP_SHARE))
    top_cost = estimate_bpe_tokens("\n".join(top)).tokens if top else 0
    lines, used = fill([files[rel] for rel in order], False, max_tokens - top_cost)
    shown = [files[rel][0] for rel in order[: len(lines)]]
    if len(lines) == len(files):
        # Every file is listed: use the room left for the sections of the long ones.
        rest = [row for rel in order for row in files[rel][1:]]
        more, extra_used = fill([[row] for row in rest], True, max_tokens - top_cost - used)
        if more:
            lines += ["SECTIONS:", *more]
            used += extra_used
            shown += rest[: len(more)]
        if len(more) < len(rest):
            lines.append(f"... {len(rest) - len(more)} more section(s) not listed; narrow with source_prefix=, or raise max_tokens.")
    else:
        lines.append(
            f"... {len(files) - len(lines)} more file(s) not listed. Search with rsym_context, or list a folder with "
            "source_prefix=<project>:<folder>/ (lower-case project)."
        )
    raw_tokens = raw_of(shown)
    return header(f"map of {len(files)} files", top_cost + used, len(shown), raw_tokens) + "\n" + "\n".join(top + lines), raw_tokens, len(shown)
