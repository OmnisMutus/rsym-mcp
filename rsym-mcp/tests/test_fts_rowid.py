"""symbolic_fts rows keyed by symbolic_records rowid: realignment of old layouts, and writes that
stay correct when an older build has written misaligned rows."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, RsymStoreInput, SqliteStorageAdapter  # noqa: E402
from rsym_mcp.storage_sqlite import FTS_ROWID_KEYED_META  # noqa: E402


def _store(eng: RsymEngine, i: int, extra: str = "") -> str:
    res = eng.store(
        RsymStoreInput(
            title=f"Card {i}",
            project="FTSKEY",
            source_id=f"docs/card_{i}.md",
            canonical_text=f"Card {i} covers topic zebra{i}. {extra}\nCONSTRAINT: Keep card {i} searchable.",
        )
    )
    assert res.ok and res.canonical is not None
    return res.canonical.id


def _misaligned(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute(
            """SELECT COUNT(*) FROM symbolic_fts f
               WHERE NOT EXISTS (SELECT 1 FROM symbolic_records s
                                 WHERE s.rowid = f.rowid AND s.symbol_id = f.symbol_id)"""
        ).fetchone()[0]
    )


def _rows_per_symbol(conn: sqlite3.Connection) -> list[int]:
    return [
        int(r[0])
        for r in conn.execute(
            """SELECT (SELECT COUNT(*) FROM symbolic_fts f WHERE f.symbol_id = s.symbol_id)
               FROM symbolic_records s"""
        )
    ]


def _make_old_layout(db_path: str) -> None:
    """Rewrite symbolic_fts the way pre-realignment builds left it: FTS5-chosen rowids that do not
    match symbolic_records, and no fts_rowid_keyed marker."""
    raw = sqlite3.connect(db_path)
    raw.execute("CREATE TEMP TABLE keep AS SELECT symbol_id, project, source_id, title, rendered_block, index_terms FROM symbolic_fts")
    raw.execute("DELETE FROM symbolic_fts")
    raw.execute(
        """INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
           SELECT 1000 + ROW_NUMBER() OVER (ORDER BY symbol_id DESC), symbol_id, project, source_id, title,
                  rendered_block, index_terms
           FROM keep"""
    )
    raw.execute("DELETE FROM rsym_meta WHERE key = ?", (FTS_ROWID_KEYED_META,))
    raw.commit()
    raw.close()


class FtsRowidKeyTests(unittest.TestCase):
    def test_old_layout_is_realigned_on_open(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-ftskey-") as tmp:
            db_path = str(Path(tmp) / "old.sqlite")
            s = SqliteStorageAdapter(db_path)
            eng = RsymEngine(storage=s)
            ids = [_store(eng, i) for i in range(12)]
            s.close()

            _make_old_layout(db_path)
            raw = sqlite3.connect(db_path)
            self.assertEqual(_misaligned(raw), 12)
            raw.close()

            s = SqliteStorageAdapter(db_path)
            try:
                raw = sqlite3.connect(db_path)
                self.assertEqual(
                    raw.execute("SELECT value FROM rsym_meta WHERE key = ?", (FTS_ROWID_KEYED_META,)).fetchone()[0],
                    "1",
                )
                self.assertEqual(_misaligned(raw), 0)
                raw.close()
                self.assertTrue(s.check_integrity().ok, s.check_integrity().issues)

                eng = RsymEngine(storage=s)
                _store(eng, 3, "Now also about walrus.")  # update in place
                self.assertTrue(s.delete_by_canonical_id(ids[5]))
                _store(eng, 99)  # new card
                hits = [h.source_id for h, _ in s.search_symbolic("walrus")]
                self.assertEqual(hits, ["docs/card_3.md"])
                self.assertEqual(s.search_symbolic("zebra5"), [])
                self.assertEqual([h.source_id for h, _ in s.search_symbolic("zebra99")], ["docs/card_99.md"])

                raw = sqlite3.connect(db_path)
                self.assertEqual(_misaligned(raw), 0)
                self.assertEqual(_rows_per_symbol(raw), [1] * 12)
                raw.close()
                self.assertTrue(s.check_integrity().ok, s.check_integrity().issues)
            finally:
                s.close()

            # The marker is set, so a second open does not rebuild again (rowids stay put).
            s = SqliteStorageAdapter(db_path)
            s.close()

    def test_writes_stay_correct_after_an_old_build_misaligns_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-ftskey-") as tmp:
            db_path = str(Path(tmp) / "mixed.sqlite")
            s = SqliteStorageAdapter(db_path)
            try:
                eng = RsymEngine(storage=s)
                ids = [_store(eng, i) for i in range(6)]

                # An old build re-saves card 2 the old way (delete by symbol_id, FTS5 picks the
                # rowid). Place its row on the rowid the next new card will get, so that card has
                # to fall back too.
                raw = sqlite3.connect(db_path)
                sym2, = raw.execute(
                    "SELECT symbol_id FROM symbolic_records WHERE source_id = 'docs/card_2.md'"
                ).fetchone()
                next_rowid = int(raw.execute("SELECT MAX(rowid) FROM symbolic_records").fetchone()[0]) + 1
                row = raw.execute(
                    "SELECT project, source_id, title, rendered_block, index_terms FROM symbolic_fts WHERE symbol_id = ?",
                    (sym2,),
                ).fetchone()
                raw.execute("DELETE FROM symbolic_fts WHERE symbol_id = ?", (sym2,))
                raw.execute(
                    """INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (next_rowid, sym2, *row),
                )
                raw.commit()
                self.assertEqual(_misaligned(raw), 1)

                _store(eng, 50)  # its rowid is taken by card 2's row
                _store(eng, 2, "Now also about narwhal.")  # card 2's row is not at its rowid
                self.assertTrue(s.delete_by_canonical_id(ids[4]))

                self.assertEqual(_rows_per_symbol(raw), [1] * 6)
                self.assertEqual([h.source_id for h, _ in s.search_symbolic("narwhal")], ["docs/card_2.md"])
                self.assertEqual([h.source_id for h, _ in s.search_symbolic("zebra50")], ["docs/card_50.md"])
                self.assertEqual(s.search_symbolic("zebra4"), [])
                self.assertTrue(s.check_integrity().ok, s.check_integrity().issues)

                # recover_fts_index puts every row back on its rowid.
                self.assertEqual(s.recover_fts_index(), 6)
                self.assertEqual(_misaligned(raw), 0)
                raw.close()
            finally:
                s.close()


if __name__ == "__main__":
    unittest.main()
