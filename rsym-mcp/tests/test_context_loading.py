"""rsym_context loads only the records it ranked, each from the store its card is in."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import (  # noqa: E402
    RsymContextRequest,
    RsymEngine,
    RsymStoreInput,
    SqliteStorageAdapter,
    VolatileRamStorageAdapter,
)


class ContextLoading(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="rsym-loading-")
        self.addCleanup(tmp.cleanup)
        self.sqlite = SqliteStorageAdapter(Path(tmp.name) / "m.sqlite")
        self.addCleanup(self.sqlite.close)
        self.ram = VolatileRamStorageAdapter()
        self.engine = RsymEngine(storage=self.sqlite, volatile_storage=self.ram)

    def _store(self, name: str, text: str, tier: str = "durable"):
        res = self.engine.store(
            RsymStoreInput(title=name, project="LOAD", source_id=f"{name}.md", canonical_text=text, tier=tier)
        )
        self.assertTrue(res.ok, res.error)
        return res

    def test_context_never_lists_the_whole_store(self) -> None:
        for i in range(40):
            self._store(f"doc{i}", f"Record number {i} about {'walrus' if i == 7 else 'gravel'} number{i}.")
        with mock.patch.object(SqliteStorageAdapter, "list_canonical", side_effect=AssertionError("full load")):
            ctx = self.engine.context(RsymContextRequest(query="walrus"))
        self.assertEqual([r.source_id for r in ctx.symbol_refs], ["doc7.md"])
        self.assertEqual(ctx.total_records, 40)

    def test_total_counts_both_stores(self) -> None:
        self._store("kept", "A durable record about walrus habitats.")
        self._store("temp", "A volatile record about penguin colonies.", tier="volatile")
        self.assertEqual(self.engine.context(RsymContextRequest(query="walrus")).total_records, 2)

    def test_same_id_in_both_stores_is_checked_against_its_own_text(self) -> None:
        kept = self._store("kept", "A durable record about walrus habitats.")
        temp = self._store("temp", "A volatile record about penguin colonies.", tier="volatile")
        self.assertEqual(kept.canonical.id, temp.canonical.id)  # each store numbers its own records
        ref = self.engine.context(RsymContextRequest(query="walrus")).symbol_refs[0]
        self.assertEqual((ref.source_id, ref.validation.status), ("kept.md", "VERIFIED"))


if __name__ == "__main__":
    unittest.main()
