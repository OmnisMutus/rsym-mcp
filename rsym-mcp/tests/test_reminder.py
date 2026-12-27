"""Tests for the rsym-reminder command (SessionStart hook output)."""

from __future__ import annotations

import contextlib
import io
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
from rsym_mcp import reminder_cli  # noqa: E402
from rsym_mcp.dsl import estimate_bpe_tokens  # noqa: E402

_ENV = ("RSYM_CLIENT", "RSYM_USAGE_LOG", "RSYM_DB_PATH")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(*argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = reminder_cli.main(list(argv))
    return code, buf.getvalue()


class ReminderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.pop(k, None) for k in _ENV}
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-reminder-")
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "memory.db"
        self.storage = SqliteStorageAdapter(str(self.db))
        self.engine = RsymEngine(storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def ingest(self, name: str, files: dict[str, str] | None = None) -> Path:
        root = self.tmp / "src" / name
        for rel, text in (files or {"a.md": f"# {name}\nThe {name} zebracorn policy says retry three times.\n"}).items():
            _write(root / rel, text)
        ingest_path(self.engine, root, project=name, storage=self.storage)
        return root

    def text(self, *extra: str) -> str:
        code, out = _run("--db", str(self.db), "--format", "text", *extra)
        self.assertEqual(code, 0)
        return out

    def test_hook_format_shape(self) -> None:
        self.ingest("alpha")
        code, out = _run("--db", str(self.db))
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(list(data), ["hookSpecificOutput"])
        inner = data["hookSpecificOutput"]
        self.assertEqual(set(inner), {"hookEventName", "additionalContext"})
        self.assertEqual(inner["hookEventName"], "SessionStart")
        self.assertIn("RSYM memory is available.", inner["additionalContext"])
        self.assertEqual(out.count("\n"), 1)

    def test_text_has_rule_and_project_count(self) -> None:
        self.ingest("alpha")
        out = self.text()
        self.assertIn(reminder_cli.RULE, out)
        self.assertIn("Projects: ALPHA 1", out)
        self.assertLess(estimate_bpe_tokens(out).tokens, 250)

    def test_projects_sorted_by_records_descending(self) -> None:
        self.ingest("small")
        body = "The service MUST retry three times before it reports a failure to the caller.\n"
        self.ingest("big", {"a.md": "# A\n" + body, "b.md": "# B\n" + body, "c.md": "# C\n" + body})
        out = self.text()
        self.assertLess(out.index("BIG 3"), out.index("SMALL 1"))

    def test_many_projects_capped_at_twelve(self) -> None:
        for i in range(15):
            self.ingest(f"proj{i:02d}")
        out = self.text()
        line = next(l for l in out.splitlines() if l.startswith("Projects:"))
        self.assertEqual(line.count("PROJ"), 12)
        self.assertIn("(+3 more)", line)
        self.assertLess(estimate_bpe_tokens(out).tokens, 250)

    def test_stale_line_and_no_freshness(self) -> None:
        root = self.ingest("alpha")
        _write(root / "a.md", "# alpha\nCompletely different content now, edited after ingest.\n")
        out = self.text()
        self.assertIn("Stale since ingest: ALPHA 1 file.", out)
        self.assertNotIn("Stale since ingest", self.text("--no-freshness"))

    def test_no_stale_line_when_fresh(self) -> None:
        self.ingest("alpha")
        self.assertNotIn("Stale since ingest", self.text())

    def test_usage_line_only_after_logged_call(self) -> None:
        self.ingest("alpha")
        self.assertNotIn("Last 7 days", self.text())
        dispatch_tool_call(self.engine, "rsym_projects", {})
        out = self.text()
        self.assertIn("Last 7 days: 1 agent calls, served ", out)
        self.assertIn("raw-equivalent", out)
        self.assertIn("upper bound", out)

    def test_missing_db_is_quiet_and_not_created(self) -> None:
        missing = self.tmp / "nope" / "missing.db"
        code, out = _run("--db", str(missing))
        self.assertEqual((code, out), (0, ""))
        code, out = _run("--db", str(missing), "--format", "text")
        self.assertEqual(code, 0)
        self.assertLess(len(out.strip().splitlines()), 2)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_empty_memory_prints_nothing_in_hook_format(self) -> None:
        code, out = _run("--db", str(self.db))
        self.assertEqual((code, out), (0, ""))

    def test_exception_exits_zero_without_traceback(self) -> None:
        self.ingest("alpha")
        err = io.StringIO()
        with mock.patch.object(reminder_cli, "_project_summaries", side_effect=RuntimeError("boom")):
            with contextlib.redirect_stderr(err):
                code, out = _run("--db", str(self.db))
        self.assertEqual((code, out), (0, ""))
        self.assertNotIn("Traceback", err.getvalue())
        with mock.patch.object(reminder_cli, "_project_summaries", side_effect=RuntimeError("boom")):
            with contextlib.redirect_stderr(err):
                code, out = _run("--db", str(self.db), "--format", "text")
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", out + err.getvalue())


if __name__ == "__main__":
    unittest.main()
