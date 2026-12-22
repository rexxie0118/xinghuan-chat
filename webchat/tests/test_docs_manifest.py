"""Guards for the Docs site manifest and the "当前 Todo" view.

`docs/docs.js` renders the "当前 Todo" link by loading `manifest.iterations[0]`
and scrolling to its `#todo` section. If the newest record loses that section
(or a referenced file goes missing) the view silently breaks, so this test
locks the contract down.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

DOCS = Path(__file__).resolve().parent.parent / "docs"


class DocsManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = json.loads((DOCS / "manifest.json").read_text(encoding="utf-8"))

    def test_manifest_references_existing_files(self) -> None:
        missing: list[str] = []
        for iteration in self.manifest["iterations"]:
            if not (DOCS / iteration["record"]).exists():
                missing.append(iteration["record"])
            for diagram in iteration.get("diagrams", []):
                if not (DOCS / diagram).exists():
                    missing.append(diagram)
        for item in self.manifest["architecture"]:
            if not (DOCS / item["src"]).exists():
                missing.append(item["src"])
        self.assertEqual(missing, [])

    def test_newest_iteration_exposes_todo_snapshot(self) -> None:
        newest = self.manifest["iterations"][0]
        record = (DOCS / newest["record"]).read_text(encoding="utf-8")
        self.assertIn('id="todo"', record, "Docs '当前 Todo' view needs #todo in the newest record")
        self.assertIn("<h2>Todo 快照</h2>", record)

    def test_updated_at_matches_newest_iteration(self) -> None:
        newest = self.manifest["iterations"][0]
        self.assertEqual(self.manifest["updated_at"], newest["date"])


if __name__ == "__main__":
    unittest.main()
