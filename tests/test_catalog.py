import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import catalog


class CatalogTests(unittest.TestCase):
    def test_bundled_catalog_matches_all_role_files(self):
        generated = catalog.catalog(catalog.ROOT / "skills").encode("utf-8")
        self.assertEqual(generated, catalog.OUTPUT.read_bytes())

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.skills = Path(temp.name)

    def add(self, name, title, instructions):
        folder = self.skills / name
        folder.mkdir()
        (folder / "ROLE.md").write_text(
            f"---\nname: {name}\ndescription: 找出遗漏的问题。\nmetadata:\n"
            f"  title: {title}\n  category: 工作成长\n  starter: 还需要问什么？\n---\n"
            f"{instructions}\n", encoding="utf-8"
        )

    def test_new_skill_is_included_without_an_app_change(self):
        self.add("first", "提问教练", "核对已知信息。")
        self.assertEqual(len(json.loads(catalog.catalog(self.skills))["skills"]), 1)
        self.add("second", "复盘教练", "回顾讨论。\n\n找出遗漏。")
        result = json.loads(catalog.catalog(self.skills))
        self.assertEqual([s["id"] for s in result["skills"]], ["first", "second"])
        self.assertEqual(result["skills"][1]["instructions"], "回顾讨论。\n\n找出遗漏。")

    def test_hidden_control_character_is_rejected(self):
        self.add("hidden", "提问教练", "核对\u202e问题。")
        with self.assertRaisesRegex(ValueError, "U\\+202E"):
            catalog.catalog(self.skills)

    def test_size_limit_counts_encoded_bytes(self):
        self.add("first", "提问教练", "核对已知信息。")
        size = len(catalog.catalog(self.skills).encode("utf-8"))
        with patch.object(catalog, "BYTE_LIMIT", size):
            self.assertTrue(catalog.catalog(self.skills))
        with patch.object(catalog, "BYTE_LIMIT", size - 1):
            with self.assertRaisesRegex(ValueError, "1 MiB"):
                catalog.catalog(self.skills)
