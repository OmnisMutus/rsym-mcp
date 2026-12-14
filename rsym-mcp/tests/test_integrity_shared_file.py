"""check_integrity() on a server that stays open while other programs write to the same file."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, RsymStoreInput, SqliteStorageAdapter  # noqa: E402


def _store(storage: SqliteStorageAdapter, name: str, text: str) -> str:
    res = RsymEngine(storage=storage).store(
        RsymStoreInput(title=name, project="SHARED", source_id=f"{name}.md", canonical_text=f"Notes: {text}")
    )
    assert res.ok and res.canonical is not None, res.error
    return res.canonical.id


class IntegrityOnSharedFile(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="rsym-shared-")
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "m.sqlite")
        self.server = SqliteStorageAdapter(self.path)
        self.addCleanup(self.server.close)

    def test_other_programs_writing_is_not_reported_as_damage(self) -> None:
        _store(self.server, "one", "walrus habitat on the coast")
        self.assertTrue(self.server.check_integrity().ok)
        for round_no in range(3):
            other = SqliteStorageAdapter(self.path)
            _store(other, "one", f"narwhal habitat round {round_no}")
            gone = _store(other, "two", "penguin colony on the ice")
            other.delete_by_canonical_id(gone)
            other.close()
            report = self.server.check_integrity()
            self.assertTrue(report.ok, report.issues)
            self.assertEqual(report.sqlite_integrity, "ok")

    def test_real_index_damage_is_still_reported(self) -> None:
        _store(self.server, "one", "walrus habitat on the coast")
        raw = sqlite3.connect(self.path)
        # Drop the index's stored segments (ids 1 and 10 are its bookkeeping rows).
        self.assertGreater(raw.execute("DELETE FROM record_fts_data WHERE id > 10").rowcount, 0)
        raw.commit()
        raw.close()
        report = self.server.check_integrity()
        self.assertFalse(report.ok)
        self.assertIn("integrity_check reported", " ".join(report.issues))

    def test_in_memory_database_can_be_checked(self) -> None:
        storage = SqliteStorageAdapter(":memory:")
        _store(storage, "one", "walrus habitat on the coast")
        report = storage.check_integrity()
        storage.close()
        self.assertTrue(report.ok, report.issues)
        self.assertEqual(report.canonical_count, 1)


if __name__ == "__main__":
    unittest.main()
