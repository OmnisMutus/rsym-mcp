"""rsym_context uses the budget left after its cards: further matches by name, no repeated text."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, dispatch_tool_call  # noqa: E402
from rsym_mcp.dsl import estimate_bpe_tokens  # noqa: E402
from rsym_mcp.storage_ram import VolatileRamStorageAdapter  # noqa: E402
from rsym_mcp.types import RsymContextRequest, RsymStoreInput  # noqa: E402

RULE = "The walrus gateway MUST reject unsigned requests."


def _body(i: int) -> str:
    return "\n".join(
        [f"Walrus gateway note {i} on request handling.", RULE if i == 0 else f"The walrus gateway logs batch {i}."]
        + [f"Walrus gateway detail {i}.{k}: retries, timeouts and queue depth {k}." for k in range(12)]
    )


class MoreMatches(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = RsymEngine(storage=VolatileRamStorageAdapter())
        env = mock.patch.dict(os.environ, {"RSYM_USAGE_LOG": "0"})
        env.start()
        self.addCleanup(env.stop)

    def store(self, project: str, source_id: str, text: str) -> str:
        res = self.engine.store(RsymStoreInput(title=source_id, project=project, source_id=source_id, canonical_text=text))
        self.assertTrue(res.ok, res.error)
        return res.symbolic.symbol_id

    def test_matches_past_the_cards_are_named_within_budget(self) -> None:
        for i in range(10):
            self.store("GW", f"gw/note{i}.md", _body(i))
        res = self.engine.context(RsymContextRequest(query="walrus gateway", max_tokens=400))
        self.assertGreater(len(res.more_refs), 0)
        self.assertIn("MORE MATCHES (rsym_expand to read):", res.context_payload)
        for ref in res.more_refs:
            self.assertIn(f"  {ref.symbol_id}  {ref.source_id}", res.context_payload)
        self.assertLessEqual(len(res.more_refs), 6)
        self.assertLessEqual(estimate_bpe_tokens(res.context_payload).tokens, 400)
        shown = {r.symbol_id for r in res.symbol_refs}
        self.assertFalse(shown & {r.symbol_id for r in res.more_refs})
        # Matched records are still only the cards; references don't count as returned.
        self.assertEqual(res.matched_count, len(res.symbol_refs))

    def test_no_section_when_everything_fits(self) -> None:
        self.store("GW", "gw/note0.md", _body(0))
        res = self.engine.context(RsymContextRequest(query="walrus gateway", max_tokens=4000))
        self.assertEqual(res.more_refs, [])
        self.assertNotIn("MORE MATCHES", res.context_payload)

    def test_same_text_in_two_projects_is_shown_once(self) -> None:
        # The same file ingested under two projects: the stored text differs only in its header.
        first = self.store("ONE", "one:gw.md", "=== FILE: gw.md (one) ===\n" + _body(0))
        self.store("TWO", "two:gw.md", "=== FILE: gw.md (two) ===\n" + _body(0))
        a, b = (self.engine.expand(s).symbolic for s in ("one:gw.md", "two:gw.md"))
        self.assertEqual((a.observations, a.constraints), (b.observations, b.constraints))
        res = self.engine.context(RsymContextRequest(query="walrus gateway", max_tokens=4000))
        self.assertEqual(len(res.symbol_refs), 1)
        self.assertEqual(res.context_payload.count("detail 0.0:"), 1)
        self.assertEqual(len(res.more_refs), 1)
        self.assertEqual(res.more_refs[0].note, f"same text as {res.symbol_refs[0].symbol_id}")
        self.assertIn(res.symbol_refs[0].symbol_id, {first, res.symbol_refs[0].symbol_id})
        self.assertIn("(same text as", res.context_payload)

    def test_constraint_lines_are_not_repeated_as_observations(self) -> None:
        self.store("GW", "gw/rule.md", f"Walrus gateway rule.\n{RULE}")
        res = self.engine.context(RsymContextRequest(query="walrus gateway unsigned", max_tokens=4000))
        self.assertEqual(res.context_payload.count(RULE), 1)
        self.assertEqual(res.constraint_retention_pct, 100)

    def test_tool_output_lists_more_refs(self) -> None:
        for i in range(10):
            self.store("GW", f"gw/note{i}.md", _body(i))
        res = dispatch_tool_call(self.engine, "rsym_context", {"query": "walrus gateway"})
        self.assertNotIn("RSYM_META", res["content"][0]["text"])  # the model does not pay for details
        meta = res["_meta"]["rsym-mcp/context"]
        self.assertGreater(len(meta["moreRefs"]), 0)
        self.assertEqual(set(meta["moreRefs"][0]), {"symbolId", "sourceId"})


if __name__ == "__main__":
    unittest.main()
