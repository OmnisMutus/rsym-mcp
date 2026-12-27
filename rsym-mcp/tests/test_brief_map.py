"""rsym_index on projects too large to list: a map of folders and key files."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import RsymEngine, SqliteStorageAdapter, ingest_path  # noqa: E402
from rsym_mcp.brief import render_brief  # noqa: E402
from rsym_mcp.dsl import estimate_bpe_tokens  # noqa: E402
from rsym_mcp.storage_ram import VolatileRamStorageAdapter  # noqa: E402


class _Base:
    def make_storage(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-map-")
        self.root = Path(self._tmp.name) / "corpus"
        self.storage = self.make_storage()
        self.engine = RsymEngine(storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def big_project(self) -> None:
        for i in range(60):
            self.write(f"assets/a{i:02d}.md", f"Asset note number {i} describes one picture in the gallery.\n")
            self.write(f"tests/t{i:02d}.md", f"Test note number {i} checks one picture in the gallery.\n")
        self.write("README.md", "The gallery project shows pictures and keeps their notes.\n")
        self.write("src/main.py", '"""Start the gallery server."""\n\n# CONSTRAINT: bind to localhost only.\n')
        self.write("LICENSE.md", "Permission is granted to use the gallery.\n")
        ingest_path(self.engine, self.root, project="p", storage=self.storage)

    def test_map_shows_every_folder_and_the_key_files_first(self) -> None:
        self.big_project()
        text, raw, shown = render_brief(self.engine, project="p", max_tokens=500)
        self.assertIn("map of 123 files", text)
        for folder in ("assets/ (60 files)", "tests/ (60 files)", "src/ (1 file)", "./ (2 files)"):
            self.assertIn(folder, text)
        key = [ln for ln in text.split("KEY FILES:\n", 1)[1].splitlines() if ln.startswith("[SYM_")]
        self.assertEqual(len(key), shown)
        self.assertIn("README.md", key[0])
        self.assertIn("src/main.py", key[1])
        self.assertIn("1 constraint(s)", key[1])
        self.assertIn("assets/", " ".join(key[2:]))
        self.assertNotIn("LICENSE.md", " ".join(key[:6]))  # ranked low, not hidden
        self.assertIn(f"{123 - shown} more file(s) not listed", text)
        self.assertGreater(raw, 0)
        self.assertLessEqual(estimate_bpe_tokens(text.split("FOLDERS:", 1)[1]).tokens, 560)  # budget plus the closing note

    def test_folder_prefix_from_the_note_works(self) -> None:
        self.big_project()
        text, _raw, shown = render_brief(self.engine, project="p", source_prefix="p:src/", max_tokens=500)
        self.assertEqual(shown, 1)
        self.assertIn("src/main.py", text)

    def test_room_left_goes_to_sections(self) -> None:
        body = "\n".join(f"## Part {i}\n{f'Paragraph about topic {i} in plain words. ' * 60}\n" for i in range(30))
        self.write("one.md", f"# One\n{body}")
        self.write("two.md", f"# Two\n{body}")
        ingest_path(self.engine, self.root, project="p", storage=self.storage)
        text, _raw, shown = render_brief(self.engine, project="p", max_tokens=400)
        self.assertIn("map of 2 files", text)
        self.assertNotIn("FOLDERS:", text)  # one folder: nothing to map
        self.assertIn("SECTIONS:", text)
        self.assertGreater(shown, 2)
        self.assertIn("more section(s) not listed", text)

    def test_small_project_and_single_file_keep_their_format(self) -> None:
        self.write("a.md", "The alpha note explains retries in detail.\n")
        self.write("b.md", "The beta note explains timeouts in detail.\n")
        ingest_path(self.engine, self.root, project="p", storage=self.storage)
        self.assertIn("(full cards)", render_brief(self.engine, project="p")[0])
        self.assertIn("(one line per record)", render_brief(self.engine, source_prefix="p:a.md", max_tokens=5)[0])

    def test_only_the_requested_project_is_loaded(self) -> None:
        self.write("a.md", "The alpha note explains retries in detail.\n")
        for project in ("p", "q"):
            ingest_path(self.engine, self.root, project=project, storage=self.storage)
        with mock.patch.object(self.storage, "list_canonical", wraps=self.storage.list_canonical) as cans:
            render_brief(self.engine, project="p")
        cans.assert_called_once_with(project="P")
        self.assertEqual({c.project for c in self.storage.list_canonical(project="P")}, {"P"})
        self.assertEqual({s.project for s in self.storage.list_symbolic(project="P")}, {"P"})
        self.assertEqual({c.project for c in self.storage.list_canonical()}, {"P", "Q"})


class TestBriefMapSqlite(_Base, unittest.TestCase):
    def make_storage(self):
        return SqliteStorageAdapter(":memory:")


class TestBriefMapRam(_Base, unittest.TestCase):
    def make_storage(self):
        return VolatileRamStorageAdapter(allows_durable=True)


if __name__ == "__main__":
    unittest.main()
