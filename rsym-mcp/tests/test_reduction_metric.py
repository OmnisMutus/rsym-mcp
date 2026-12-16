from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import (  # noqa: E402
    RsymContextRequest,
    RsymEngine,
    RsymStoreInput,
    VolatileRamStorageAdapter,
)
from rsym_mcp.dsl import estimate_bpe_tokens  # noqa: E402


def _large_text(tag: str, n: int = 60) -> str:
    return "\n".join(
        f"{tag} paragraph {i}: unrelated filler content about {tag} subsystem number {i} with several words."
        for i in range(n)
    )


def _store(eng: RsymEngine, title: str, source_id: str, text: str) -> None:
    eng.store(
        RsymStoreInput(
            title=title,
            project="REDUCTION",
            source_id=source_id,
            tier="volatile",
            canonical_text=text,
        )
    )


def _add_unrelated(eng: RsymEngine, start: int, count: int) -> None:
    for i in range(start, start + count):
        tag = f"zebra{i}"
        _store(eng, f"Unrelated {i}", f"filler/{i}.md", _large_text(tag))


class TestReductionMetric(unittest.TestCase):
    def setUp(self) -> None:
        self.ram = VolatileRamStorageAdapter()
        self.eng = RsymEngine(storage=self.ram)

    def tearDown(self) -> None:
        self.ram.close()

    def _seed_related(self) -> None:
        for n, src in ((1, "quasar/a.md"), (2, "quasar/b.md")):
            _store(self.eng, f"Quasar note {n}", src, f"Quasar note {n} covers the {src} rollout.\n" + _large_text("quasarflux", 40))

    def test_baseline_is_only_returned_records(self) -> None:
        self._seed_related()
        _add_unrelated(self.eng, 0, 20)
        req = RsymContextRequest(query="quasarflux", max_tokens=2000)
        ctx = self.eng.context(req)

        self.assertEqual(ctx.matched_count, 2)
        self.assertEqual(ctx.total_records, 22)
        by_id = {c.id: c for c in self.ram.list_canonical()}
        expected = "\n\n".join(
            f"=== CANONICAL {by_id[r.canonical_id].id} ({by_id[r.canonical_id].source_id}) ===\n"
            f"{by_id[r.canonical_id].canonical_text}"
            for r in ctx.symbol_refs
        )
        self.assertEqual(ctx.canonical_tokens.tokens, estimate_bpe_tokens(expected).tokens)
        self.assertGreater(ctx.reduction_pct, 0.0)

    def test_reduction_independent_of_unrelated_memory(self) -> None:
        self._seed_related()
        _add_unrelated(self.eng, 0, 20)
        req = RsymContextRequest(query="quasarflux", max_tokens=2000)
        before = self.eng.context(req)
        _add_unrelated(self.eng, 20, 20)
        after = self.eng.context(req)

        self.assertEqual(before.total_records, 22)
        self.assertEqual(after.total_records, 42)
        self.assertEqual(before.canonical_tokens.tokens, after.canonical_tokens.tokens)
        self.assertEqual(before.reduction_pct, after.reduction_pct)

    def test_auto_expanded_single_match_reduction_near_zero(self) -> None:
        _store(
            self.eng,
            "Short SLA Note",
            "sla/small.md",
            "CONSTRAINT: Never exceed 300ms p99 webhook verification latency.\n"
            "Small note suitable for single-hop auto-expansion.",
        )
        ctx = self.eng.context(
            RsymContextRequest(
                query="webhook verification latency 300ms",
                max_tokens=400,
                auto_expand_if_under_tokens=120,
            )
        )
        self.assertEqual(ctx.matched_count, 1)
        self.assertEqual(ctx.auto_expanded_count, 1)
        self.assertLessEqual(ctx.reduction_pct, 10.0)

    def test_empty_match_is_zero(self) -> None:
        _add_unrelated(self.eng, 0, 3)
        ctx = self.eng.context(RsymContextRequest(query="nonexistentqueryterm", max_tokens=400))
        self.assertEqual(ctx.matched_count, 0)
        self.assertEqual(ctx.canonical_tokens.tokens, 0)
        self.assertEqual(ctx.reduction_pct, 0.0)
        self.assertEqual(ctx.total_records, 3)


if __name__ == "__main__":
    unittest.main()
