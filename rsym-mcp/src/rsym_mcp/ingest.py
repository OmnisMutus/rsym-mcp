"""
Corpus ingester: load a file or folder into durable RSYM memory.

Python port of the web workbench's `corpusIngestor.ts`, adapted for persistent memory.
The browser version squeezes a whole upload into at most 14 clusters, which suits a
one-off demo. Here every file becomes its own record (large files are split into
sections at paragraph/heading boundaries), so `rsym_expand` returns a bounded slice and
re-ingesting the same folder updates records in place instead of duplicating them.

Each record's source_id is `<project>:<relative/path>` (plus `#<part>` when split), which
makes ingestion idempotent: unchanged files are skipped by comparing SHA-256 digests.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .dsl import estimate_bpe_tokens
from .engine import RsymEngine
from .extractors import CODE_DOMAIN
from .hashing import scrub_pii, sha256_hex
from .prose import clean_inline, shorten
from .types import EVIDENCE_CLASSES, RsymStoreInput, SourceFile, StorageAdapter

SKIP_DIRS = frozenset(
    {
        ".git", "node_modules", "dist", "build", ".next", ".venv", "venv", "__pycache__",
        "target", "coverage", ".turbo", ".cache", ".rsym", ".playwright-cli", ".pytest_cache",
        ".mypy_cache", ".idea", ".vscode", ".claude",
    }
)
SKIP_FILES = frozenset(
    {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock", "bun.lock", ".ds_store"}
)
BINARY_EXTS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svg", ".mp3", ".mp4", ".wav",
        ".mov", ".avi", ".zip", ".tar", ".gz", ".7z", ".rar", ".pdf", ".exe", ".dll", ".so",
        ".dylib", ".wasm", ".ttf", ".otf", ".woff", ".woff2", ".pyc", ".class", ".o", ".a",
        ".sqlite", ".db", ".lock", ".bin", ".pkl", ".npy", ".parquet",
    }
)
# Never read these: the PII scrubber only recognises some secret formats.
SECRET_FILES = frozenset(
    {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".npmrc", ".pypirc", ".netrc", "credentials.json", "secrets.json"}
)
SECRET_EXTS = frozenset({".pem", ".key", ".p12", ".pfx", ".keystore", ".jks"})
DEFAULT_MAX_SECTION_CHARS = 6000
DEFAULT_MAX_FILE_BYTES = 512 * 1024
MIN_CANONICAL_CHARS = 16

_PARA_SPLIT = re.compile(r"(\n[ \t]*\n)")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\S")


@dataclass
class IngestRecord:
    source_id: str
    rel_path: str
    part: int
    parts: int
    action: str  # "stored" | "updated" | "unchanged" | "failed" | "planned"
    symbol_id: str | None = None
    raw_tokens: int = 0
    card_tokens: int = 0
    error: str | None = None
    redactions: int = 0


@dataclass
class IngestReport:
    root: str
    project: str
    evidence: str
    dry_run: bool
    files_ingested: int = 0
    skipped: list[str] = field(default_factory=list)
    records: list[IngestRecord] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)

    def count(self, action: str) -> int:
        return sum(1 for r in self.records if r.action == action)

    @property
    def raw_tokens(self) -> int:
        return sum(r.raw_tokens for r in self.records)

    @property
    def card_tokens(self) -> int:
        return sum(r.card_tokens for r in self.records)

    @property
    def redactions(self) -> int:
        return sum(r.redactions for r in self.records)

    @property
    def redacted_files(self) -> list[str]:
        return sorted({r.rel_path for r in self.records if r.redactions})


def project_key(project: str) -> str:
    """Normalise a project label the same way the engine does (upper, underscores)."""
    return "_".join(project.strip().upper().split())


def _looks_secret(base: str) -> bool:
    lower = base.lower()
    if lower.startswith(".env") and not lower.endswith((".example", ".sample", ".template")):
        return True
    stem, ext = os.path.splitext(lower)
    if lower in SECRET_FILES or ext in SECRET_EXTS:
        return True
    # Data files named like credentials (e.g. `unconscious_token.txt`); source code such as
    # `tokenizer.py` or docs such as `password-policy.md` are still read.
    return bool(_SECRET_NAME.search(stem)) and ext not in _CODE_OR_DOC_EXTS


_SECRET_NAME = re.compile(r"(token|secret|passw(or)?d|credential|api[_-]?key|private[_-]?key)")
_CODE_OR_DOC_EXTS = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".go", ".java", ".kt", ".c", ".cpp",
     ".h", ".hpp", ".cs", ".rb", ".php", ".swift", ".md", ".rst", ".html", ".css", ".sql"}
)


def matches_exclude(rel_path: str, patterns: tuple[str, ...]) -> bool:
    """`books`, `books/` and `books/**` exclude a folder; globs like `*.log` or `out/*.json` match paths."""
    for pat in patterns:
        p = pat.strip().replace("\\", "/").rstrip("/")
        if p.endswith("/**"):
            p = p[:-3]
        if not p:
            continue
        if rel_path == p or rel_path.startswith(p + "/") or fnmatch.fnmatch(rel_path, p):
            return True
    return False


def skip_reason(rel_path: str, size_bytes: int, max_file_bytes: int) -> str | None:
    parts = rel_path.replace("\\", "/").split("/")
    for seg in parts[:-1]:
        if seg in SKIP_DIRS:
            return f"ignored directory ({seg})"
    base = parts[-1]
    if base in SKIP_DIRS:  # e.g. the `.git` pointer file in a git worktree
        return f"ignored name ({base})"
    if base.lower() in SKIP_FILES:
        return "lockfile"
    if _looks_secret(base):
        return "may contain secrets"
    ext = os.path.splitext(base)[1].lower()
    if ext in BINARY_EXTS:
        return f"binary/unsupported extension ({ext})"
    if size_bytes > max_file_bytes:
        return f"too large ({size_bytes:,} bytes > {max_file_bytes:,})"
    return None


def looks_binary(raw: bytes) -> bool:
    sample = raw[:2048]
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    ctrl = sum(1 for b in sample if b < 9 or 13 < b < 32)
    return ctrl / len(sample) > 0.12


def collect_files(
    target: Path, max_file_bytes: int, exclude: tuple[str, ...] = ()
) -> tuple[list[tuple[str, str]], list[str]]:
    """Return ([(relative_posix_path, text)], [skip notes]) for a file or directory."""
    files: list[tuple[str, str]] = []
    skipped: list[str] = []

    def consider(path: Path, rel: str) -> None:
        if exclude and matches_exclude(rel, exclude):
            skipped.append(f"{rel}: excluded")
            return
        try:
            size = path.stat().st_size
        except OSError as exc:
            skipped.append(f"{rel}: unreadable ({exc.strerror})")
            return
        reason = skip_reason(rel, size, max_file_bytes)
        if reason:
            skipped.append(f"{rel}: {reason}")
            return
        try:
            raw = path.read_bytes()
        except OSError as exc:
            skipped.append(f"{rel}: unreadable ({exc.strerror})")
            return
        if looks_binary(raw):
            skipped.append(f"{rel}: binary bytes detected")
            return
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
        if len(text.strip()) < MIN_CANONICAL_CHARS:
            skipped.append(f"{rel}: empty or < {MIN_CANONICAL_CHARS} chars")
            return
        files.append((rel, text))

    if target.is_file():
        consider(target, target.name)
        return files, skipped

    for root, dirs, names in os.walk(target):
        kept = []
        for d in sorted(dirs):
            rel_dir = (Path(root) / d).relative_to(target).as_posix()
            if d in SKIP_DIRS:
                skipped.append(f"{rel_dir}/: ignored directory ({d})")
            elif exclude and matches_exclude(rel_dir, exclude):
                skipped.append(f"{rel_dir}/: excluded")
            else:
                kept.append(d)
        dirs[:] = kept
        for name in sorted(names):
            path = Path(root) / name
            consider(path, path.relative_to(target).as_posix())
    return files, skipped


def split_sections(text: str, max_chars: int) -> list[str]:
    """Split text into parts of at most ~max_chars, cutting at blank lines and preferring
    Markdown headings. Concatenating the parts reproduces the text (minus edge whitespace)."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]

    # Paragraphs keep their trailing separator so joins stay byte-exact.
    pieces = _PARA_SPLIT.split(text)
    paragraphs: list[str] = []
    for i in range(0, len(pieces), 2):
        sep = pieces[i + 1] if i + 1 < len(pieces) else ""
        paragraphs.append(pieces[i] + sep)

    # Break any paragraph that alone exceeds the budget into line-sized, then char-sized runs.
    units: list[str] = []
    for para in paragraphs:
        if len(para) <= max_chars:
            units.append(para)
            continue
        buf = ""
        for line in para.splitlines(keepends=True):
            while len(line) > max_chars:
                if buf:
                    units.append(buf)
                    buf = ""
                units.append(line[:max_chars])
                line = line[max_chars:]
            if buf and len(buf) + len(line) > max_chars:
                units.append(buf)
                buf = ""
            buf += line
        if buf:
            units.append(buf)

    parts: list[str] = []
    cur = ""
    for unit in units:
        starts_heading = bool(_MD_HEADING.match(unit))
        overflow = len(cur) + len(unit) > max_chars
        heading_break = starts_heading and len(cur) >= max_chars // 2
        if cur and (overflow or heading_break):
            parts.append(cur)
            cur = ""
        cur += unit
    if cur:
        parts.append(cur)

    # A leftover too short to be a record of its own joins a neighbour (so that part may
    # exceed max_chars by a few characters); nothing is discarded.
    merged: list[str] = []
    for p in parts:
        if merged and min(len(p.strip()), len(merged[-1].strip())) < MIN_CANONICAL_CHARS:
            merged[-1] += p
        else:
            merged.append(p)
    return [p.strip() for p in merged if p.strip()]


