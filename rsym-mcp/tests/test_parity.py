"""Review-parity fixes: case-sensitive constraint match, FTS content check, schema v3."""

from __future__ import annotations

import dataclasses
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import (  # noqa: E402
    SQLITE_SCHEMA_VERSION,
    RsymEngine,
    RsymStoreInput,
    SqliteStorageAdapter,
    VolatileRamStorageAdapter,
    validate_symbolic_against_canonical,
)

CONSTRAINT = "never persist biometric timing streams to disk"


class TestConstraintCaseSensitive(unittest.TestCase):
    def test_case_differing_constraint_counts_as_missing(self) -> None:
        ram = VolatileRamStorageAdapter()
        try:
            eng = RsymEngine(storage=ram)
            res = eng.store(
                RsymStoreInput(
                    title="Case Record",
                    project="PARITY",
                    source_id="case/1.md",
                    tier="volatile",
                    canonical_text=f"CONSTRAINT: {CONSTRAINT}\nCase sensitivity check record.",
                )
            )
            self.assertTrue(res.ok)
            assert res.canonical is not None and res.symbolic is not None
            self.assertIn(CONSTRAINT, res.canonical.constraints[0])
            ok = validate_symbolic_against_canonical(res.symbolic, res.canonical)
            self.assertTrue(ok.constraints_preserved)

            altered = dataclasses.replace(
                res.symbolic,
                rendered_block=res.symbolic.rendered_block.replace(CONSTRAINT, CONSTRAINT.upper()),
            )
            self.assertNotEqual(altered.rendered_block, res.symbolic.rendered_block)
            bad = validate_symbolic_against_canonical(altered, res.canonical)
            self.assertFalse(bad.constraints_preserved)
            self.assertFalse(bad.valid)
        finally:
            ram.close()


class TestFtsContentCheck(unittest.TestCase):
    def test_corrupted_fts_text_is_detected_and_recovered(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-parity-") as tmp:
            path = str(Path(tmp) / "fts.sqlite")
            store = SqliteStorageAdapter(path)
            try:
                eng = RsymEngine(storage=store)
                for i in range(4):
                    r = eng.store(
                        RsymStoreInput(
                            title=f"Record {i}",
                            project="PARITY",
                            source_id=f"fts/{i}.md",
                            canonical_text=f"CONSTRAINT: keep item {i} stable.\nBody text for record {i}.",
                        )
                    )
                    self.assertTrue(r.ok)
                self.assertTrue(store.check_integrity().ok)

                # Same row count, different indexed text.
                store._conn.execute(
                    "UPDATE symbolic_fts SET rendered_block = 'tampered' "
                    "WHERE rowid = (SELECT MIN(rowid) FROM symbolic_fts)"
                )
                store._conn.commit()
                report = store.check_integrity()
                self.assertFalse(report.ok)
                self.assertEqual(report.fts_count, report.symbolic_count)
                self.assertTrue(any("FTS5 content desync: 1 row(s)" in m for m in report.issues))

                store.recover_fts_index()
                self.assertTrue(store.check_integrity().ok)

                # An FTS row with no symbolic record is reported too.
                store._conn.execute(
                    "INSERT INTO symbolic_fts (symbol_id, project, source_id, title, rendered_block, index_terms) "
                    "VALUES ('ghost', 'P', 's', 't', 'r', 'x')"
                )
                store._conn.commit()
                report = store.check_integrity()
                self.assertFalse(report.ok)
                self.assertTrue(any("FTS5 content desync" in m for m in report.issues))
                store.recover_fts_index()
                self.assertTrue(store.check_integrity().ok)
            finally:
                store.close()


class TestSchemaV3(unittest.TestCase):
    def _open_version(self, path: str) -> int:
        s = SqliteStorageAdapter(path)
        try:
            self.assertTrue(s.check_integrity().ok)
            return s.get_schema_version()
        finally:
            s.close()

    def test_v1_and_v2_databases_open_at_v3(self) -> None:
        self.assertEqual(SQLITE_SCHEMA_VERSION, 3)
        with tempfile.TemporaryDirectory(prefix="rsym-schema-") as tmp:
            v1 = str(Path(tmp) / "v1.sqlite")
            raw = sqlite3.connect(v1)
            raw.execute("CREATE TABLE rsym_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            raw.execute("INSERT INTO rsym_meta (key, value) VALUES ('schema_version', '1')")
            raw.commit()
            raw.close()
            self.assertEqual(self._open_version(v1), 3)

            v2 = str(Path(tmp) / "v2.sqlite")
            SqliteStorageAdapter(v2).close()
            raw = sqlite3.connect(v2)
            raw.execute("UPDATE rsym_meta SET value = '2' WHERE key = 'schema_version'")
            raw.commit()
            raw.close()
            self.assertEqual(self._open_version(v2), 3)


if __name__ == "__main__":
    unittest.main()
