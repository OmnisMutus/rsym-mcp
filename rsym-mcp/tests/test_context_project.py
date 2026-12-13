"""rsym_context can be limited to one project, in both stores."""

from __future__ import annotations

import os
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
from rsym_mcp.protocol import TOOL_DEFINITIONS, dispatch_tool_call  # noqa: E402


class _Cases:
    def make_storage(self):
        raise NotImplementedError

    def setUp(self) -> None:
        self.storage = self.make_storage()
        self.addCleanup(self.storage.close)
        self.engine = RsymEngine(storage=self.storage)
        # 40 stronger matches in another project: filtering after the top 24 would find nothing.
        for i in range(40):
            self._store("Loud One", f"loud/{i}.md", "walrus walrus walrus walrus")
        self._store("Quiet Two", "quiet/a.md", "a long note that mentions a walrus once among many other words")

    def _store(self, project: str, sid: str, text: str) -> None:
        res = self.engine.store(RsymStoreInput(title="T", project=project, source_id=sid, canonical_text=text))
        self.assertTrue(res.ok, res.error)

    def _sources(self, **kw) -> list[str]:
        ctx = self.engine.context(RsymContextRequest(query="walrus", max_tokens=4000, **kw))
        return [r.source_id for r in ctx.symbol_refs]

    def test_filter_applies_before_the_result_limit(self) -> None:
        self.assertNotIn("quiet/a.md", self._sources())
        self.assertEqual(self._sources(project="QUIET_TWO"), ["quiet/a.md"])

    def test_project_label_is_normalised(self) -> None:
        self.assertEqual(self._sources(project="  quiet   two "), ["quiet/a.md"])

    def test_blank_project_searches_everything(self) -> None:
        self.assertEqual(self._sources(project="  "), self._sources())

    def test_query_without_search_terms_respects_the_project(self) -> None:
        found = self.storage.search_symbolic("the", 24, project="QUIET_TWO")
        self.assertEqual([s.source_id for s, _ in found], ["quiet/a.md"])

    def test_empty_answer_says_whether_the_project_exists(self) -> None:
        unknown = self.engine.context(RsymContextRequest(query="walrus", project="nope"))
        self.assertIn("PROJECT: NOPE is not in memory", unknown.context_payload)
        known = self.engine.context(RsymContextRequest(query="zeppelin", project="quiet two"))
        self.assertIn("PROJECT: QUIET_TWO (retry without project", known.context_payload)

    def test_tool_call_filters_and_logs_the_project(self) -> None:
        with mock.patch.dict(os.environ, {"RSYM_USAGE_LOG": "1"}):
            out = dispatch_tool_call(self.engine, "rsym_context", {"query": "walrus", "project": "quiet two"})
            dispatch_tool_call(self.engine, "rsym_context", {"query": "walrus"})
        self.assertIn("quiet/a.md", out["content"][0]["text"])
        self.assertNotIn("loud/", out["content"][0]["text"])
        self.assertEqual([u.project for u in self.engine.list_usage()], ["QUIET_TWO", ""])


class SqliteProjectFilter(_Cases, unittest.TestCase):
    def make_storage(self):
        tmp = tempfile.TemporaryDirectory(prefix="rsym-filter-")
        self.addCleanup(tmp.cleanup)
        return SqliteStorageAdapter(Path(tmp.name) / "m.sqlite")


class RamProjectFilter(_Cases, unittest.TestCase):
    def make_storage(self):
        return VolatileRamStorageAdapter(allows_durable=True)


class Schema(unittest.TestCase):
    def test_project_is_optional(self) -> None:
        schema = next(t for t in TOOL_DEFINITIONS if t["name"] == "rsym_context")["inputSchema"]
        self.assertIn("project", schema["properties"])
        self.assertEqual(schema["required"], ["query"])


if __name__ == "__main__":
    unittest.main()
