"""The hints in tools/list must match what each tool really does to memory."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, SqliteStorageAdapter, dispatch_tool_call, handle_jsonrpc_message, ingest_path  # noqa: E402

HINTS = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
TEXT = "The alpha service retries three times.\n"


class TestToolAnnotations(unittest.TestCase):
    def setUp(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("RSYM_")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory(prefix="rsym-hints-")
        self.addCleanup(tmp.cleanup)
        self.doc = Path(tmp.name) / "a.md"
        self.doc.write_text(TEXT, encoding="utf-8")
        self.storage = SqliteStorageAdapter(":memory:")
        self.addCleanup(self.storage.close)
        self.engine = RsymEngine(storage=self.storage)
        ingest_path(self.engine, self.doc, project="p", storage=self.storage)

    def hints(self) -> dict[str, dict[str, bool]]:
        _code, resp = handle_jsonrpc_message(self.engine, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {t["name"]: t["annotations"] for t in resp["result"]["tools"]}

    def memory(self) -> list[str]:
        """Everything stored, except the usage log."""
        return [line for line in self.storage._conn.iterdump() if "usage_log" not in line]

    def changes(self, tool: str, args: dict) -> bool:
        before = self.memory()
        res = dispatch_tool_call(self.engine, tool, args)
        self.assertFalse(res.get("isError"), res)
        return self.memory() != before

    def test_every_tool_has_all_four_hints(self) -> None:
        hints = self.hints()
        self.assertEqual(len(hints), 9)
        for name, h in hints.items():
            self.assertEqual(set(h), HINTS, name)
            self.assertTrue(all(isinstance(v, bool) for v in h.values()), name)
            self.assertNotEqual(h["readOnlyHint"], h["destructiveHint"], name)

    def test_read_only_tools_change_nothing_even_when_a_file_changed(self) -> None:
        ref = self.storage.list_symbolic()[0].symbol_id
        self.doc.write_text(TEXT + "It never retries deletes.\n", encoding="utf-8")
        args = {"rsym_expand": {"ref_id": ref}, "rsym_index": {"project": "p"}, "rsym_projects": {}, "rsym_usage": {}}
        self.assertEqual({n for n, h in self.hints().items() if h["readOnlyHint"]}, set(args))
        for tool, a in args.items():
            self.assertFalse(self.changes(tool, a), tool)

    def test_context_label_follows_the_refresh_setting(self) -> None:
        query = {"query": "alpha service retries"}
        self.doc.write_text(TEXT + "It never retries deletes.\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"RSYM_AUTO_REFRESH": "0"}):
            self.assertTrue(self.hints()["rsym_context"]["readOnlyHint"])
            self.assertFalse(self.changes("rsym_context", query))
        self.engine.allow_path_ingest = False  # HTTP without RSYM_HTTP_ALLOW_INGEST=1
        self.assertTrue(self.hints()["rsym_context"]["readOnlyHint"])
        self.assertFalse(self.changes("rsym_context", query))
        self.engine.allow_path_ingest = True
        self.assertFalse(self.hints()["rsym_context"]["readOnlyHint"])
        self.assertTrue(self.changes("rsym_context", query))

    def test_store_replaces_a_record_and_repeating_it_adds_nothing(self) -> None:
        args = {"title": "T", "project": "p", "source_id": "p:note", "canonical_text": "The beta service caches answers."}
        self.assertTrue(self.changes("rsym_store", args))
        count = self.storage.count_canonical()
        dispatch_tool_call(self.engine, "rsym_store", args)
        dispatch_tool_call(self.engine, "rsym_store", {**args, "canonical_text": "The beta service streams answers."})
        self.assertEqual(self.storage.count_canonical(), count)
        self.assertFalse(any("caches answers" in c.canonical_text for c in self.storage.list_canonical()))


if __name__ == "__main__":
    unittest.main()
