"""
Local file/folder packer turning a file or repository folder into a compact,
SHA-256-verified RSYM_LLM_HANDOFF_PACK with initial-pass clustering and verbatim constraints.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .dsl import estimate_bpe_tokens
from .extractors import count_omitted_constraints, extract_constraints_from_canonical, extract_open_tasks_from_canonical
from .hashing import scrub_pii, sha256_hex

SKIP_DIRS = frozenset(
    {
        ".git", "node_modules", "dist", "build", ".next", ".venv", "venv",
        "__pycache__", "target", "coverage", ".turbo", ".cache", ".rsym",
    }
)
SKIP_FILES = frozenset(
    {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock", ".ds_store"}
)
ALLOWED_EXTS = frozenset(
    {
        ".md", ".txt", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        ".rs", ".go", ".java", ".kt", ".c", ".cpp", ".h", ".hpp", ".cs",
        ".json", ".yaml", ".yml", ".toml", ".sql", ".sh", ".tex", ".csv", ".ini",
    }
)

_HEADING_REGEX = re.compile(
    r"^(?:#{1,4}\s+.+|(?:Part|Chapter|Section|Appendix)\s+[A-Z0-9][A-Za-z0-9.\-]*\b.{0,100}|[A-Z][A-Z0-9 _\-/:]{4,60})$"
)
_LOWERCASE_FALSE_HEADING = re.compile(r"^[a-z]")


@dataclass
class PackCluster:
    symbol_ref: str
    title: str
    scope: str
    source_id: str
    raw_text: str
    raw_tokens: int
    raw_words: int
    observations: list[str]
    constraints: list[str]
    open_tasks: list[str]
    sha256_short: str
    constraints_omitted: int = 0  # found in the section but not listed


@dataclass
class PackResult:
    source_label: str
    clusters: list[PackCluster]
    raw_tokens: int
    pack_tokens: int
    reduction_pct: float
    handoff_markdown: str


def _clean_title(raw: str) -> str:
    cleaned = re.sub(r"\s*\(merged\)", "", raw, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"^#{1,6}\s+", "", cleaned).strip()
    return cleaned[:92] if len(cleaned) > 92 else cleaned


def _split_document_sections(text: str, filename: str, target_clusters: int) -> list[tuple[str, str]]:
    """Divide a single large document into logical sections on the initial pass."""
    lines = text.splitlines()
    sections: list[tuple[str, list[str]]] = []
    current_title = f"{filename} Overview"
    current_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        is_heading = (
            bool(stripped)
            and len(stripped) <= 110
            and not _LOWERCASE_FALSE_HEADING.match(stripped)
            and bool(_HEADING_REGEX.match(stripped))
        )
        if is_heading and current_lines:
            sections.append((current_title, current_lines))
            current_title = _clean_title(stripped)
            current_lines = [line]
        else:
            current_lines.append(line)

    if current_lines:
        sections.append((current_title, current_lines))

    if len(sections) <= 1 and len(lines) >= 24:
        chunk_count = max(2, min(target_clusters, max(2, len(lines) // 25)))
        chunk_size = max(1, (len(lines) + chunk_count - 1) // chunk_count)
        sections = []
        for idx in range(0, len(lines), chunk_size):
            part = lines[idx : idx + chunk_size]
            first_meaningful = next((l.strip() for l in part if len(l.strip()) >= 8), f"Part {len(sections) + 1}")
            title = (
                _clean_title(first_meaningful)
                if not _LOWERCASE_FALSE_HEADING.match(first_meaningful)
                else f"{filename} Section {len(sections) + 1}"
            )
            sections.append((title, part))

    return [(t, "\n".join(body).strip()) for t, body in sections if "\n".join(body).strip()]


def _merge_sections_to_budget(sections: list[tuple[str, str]], max_clusters: int) -> list[tuple[str, str]]:
    if len(sections) <= max_clusters:
        return sections
    grouped: list[tuple[str, str]] = []
    bucket_size = (len(sections) + max_clusters - 1) // max_clusters
    for i in range(0, len(sections), bucket_size):
        chunk = sections[i : i + bucket_size]
        base_title = _clean_title(chunk[0][0])
        title = base_title if len(chunk) == 1 else f"{base_title} (+{len(chunk) - 1} merged)"
        body = "\n\n".join(c[1] for c in chunk)
        grouped.append((title, body))
    return grouped


def _make_slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return slug[:36] or "cluster"


def _make_project_tag(title: str) -> str:
    words = [w for w in re.split(r"[^A-Za-z0-9]+", title.upper()) if len(w) >= 2]
    if len(words) >= 2:
        return f"{words[0][:4]}_{words[1][:4]}"
    return words[0][:8] if words else "DOC"


def _build_cluster(idx: int, title: str, scope: str, body: str) -> PackCluster:
    cleaned, _ = scrub_pii(body)
    tok = estimate_bpe_tokens(cleaned)
    proj = _make_project_tag(title)
    symbol_ref = f"SYM_{proj}_{idx:02d}"
    source_id = f"{_make_slug(title)}_{idx:02d}"
    constraints = extract_constraints_from_canonical(cleaned, max_items=4)
    tasks = extract_open_tasks_from_canonical(cleaned, max_items=3)

    obs: list[str] = []
    for raw_line in cleaned.splitlines():
        s = re.sub(r"^(?://+|#+|[-*•])\s*", "", raw_line.strip()).strip()
        if len(s) >= 20 and s not in constraints and s not in tasks:
            obs.append(s if len(s) <= 140 else s[:137].rstrip() + "...")
        if len(obs) >= 3:
            break

    return PackCluster(
        symbol_ref=symbol_ref,
        title=title,
        scope=scope,
        source_id=source_id,
        raw_text=cleaned,
        raw_tokens=tok.tokens,
        raw_words=tok.words,
        observations=obs,
        constraints=constraints,
        constraints_omitted=count_omitted_constraints(cleaned, constraints),
        open_tasks=tasks,
        sha256_short="0x" + sha256_hex(cleaned)[:8].upper(),
    )


def pack_path(target: str | Path, max_clusters: int = 8) -> PackResult:
    """Pack a single file or directory into a hash-verified RSYM_LLM_HANDOFF_PACK."""
    p = Path(target).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {p}")

    max_c = max(1, min(24, int(max_clusters)))
    raw_sections: list[tuple[str, str, str]] = []

    if p.is_file():
        text = p.read_text(encoding="utf-8", errors="replace")
        split = _split_document_sections(text, p.name, max_c)
        merged = _merge_sections_to_budget(split, max_c)
        for i, (title, body) in enumerate(merged, start=1):
            raw_sections.append((title, f"Section {i} of {p.name}", body))
        source_label = p.name
    else:
        collected: list[tuple[str, str]] = []
        for root, dirs, files in os.walk(p):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for fname in sorted(files):
                if fname.lower() in SKIP_FILES:
                    continue
                fpath = Path(root) / fname
                if fpath.suffix.lower() not in ALLOWED_EXTS:
                    continue
                try:
                    raw_bytes = fpath.read_bytes()
                    if b"\x00" in raw_bytes[:2048]:
                        continue
                    rel = fpath.relative_to(p).as_posix()
                    collected.append((rel, raw_bytes.decode("utf-8", errors="replace")))
                except OSError:
                    continue

        if not collected:
            raise ValueError(f"No readable source/text files found under {p}")

        by_group: dict[str, list[tuple[str, str]]] = {}
        for rel, content in collected:
            top = rel.split("/", 1)[0] if "/" in rel else rel
            by_group.setdefault(top, []).append((rel, content))

        expanded = [
            (
                group,
                "\n\n".join(f"### FILE: {rel}\n{txt}" for rel, txt in items),
            )
            for group, items in sorted(by_group.items())
        ]
        merged = _merge_sections_to_budget(expanded, max_c)
        for title, body in merged:
            raw_sections.append((title, f"Directory/file cluster from {p.name}", body))
        source_label = p.name

    clusters = [
        _build_cluster(idx, title, scope, body)
        for idx, (title, scope, body) in enumerate(raw_sections, start=1)
    ]
    total_raw_tokens = sum(c.raw_tokens for c in clusters)

    body_lines: list[str] = []
    for c in clusters:
        body_lines.append(f"## [{c.symbol_ref}] {c.title}")
        body_lines.append(f"SYMBOL_REF: {c.symbol_ref}")
        body_lines.append(f"SCOPE: {c.scope}")
        body_lines.append(f"RAW_SIZE: {c.raw_tokens} tok ({c.raw_words} words)")
        if c.observations:
            body_lines.append("OBSERVATIONS:")
            for o in c.observations:
                body_lines.append(f"  {o}")
        if c.constraints:
            body_lines.append("CONSTRAINT:")
            for con in c.constraints:
                body_lines.append(f"  {con}")
        if c.constraints_omitted:
            body_lines.append(f"CONSTRAINTS_OMITTED: {c.constraints_omitted} more in the source")
        if c.open_tasks:
            body_lines.append("OPEN_TASK:")
            for t in c.open_tasks:
                body_lines.append(f"  {t}")
        body_lines.append(f"SOURCE: {c.source_id}")
        body_lines.append(f"CANONICAL_HASH: {c.sha256_short}")
        body_lines.append("")

    body_str = "\n".join(body_lines).strip()
    draft_pack_tokens = estimate_bpe_tokens(body_str).tokens + 75
    reduction_pct = (
        round(((total_raw_tokens - draft_pack_tokens) / total_raw_tokens) * 100, 2)
        if total_raw_tokens > 0
        else 0.0
    )
    header = "\n".join(
        [
            "# RSYM_LLM_HANDOFF_PACK (Hash-Verified Symbolic Index)",
            f"SOURCE: {source_label}",
            f"CLUSTERS: {len(clusters)} hash-verified records",
            f"TOKEN_ESTIMATE: ~{draft_pack_tokens:,} tok vs {total_raw_tokens:,} raw tok ({-reduction_pct:+.2f}%)",
            "PROTOCOL: Reason from these symbols and preserve every CONSTRAINT verbatim. Ask to expand a SYMBOL_REF when exact canonical text is needed.",
            "",
        ]
    )
    full_markdown = f"{header}\n{body_str}\n"
    actual_pack_tokens = estimate_bpe_tokens(full_markdown).tokens
    actual_reduction = (
        round(((total_raw_tokens - actual_pack_tokens) / total_raw_tokens) * 100, 2)
        if total_raw_tokens > 0
        else 0.0
    )
    return PackResult(
        source_label=source_label,
        clusters=clusters,
        raw_tokens=total_raw_tokens,
        pack_tokens=actual_pack_tokens,
        reduction_pct=actual_reduction,
        handoff_markdown=full_markdown,
    )
