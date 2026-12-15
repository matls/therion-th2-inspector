import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import therion_kontrola as inspector


class WallOrientationTests(unittest.TestCase):
    def test_approval_reverses_curve_and_preserves_attributes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "wall.th2"
            path.write_text(
                "scrap sample\nline wall -close on\n"
                "  0 0\n  subtype presumed\n  0 3 0 7 0 10\n  altitude .\n"
                "  subtype pit\n  10 10\n  10 0\n  subtype invisible\nendline\nendscrap\n",
                encoding="utf-8",
            )
            before = path.read_bytes()
            with patch.object(inspector, "ROOT", root), patch.object(inspector, "CACHE", {}):
                result = inspector.scan()
                self.assertEqual(result["errors"], [])
                candidates = [f for f in result["findings"] if f.get("orientation")]
                self.assertEqual(len(candidates), 1)
                self.assertTrue(candidates[0]["safe"])
                self.assertEqual(path.read_bytes(), before)
                inspector.apply_fixes([candidates[0]["id"]])
                after = path.read_text(encoding="utf-8")
                self.assertIn("  0 10\n  altitude .\n  subtype presumed", after)
                self.assertIn("  0 7 0 3 0 0\n  subtype invisible", after)
                self.assertFalse(any(f.get("orientation") for f in inspector.scan()["findings"]))
            backups = list((root / "_Therion_zalohy").rglob("wall.th2"))
            self.assertEqual([backup.read_bytes() for backup in backups], [before])

    def test_reverse_flag_contributes_to_effective_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "wall.th2"
            path.write_text(
                "scrap sample\nline wall -close on -reverse on\n"
                "  0 0\n  10 0\n  10 10\n  0 10\n  0 0\nendline\nendscrap\n",
                encoding="utf-8",
            )
            with patch.object(inspector, "ROOT", root), patch.object(inspector, "CACHE", {}):
                candidates = [f for f in inspector.scan()["findings"] if f.get("orientation")]
                self.assertEqual(len(candidates), 1)
                self.assertTrue(candidates[0]["reverse_on"])
                inspector.apply_fixes([candidates[0]["id"]])
                self.assertIn("line wall -close on -reverse on\n  0 0\n  0 10", path.read_text())
                self.assertFalse(any(f.get("orientation") for f in inspector.scan()["findings"]))
