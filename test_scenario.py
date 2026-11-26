"""标准场景必须整体通过（端到端验收）。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scenario


class ScenarioTests(unittest.TestCase):
    def test_full_canonical_run(self):
        with tempfile.TemporaryDirectory() as directory:
            report = scenario.run(out_dir=Path(directory))
        self.assertTrue(report["all_checks_passed"])
        self.assertTrue(all(item["ok"] for item in report["checks"]))


if __name__ == "__main__":
    unittest.main()
