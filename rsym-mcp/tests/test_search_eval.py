"""The search evaluation scores ranks correctly and never touches the database it evaluates."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT / "src", ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from benchmarks.search_eval import (  # noqa: E402
    Question,
    evaluate,
    evaluate_database,
    evaluate_repo,
    evaluate_sample,
    file_of,
    load_questions,
    main,
)
from rsym_mcp import RsymEngine, RsymStoreInput, SqliteStorageAdapter  # noqa: E402


class SearchEval(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="rsym-search-eval-test-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "m.sqlite"
        storage = SqliteStorageAdapter(self.db)
        engine = RsymEngine(storage=storage)
        for project, sid, text in (
            ("A", "a:doc.md#1", "walrus walrus walrus habitat notes on cold northern beaches"),
            ("A", "a:doc.md#2", "penguin notes on southern ice and rock colonies"),
            ("B", "b:other.md", "penguin penguin penguin penguin colonies"),
        ):
            res = engine.store(RsymStoreInput(title="Notes", project=project, source_id=sid, canonical_text=text))
            self.assertTrue(res.ok, res.error)
        storage.close()

    def _eval(self, *questions: Question):
        return evaluate_database(self.db, list(questions))

    def test_file_and_record_ranks_are_separate(self) -> None:
        r = self._eval(Question("walrus habitat", ["a:doc.md#2"], "A")).results[0]
        self.assertEqual(r.file_rank, 1)
        self.assertIsNone(r.record_rank)

    def test_expectation_without_part_accepts_any_part(self) -> None:
        r = self._eval(Question("walrus habitat", ["A:doc.md"], "A")).results[0]
        self.assertEqual((r.file_rank, r.record_rank), (1, 1))

    def test_project_limited_rank_ignores_other_projects(self) -> None:
        r = self._eval(Question("penguin colonies", ["a:doc.md#2"], "A")).results[0]
        self.assertEqual((r.top, r.file_rank, r.project_file_rank), ("b:other.md", 2, 1))

    def test_no_match_counts_as_a_miss(self) -> None:
        rep = self._eval(Question("zeppelin", ["a:doc.md#1"]), Question("walrus", ["a:doc.md#1"]))
        self.assertIsNone(rep.results[0].file_rank)
        self.assertEqual((rep.overall.file_hit1, rep.overall.file_mrr), (50.0, 0.5))

    def test_unknown_expected_record_is_an_error(self) -> None:
        for missing in ("a:gone.md", "a:doc.md#9"):
            with self.assertRaisesRegex(ValueError, "not in memory"):
                self._eval(Question("walrus", [missing]))

    def test_evaluated_database_is_not_changed(self) -> None:
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self._eval(Question("walrus", ["a:doc.md#1"]))
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)

    def test_bad_questions_are_rejected(self) -> None:
        path = self.dir / "q.jsonl"
        for bad in ('{"query": "", "expected": ["a"]}', '{"query": "x", "expected": []}', '{"query": "x", "expected": ["a"], "kind": "odd"}', ""):
            path.write_text(bad, encoding="utf-8")
            with self.assertRaises(ValueError):
                load_questions(path)

    def test_compare_names_fixed_and_broken_questions(self) -> None:
        questions, out = self.dir / "q.jsonl", self.dir / "before.json"
        questions.write_text('{"query": "walrus", "expected": ["a:doc.md"]}\n', encoding="utf-8")
        args = ["--db", str(self.db), "--questions", str(questions)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([*args, "--out", str(out)]), 0)
        saved = json.loads(out.read_text(encoding="utf-8"))
        saved["results"][0]["file_rank"] = 4
        saved["overall"]["file_hit1"] = 0.0
        out.write_text(json.dumps(saved), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(main([*args, "--compare", str(out)]), 0)
        self.assertIn("file_hit1: 0.0 -> 100.0", buf.getvalue())
        self.assertIn("fixed: 'walrus' rank 4 -> 1", buf.getvalue())

    def test_file_of(self) -> None:
        self.assertEqual(file_of("P:docs/A.md#12"), "p:docs/a.md")
        self.assertEqual(file_of("p:c#notes.md"), "p:c#notes.md")

    def test_bundled_sample_runs(self) -> None:
        rep = evaluate_sample()
        self.assertEqual(rep.overall.questions, 12)
        self.assertEqual(rep.by_kind["identifier"].file_hit1, 100.0)
        self.assertGreaterEqual(rep.overall.file_hit1, 80.0)

    def test_repo_questions_still_point_at_real_files(self) -> None:
        # evaluate() raises if an expected file is gone, so a rename that orphans a question fails here.
        rep = evaluate_repo()
        self.assertEqual(rep.overall.questions, 36)
        self.assertEqual(set(rep.by_kind), {"keyword", "paraphrase", "identifier"})
        self.assertGreaterEqual(rep.overall.file_hit10, 60.0)  # a floor against breakage, not a target


if __name__ == "__main__":
    unittest.main()
