"""A search for a code name ranks the file that defines it above the files that only use it."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, RsymStoreInput, SqliteStorageAdapter  # noqa: E402
from rsym_mcp.hashing import defines_identifier, query_identifiers  # noqa: E402
from rsym_mcp.storage_ram import VolatileRamStorageAdapter  # noqa: E402

DEFINES = "def parse_ledger_row(line):\n    return line.split(',')\n"
USES = "\n".join(
    ["from ledger import parse_ledger_row", "", "def load(path):"]
    + [f"    rows.append(parse_ledger_row(line))  # parse_ledger_row call {i}" for i in range(6)]
)


class Helpers(unittest.TestCase):
    def test_query_identifiers(self) -> None:
        self.assertEqual(query_identifiers("where is parse_ledger_row used?"), ["parse_ledger_row"])
        self.assertEqual(query_identifiers("SqliteStorageAdapter._sqlite_integrity"), ["_sqlite_integrity"])
        self.assertEqual(query_identifiers("RsymContextRequest fields"), ["RsymContextRequest"])
        self.assertEqual(query_identifiers("how does search work"), [])
        self.assertEqual(query_identifiers("Python and SQLite"), [])

    def test_defines_identifier(self) -> None:
        for text in (
            "def parse_ledger_row(x):",
            "async def parse_ledger_row(x):",
            "class parse_ledger_row:",
            "export function parse_ledger_row() {}",
            "export const parse_ledger_row = () => 1;",
            "parse_ledger_row = make_parser()",
            "parse_ledger_row: Callable = make_parser()",
        ):
            self.assertTrue(defines_identifier(text, ["parse_ledger_row"]), text)
        for text in ("x = parse_ledger_row(y)", "if parse_ledger_row == y:", "from a import parse_ledger_row", "parse_ledger_row(x)"):
            self.assertFalse(defines_identifier(text, ["parse_ledger_row"]), text)


class _Ranking:
    def make_storage(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def setUp(self) -> None:
        self.storage = self.make_storage()
        engine = RsymEngine(storage=self.storage)
        for sid, text in (("p:loader.py", USES), ("p:ledger.py", DEFINES)):
            res = engine.store(RsymStoreInput(title=sid, project="P", source_id=sid, canonical_text=text, domain="code"))
            self.assertTrue(res.ok, res.error)

    def tearDown(self) -> None:
        self.storage.close()

    def test_definition_ranks_first(self) -> None:
        hits = self.storage.search_symbolic("parse_ledger_row", 5)
        self.assertEqual(hits[0][0].source_id, "p:ledger.py")
        self.assertIn("p:loader.py", [s.source_id for s, _ in hits])

    def test_plain_words_are_unaffected(self) -> None:
        hits = self.storage.search_symbolic("rows append load", 5)
        self.assertEqual(hits[0][0].source_id, "p:loader.py")


class SqliteRanking(_Ranking, unittest.TestCase):
    def make_storage(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        return SqliteStorageAdapter(str(Path(self._tmp.name) / "m.sqlite"))


class RamRanking(_Ranking, unittest.TestCase):
    def make_storage(self):
        return VolatileRamStorageAdapter()


if __name__ == "__main__":
    unittest.main()
