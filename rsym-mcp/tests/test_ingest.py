"""Tests for the corpus ingester (rsym-ingest) and the evidence field."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import (  # noqa: E402
    RsymContextRequest,
    RsymEngine,
    RsymStoreInput,
    SqliteStorageAdapter,
    dispatch_tool_call,
    ingest_path,
)
from rsym_mcp.brief import build_brief  # noqa: E402
from rsym_mcp.ingest import plan_parts, split_sections  # noqa: E402
from rsym_mcp.ingest_cli import main as ingest_main  # noqa: E402


def _write(root: Path, rel: str, text: str | bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


LONG_DOC = "\n\n".join(
    [f"## Section {n}\n" + "\n".join(f"Paragraph {n}.{k} explains the router retry budget in detail." for k in range(12)) for n in range(8)]
)


class TestSplitSections(unittest.TestCase):
    def test_short_text_is_one_part(self) -> None:
        self.assertEqual(split_sections("hello world, this is short", 6000), ["hello world, this is short"])

    def test_long_text_splits_under_budget_and_loses_nothing(self) -> None:
        parts = split_sections(LONG_DOC, 1500)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(len(p), 1500)
        # Every line of the source appears in exactly the order given.
        joined = "\n".join(parts)
        for line in LONG_DOC.splitlines():
            if line.strip():
                self.assertIn(line, joined)
        self.assertEqual("".join(parts).replace("\n", ""), LONG_DOC.replace("\n", ""))

    def test_prefers_heading_boundaries(self) -> None:
        parts = split_sections(LONG_DOC, 1500)
        starts_with_heading = sum(1 for p in parts if p.startswith("## Section"))
        self.assertGreaterEqual(starts_with_heading, len(parts) - 1)

    def test_single_giant_line_is_hard_split(self) -> None:
        text = "x" * 5000
        parts = split_sections(text, 1000)
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(len(p) <= 1000 for p in parts))

    def test_short_leftover_is_kept_with_its_neighbour(self) -> None:
        # A fragment under MIN_CANONICAL_CHARS must not vanish, wherever it falls.
        for text in ("x" * 1000 + "}}", "# Index\n\n" + "y" * 1000, "z" * 1000 + "\n\nend.\n\n" + "w" * 1000):
            parts = split_sections(text, 1000)
            self.assertEqual("".join("".join(parts).split()), "".join(text.split()))

    def test_markdown_heading_alone_in_its_group_is_kept(self) -> None:
        big = "```\n" + "row of output\n" * 200 + "```"
        for text in (f"## Audit\n\n## Rows\n{big}", f"## Intro\n\n{big}\n## End\n", f"## A\n{big}\n## B\n## C\n{big}"):
            for max_chars in (500, 1000, 3000):
                parts = plan_parts(text, "doc.md", max_chars)
                joined = "".join(p.body for p in parts)
                self.assertEqual("".join(joined.split()), "".join(text.split()), (text[:20], max_chars))


class TestIngestPath(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-ingest-")
        self.tmp = Path(self._tmp.name)
        self.corpus = self.tmp / "corpus"
        _write(self.corpus, "README.md", "# Demo\nThe service MUST NOT store raw keys on disk. TODO: add rotation.\n")
        _write(self.corpus, "src/router.py", "def route(x):\n    # retries are capped at 3 per request\n    return x\n")
        _write(self.corpus, "docs/long.md", LONG_DOC)
        _write(self.corpus, "node_modules/pkg/index.js", "module.exports = 1; // should be skipped")
        _write(self.corpus, "image.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        _write(self.corpus, "blob.txt", b"abc\x00def" * 20)
        _write(self.corpus, "tiny.txt", "hi")
        _write(self.corpus, ".git", "gitdir: C:/somewhere/.git/worktrees/x\n")
        _write(self.corpus, ".env", "API_TOKEN=supersecretvalue1234567890\n")
        _write(self.corpus, "certs/server.pem", "-----BEGIN PRIVATE KEY-----\nabcdefghijklmnop\n")
        self.storage = SqliteStorageAdapter(str(self.tmp / "mem.sqlite"))
        self.engine = RsymEngine(storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def _ingest(self, **kw):
        return ingest_path(self.engine, self.corpus, max_section_chars=1500, storage=self.storage, **kw)

    def test_ingests_text_files_and_skips_junk(self) -> None:
        report = self._ingest()
        self.assertEqual(report.project, "CORPUS")
        self.assertEqual(report.files_ingested, 3)
        self.assertEqual(report.count("failed"), 0)
        skipped = "\n".join(report.skipped)
        for name in ("node_modules", "image.png", "blob.txt", "tiny.txt", ".git:", ".env:", "server.pem"):
            self.assertIn(name, skipped)
        long_parts = [r for r in report.records if r.rel_path == "docs/long.md"]
        self.assertGreater(len(long_parts), 1)
        self.assertTrue(all(r.source_id.startswith("corpus:docs/long.md#") for r in long_parts))
        self.assertEqual(len(self.storage.list_canonical()), len(report.records))

    def test_records_are_searchable_expandable_and_tagged(self) -> None:
        self._ingest()
        ctx = self.engine.context(RsymContextRequest(query="raw keys on disk", max_tokens=600))
        self.assertGreater(ctx.matched_count, 0)
        top = ctx.symbol_refs[0]
        self.assertEqual(top.source_id, "corpus:README.md")
        self.assertEqual(top.evidence, "source")
        self.assertIn("EVIDENCE: source", ctx.context_payload)
        exp = self.engine.expand("corpus:README.md")
        self.assertTrue(exp.ok)
        self.assertIn("MUST NOT store raw keys on disk", exp.canonical.canonical_text)
        self.assertEqual(exp.validation.status, "VERIFIED")

    def test_reingest_is_idempotent_then_updates_changed_file(self) -> None:
        first = self._ingest()
        n = len(self.storage.list_canonical())
        second = self._ingest()
        self.assertEqual(second.count("unchanged"), len(second.records))
        self.assertEqual(len(self.storage.list_canonical()), n)

        _write(self.corpus, "src/router.py", "def route(x):\n    # retries are capped at 5 per request now\n    return x\n")
        third = self._ingest()
        changed = [r for r in third.records if r.action == "updated"]
        self.assertEqual([r.source_id for r in changed], ["corpus:src/router.py"])
        self.assertEqual(len(self.storage.list_canonical()), n)
        exp = self.engine.expand("corpus:src/router.py")
        self.assertIn("capped at 5", exp.canonical.canonical_text)
        # Symbol id is stable across the update.
        before = next(r for r in first.records if r.source_id == "corpus:src/router.py")
        self.assertEqual(changed[0].symbol_id, before.symbol_id)

    def test_dry_run_writes_nothing(self) -> None:
        report = self._ingest(dry_run=True)
        self.assertGreater(report.count("planned"), 0)
        self.assertEqual(self.storage.list_canonical(), [])

    def test_prune_removes_only_vanished_files_in_this_project(self) -> None:
        self._ingest()
        self.engine.store(
            RsymStoreInput(
                title="Other project note",
                project="OTHER",
                source_id="other:note",
                canonical_text="An unrelated note that prune must never touch.",
            )
        )
        (self.corpus / "src" / "router.py").unlink()
        no_prune = self._ingest()
        self.assertEqual(no_prune.pruned, [])
        self.assertTrue(self.engine.expand("corpus:src/router.py").ok)

        pruned = self._ingest(prune=True)
        self.assertEqual(pruned.pruned, ["corpus:src/router.py"])
        self.assertFalse(self.engine.expand("corpus:src/router.py").ok)
        self.assertTrue(self.engine.expand("other:note").ok)

    def test_project_and_evidence_options(self) -> None:
        report = self._ingest(project="my docs", evidence="unresolved")
        self.assertEqual(report.project, "MY_DOCS")
        exp = self.engine.expand("my_docs:README.md")
        self.assertTrue(exp.ok)
        self.assertEqual(exp.canonical.metadata.get("EVIDENCE"), "unresolved")
        with self.assertRaises(ValueError):
            self._ingest(evidence="rumour")

    def test_single_file_target(self) -> None:
        report = ingest_path(self.engine, self.corpus / "README.md", storage=self.storage)
        self.assertEqual(report.project, "README")
        self.assertEqual([r.source_id for r in report.records], ["readme:README.md"])


class TestEvidenceField(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-evidence-")
        self.storage = SqliteStorageAdapter(str(Path(self._tmp.name) / "mem.sqlite"))
        self.engine = RsymEngine(storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def test_store_rejects_unknown_evidence(self) -> None:
        res = self.engine.store(
            RsymStoreInput(title="t", project="P", source_id="s", canonical_text="long enough canonical text", evidence="vibes")
        )
        self.assertFalse(res.ok)
        self.assertIn("evidence must be one of", res.error)

    def test_store_without_evidence_has_no_tag(self) -> None:
        res = self.engine.store(RsymStoreInput(title="t", project="P", source_id="s", canonical_text="long enough canonical text"))
        self.assertTrue(res.ok)
        self.assertNotIn("EVIDENCE", res.canonical.metadata)

    def test_mcp_store_and_context_carry_evidence(self) -> None:
        stored = dispatch_tool_call(
            self.engine,
            "rsym_store",
            {
                "title": "Padding buckets",
                "project": "SWITCHBOARD",
                "source_id": "sb:padding",
                "canonical_text": "256/512/1024 B padding buckets are workbench exploration, not an approved spec.",
                "evidence": "simulated",
            },
        )
        self.assertNotIn("isError", stored)
        self.assertEqual(json.loads(stored["content"][0]["text"])["evidence"], "simulated")

        ctx = dispatch_tool_call(self.engine, "rsym_context", {"query": "padding buckets"})
        text = ctx["content"][0]["text"]
        self.assertIn("EVIDENCE: simulated", text)
        meta = json.loads(text.split("# RSYM_META\n", 1)[1])
        self.assertEqual(meta["symbolRefs"][0]["evidence"], "simulated")

        bad = dispatch_tool_call(
            self.engine,
            "rsym_store",
            {"title": "x", "project": "P", "source_id": "x", "canonical_text": "long enough canonical text", "evidence": "nope"},
        )
        self.assertTrue(bad.get("isError"))

    def test_evidence_survives_update_and_reindex(self) -> None:
        self.engine.store(
            RsymStoreInput(title="t", project="P", source_id="s", canonical_text="first canonical version text", evidence="decided")
        )
        dispatch_tool_call(self.engine, "rsym_update_canonical", {"ref_id": "s", "canonical_text": "second canonical version text"})
        dispatch_tool_call(self.engine, "rsym_reindex", {"ref_id": "s"})
        exp = self.engine.expand("s")
        self.assertEqual(exp.canonical.metadata.get("EVIDENCE"), "decided")
        self.assertEqual(exp.validation.status, "VERIFIED")


class TestIngestCli(unittest.TestCase):
    def test_cli_round_trip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-ingest-cli-") as tmp:
            root = Path(tmp)
            _write(root / "notes", "plan.md", "# Plan\nWe MUST keep the volatile tier in RAM only.\n")
            db = root / "m.sqlite"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = ingest_main([str(root / "notes"), "--db", str(db), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["project"], "NOTES")
            self.assertEqual(payload["records"][0]["action"], "stored")

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = ingest_main([str(root / "notes"), "--db", str(db)])
            self.assertEqual(code, 0)
            self.assertIn("1 unchanged", buf.getvalue())

            with redirect_stdout(io.StringIO()):
                self.assertEqual(ingest_main([str(root / "missing"), "--db", str(db)]), 2)


if __name__ == "__main__":
    unittest.main()


class TestBriefTools(unittest.TestCase):
    def test_ingest_tool_returns_brief_and_index_lists_sections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-brief-") as tmp:
            root = Path(tmp)
            doc = _write(root / "docs", "spec.md", "# Spec\n\n## Rules\nThe relay must never\ndecrypt the body mid-hop.\n\n## Wire\nThe header is 96 bytes: magic; version; flags\n")
            storage = SqliteStorageAdapter(str(root / "m.sqlite"))
            engine = RsymEngine(storage=storage)
            try:
                out = dispatch_tool_call(engine, "rsym_ingest", {"path": str(doc), "project": "net"})
                text = out["content"][0]["text"]
                self.assertNotIn("isError", out)
                self.assertIn("# RSYM_BRIEF", text)
                # Wrapped constraint is kept whole.
                self.assertIn("The relay must never decrypt the body mid-hop.", text)

                idx = dispatch_tool_call(engine, "rsym_index", {"project": "net"})["content"][0]["text"]
                self.assertIn("SOURCE: net:spec.md", idx)

                tiny = build_brief(engine, project="net", max_tokens=20)
                self.assertIn("one line per record", tiny)

                cards = dispatch_tool_call(engine, "rsym_index", {"project": "net", "format": "json"})["structuredContent"]["cards"]
                self.assertTrue(cards and all(c["status"] == "VERIFIED" for c in cards))
                self.assertTrue(any("Spec" in c["section"] for c in cards))
                self.assertEqual(json.loads(dispatch_tool_call(engine, "rsym_index", {"project": "net", "format": "json"})["content"][0]["text"]), cards)

                projects = dispatch_tool_call(engine, "rsym_projects", {})["structuredContent"]["projects"]
                self.assertEqual([(p["project"], p["records"], p["files"]) for p in projects], [("NET", len(cards), 1)])

                empty = dispatch_tool_call(engine, "rsym_index", {"project": "nothing"})["content"][0]["text"]
                self.assertIn("No records found", empty)

                engine.allow_path_ingest = False
                blocked = dispatch_tool_call(engine, "rsym_ingest", {"path": str(doc)})
                self.assertTrue(blocked.get("isError"))
            finally:
                storage.close()

    def test_markdown_parts_carry_section_titles(self) -> None:
        from rsym_mcp.ingest import plan_parts

        parts = plan_parts(LONG_DOC, "long.md", 1500)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(p.section.startswith("Section") for p in parts))


class TestExcludeAndSecretNames(unittest.TestCase):
    def test_secret_named_data_files_skipped_but_code_kept(self) -> None:
        from rsym_mcp.ingest import skip_reason

        self.assertEqual(skip_reason("out/unconscious_token.txt", 10, 10**6), "may contain secrets")
        self.assertEqual(skip_reason("cfg/api_key.json", 10, 10**6), "may contain secrets")
        self.assertIsNone(skip_reason("src/tokenizer.py", 10, 10**6))
        self.assertIsNone(skip_reason("docs/password-policy.md", 10, 10**6))

    def test_exclude_patterns(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-excl-") as tmp:
            root = Path(tmp) / "proj"
            _write(root, "books/a.md", "A long enough book text for ingest.")
            _write(root, "private/notes.md", "Private notes that must not be ingested.")
            _write(root, "out/run.json", '{"result": "generated output file"}')
            _write(root, "src/main.py", "print('the main program entry point')")
            storage = SqliteStorageAdapter(str(Path(tmp) / "m.sqlite"))
            try:
                rep = ingest_path(RsymEngine(storage=storage), root, exclude=["books", "private/", "out/*.json"], storage=storage)
                self.assertEqual([r.rel_path for r in rep.records], ["src/main.py"])
                self.assertEqual(sum("excluded" in s for s in rep.skipped), 3)
            finally:
                storage.close()
