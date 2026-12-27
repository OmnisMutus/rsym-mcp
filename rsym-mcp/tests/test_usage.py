"""Tests for the per-call usage log and the rsym_usage tool."""

from __future__ import annotations

import io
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
from rsym_mcp.dsl import estimate_bpe_tokens  # noqa: E402
from rsym_mcp.stdio_server import serve_stdio  # noqa: E402
from rsym_mcp.storage_ram import VolatileRamStorageAdapter  # noqa: E402
from rsym_mcp.types import UsageRow  # noqa: E402

QUERY = "zebracorn retry policy"
_ENV = ("RSYM_CLIENT", "RSYM_USAGE_LOG")


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _text(res: dict) -> str:
    return res["content"][0]["text"]


def _filler(word: str) -> str:
    return " ".join(f"The {word} service handles request number {i} and records the outcome in the audit trail." for i in range(40))


class _Base:
    """Shared tests; subclasses provide make_storage()."""

    def make_storage(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def setUp(self) -> None:
        self._saved_env = {k: os.environ.pop(k, None) for k in _ENV}
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-usage-")
        self.tmp = Path(self._tmp.name)
        self.corpus = self.tmp / "corpus"
        _write(self.corpus, "a.md", f"# Alpha\nThe zebracorn retry policy says retry three times.\n\n{_filler('alpha')}\n")
        _write(self.corpus, "b.md", f"# Beta\nThe zebracorn retry policy says never cache credentials.\n\n{_filler('beta')}\n")
        _write(self.corpus, "c.md", f"# Gamma\nThe zebracorn retry policy covers timeouts too.\n\n{_filler('gamma')}\n")
        self.storage = self.make_storage()
        self.engine = RsymEngine(storage=self.storage)
        ingest_path(self.engine, self.corpus, storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def call(self, tool: str, args: dict | None = None) -> dict:
        return dispatch_tool_call(self.engine, tool, args or {})

    def rows(self) -> list[UsageRow]:
        return self.engine.list_usage()

    def read_all(self) -> None:
        self.call("rsym_context", {"query": QUERY})
        self.call("rsym_index", {"project": "corpus"})
        self.call("rsym_index", {"project": "corpus", "format": "json"})
        self.call("rsym_expand", {"ref_id": "corpus:a.md"})
        self.call("rsym_projects")

    def test_read_calls_log_five_rows(self) -> None:
        self.assertEqual(self.rows(), [])  # ingest itself logs nothing
        self.read_all()
        rows = self.rows()
        self.assertEqual([r.tool for r in rows], ["rsym_context", "rsym_index:brief", "rsym_index:json", "rsym_expand", "rsym_projects"])
        for r in rows:
            self.assertGreater(r.served_tokens, 0)
            self.assertTrue(r.ts_iso.endswith("Z"))
            self.assertEqual(r.client, "unknown")
        ctx, idx_text, idx_json, exp, proj = rows
        self.assertEqual(ctx.project, "")
        self.assertGreater(ctx.records, 1)
        self.assertGreater(ctx.raw_equivalent_tokens, ctx.served_tokens)
        corpus_raw = sum(estimate_bpe_tokens(c.canonical_text).tokens for c in self.storage.list_canonical() if c.project == "CORPUS")
        self.assertEqual(idx_text.raw_equivalent_tokens, corpus_raw)
        self.assertEqual(idx_json.raw_equivalent_tokens, corpus_raw)
        self.assertEqual((idx_text.project, idx_json.project, exp.project), ("CORPUS", "CORPUS", "CORPUS"))
        self.assertEqual(idx_text.records, 3)
        self.assertEqual(idx_json.records, 3)
        expanded = self.storage.find_symbolic_by_ref("corpus:a.md")
        can = self.storage.get_canonical_by_id(expanded.canonical_id)
        self.assertEqual(exp.records, 1)
        self.assertEqual(exp.raw_equivalent_tokens, estimate_bpe_tokens(can.canonical_text).tokens)
        self.assertEqual(proj.raw_equivalent_tokens, 0)
        self.assertEqual(proj.project, "")

    def test_context_raw_counts_only_returned_records(self) -> None:
        # Unrelated records must not inflate the raw-equivalent count of a search.
        for i in range(5):
            self.call("rsym_store", {"title": f"U{i}", "project": "other", "source_id": f"other:u{i}",
                                     "canonical_text": f"Unrelated gardening note {i}. " * 40})
        res = self.call("rsym_context", {"query": QUERY})
        refs = json.loads(_text(res).split("# RSYM_META\n", 1)[1])["symbolRefs"]
        expected = 0
        for ref in refs:
            sym = self.storage.find_symbolic_by_ref(ref["symbolId"])
            expected += estimate_bpe_tokens(self.storage.get_canonical_by_id(sym.canonical_id).canonical_text).tokens
        self.assertEqual(self.rows()[-1].raw_equivalent_tokens, expected)

    def test_served_tokens_match_result_text(self) -> None:
        res = self.call("rsym_index", {"project": "corpus"})
        self.assertEqual(self.rows()[0].served_tokens, estimate_bpe_tokens(_text(res)).tokens)

    def test_failed_and_write_calls_log_nothing(self) -> None:
        self.assertTrue(self.call("rsym_context", {"query": ""}).get("isError"))
        self.assertTrue(self.call("rsym_expand", {"ref_id": "nope:missing"}).get("isError"))
        self.call("rsym_store", {"title": "N", "project": "corpus", "source_id": "corpus:n", "canonical_text": "A note about retries."})
        self.call("rsym_update_canonical", {"ref_id": "corpus:n", "canonical_text": "A changed note about retries."})
        self.call("rsym_reindex", {"ref_id": "corpus:n"})
        self.assertEqual(self.rows(), [])

    def test_rsym_usage_is_not_logged(self) -> None:
        self.call("rsym_projects")
        self.call("rsym_usage")
        self.call("rsym_usage", {"group_by": "day"})
        self.assertEqual(len(self.rows()), 1)

    def usage(self, **args) -> dict:
        res = self.call("rsym_usage", args)
        self.assertFalse(res.get("isError"), _text(res))
        return res["structuredContent"]

    def test_usage_totals_and_groups(self) -> None:
        self.read_all()
        rows = [r for r in self.rows() if r.tool != "rsym_index:json"]  # UI data is not counted
        by_tool = self.usage()
        t = by_tool["totals"]
        served = sum(r.served_tokens for r in rows)
        raw = sum(r.raw_equivalent_tokens for r in rows)
        self.assertEqual(t["calls"], 4)
        self.assertEqual(by_tool["notCounted"]["panel"]["calls"], 1)
        self.assertEqual(t["servedTokens"], served)
        self.assertEqual(t["rawEquivalentTokens"], raw)
        self.assertEqual(t["savedTokens"], raw - served)
        self.assertEqual(t["ratio"], round(raw / served, 1))
        groups = {g["group"]: g for g in by_tool["groups"]}
        self.assertEqual(set(groups), {"rsym_context", "rsym_index:brief", "rsym_expand", "rsym_projects"})
        self.assertEqual(groups["rsym_index:brief"]["calls"], 1)
        self.assertLess(groups["rsym_projects"]["savedTokens"], 0)
        for key in ("project", "client", "day"):
            g = self.usage(group_by=key)["groups"]
            self.assertEqual(sum(x["calls"] for x in g), 4)
            self.assertEqual(sum(x["servedTokens"] for x in g), served)
            self.assertEqual(sum(x["rawEquivalentTokens"] for x in g), raw)
            self.assertEqual(sum(x["savedTokens"] for x in g), raw - served)
        self.assertEqual({g["group"] for g in self.usage(group_by="project")["groups"]}, {"(none)", "CORPUS"})
        self.assertEqual([g["group"] for g in self.usage(group_by="client")["groups"]], ["unknown"])
        self.assertEqual(len(self.usage(group_by="day")["groups"]), 1)
        text = _text(self.call("rsym_usage"))
        self.assertIn("upper bound on savings", text)
        self.assertIn("TOTAL", text)

    def test_invalid_arguments_are_errors(self) -> None:
        self.assertTrue(self.call("rsym_usage", {"group_by": "weekday"}).get("isError"))
        self.assertTrue(self.call("rsym_usage", {"since": "yesterday-ish"}).get("isError"))

    def test_since_filters(self) -> None:
        old = UsageRow("2020-01-01T00:00:00.000000Z", "rsym_context", "", "unknown", 10, 100, 2)
        new = UsageRow("2030-06-15T12:00:00.000000Z", "rsym_context", "", "unknown", 20, 40, 1)
        self.engine.append_usage(old)
        self.engine.append_usage(new)
        self.assertEqual(self.usage()["totals"]["calls"], 2)
        self.assertEqual(self.usage(since="2025-01-01")["totals"]["calls"], 1)
        self.assertEqual(self.usage(since="2030-06-15T12:00:00Z")["totals"]["calls"], 1)
        self.assertEqual(self.usage(since="2030-06-15T12:00:01Z")["totals"]["calls"], 0)
        self.assertEqual(self.usage(since="2020-01-01")["totals"]["calls"], 2)
        by_day = self.usage(group_by="day")["groups"]
        self.assertEqual([g["group"] for g in by_day], ["2020-01-01", "2030-06-15"])
        self.assertEqual(by_day[0]["ratio"], 10.0)

    def test_conservative_figure_counts_one_record_per_answer(self) -> None:
        self.call("rsym_context", {"query": QUERY, "max_tokens": 4000})
        self.call("rsym_index", {"project": "corpus"})
        self.call("rsym_projects")
        ctx, brief, projects = self.rows()
        self.assertGreater(ctx.records, 1)
        self.assertLess(ctx.conservative_raw_tokens, ctx.raw_equivalent_tokens)
        self.assertGreater(ctx.conservative_raw_tokens, 0)
        self.assertEqual(brief.conservative_raw_tokens, brief.raw_equivalent_tokens // brief.records)
        self.assertEqual(projects.conservative_raw_tokens, 0)
        t = self.usage()["totals"]
        low = ctx.conservative_raw_tokens + brief.conservative_raw_tokens
        served = ctx.served_tokens + brief.served_tokens + projects.served_tokens
        self.assertEqual((t["conservativeCalls"], t["conservativeRawTokens"]), (3, low))
        self.assertEqual(t["conservativeSavedTokens"], low - served)
        self.assertEqual(t["conservativeRatio"], round(low / served, 1))
        self.assertLess(t["conservativeRatio"], t["ratio"])
        self.assertIn("low ratio", _text(self.call("rsym_usage")))

    def test_brief_is_credited_only_with_the_records_it_shows(self) -> None:
        for i in range(30):
            _write(self.corpus, f"n{i:02d}.md", f"# Note {i}\n{_filler(f'note{i}')}\n")
        ingest_path(self.engine, self.corpus, storage=self.storage)
        text = _text(self.call("rsym_index", {"project": "corpus", "max_tokens": 300}))
        row = self.rows()[-1]
        shown = [ln for ln in text.splitlines() if ln.startswith("[SYM_")]
        self.assertLess(len(shown), 33)
        self.assertEqual(row.records, len(shown))
        self.assertIn(f"33 records ({len(shown)} shown)", text)
        expected = 0
        for ln in shown:
            sym = self.storage.find_symbolic_by_ref(ln[1:].split("]", 1)[0])
            expected += estimate_bpe_tokens(self.storage.get_canonical_by_id(sym.canonical_id).canonical_text).tokens
        self.assertEqual(row.raw_equivalent_tokens, expected)

    def test_panel_reads_and_old_briefs_are_not_counted(self) -> None:
        def add(tool: str, client: str, served: int, raw: int) -> None:
            self.engine.append_usage(UsageRow("2030-01-01T00:00:00.000000Z", tool, "P", client, served, raw, 1, raw))

        add("rsym_context", "claude-code", 10, 20)
        add("rsym_index:brief", "workbench-rsym-panel", 100, 9000)
        add("rsym_index:json", "unknown", 1000, 90000)
        add("rsym_index", "unknown", 50, 700000)  # logged by 0.4.0: whole-project credit
        s = self.usage()
        self.assertEqual((s["totals"]["calls"], s["totals"]["ratio"]), (1, 2.0))
        self.assertEqual([g["group"] for g in s["groups"]], ["rsym_context"])
        self.assertEqual((s["notCounted"]["panel"]["calls"], s["notCounted"]["oldBriefs"]["calls"]), (2, 1))
        text = _text(self.call("rsym_usage"))
        self.assertIn("2 read(s) by a UI panel, 1100 tokens served", text)
        self.assertIn("1 brief(s) logged by rsym-mcp 0.4.0 or earlier", text)

    def test_stdio_client_name_labels_the_calls(self) -> None:
        def serve(info: object) -> None:
            msgs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": info}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "rsym_projects", "arguments": {}}},
            ]
            serve_stdio(self.engine, io.StringIO("".join(json.dumps(m) + "\n" for m in msgs)), io.StringIO())

        serve({"name": "claude-code", "version": "1"})
        serve("not an object")
        os.environ["RSYM_CLIENT"] = "mine"
        serve({"name": "claude-code"})
        self.assertEqual([r.client for r in self.rows()], ["claude-code", "unknown", "mine"])

    def test_rows_without_conservative_figure_are_left_out_of_it(self) -> None:
        self.engine.append_usage(UsageRow("2020-01-01T00:00:00.000000Z", "rsym_context", "", "unknown", 10, 100, 2))
        self.engine.append_usage(UsageRow("2020-01-02T00:00:00.000000Z", "rsym_context", "", "unknown", 20, 80, 2, 40))
        t = self.usage()["totals"]
        self.assertEqual((t["calls"], t["ratio"]), (2, 6.0))
        self.assertEqual((t["conservativeCalls"], t["conservativeRawTokens"], t["conservativeRatio"]), (1, 40, 2.0))

    def test_empty_log_ratio_is_null(self) -> None:
        s = self.usage()
        self.assertEqual(
            s["totals"],
            {
                "calls": 0,
                "servedTokens": 0,
                "rawEquivalentTokens": 0,
                "savedTokens": 0,
                "ratio": None,
                "conservativeCalls": 0,
                "conservativeRawTokens": 0,
                "conservativeSavedTokens": 0,
                "conservativeRatio": None,
            },
        )
        self.assertEqual(s["groups"], [])
        self.assertIn("n/a", _text(self.call("rsym_usage")))

    def test_client_label_is_stored(self) -> None:
        os.environ["RSYM_CLIENT"] = "antigravity"
        self.call("rsym_projects")
        os.environ["RSYM_CLIENT"] = "claude"
        self.call("rsym_projects")
        self.assertEqual([r.client for r in self.rows()], ["antigravity", "claude"])
        self.assertEqual([g["group"] for g in self.usage(group_by="client")["groups"]], ["antigravity", "claude"])

    def test_usage_log_off_switch(self) -> None:
        os.environ["RSYM_USAGE_LOG"] = "0"
        self.read_all()
        self.assertEqual(self.rows(), [])
        os.environ["RSYM_USAGE_LOG"] = "1"
        self.call("rsym_projects")
        self.assertEqual(len(self.rows()), 1)

    def test_logging_failure_does_not_change_result(self) -> None:
        before = self.call("rsym_index", {"project": "corpus"})

        def boom(_row):
            raise RuntimeError("log is broken")

        self.engine.append_usage = boom  # type: ignore[method-assign]
        after = self.call("rsym_index", {"project": "corpus"})
        self.assertEqual(before, after)
        self.assertNotIn("isError", after)
        self.assertEqual(len(self.rows()), 1)  # only the call made before the failure was logged

    def test_no_query_text_or_content_stored(self) -> None:
        self.call("rsym_context", {"query": QUERY})
        self.call("rsym_expand", {"ref_id": "corpus:a.md"})
        self.assertEqual(len(self.rows()), 2)
        for r in self.rows():
            blob = json.dumps(r.__dict__).lower()
            self.assertNotIn("zebracorn", blob)
            self.assertNotIn("retry", blob)
            self.assertNotIn(str(self.corpus).lower(), blob)
            self.assertNotIn("a.md", blob)


class TestUsageSqlite(_Base, unittest.TestCase):
    def make_storage(self):
        return SqliteStorageAdapter(str(self.tmp / "mem.sqlite"))

    def test_stored_row_contains_no_query_text(self) -> None:
        self.call("rsym_context", {"query": QUERY})
        conn = sqlite3.connect(str(self.tmp / "mem.sqlite"))
        stored = conn.execute("SELECT * FROM usage_log").fetchall()
        conn.close()
        self.assertEqual(len(stored), 1)
        self.assertNotIn("zebracorn", json.dumps(stored).lower())

    def test_old_usage_table_gains_the_conservative_column(self) -> None:
        self.storage.close()
        db = str(self.tmp / "mem.sqlite")
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE usage_log")
        conn.execute(
            """CREATE TABLE usage_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_iso TEXT NOT NULL, tool TEXT NOT NULL,
               project TEXT NOT NULL, client TEXT NOT NULL, served_tokens INTEGER NOT NULL,
               raw_equivalent_tokens INTEGER NOT NULL, records INTEGER NOT NULL)"""
        )
        conn.execute("INSERT INTO usage_log VALUES (NULL, '2020-01-01T00:00:00.000000Z', 'rsym_context', '', 'old', 10, 100, 2)")
        conn.commit()
        conn.close()
        self.storage = SqliteStorageAdapter(db)
        self.engine = RsymEngine(storage=self.storage)
        self.call("rsym_projects")
        old, new = self.rows()
        self.assertIsNone(old.conservative_raw_tokens)
        self.assertEqual(new.conservative_raw_tokens, 0)
        # An older build's insert, which names only the original columns, still works.
        conn = sqlite3.connect(db)
        conn.execute(
            """INSERT INTO usage_log (ts_iso, tool, project, client, served_tokens, raw_equivalent_tokens, records)
               VALUES ('2020-01-02T00:00:00.000000Z', 'rsym_context', '', 'old', 5, 50, 1)"""
        )
        conn.commit()
        conn.close()
        self.assertEqual(len(self.rows()), 3)

    def test_old_db_without_table_gains_it(self) -> None:
        self.storage.close()
        db = str(self.tmp / "mem.sqlite")
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE usage_log")
        conn.commit()
        conn.close()
        self.storage = SqliteStorageAdapter(db)
        self.engine = RsymEngine(storage=self.storage)
        self.assertEqual(self.engine.list_usage(), [])
        self.call("rsym_projects")
        self.assertEqual(len(self.rows()), 1)
        conn = sqlite3.connect(db)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        conn.close()
        self.assertIn("usage_log", names)
        self.assertIn("idx_usage_log_ts", names)


class TestUsageRam(_Base, unittest.TestCase):
    def make_storage(self):
        return VolatileRamStorageAdapter(allows_durable=True)


if __name__ == "__main__":
    unittest.main()