MARKDOWN_EXTS = frozenset({".md", ".markdown", ".mdx"})
PROSE_EXTS = MARKDOWN_EXTS | frozenset({".txt", ".rst", ".tex", ".org", ""})
_HEADING_LINE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_LINE = re.compile(r"^\s*(```|~~~)")


@dataclass
class PlannedPart:
    body: str
    section: str = ""  # heading path at the start of the part
    covers: list[str] = field(default_factory=list)  # other same-level headings inside it


@dataclass
class _Block:
    level: int  # 0 = text before the first heading
    path: list[str]
    text: str


def _heading_title(raw: str) -> str:
    return shorten(clean_inline(raw), 90)


def _markdown_blocks(text: str) -> list[_Block]:
    """Split Markdown at headings (outside code fences), tracking the heading path."""
    blocks: list[_Block] = []
    stack: list[tuple[int, str]] = []
    cur_lines: list[str] = []
    cur_level, cur_path = 0, []
    in_fence = False
    for line in text.splitlines(keepends=True):
        if _FENCE_LINE.match(line):
            in_fence = not in_fence
        m = None if in_fence else _HEADING_LINE.match(line.rstrip("\n"))
        if m:
            if cur_lines:
                blocks.append(_Block(cur_level, cur_path, "".join(cur_lines)))
            level, title = len(m.group(1)), _heading_title(m.group(2))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            cur_lines, cur_level, cur_path = [line], level, [t for _l, t in stack]
        else:
            cur_lines.append(line)
    if cur_lines:
        blocks.append(_Block(cur_level, cur_path, "".join(cur_lines)))
    return blocks


