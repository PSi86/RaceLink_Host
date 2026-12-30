"""The script behind the test run on GitHub must not call a failed run a good one."""

import subprocess
import sys
import unittest
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


class RunTestsTests(unittest.TestCase):
    def run_with(self, body: str) -> subprocess.CompletedProcess:
        # Not test_*.py: another run must not pick it up.
        file = ROOT / "tests" / f"tmp_run_tests_{uuid4().hex}.py"
        file.write_text(body, encoding="utf-8")
        self.addCleanup(file.unlink)
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "run_tests.py"), file.name],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        )

    def test_a_good_file(self):
        done = self.run_with("def test_a():\n    pass\n")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("1 files, 1 passed", done.stdout)

    def test_a_failed_test_is_shown_and_ends_with_1(self):
        done = self.run_with("def test_a():\n    pass\n\ndef test_b():\n    assert 1 == 2\n")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("assert 1 == 2", done.stdout)
        self.assertIn("FAILED: tmp_run_tests_", done.stdout)

    def test_a_file_that_does_not_load_ends_with_1(self):
        self.assertEqual(self.run_with("import does_not_exist\n").returncode, 1)

    def test_a_process_that_dies_ends_with_1(self):
        self.assertEqual(self.run_with("import os\n\ndef test_a():\n    os._exit(3)\n").returncode, 1)

    def test_a_run_without_any_test_ends_with_1(self):
        self.assertEqual(self.run_with("").returncode, 1)

    def test_a_skipped_test_is_named_with_its_reason(self):
        done = self.run_with("import pytest\n\ndef test_a():\n    pass\n\ndef test_b():\n    pytest.skip('no tool')\n")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertRegex(done.stdout, r"SKIPPED .*no tool")

    def test_the_tests_get_an_empty_home_folder(self):
        done = self.run_with(
            "import os\nfrom pathlib import Path\n\ndef test_a():\n"
            f"    assert Path.home() != Path({str(Path.home())!r})\n"
            "    assert os.listdir(Path.home()) == []\n"
        )
        self.assertEqual(done.returncode, 0, done.stdout)


if __name__ == "__main__":
    unittest.main()
