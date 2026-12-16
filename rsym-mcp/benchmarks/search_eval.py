#!/usr/bin/env python3
"""Search-quality evaluation: does rsym_context rank the right record first?

    python benchmarks/search_eval.py                                   # bundled sample (smoke check)
    python benchmarks/search_eval.py --db ~/.rsym/memory.db --questions my_questions.jsonl --misses
    python benchmarks/search_eval.py ... --out before.json             # later: --compare before.json

Each line of a questions file is one JSON object:

    {"query": "how are webhook signatures checked?", "project": "MYREPO", "kind": "paraphrase",
     "expected": ["myrepo:src/crypto.py"]}

`expected` lists acceptable source_ids. With a part number ("myrepo:docs/spec.md#3") the exact part
counts as a record hit and any part of the same file as a file hit. `kind` only groups the results:
"keyword" (shares words with the text), "paraphrase" (mostly different words), "identifier"
(a function, file or setting name).

The database is copied first, so the evaluation never changes it. Questions about private
projects should stay in a private file.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymContextRequest, RsymEngine, SqliteStorageAdapter  # noqa: E402
from rsym_mcp.ingest import ingest_path  # noqa: E402

SAMPLE_QUESTIONS = Path(__file__).resolve().parent / "search_eval_sample.jsonl"
SAMPLE_REPO = ROOT / "demo" / "sample_repo"
SAMPLE_PROJECT = "SAMPLE"
REPO_QUESTIONS = Path(__file__).resolve().parent / "search_eval_repo.jsonl"
REPO_PROJECT = "RSYM"
# The package's own code and docs, minus its tests and the sample repo (ingested as SAMPLE).
REPO_EXCLUDE = ("tests", "demo/sample_repo", "build", "dist", "*.egg-info", "*.jsonl")
KINDS = ("keyword", "paraphrase", "identifier")


@dataclass
class Question:
    query: str
    expected: list[str]
    project: str = ""
    kind: str = "keyword"


@dataclass
class QuestionResult:
    query: str
    kind: str
    project: str
    expected: list[str]
    file_rank: int | None  # 1-based rank of the first result from an expected file
    record_rank: int | None  # ... of the first exact expected record
    project_file_rank: int | None  # file_rank when the search is limited to the question's project
    in_answer: bool  # an expected file is in the rsym_context answer at the default budget
    in_project_answer: bool  # ... when rsym_context is given the question's project
    top: str  # source_id ranked first
    in_answer_or_ref: bool = False  # ... as a card or a MORE MATCHES reference
    in_project_answer_or_ref: bool = False


@dataclass
class Summary:
    questions: int
    file_hit1: float
    file_hit3: float
    file_hit10: float
    file_mrr: float
    record_hit1: float
    in_answer: float
    project_file_hit1: float
    project_file_hit10: float
    in_project_answer: float
    in_answer_or_ref: float = 0.0
    in_project_answer_or_ref: float = 0.0


@dataclass
class SearchEvalReport:
    records: int
    context_median_ms: float
    context_p95_ms: float
    overall: Summary
    by_kind: dict[str, Summary]
    results: list[QuestionResult] = field(default_factory=list)


def file_of(source_id: str) -> str:
    """Drop the part number: 'proj:docs/a.md#3' -> 'proj:docs/a.md'."""
    head, sep, tail = source_id.lower().rpartition("#")
    return head if sep and tail.isdigit() else source_id.lower()


def load_questions(path: str | Path) -> list[Question]:
    out: list[Question] = []
    for no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        raw = json.loads(line)
        q = Question(
            query=str(raw["query"]).strip(),
            expected=[str(e) for e in raw["expected"]],
            project=str(raw.get("project", "")).strip().upper(),
            kind=str(raw.get("kind", "keyword")),
        )
        if not q.query or not q.expected:
            raise ValueError(f"{path}:{no}: query and expected must not be empty")
        if q.kind not in KINDS:
            raise ValueError(f"{path}:{no}: kind must be one of {', '.join(KINDS)} (got {q.kind!r})")
        out.append(q)
    if not out:
        raise ValueError(f"{path}: no questions")
    return out


def _rank(ids: list[str], wanted: set[str]) -> int | None:
    return next((i for i, sid in enumerate(ids, start=1) if sid in wanted), None)


def _summary(rows: list[QuestionResult]) -> Summary:
    n = len(rows)

    def pct(hits: int) -> float:
        return round(100.0 * hits / n, 1)

    def within(ranks: list[int | None], k: int) -> int:
        return sum(1 for r in ranks if r is not None and r <= k)

    files = [r.file_rank for r in rows]
    scoped = [r.project_file_rank for r in rows]
    return Summary(
        questions=n,
        file_hit1=pct(within(files, 1)),
        file_hit3=pct(within(files, 3)),
        file_hit10=pct(within(files, 10)),
        file_mrr=round(sum(1.0 / r for r in files if r) / n, 3),
        record_hit1=pct(within([r.record_rank for r in rows], 1)),
        in_answer=pct(sum(r.in_answer for r in rows)),
        project_file_hit1=pct(within(scoped, 1)),
        project_file_hit10=pct(within(scoped, 10)),
        in_project_answer=pct(sum(r.in_project_answer for r in rows)),
        in_answer_or_ref=pct(sum(r.in_answer_or_ref for r in rows)),
        in_project_answer_or_ref=pct(sum(r.in_project_answer_or_ref for r in rows)),
    )


def evaluate(storage: SqliteStorageAdapter, questions: list[Question]) -> SearchEvalReport:
    """Score every question. Raises if an expected record is not in the store (a stale question)."""
    engine = RsymEngine(storage=storage)
    known = {c.source_id.lower() for c in storage.list_canonical()}
    known_files = {file_of(s) for s in known}
    stale = sorted(
        {e for q in questions for e in q.expected if e.lower() not in known and not ("#" not in e and file_of(e) in known_files)}
    )
    if stale:
        raise ValueError(f"expected records not in memory: {', '.join(stale)}")

    results: list[QuestionResult] = []
    latency: list[float] = []
    for q in questions:
        hits = storage.search_symbolic(q.query, max(1, len(known)))
        ids = [sym.source_id.lower() for sym, _score in hits]
        in_project = storage.search_symbolic(q.query, max(1, len(known)), project=q.project or None)
        scoped = [sym.source_id.lower() for sym, _score in in_project]
        exact = {e.lower() for e in q.expected}
        files = {file_of(e) for e in q.expected}

        started = time.perf_counter()
        answer = engine.context(RsymContextRequest(query=q.query))
        latency.append((time.perf_counter() - started) * 1000)

        project_answer = engine.context(RsymContextRequest(query=q.query, project=q.project or None))

        file_rank = _rank([file_of(i) for i in ids], files)
        results.append(
            QuestionResult(
                query=q.query,
                kind=q.kind,
                project=q.project,
                expected=q.expected,
                file_rank=file_rank,
                # An expectation without a part number is met by any part of the file.
                record_rank=_rank([i if i in exact else file_of(i) for i in ids], exact),
                project_file_rank=_rank([file_of(i) for i in scoped], files),
                in_answer=any(file_of(r.source_id) in files for r in answer.symbol_refs),
                in_project_answer=any(file_of(r.source_id) in files for r in project_answer.symbol_refs),
                top=hits[0][0].source_id if hits else "",
                in_answer_or_ref=any(file_of(r.source_id) in files for r in [*answer.symbol_refs, *answer.more_refs]),
                in_project_answer_or_ref=any(
                    file_of(r.source_id) in files for r in [*project_answer.symbol_refs, *project_answer.more_refs]
                ),
            )
        )

    latency.sort()
    return SearchEvalReport(
        records=len(known),
        context_median_ms=round(statistics.median(latency), 1),
        context_p95_ms=round(latency[min(len(latency) - 1, int(len(latency) * 0.95))], 1),
        overall=_summary(results),
        by_kind={k: _summary(rows) for k in KINDS if (rows := [r for r in results if r.kind == k])},
        results=results,
    )


def evaluate_database(db_path: str | Path, questions: list[Question]) -> SearchEvalReport:
    """Evaluate against a temporary copy of a memory database; the original is opened read-only."""
    source = Path(db_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"database not found: {source}")
    with tempfile.TemporaryDirectory(prefix="rsym-search-eval-") as tmp:
        copy = Path(tmp) / "copy.sqlite"
        src = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
        dst = sqlite3.connect(copy)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        storage = SqliteStorageAdapter(copy)
        try:
            return evaluate(storage, questions)
        finally:
            storage.close()


def evaluate_repo() -> SearchEvalReport:
    """Evaluate questions about this package on its own code and docs (with the sample repo as a second project)."""
    with tempfile.TemporaryDirectory(prefix="rsym-search-eval-") as tmp:
        storage = SqliteStorageAdapter(Path(tmp) / "repo.sqlite")
        try:
            engine = RsymEngine(storage=storage)
            ingest_path(engine, ROOT, project=REPO_PROJECT, exclude=list(REPO_EXCLUDE))
            ingest_path(engine, SAMPLE_REPO, project=SAMPLE_PROJECT)
            return evaluate(storage, load_questions(REPO_QUESTIONS))
        finally:
            storage.close()


def evaluate_sample() -> SearchEvalReport:
    """Evaluate the bundled questions on the bundled demo repository."""
    with tempfile.TemporaryDirectory(prefix="rsym-search-eval-") as tmp:
        storage = SqliteStorageAdapter(Path(tmp) / "sample.sqlite")
        try:
            ingest_path(RsymEngine(storage=storage), SAMPLE_REPO, project=SAMPLE_PROJECT)
            return evaluate(storage, load_questions(SAMPLE_QUESTIONS))
        finally:
            storage.close()


def format_report(report: SearchEvalReport, *, misses: bool = False, before: dict | None = None) -> str:
    lines = [
        f"Search evaluation: {report.overall.questions} questions, {report.records} records, "
        f"rsym_context median {report.context_median_ms} ms / p95 {report.context_p95_ms} ms",
        "",
        "| Questions | n | Right file 1st | in top 3 | in top 10 | MRR | Exact record 1st | In default answer | 1st with project set | top 10 with project | In answer with project | ... or referenced | ... or referenced, with project |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, s in [("all", report.overall), *report.by_kind.items()]:
        lines.append(
            f"| {label} | {s.questions} | {s.file_hit1}% | {s.file_hit3}% | {s.file_hit10}% | {s.file_mrr} | "
            f"{s.record_hit1}% | {s.in_answer}% | {s.project_file_hit1}% | {s.project_file_hit10}% | {s.in_project_answer}% | "
            f"{s.in_answer_or_ref}% | {s.in_project_answer_or_ref}% |"
        )
    if before is not None:
        old, new = before["overall"], asdict(report.overall)
        lines += ["", "Change since the compared run:"]
        lines += [f"  {k}: {old[k]} -> {new[k]}" for k in new if k in old and old[k] != new[k]] or ["  none"]
        old_rank = {r["query"]: r["file_rank"] for r in before["results"]}
        for r in report.results:
            was = old_rank.get(r.query, r.file_rank)
            if (was == 1) != (r.file_rank == 1):
                lines.append(f"  {'fixed' if r.file_rank == 1 else 'BROKE'}: {r.query!r} rank {was} -> {r.file_rank}")
    if misses:
        lines += ["", "Not ranked first:"]
        for r in report.results:
            if r.file_rank != 1:
                lines.append(
                    f"  [{r.kind}] {r.query!r}: rank {r.file_rank or 'none'} "
                    f"(with project {r.project_file_rank or 'none'}); wanted {r.expected[0]}, got {r.top or 'nothing'}"
                )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Measure how well rsym search ranks the right record.")
    ap.add_argument("--db", help="memory database to evaluate (a copy is used); needs --questions")
    ap.add_argument("--questions", help="questions file (JSON lines)")
    ap.add_argument(
        "--suite",
        choices=("sample", "repo"),
        default="sample",
        help="bundled questions when --db is not given: sample (12, demo repo) or repo (36, this package's own code and docs)",
    )
    ap.add_argument("--misses", action="store_true", help="list every question whose file is not ranked first")
    ap.add_argument("--out", help="write the full report as JSON")
    ap.add_argument("--compare", help="earlier --out file to compare with")
    args = ap.parse_args(argv)
    if bool(args.db) != bool(args.questions):
        ap.error("--db and --questions go together")

    try:
        if args.db:
            report = evaluate_database(args.db, load_questions(args.questions))
        else:
            report = evaluate_repo() if args.suite == "repo" else evaluate_sample()
        before = json.loads(Path(args.compare).read_text(encoding="utf-8")) if args.compare else None
    except (OSError, ValueError, KeyError) as err:
        print(f"[search-eval] {err}", file=sys.stderr)
        return 2
    print(format_report(report, misses=args.misses, before=before))
    if args.out:
        Path(args.out).write_text(json.dumps(asdict(report), indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