def _section_label(path: list[str]) -> str:
    # Drop a lone document title (# Title) from the path when deeper headings exist.
    return " › ".join(path[-3:])


def plan_parts(text: str, rel_path: str, max_chars: int) -> list[PlannedPart]:
    """Plan a file's records. Markdown splits at headings (preferring the main section level),
    other text at paragraphs. Concatenating the parts reproduces the text."""
    text = text.strip()
    ext = os.path.splitext(rel_path)[1].lower()
    blocks = _markdown_blocks(text) if ext in MARKDOWN_EXTS else []
    headed = [b for b in blocks if b.level]
    if not headed:
        return [PlannedPart(body=p) for p in split_sections(text, max_chars)]

    levels = [b.level for b in headed]
    repeated = sorted({lv for lv in levels if levels.count(lv) >= 2})
    break_level = repeated[0] if repeated else min(levels)

    groups: list[list[_Block]] = []
    cur: list[_Block] = []
    cur_len = 0
    for b in blocks:
        blen = len(b.text)
        prefer_break = 0 < b.level <= break_level and cur_len >= max_chars * 0.6
        if cur and (cur_len + blen > max_chars or prefer_break):
            groups.append(cur)
            cur, cur_len = [], 0
        cur.append(b)
        cur_len += blen
    if cur:
        groups.append(cur)

    # A group too short to be a record (a lone heading) joins the next one, or the last.
    whole: list[list[_Block]] = []
    carry: list[_Block] = []
    for g in groups:
        carry += g
        if len("".join(b.text for b in carry).strip()) >= MIN_CANONICAL_CHARS:
            whole.append(carry)
            carry = []
    if carry:
        if whole:
            whole[-1] += carry
        else:
            whole.append(carry)

    parts: list[PlannedPart] = []
    for g in whole:
        body = "".join(b.text for b in g).strip()
        first = next((b for b in g if b.level), None)
        section = _section_label(first.path) if first else ""
        inner = [b for b in g if b.level and b is not first]
        covers: list[str] = []
        if inner:
            top = min(b.level for b in inner)
            covers = [b.path[-1] for b in inner if b.level == top][:8]
        if len(body) > max_chars:
            pieces = split_sections(body, max_chars)
            for k, piece in enumerate(pieces, start=1):
                label = section if k == 1 else f"{section} (cont. {k}/{len(pieces)})"
                parts.append(PlannedPart(body=piece, section=label, covers=covers if k == 1 else []))
        elif body:
            parts.append(PlannedPart(body=body, section=section, covers=covers))
    return parts or [PlannedPart(body=text)]


