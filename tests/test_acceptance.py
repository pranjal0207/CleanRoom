import json
import os
import tempfile
import unittest
from pathlib import Path

from cleanroom.fixtures import CASES, STATIC, acceptance


class AcceptanceTests(unittest.TestCase):
    def test_matrix_has_all_twenty_three_verdicts_and_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            status = acceptance(out)
            report = json.loads((out / "verdict.json").read_text())
            rows = report["fixtures"]
            self.assertEqual(len(rows), 23)
            self.assertEqual({row["fixture"] for row in rows}, set(CASES))
            for row in rows:
                evidence = out / row["trace"]
                self.assertTrue(evidence.is_file())
                for name in ("diff.txt", "verdict.json", "input.json"):
                    self.assertTrue((evidence.parent / name).is_file())
                if row["fixture"] in STATIC:
                    self.assertEqual(row["status"], "matched")
            self.assertEqual(status, int(not all(row["status"] == "matched" for row in rows)))
            blocked = any(row["status"] == "blocked" for row in rows)
            if blocked and os.environ.get("CI") != "true":
                self.skipTest("Docker rows are blocked, so the acceptance suite was not run")
            self.assertEqual(status, 0, "Acceptance release gate failed")
