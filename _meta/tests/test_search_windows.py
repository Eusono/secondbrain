"""Native Windows direct-search integration tests with synthetic notes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == "nt", "requires native Windows handles")
class WindowsSearchTests(unittest.TestCase):
    def test_search_finds_local_note_but_never_follows_junction(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "brain with spaces"
            notes = root / "work" / "projects"
            notes.mkdir(parents=True)
            (root / "state").mkdir()
            shutil.copyfile(REPO / "state/config.json", root / "state/config.json")
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (notes / "local.md").write_text("# Juniper marker\n\nLocal note.\n", encoding="utf-8")
            outside = base / "outside"
            outside.mkdir()
            (outside / "external.md").write_text("# Juniper marker\n\nExternal note.\n", encoding="utf-8")
            junction = notes / "junction"
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                           check=True, capture_output=True)
            sys.path.insert(0, str(REPO / "_meta"))
            try:
                from brain_common import PathSafetyError
                from brain_search_windows import open_regular

                with self.assertRaises(PathSafetyError):
                    open_regular(root.resolve(), "work/projects/junction/external.md")
            finally:
                sys.path.pop(0)

            for engine in ("auto", "direct"):
                with self.subTest(engine=engine):
                    proc = subprocess.run(
                        [sys.executable, str(REPO / "_meta/brain-search.py"), "--root", str(root),
                         "--engine", engine, "--json", "juniper"],
                        cwd=base, check=True, capture_output=True, text=True,
                    )
                    result = json.loads(proc.stdout)
                    self.assertEqual({item["path"] for item in result["results"]}, {"work/projects/local.md"})
                    self.assertFalse((root / "local/brain-search.db").exists())


if __name__ == "__main__":
    unittest.main()