def _part_label(part_text: str) -> str:
    for line in part_text.splitlines():
        s = line.strip()
        if _MD_HEADING.match(s):
            return re.sub(r"^#+\s*", "", s)[:70]
    for line in part_text.splitlines():
        s = line.strip().lstrip("/#*-• ").strip()
        if len(s) >= 8:
            return s[:70]
    return ""


def _canonical_digest(canonical_text: str) -> str:
    # Mirror RsymEngine.store: strip, then PII-scrub, then hash.
    cleaned, _ = scrub_pii(canonical_text.strip())
    return sha256_hex(cleaned)


def file_fingerprint(path: Path, ingested_text: str | None = None) -> tuple[int, int, str]:
    """Return (size, st_mtime_ns, sha256 of the raw bytes) for a file on disk.

    With `ingested_text`, the bytes must still decode to that text (the way collect_files
    decodes them). If the file changed after it was read, return a fingerprint that can never
    match, so its cards show as stale instead of fresh with old text.
    """
    st = path.stat()
    raw = path.read_bytes()
    if ingested_text is not None and raw.decode("utf-8", errors="replace").replace("\r\n", "\n") != ingested_text:
        return -1, -1, ""
    return st.st_size, st.st_mtime_ns, hashlib.sha256(raw).hexdigest()


def _ingest_text(
    engine: RsymEngine,
    report: IngestReport,
    rel: str,
    text: str,
    *,
    key: str,
    evidence: str,
    max_section_chars: int,
    dry_run: bool,
    seen: set[str],
) -> None:
    """Store (or skip as unchanged) every part of one file's text, recording each in `report`."""
    prefix = f"{key.lower()}:"
    planned = plan_parts(text, rel, max_section_chars)
    domain = "document" if os.path.splitext(rel)[1].lower() in PROSE_EXTS else CODE_DOMAIN
    n = len(planned)
    for i, part in enumerate(planned, start=1):
        body = part.body
        source_id = f"{prefix}{rel}" if n == 1 else f"{prefix}{rel}#{i}"
        seen.add(source_id.lower())
        header = f"=== FILE: {rel} ===" if n == 1 else f"=== FILE: {rel} (part {i}/{n}) ==="
        canonical_text = f"{header}\n{body}"
        raw_tok = estimate_bpe_tokens(canonical_text).tokens
        rec = IngestRecord(
            source_id=source_id,
            rel_path=rel,
            part=i,
            parts=n,
            action="planned",
            raw_tokens=raw_tok,
            redactions=scrub_pii(canonical_text.strip())[1],
        )
        report.records.append(rec)

        existing = engine.expand(source_id)
        if (
            existing.ok
            and existing.canonical is not None
            and existing.canonical.source_id == source_id
            and existing.canonical.sha256 == _canonical_digest(canonical_text)
            and existing.canonical.metadata.get("EVIDENCE") == evidence
            and existing.canonical.metadata.get("SECTION", "") == part.section
            and existing.symbolic is not None
            and existing.symbolic.derived_by == engine.extractor_name
        ):
            rec.action = "unchanged"
            rec.symbol_id = existing.symbolic.symbol_id if existing.symbolic else None
            if existing.symbolic is not None:
                rec.card_tokens = estimate_bpe_tokens(existing.symbolic.rendered_block).tokens
            continue
        if dry_run:
            continue

        label_text = part.section or (_part_label(body) if n > 1 else "")
        title = rel if not label_text else f"{rel} › {label_text}"
        metadata = {"FILE": rel}
        if part.section:
            metadata["SECTION"] = part.section
        if part.covers:
            metadata["COVERS"] = "; ".join(part.covers)
        if n > 1:
            metadata["PART"] = f"{i}/{n}"
        metadata["RAW_SIZE"] = f"{raw_tok} tok"
        res = engine.store(
            RsymStoreInput(
                title=title,
                project=key,
                source_id=source_id,
                canonical_text=canonical_text,
                domain=domain,
                metadata=metadata,
                evidence=evidence,
            )
        )
        if not res.ok or res.symbolic is None:
            rec.action = "failed"
            rec.error = res.error or "store failed"
            continue
        rec.action = "updated" if existing.ok else "stored"
        rec.symbol_id = res.symbolic.symbol_id
        rec.card_tokens = estimate_bpe_tokens(res.symbolic.rendered_block).tokens


