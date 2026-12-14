"""The search index: what it finds, the one-time upgrade, and staying current whoever writes."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, RsymStoreInput, SqliteStorageAdapter  # noqa: E402
from rsym_mcp.storage_sqlite import _RECORD_FTS_TRIGGERS, RECORD_FTS_META  # noqa: E402
from rsym_mcp.types import RsymUpdateCanonicalInput  # noqa: E402


class RecordFts(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="rsym-recordfts-")
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "m.sqlite")
        self._open()
        self.addCleanup(lambda: self.storage.close())

    def _open(self) -> None:
        self.storage = SqliteStorageAdapter(self.path)
        self.engine = RsymEngine(storage=self.storage)

    def _raw(self, *statements: str) -> None:
        conn = sqlite3.connect(self.path, isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON")
        for s in statements:
            conn.execute(s)
        conn.close()

    def _store(self, name: str, text: str):
        res = self.engine.store(
            RsymStoreInput(title=name, project="FTS", source_id=f"{name}.md", canonical_text=f"Notes: {text}")
        )
        self.assertTrue(res.ok, res.error)
        return res

    def _find(self, query: str) -> list[str]:
        return [s.source_id for s, _ in self.storage.search_symbolic(query)]

    def _assert_healthy(self) -> None:
        report = self.storage.check_integrity()
        self.assertTrue(report.ok, report.issues)

    def test_word_forms_match(self) -> None:
        self._store("keys", "We rotated the signing keys last week.")
        self.assertEqual(self._find("rotating"), ["keys.md"])

    def test_partial_words_still_match(self) -> None:
        self._store("login", "Authentication happens at the gateway.")
        self.assertEqual(self._find("authent"), ["login.md"])

    def test_grammar_words_do_not_drive_the_ranking(self) -> None:
        self._store("chatter", "it is to be as it is, if it is to be so, or it is not to be")
        self._store("answer", "billing runs at midnight")
        self.assertEqual(self._find("when is it that billing is to run"), ["answer.md"])
        self.assertIn("chatter.md", self._find("to be"))  # still usable when that is all there is

    def test_source_text_missing_from_the_card_is_found(self) -> None:
        filler = "\n\n".join(f"Paragraph {i} describes ordinary gravel deliveries in detail." for i in range(60))
        res = self._store("long", f"{filler}\n\nThe zeppelin hangar sits by the river.\n\n{filler}")
        self.assertNotIn("zeppelin", res.symbolic.rendered_block.lower())
        self.assertEqual(self._find("zeppelin"), ["long.md"])

    def test_old_database_is_upgraded_once_on_open(self) -> None:
        self._store("a", "walrus habitat")
        self.storage.close()
        self._raw(
            *(f"DROP TRIGGER {t}" for t in _RECORD_FTS_TRIGGERS),
            "DROP TABLE record_fts",
            "DROP TABLE record_fts_ids",
            f"DELETE FROM rsym_meta WHERE key = '{RECORD_FTS_META}'",
        )
        self._open()
        self.assertEqual(self._find("walrus"), ["a.md"])
        self._assert_healthy()
        self.storage.close()

        calls: list[int] = []
        original = SqliteStorageAdapter._rebuild_record_fts
        SqliteStorageAdapter._rebuild_record_fts = lambda s: calls.append(1)  # type: ignore[method-assign]
        try:
            self._open()
        finally:
            SqliteStorageAdapter._rebuild_record_fts = original  # type: ignore[method-assign]
        self.assertEqual(calls, [])

    def test_changed_version_rebuilds_over_the_existing_index(self) -> None:
        self._store("a", "walrus habitat")
        self.storage.close()
        self._raw(f"UPDATE rsym_meta SET value = '0' WHERE key = '{RECORD_FTS_META}'")
        self._open()
        self.assertEqual(self._find("walrus"), ["a.md"])
        self._assert_healthy()

    def test_failed_upgrade_leaves_the_database_as_it_was(self) -> None:
        self._store("a", "walrus habitat")
        self.storage.close()
        self._raw(f"UPDATE rsym_meta SET value = '0' WHERE key = '{RECORD_FTS_META}'")
        original = SqliteStorageAdapter._rebuild_record_fts

        def _boom(_self) -> None:
            raise RuntimeError("stopped halfway")

        SqliteStorageAdapter._rebuild_record_fts = _boom  # type: ignore[method-assign]
        try:
            with self.assertRaisesRegex(RuntimeError, "stopped halfway"):
                SqliteStorageAdapter(self.path)
        finally:
            SqliteStorageAdapter._rebuild_record_fts = original  # type: ignore[method-assign]
        self._open()
        self.assertEqual(self._find("walrus"), ["a.md"])
        self._assert_healthy()

    def test_opening_waits_for_another_server_that_is_upgrading(self) -> None:
        busy = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        busy.execute("BEGIN IMMEDIATE")
        release = threading.Timer(1.2, lambda: busy.execute("COMMIT"))
        release.start()
        try:
            opened = SqliteStorageAdapter(self.path, busy_timeout_ms=500)
            timeout = opened._conn.execute("PRAGMA busy_timeout").fetchone()[0]
            opened.close()
        finally:
            release.join()
            busy.close()
        self.assertEqual(timeout, 500)  # the caller's setting applies again once open

    def test_writes_from_another_program_are_indexed(self) -> None:
        """Older builds and the TypeScript port write the two record tables and know nothing of record_fts."""
        self._store("a", "walrus habitat")
        self._store("b", "penguin colony")
        self._raw(
            "UPDATE canonical_records SET canonical_text = 'narwhal habitat' WHERE source_id = 'a.md'",
            "UPDATE symbolic_records SET rendered_block = 'narwhal card' WHERE source_id = 'a.md'",
            "DELETE FROM canonical_records WHERE source_id = 'b.md'",  # the card goes by cascade
        )
        self.assertEqual(self._find("narwhal"), ["a.md"])
        self.assertEqual(self._find("walrus"), [])
        self.assertEqual(self._find("penguin"), [])
        self.assertEqual(self.storage._count_record_fts_mismatches(), 0)

    def test_edits_and_deletes_through_the_engine(self) -> None:
        self._store("a", "walrus habitat")
        b = self._store("b", "penguin colony")
        self._store("a", "narwhal habitat")
        self.assertTrue(self.storage.delete_by_canonical_id(b.canonical.id))
        self.assertEqual((self._find("narwhal"), self._find("walrus"), self._find("penguin")), (["a.md"], [], []))
        self._assert_healthy()

    def test_updated_source_is_searchable_before_the_card_is_reindexed(self) -> None:
        a = self._store("a", "walrus habitat")
        res = self.engine.update_canonical(
            RsymUpdateCanonicalInput(ref_id=a.canonical.id, canonical_text="Notes: narwhal habitat")
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self._find("narwhal"), ["a.md"])
        self._assert_healthy()

    def test_vacuum_does_not_mix_up_rows(self) -> None:
        ids = [self._store(f"doc{i}", f"topic zebra{i}x here").canonical.id for i in range(12)]
        for i in (0, 3, 4, 7):
            self.storage.delete_by_canonical_id(ids[i])
        self.storage.close()
        self._raw("VACUUM")
        self._open()
        self._store("doc9", "topic okapi here")
        self._store("new", "topic quokka here")
        self.assertEqual(self._find("zebra10x"), ["doc10.md"])
        self.assertEqual((self._find("okapi"), self._find("zebra9x")), (["doc9.md"], []))
        self.assertEqual(self._find("quokka"), ["new.md"])
        self.assertEqual(self.storage._count_record_fts_mismatches(), 0)

    def test_damage_is_detected_and_repaired(self) -> None:
        self._store("a", "walrus habitat")
        self._store("b", "penguin colony")
        for damage in (
            "UPDATE record_fts SET source_text = 'tampered' WHERE rowid = 1",
            "DELETE FROM record_fts WHERE rowid = 1",
            "INSERT INTO record_fts (rowid, title) VALUES (999, 'stray')",
        ):
            self._raw(damage)
            report = self.storage.check_integrity()
            self.assertFalse(report.ok, damage)
            self.assertIn("Search index desync: 1 row", " ".join(report.issues))
            self.storage.recover_fts_index()
            self._assert_healthy()


if __name__ == "__main__":
    unittest.main()
