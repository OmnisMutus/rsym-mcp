"""rsym_context refreshes changed source files before answering, and flags the ones it could not."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, SqliteStorageAdapter, dispatch_tool_call, ingest_path  # noqa: E402
from rsym_mcp.freshness import file_freshness  # noqa: E402
from rsym_mcp.storage_ram import VolatileRamStorageAdapter  # noqa: E402


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _split(text: str) -> tuple[str, dict]:
    body, _, meta = text.partition("\n\n# RSYM_META\n")
    return body, json.loads(meta)


class _Base:
    def make_storage(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-refresh-")
        self.tmp = Path(self._tmp.name)
        self.corpus = self.tmp / "corpus"
        self.a = _write(self.corpus, "docs/alpha.md", "# Alpha\nThe alpha service MUST retry three times before failing.\n")
        self.b = _write(self.corpus, "beta.md", "# Beta\nThe beta service MUST NOT cache credentials anywhere.\n")
        self.storage = self.make_storage()
        self.engine = RsymEngine(storage=self.storage)
        env = mock.patch.dict(os.environ, {"RSYM_USAGE_LOG": "0"})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def ingest(self, **kw):
        return ingest_path(self.engine, self.corpus, storage=self.storage, **kw)

    def context(self, query: str, **kw) -> tuple[str, dict]:
        res = dispatch_tool_call(self.engine, "rsym_context", {"query": query, "max_tokens": 4000, **kw})
        self.assertFalse(res.get("isError"), res)
        return _split(res["content"][0]["text"])

    def source_ids(self) -> list[str]:
        return sorted(c.source_id for c in self.storage.list_canonical())

    def test_fresh_files_get_no_notice(self) -> None:
        self.ingest()
        body, meta = self.context("alpha retry")
        self.assertNotIn("REFRESHED", body)
        self.assertNotIn("STALE", body)
        self.assertEqual(meta["refreshedFiles"], [])
        self.assertEqual(meta["staleFiles"], [])
        self.assertEqual({r["freshness"] for r in meta["symbolRefs"]}, {"fresh"})

    def test_changed_file_is_refreshed_before_answering(self) -> None:
        self.ingest()
        _write(self.corpus, "docs/alpha.md", "# Alpha\nThe alpha service MUST retry five times, then page the zebra rota.\n")
        body, meta = self.context("alpha retry")
        self.assertIn("REFRESHED: 1 file(s)", body)
        self.assertIn("docs/alpha.md", body)
        self.assertIn("zebra", body)
        self.assertNotIn("three times", body)
        self.assertEqual(meta["refreshedFiles"], ["docs/alpha.md"])
        self.assertIn("refreshed", {r["freshness"] for r in meta["symbolRefs"]})
        # Refreshed under its own path and project: no duplicate record, tracking row current.
        self.assertEqual(self.source_ids(), ["corpus:beta.md", "corpus:docs/alpha.md"])
        self.assertEqual(set(file_freshness(self.engine).values()), {"fresh"})
        # The next call has nothing left to refresh.
        body2, meta2 = self.context("alpha retry")
        self.assertNotIn("REFRESHED", body2)
        self.assertEqual(meta2["refreshedFiles"], [])

    def test_new_text_can_be_found_after_refresh(self) -> None:
        self.ingest()
        _write(self.corpus, "docs/alpha.md", "# Alpha\nThe alpha service now hands failures to the quokka queue.\n")
        body, _meta = self.context("alpha service")
        self.assertIn("quokka", body)
        body2, meta2 = self.context("quokka queue")
        self.assertIn("quokka", body2)
        self.assertEqual(meta2["symbolRefs"][0]["sourceId"], "corpus:docs/alpha.md")

    def test_refresh_off_flags_instead(self) -> None:
        self.ingest()
        _write(self.corpus, "docs/alpha.md", "# Alpha\nThe alpha service MUST retry five times now.\n")
        with mock.patch.dict(os.environ, {"RSYM_AUTO_REFRESH": "0"}):
            body, meta = self.context("alpha retry")
        self.assertIn("STALE: 1 file(s) changed since ingest and were NOT refreshed: docs/alpha.md (automatic refresh is off)", body)
        self.assertIn("three times", body)
        self.assertEqual(meta["staleFiles"], [{"file": "docs/alpha.md", "reason": "automatic refresh is off"}])
        self.assertIn("stale", {r["freshness"] for r in meta["symbolRefs"]})

    def test_transport_without_path_ingest_only_flags(self) -> None:
        self.ingest()
        _write(self.corpus, "docs/alpha.md", "# Alpha\nThe alpha service MUST retry five times now.\n")
        self.engine.allow_path_ingest = False
        body, meta = self.context("alpha retry")
        self.assertIn("STALE: 1 file(s)", body)
        self.assertEqual(meta["refreshedFiles"], [])

    def test_missing_file_is_flagged_and_kept(self) -> None:
        self.ingest()
        self.a.unlink()
        body, meta = self.context("alpha retry")
        self.assertIn("MISSING: 1 file(s) no longer exist where they were ingested: docs/alpha.md", body)
        self.assertEqual(meta["missingFiles"], ["docs/alpha.md"])
        self.assertIn("corpus:docs/alpha.md", self.source_ids())

    def test_unreadable_change_is_flagged_with_reason(self) -> None:
        self.ingest()
        self.a.write_bytes(b"\x00\x01\x02 binary now " * 20)
        body, meta = self.context("alpha retry")
        self.assertEqual(meta["staleFiles"], [{"file": "docs/alpha.md", "reason": "binary bytes detected"}])
        self.assertIn("NOT refreshed: docs/alpha.md (binary bytes detected)", body)

    def test_parts_the_file_no_longer_has_are_removed(self) -> None:
        para = "The gamma pipeline MUST checkpoint every stage before it moves on. " * 12
        _write(self.corpus, "gamma.md", "\n\n".join(f"## Stage {i}\n{para}" for i in range(6)))
        self.ingest(max_section_chars=1000)
        self.assertGreater(sum(1 for s in self.source_ids() if s.startswith("corpus:gamma.md#")), 1)
        _write(self.corpus, "gamma.md", "# Gamma\nThe gamma pipeline MUST checkpoint once at the end.\n")
        body, _meta = self.context("gamma pipeline checkpoint")
        self.assertIn("REFRESHED", body)
        self.assertEqual([s for s in self.source_ids() if s.startswith("corpus:gamma")], ["corpus:gamma.md"])

    def test_one_part_file_that_grows_drops_its_old_record(self) -> None:
        self.ingest()
        para = "The alpha service MUST retry with backoff and log each attempt. " * 12
        _write(self.corpus, "docs/alpha.md", "\n\n".join(f"## Retry {i}\n{para}" for i in range(14)))
        self.context("alpha retry")
        alpha = [s for s in self.source_ids() if s.startswith("corpus:docs/alpha")]
        self.assertGreater(len(alpha), 1)
        self.assertNotIn("corpus:docs/alpha.md", alpha)

    def test_evidence_is_kept(self) -> None:
        self.ingest(evidence="decided")
        _write(self.corpus, "docs/alpha.md", "# Alpha\nThe alpha service MUST retry five times now.\n")
        _body, meta = self.context("alpha retry")
        self.assertEqual(meta["refreshedFiles"], ["docs/alpha.md"])
        self.assertEqual({r["evidence"] for r in meta["symbolRefs"]}, {"decided"})

    def test_refresh_limit_per_call(self) -> None:
        for i in range(7):
            _write(self.corpus, f"many/f{i}.md", f"# File {i}\nThe walrus service MUST log event {i} to the audit trail.\n")
        self.ingest()
        for i in range(7):
            _write(self.corpus, f"many/f{i}.md", f"# File {i}\nThe walrus service MUST log event {i} twice to the audit trail.\n")
        body, meta = self.context("walrus audit trail")
        self.assertEqual(len(meta["refreshedFiles"]), 5)
        self.assertEqual([s["reason"] for s in meta["staleFiles"]], ["over this call's refresh limit"] * 2)
        self.assertIn("STALE: 2 file(s)", body)
        _body2, meta2 = self.context("walrus audit trail")
        self.assertEqual(len(meta2["refreshedFiles"]), 2)
        self.assertEqual(meta2["staleFiles"], [])

    def test_stored_records_are_untracked_and_untouched(self) -> None:
        dispatch_tool_call(
            self.engine,
            "rsym_store",
            {"title": "Note", "project": "NOTES", "source_id": "notes:ostrich", "canonical_text": "The ostrich rule says never batch writes."},
        )
        body, meta = self.context("ostrich rule")
        self.assertNotIn("REFRESHED", body)
        self.assertEqual({r["freshness"] for r in meta["symbolRefs"]}, {"untracked"})


class SqliteAutoRefreshTests(_Base, unittest.TestCase):
    def make_storage(self):
        return SqliteStorageAdapter(str(self.tmp / "m.sqlite"))


class RamAutoRefreshTests(_Base, unittest.TestCase):
    def make_storage(self):
        return VolatileRamStorageAdapter()


if __name__ == "__main__":
    unittest.main()