def ingest_path(
    engine: RsymEngine,
    target: str | Path,
    *,
    project: str | None = None,
    evidence: str = "source",
    max_section_chars: int = DEFAULT_MAX_SECTION_CHARS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    exclude: list[str] | tuple[str, ...] | None = None,
    dry_run: bool = False,
    prune: bool = False,
    storage: StorageAdapter | None = None,
) -> IngestReport:
    """Ingest a file or folder into `engine`'s durable memory.

    `prune=True` deletes records under this project's `<project>:` source_id prefix whose
    file/part no longer exists; it needs the `storage` adapter the engine writes to.
    """
    root = Path(target).resolve()
    if not root.exists():
        raise FileNotFoundError(f"Path not found: {root}")
    if evidence not in EVIDENCE_CLASSES:
        raise ValueError(f"evidence must be one of {', '.join(EVIDENCE_CLASSES)}")
    if prune and storage is None:
        raise ValueError("prune=True requires the storage adapter")
    max_section_chars = max(500, int(max_section_chars))

    label = project or (root.name if root.is_dir() else root.stem)
    key = project_key(label)
    if not key:
        raise ValueError("project label is empty")
    prefix = f"{key.lower()}:"

    report = IngestReport(root=str(root), project=key, evidence=evidence, dry_run=dry_run)
    files, report.skipped = collect_files(root, max_file_bytes, tuple(exclude or ()))
    report.files_ingested = len(files)
    seen: set[str] = set()

    for rel, text in files:
        _ingest_text(
            engine,
            report,
            rel,
            text,
            key=key,
            evidence=evidence,
            max_section_chars=max_section_chars,
            dry_run=dry_run,
            seen=seen,
        )

    if not dry_run:
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        tracked: list[SourceFile] = []
        for rel, text in files:
            abs_path = root if root.is_file() else root / rel
            try:
                size, mtime_ns, digest = file_fingerprint(abs_path, text)
            except OSError:
                continue  # vanished since it was read; leave it untracked
            tracked.append(SourceFile(key, rel, str(abs_path), size, mtime_ns, digest, now_iso))
        engine.upsert_source_files(tracked)

    if prune and storage is not None:
        for can in storage.list_canonical():
            sid = can.source_id.lower()
            if can.project == key and sid.startswith(prefix) and sid not in seen:
                report.pruned.append(can.source_id)
                if not dry_run:
                    storage.delete_by_canonical_id(can.id)
        if not dry_run:
            kept = {rel for rel, _t in files}
            gone = [sf.rel_path for sf in storage.list_source_files(key) if sf.rel_path not in kept]
            storage.delete_source_files(key, gone)

    changed = any(r.action in ("stored", "updated") for r in report.records) or (report.pruned and not dry_run)
    maintain = getattr(storage or engine.primary_storage, "optimize_search_index_if_fragmented", None)
    if changed and not dry_run and maintain is not None:
        maintain()

    return report


