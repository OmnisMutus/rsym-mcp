"""Constraints are never dropped from a card without a notice, and retention is measured against the source."""

from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import (  # noqa: E402
    RsymContextRequest,
    RsymEngine,
    RsymReindexInput,
    RsymStoreInput,
    RsymUpdateCanonicalInput,
    SqliteStorageAdapter,
)
from rsym_mcp.brief import build_brief  # noqa: E402
from rsym_mcp.ingest import ingest_path  # noqa: E402
from rsym_mcp.packer import pack_path  # noqa: E402
from rsym_mcp.protocol import dispatch_tool_call  # noqa: E402

NOTICE = "CONSTRAINTS_OMITTED:"


def labelled(n: int) -> str:
    return "Zebra rules.\n" + "\n".join(f"CONSTRAINT: Labelled rule {i:02d} must hold." for i in range(n))


def inferred(n: int) -> str:
    return "Zebra notes.\n\n" + "\n\n".join(f"Operators must never skip zebra step {i:02d} in production." for i in range(n))


class ConstraintOmissions(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="rsym-omit-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.storage = SqliteStorageAdapter(self.dir / "m.sqlite")
        self.addCleanup(self.storage.close)
        self.engine = RsymEngine(storage=self.storage)

    def _store(self, text: str, **kw):
        res = self.engine.store(
            RsymStoreInput(title="Zebra", project="OMIT", source_id="zebra.md", canonical_text=text, **kw)
        )
        self.assertTrue(res.ok, res.error)
        return res

    def _context(self, **kw):
        return self.engine.context(RsymContextRequest(query="zebra", max_tokens=4000, **kw))

    def _age_card(self) -> None:
        """Turn the stored card into what the previous extractor wrote: same cap, no notice."""
        sym = self.storage.find_symbolic_by_ref("zebra.md")
        can = self.storage.get_canonical_by_id(sym.canonical_id)
        block = "\n".join(l for l in sym.rendered_block.splitlines() if not l.startswith(NOTICE))
        header = [h for h in sym.header_fields if h["key"] != NOTICE.rstrip(":")]
        self.storage.save_pair(
            can, dataclasses.replace(sym, header_fields=header, rendered_block=block, derived_by="deterministic-v3")
        )

    def test_every_labelled_constraint_is_kept(self) -> None:
        res = self._store(labelled(12))
        self.assertEqual(len(res.symbolic.constraints), 12)
        self.assertNotIn(NOTICE, res.symbolic.rendered_block)
        ctx = self._context()
        self.assertEqual((ctx.constraint_retention_pct, ctx.constraints_omitted), (100, 0))

    def test_every_caller_constraint_is_kept(self) -> None:
        mine = [f"Caller rule {i:02d} applies to exports." for i in range(10)]
        res = self._store(labelled(3), constraints=mine)
        self.assertEqual(len(res.symbolic.constraints), 13)

    def test_omitted_inferred_constraints_are_counted_and_lower_retention(self) -> None:
        res = self._store(inferred(10))
        self.assertEqual(len(res.symbolic.constraints), 6)
        self.assertIn(f"{NOTICE} 4 more", res.symbolic.rendered_block)
        ctx = self._context()
        self.assertIn(f"{NOTICE} 4 more", ctx.context_payload)
        self.assertEqual((ctx.constraint_retention_pct, ctx.constraints_omitted), (60, 4))

    def test_too_long_constraint_is_counted(self) -> None:
        res = self._store("Zebra notes.\n\nOperators must never " + "really " * 60 + "skip the zebra step.")
        self.assertEqual(res.symbolic.constraints, [])
        self.assertIn(f"{NOTICE} 1 more", res.symbolic.rendered_block)

    def test_code_constraints_are_counted(self) -> None:
        text = "def zebra():\n" + "\n".join(f"    # must never call step_{i:02d} twice" for i in range(9))
        res = self._store(text, domain="code")
        self.assertEqual(len(res.symbolic.constraints), 6)
        self.assertIn(f"{NOTICE} 3 more", res.symbolic.rendered_block)

    def test_one_line_data_files_are_not_counted_as_constraints(self) -> None:
        res = self._store('{"zebra": "' + "you must never skip it; " * 200 + '"}', domain="code")
        self.assertNotIn(NOTICE, res.symbolic.rendered_block)

    def test_stale_card_reports_a_constraint_added_to_the_source(self) -> None:
        self._store(labelled(2))
        self.engine.update_canonical(
            RsymUpdateCanonicalInput(ref_id="zebra.md", canonical_text=labelled(2) + "\nCONSTRAINT: A brand new rule applies.")
        )
        ctx = self._context()
        self.assertEqual((ctx.stale_drift_count, ctx.constraints_omitted, ctx.constraint_retention_pct), (1, 1, 66))

    def test_auto_expanded_answer_omits_nothing(self) -> None:
        self._store(inferred(10))
        ctx = self._context(auto_expand_if_under_tokens=2000)
        self.assertEqual(ctx.auto_expanded_count, 1)
        self.assertNotIn(NOTICE, ctx.context_payload)
        self.assertEqual((ctx.constraint_retention_pct, ctx.constraints_omitted), (100, 0))

    def test_retention_never_rounds_up_to_100(self) -> None:
        self._store(labelled(250) + "\n\n" + inferred(1))
        ctx = self._context()
        self.assertEqual(ctx.constraints_omitted, 1)
        self.assertEqual(ctx.constraint_retention_pct, 99)

    def test_reindex_keeps_the_count_stable(self) -> None:
        first = self._store(inferred(10)).symbolic
        for _ in range(2):
            again = self.engine.reindex(RsymReindexInput(ref_id="zebra.md"))
            self.assertTrue(again.ok, again.error)
            self.assertEqual(again.symbolic.rendered_block, first.rendered_block)

    def test_cards_from_an_older_extractor_still_show_the_notice(self) -> None:
        self._store(inferred(10))
        self._age_card()
        self.assertIn(f"{NOTICE} 4 more", self._context().context_payload)
        self.assertEqual(self._context().constraint_retention_pct, 60)
        self.assertEqual(build_brief(self.engine, project="OMIT").count(NOTICE), 1)

    def test_brief_shows_the_notice_once_in_every_format(self) -> None:
        self._store(inferred(10))
        self.assertEqual(build_brief(self.engine, project="OMIT").count(NOTICE), 1)
        self.assertIn("6 constraint(s) (+4 omitted)", build_brief(self.engine, project="OMIT", max_tokens=80))
        out = dispatch_tool_call(self.engine, "rsym_index", {"project": "OMIT", "format": "json"})
        self.assertIn('"constraintsOmitted": 4', json.dumps(json.loads(out["content"][0]["text"])))

    def test_reingest_refreshes_cards_from_an_older_extractor(self) -> None:
        (self.dir / "doc.md").write_text(labelled(12), encoding="utf8")
        ingest_path(self.engine, self.dir / "doc.md", project="D", storage=self.storage)
        sym = self.storage.find_symbolic_by_ref("d:doc.md")
        can = self.storage.get_canonical_by_id(sym.canonical_id)
        self.storage.save_pair(
            dataclasses.replace(can, constraints=can.constraints[:6]),
            dataclasses.replace(sym, constraints=sym.constraints[:6], derived_by="deterministic-v3"),
        )
        report = ingest_path(self.engine, self.dir / "doc.md", project="D", storage=self.storage)
        self.assertEqual(report.count("updated"), 1)
        self.assertEqual(len(self.storage.find_symbolic_by_ref("d:doc.md").constraints), 12)
        again = ingest_path(self.engine, self.dir / "doc.md", project="D", storage=self.storage)
        self.assertEqual(again.count("unchanged"), 1)

    def test_handoff_pack_keeps_labelled_and_counts_the_rest(self) -> None:
        (self.dir / "a.md").write_text(labelled(7), encoding="utf8")
        (self.dir / "b.md").write_text(inferred(7), encoding="utf8")
        a = pack_path(self.dir / "a.md", max_clusters=1)
        self.assertEqual(a.handoff_markdown.count("\n  Labelled rule"), 7)
        self.assertNotIn(NOTICE, a.handoff_markdown)
        b = pack_path(self.dir / "b.md", max_clusters=1)
        self.assertIn(f"{NOTICE} 3 more", b.handoff_markdown)


if __name__ == "__main__":
    unittest.main()
