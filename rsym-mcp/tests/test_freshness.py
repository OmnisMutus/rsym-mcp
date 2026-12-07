"""Tests for source-file freshness flags (fresh / stale / missing / untracked)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import (  # noqa: E402
    RsymEngine,
    SqliteStorageAdapter,
    dispatch_tool_call,
    ingest_path,
)
from rsym_mcp.freshness import file_freshness  # noqa: E402
from rsym_mcp.storage_ram import VolatileRamStorageAdapter  # noqa: E402

WARNING = "WARNING: source file changed since ingest"


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _text(res: dict) -> str:
    return res["content"][0]["text"]


class _Base:
    """Shared tests; subclasses provide self.storage."""

    def make_storage(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-fresh-")
        self.tmp = Path(self._tmp.name)
        self.corpus = self.tmp / "corpus"
        self.a = _write(self.corpus, "a.md", "# Alpha\nThe alpha service MUST retry three times before failing.\n")
        self.b = _write(self.corpus, "b.md", "# Beta\nThe beta service MUST NOT cache credentials anywhere.\n")
        self.storage = self.make_storage()
        self.engine = RsymEngine(storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def ingest(self, **kw):
        return ingest_path(self.engine, self.corpus, storage=self.storage, **kw)

    def cards(self) -> dict[str, str]:
        res = dispatch_tool_call(self.engine, "rsym_index", {"format": "json"})
        return {c["sourceId"]: c["freshness"] for c in json.loads(_text(res))}

    def brief(self) -> str:
        return _text(dispatch_tool_call(self.engine, "rsym_index", {"project": "corpus"}))

    def test_all_fresh_after_ingest(self) -> None:
        self.ingest()
        self.assertEqual(self.cards(), {"corpus:a.md": "fresh", "corpus:b.md": "fresh"})
        self.assertNotIn("STALE", self.brief())
        self.assertNotIn("MISSING", self.brief())

    def test_mtime_only_change_stays_fresh(self) -> None:
        self.ingest()
        st = self.a.stat()
        os.utime(self.a, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        self.assertEqual(file_freshness(self.engine)[("CORPUS", "a.md")], "fresh")
        self.assertEqual(self.cards()["corpus:a.md"], "fresh")

    def test_file_changed_between_read_and_fingerprint_is_stale(self) -> None:
        from rsym_mcp.ingest import file_fingerprint

        read_text = self.a.read_text(encoding="utf-8")
        self.assertEqual(file_fingerprint(self.a, read_text)[2] != "", True)
        _write(self.corpus, "a.md", read_text + "Edited after the read.\n")
        self.assertEqual(file_fingerprint(self.a, read_text), (-1, -1, ""))

    def test_changed_content_is_stale_everywhere(self) -> None:
        self.ingest()
        self.a.write_text("# Alpha\nThe alpha service MUST retry five times now, changed.\n", encoding="utf-8")
        self.assertEqual(self.cards(), {"corpus:a.md": "stale", "corpus:b.md": "fresh"})
        brief = self.brief()
        self.assertIn("STALE: 1 file(s) changed since ingest: a.md", brief)
        self.assertNotIn("b.md (re-run", brief)
        exp = _text(dispatch_tool_call(self.engine, "rsym_expand", {"ref_id": "corpus:a.md"}))
        self.assertTrue(exp.startswith(WARNING))
        fine = _text(dispatch_tool_call(self.engine, "rsym_expand", {"ref_id": "corpus:b.md"}))
        self.assertNotIn(WARNING, fine)
        projects = json.loads(_text(dispatch_tool_call(self.engine, "rsym_projects", {})))
        self.assertEqual(projects[0]["staleFiles"], 1)
        self.assertEqual(projects[0]["missingFiles"], 0)
        self.assertEqual(projects[0]["untrackedFiles"], 0)

    def test_deleted_file_is_missing(self) -> None:
        self.ingest()
        self.b.unlink()
        self.assertEqual(self.cards()["corpus:b.md"], "missing")
        self.assertIn("MISSING: 1 file(s)", self.brief())
        exp = _text(dispatch_tool_call(self.engine, "rsym_expand", {"ref_id": "corpus:b.md"}))
        self.assertTrue(exp.startswith(WARNING))

    def test_reingest_restores_fresh_and_unchanged(self) -> None:
        first = self.ingest()
        self.assertEqual(first.count("unchanged"), 0)
        again = self.ingest()
        self.assertEqual(again.count("unchanged"), len(again.records))
        self.a.write_text("# Alpha\nThe alpha service MUST retry five times now, changed.\n", encoding="utf-8")
        self.assertEqual(self.cards()["corpus:a.md"], "stale")
        self.ingest()
        self.assertEqual(self.cards(), {"corpus:a.md": "fresh", "corpus:b.md": "fresh"})

    def test_prune_removes_source_file_row(self) -> None:
        self.ingest()
        self.b.unlink()
        self.ingest()
        self.assertEqual({sf.rel_path for sf in self.engine.list_source_files("CORPUS")}, {"a.md", "b.md"})
        self.ingest(prune=True)
        self.assertEqual({sf.rel_path for sf in self.engine.list_source_files("CORPUS")}, {"a.md"})

    def test_stored_record_without_file_is_untracked(self) -> None:
        self.ingest()
        dispatch_tool_call(
            self.engine,
            "rsym_store",
            {"title": "Note", "project": "corpus", "source_id": "corpus:note", "canonical_text": "A free standing note about retries."},
        )
        self.assertEqual(self.cards()["corpus:note"], "untracked")
        self.assertNotIn("STALE", self.brief())
        self.assertNotIn("untracked", self.brief().lower())

    def test_single_file_ingest_is_tracked(self) -> None:
        ingest_path(self.engine, self.a, project="solo", storage=self.storage)
        rows = self.engine.list_source_files("SOLO")
        self.assertEqual([(r.rel_path, r.abs_path) for r in rows], [("a.md", str(self.a.resolve()))])
        self.assertEqual(file_freshness(self.engine, "SOLO"), {("SOLO", "a.md"): "fresh"})

    def test_dry_run_tracks_nothing(self) -> None:
        self.ingest(dry_run=True)
        self.assertEqual(self.engine.list_source_files(), [])


class TestFreshnessSqlite(_Base, unittest.TestCase):
    def make_storage(self):
        return SqliteStorageAdapter(str(self.tmp / "mem.sqlite"))

    def test_old_db_without_table_gains_it_and_reports_untracked(self) -> None:
        self.ingest()
        self.storage.close()
        db = str(self.tmp / "mem.sqlite")
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE source_files")
        conn.commit()
        conn.close()
        self.storage = SqliteStorageAdapter(db)
        self.engine = RsymEngine(storage=self.storage)
        self.assertEqual(self.engine.list_source_files(), [])
        self.assertEqual(self.cards(), {"corpus:a.md": "untracked", "corpus:b.md": "untracked"})
        self.assertNotIn("STALE", self.brief())
        again = self.ingest()
        self.assertEqual(again.count("unchanged"), len(again.records))
        self.assertEqual(self.cards(), {"corpus:a.md": "fresh", "corpus:b.md": "fresh"})

    def test_metadata_and_cards_carry_no_tracking_data(self) -> None:
        self.ingest()
        for can in self.storage.list_canonical():
            self.assertEqual(set(can.metadata) - {"FILE", "RAW_SIZE", "EVIDENCE", "SECTION", "COVERS", "PART"}, set())
        for sym in self.storage.list_symbolic():
            self.assertNotIn(str(self.corpus), sym.rendered_block)


class TestFreshnessRam(_Base, unittest.TestCase):
    def make_storage(self):
        return VolatileRamStorageAdapter(allows_durable=True)


if __name__ == "__main__":
    unittest.main()
