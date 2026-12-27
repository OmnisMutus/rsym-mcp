"""Alternative wordings (`also`) in rsym_context."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymContextRequest, RsymEngine, RsymStoreInput, SqliteStorageAdapter, dispatch_tool_call  # noqa: E402
from rsym_mcp.engine import MAX_ALSO  # noqa: E402
from rsym_mcp.storage_ram import VolatileRamStorageAdapter  # noqa: E402

NOTES = {
    "p:redact.py": "Scrub credentials and redact tokens before a record is persisted.",
    "p:garden.md": "Keep the garden gate shut so the notes on tulips stay dry.",
    "p:billing.md": "Invoices are sent monthly and overdue accounts are flagged.",
}
QUESTION = "how are passwords kept out of the notes"


class _Base:
    def make_storage(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def setUp(self) -> None:
        self.storage = self.make_storage()
        self.engine = RsymEngine(storage=self.storage)
        for sid, text in NOTES.items():
            res = self.engine.store(RsymStoreInput(title=sid, project="P", source_id=sid, canonical_text=text))
            self.assertTrue(res.ok, res.error)

    def tearDown(self) -> None:
        self.storage.close()

    def found(self, query: str, also: list[str] | None = None, project: str | None = None) -> list[str]:
        res = self.engine.context(RsymContextRequest(query=query, also=also, project=project, max_tokens=4000))
        return [r.source_id for r in res.symbol_refs]

    def test_other_wordings_find_what_the_question_misses(self) -> None:
        self.assertNotIn("p:redact.py", self.found(QUESTION))
        self.assertEqual(self.found(QUESTION, ["redact credentials", "scrub tokens", "redact.py"])[0], "p:redact.py")

    def test_question_outweighs_one_wording(self) -> None:
        self.assertEqual(self.found("overdue invoices", ["tulips garden"])[:2], ["p:billing.md", "p:garden.md"])

    def test_unusable_wordings_change_nothing(self) -> None:
        plain = self.engine.context(RsymContextRequest(query="overdue invoices"))
        for also in ([], ["", "  ", "?!"], ["Overdue Invoices"]):
            res = self.engine.context(RsymContextRequest(query="overdue invoices", also=also))
            self.assertEqual(res.context_payload, plain.context_payload, also)
            self.assertEqual([r.score for r in res.symbol_refs], [r.score for r in plain.symbol_refs], also)

    def test_only_the_first_wordings_are_used(self) -> None:
        extra = [f"zzz{i}" for i in range(MAX_ALSO)] + ["tulips garden"]
        self.assertNotIn("p:garden.md", self.found("overdue invoices", extra))

    def test_wordings_stay_inside_the_project(self) -> None:
        self.engine.store(RsymStoreInput(title="o", project="Q", source_id="q:o", canonical_text="Redact credentials and scrub tokens."))
        self.assertNotIn("q:o", self.found(QUESTION, ["redact credentials"], project="p"))

    def test_tool_argument(self) -> None:
        def refs(**args) -> list[str]:
            res = dispatch_tool_call(self.engine, "rsym_context", {"query": QUESTION, **args})
            self.assertFalse(res.get("isError"))
            meta = json.loads(res["content"][0]["text"].split("# RSYM_META\n", 1)[1])
            return [r["sourceId"] for r in meta["symbolRefs"]]

        self.assertEqual(refs(also=["redact credentials", "scrub tokens", "redact.py"])[0], "p:redact.py")
        self.assertEqual(refs(also="not a list"), refs())


class TestAlsoSqlite(_Base, unittest.TestCase):
    def make_storage(self):
        return SqliteStorageAdapter(":memory:")


class TestAlsoRam(_Base, unittest.TestCase):
    def make_storage(self):
        return VolatileRamStorageAdapter(allows_durable=True)


if __name__ == "__main__":
    unittest.main()