def _drop_parts_not_seen(engine: RsymEngine, storage: StorageAdapter, base: str, seen: set[str]) -> int:
    """Delete the records of one file (`base`, `base#1`, `base#2`, ...) that this ingest did not write.

    A file that shrank from 3 parts to 2 would otherwise keep its old part 3. Parts are numbered
    from 1 without gaps, so the search stops at the first number with no record.
    """
    dropped = 0

    def drop(source_id: str) -> bool:
        nonlocal dropped
        exp = engine.expand(source_id)
        if not exp.ok or exp.canonical is None or exp.canonical.source_id.lower() != source_id.lower():
            return False
        if storage.delete_by_canonical_id(exp.canonical.id):
            dropped += 1
        return True

    if base.lower() not in seen:
        drop(base)
    k = 1
    while True:
        source_id = f"{base}#{k}"
        if source_id.lower() not in seen and not drop(source_id):
            break
        k += 1
    return dropped


def refresh_file(
    engine: RsymEngine,
    tracked: SourceFile,
    *,
    evidence: str = "source",
    storage: StorageAdapter | None = None,
    max_section_chars: int = DEFAULT_MAX_SECTION_CHARS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> str | None:
    """Re-ingest one tracked file in place, under the project and path it was ingested with.

    Returns None on success, or the reason the file was not refreshed (left as it was).
    With `storage`, records for parts the file no longer has are deleted.
    """
    path = Path(tracked.abs_path)
    if not path.is_file():
        return "file is missing"
    files, skipped = collect_files(path, max_file_bytes)
    if not files:
        return skipped[0].split(": ", 1)[-1] if skipped else "unreadable"
    text = files[0][1]
    key = tracked.project
    report = IngestReport(root=str(path), project=key, evidence=evidence, dry_run=False)
    seen: set[str] = set()
    _ingest_text(
        engine,
        report,
        tracked.rel_path,
        text,
        key=key,
        evidence=evidence,
        max_section_chars=max(500, int(max_section_chars)),
        dry_run=False,
        seen=seen,
    )
    failed = [r for r in report.records if r.action == "failed"]
    if failed:
        return failed[0].error or "store failed"
    if storage is not None:
        _drop_parts_not_seen(engine, storage, f"{key.lower()}:{tracked.rel_path}", seen)
    try:
        size, mtime_ns, digest = file_fingerprint(path, text)
    except OSError:
        return "file vanished while it was read"
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    engine.upsert_source_files([SourceFile(key, tracked.rel_path, tracked.abs_path, size, mtime_ns, digest, now_iso)])
    if size < 0:
        return "file changed again while it was read"
    return None


def format_report(report: IngestReport, max_skips: int = 12) -> str:
    verb = "Would ingest" if report.dry_run else "Ingested"
    lines = [
        f"{verb} {report.root} as project {report.project} (evidence={report.evidence})",
        f"  files: {report.files_ingested} read, {len(report.skipped)} skipped",
        (
            f"  records: {report.count('stored')} new, {report.count('updated')} updated, "
            f"{report.count('unchanged')} unchanged, {report.count('failed')} failed"
            + (f", {report.count('planned')} to write" if report.dry_run else "")
        ),
    ]
    if report.pruned:
        lines.append(f"  pruned: {len(report.pruned)} records for files that no longer exist")
    if report.raw_tokens:
        lines.append(
            f"  tokens: ~{report.raw_tokens:,} raw text vs ~{report.card_tokens:,} in cards "
            "(cards are what rsym_context returns; rsym_expand returns one raw record)"
        )
    if report.redactions:
        lines.append(f"  redacted (secrets, emails, phones): {report.redactions} in files: {', '.join(report.redacted_files)}")
    for r in report.records:
        if r.action == "failed":
            lines.append(f"  FAILED {r.source_id}: {r.error}")
    if report.skipped:
        lines.append("  skipped:")
        for s in report.skipped[:max_skips]:
            lines.append(f"    {s}")
        if len(report.skipped) > max_skips:
            lines.append(f"    ... and {len(report.skipped) - max_skips} more")
    return "\n".join(lines)
