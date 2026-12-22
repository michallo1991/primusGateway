"""The offline demo must work on a clean synthetic repository without network."""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("git"), "Git is required for the repository demo")
class DemoTest(unittest.TestCase):
    def test_offline_demo_runs_and_denies_unlisted_path(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "run_demo.py")],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Northwind Field Notes", result.stdout)
        self.assertIn("path_denied", result.stdout)
        self.assertIn("Demo OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
