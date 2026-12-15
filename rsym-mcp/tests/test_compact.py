"""Search-index fragmentation: merged after ingest when needed, and rsym-mcp --compact."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, RsymStoreInput, SqliteStorageAdapter, ingest_path  # noqa: E402
from rsym_mcp.cli import main as cli_main  # noqa: E402


def _blocks(storage: SqliteStorageAdapter, table: str) -> int:
    return int(storage._conn.execute(f"SELECT COUNT(*) FROM {table}_data").fetchone()[0])


class Compact(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="rsym-compact-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "m.sqlite"
        self.storage = SqliteStorageAdapter(str(self.db))
        self.engine = RsymEngine(storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()

    def fragment(self, records: int = 40, rounds: int = 12) -> None:
        # Rewriting the same cards over and over leaves old index segments behind.
        for r in range(rounds):
            for i in range(records):
                res = self.engine.store(
                    RsymStoreInput(
                        title=f"Note {i}",
                        project="P",
                        source_id=f"p:note{i}.md",
                        canonical_text=f"The walrus service note {i} revision {r} covers retries and timeouts {r * i}.",
                    )
                )
                self.assertTrue(res.ok, res.error)

    def test_merge_only_when_grown_since_last_merge(self) -> None:
        self.engine.store(RsymStoreInput(title="One", project="P", source_id="p:one.md", canonical_text="A single walrus note on retries."))
        self.assertFalse(self.storage.optimize_search_index_if_fragmented())  # tiny: below min_blocks
        self.fragment()
        before = _blocks(self.storage, "symbolic_fts")
        self.assertTrue(self.storage.optimize_search_index_if_fragmented(min_blocks=1))  # first merge sets the baseline
        self.assertLessEqual(_blocks(self.storage, "symbolic_fts"), before)
        self.assertFalse(self.storage.optimize_search_index_if_fragmented(min_blocks=1))  # nothing grew
        self.fragment(records=40, rounds=40)
        self.assertTrue(self.storage.optimize_search_index_if_fragmented(growth=1.0, min_blocks=1))
        self.assertTrue(self.storage.check_integrity().ok)
        self.assertEqual(self.storage.search_symbolic("walrus revision", 3)[0][0].project, "P")

    def test_ingest_that_changes_records_runs_the_check(self) -> None:
        corpus = self.dir / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("# A\nThe walrus gateway MUST reject unsigned requests.\n", encoding="utf-8")
        calls: list[int] = []
        original = self.storage.optimize_search_index_if_fragmented
        self.storage.optimize_search_index_if_fragmented = lambda: calls.append(1) or original(min_blocks=1)  # type: ignore[method-assign]
        ingest_path(self.engine, corpus, storage=self.storage)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(self.storage._get_meta("fts_blocks_after_optimize"))
        ingest_path(self.engine, corpus, storage=self.storage)  # unchanged: no check
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.storage.check_integrity().ok)

    def test_compact_keeps_every_record_searchable(self) -> None:
        self.fragment()
        before, after = self.storage.compact()
        self.assertGreater(before, 0)
        self.assertLessEqual(after, before)
        report = self.storage.check_integrity()
        self.assertTrue(report.ok, report.issues)
        self.assertEqual(report.canonical_count, 40)
        self.assertEqual(len(self.storage.search_symbolic("walrus", 100)), 40)

    def test_cli_compact(self) -> None:
        self.fragment(records=10, rounds=3)
        self.storage.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_main(["--db", str(self.db), "--compact"]), 0)
        self.assertIn("Compacted", out.getvalue())
        self.storage = SqliteStorageAdapter(str(self.db))
        self.assertTrue(self.storage.check_integrity().ok)

    def test_cli_compact_needs_an_existing_file(self) -> None:
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()), open(os.devnull, "w") as null:
            sys.stderr, saved = null, sys.stderr
            try:
                cli_main(["--db", str(self.dir / "missing.sqlite"), "--compact"])
            finally:
                sys.stderr = saved


if __name__ == "__main__":
    unittest.main()
