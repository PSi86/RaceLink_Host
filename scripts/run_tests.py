"""Run all tests, every file in a process of its own.

    python scripts/run_tests.py [-j JOBS] [file ...]

Not in one process: some files replace Flask with a stub, others need the real
one, and the repositories of the host are shared by all its instances. The home
folder is an empty one, so that no test sees or changes the scenes and presets of
whoever runs it. Needs pytest and the dependencies of the package. Ends with 1 if
a test failed.
"""

from __future__ import annotations

import argparse
import os
import re
import site
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Puts a folder into the repository for a moment, which others would see.
ALONE = ("test_packaging_assets.py",)
#: pytest found no test in the file.
NO_TESTS = 5


def run(name: str) -> tuple[str, int, str, float]:
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="racelink-test-home-", ignore_cleanup_errors=True) as home:
        # The packages of the user stay in reach, they are found through the home folder.
        env = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONUSERBASE=site.getuserbase())
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", f"tests/{name}"],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        )
    return name, done.returncode, done.stdout, time.monotonic() - start


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-j", "--jobs", type=int, default=max(2, (os.cpu_count() or 2) // 2))
    parser.add_argument("files", nargs="*", help="names in tests/, default: all")
    args = parser.parse_args()

    names = [Path(f).name for f in args.files] or sorted(p.name for p in (ROOT / "tests").glob("test_*.py"))
    start = time.monotonic()
    results = [run(name) for name in names if name in ALONE]
    with ThreadPoolExecutor(args.jobs) as pool:
        results += pool.map(run, [name for name in names if name not in ALONE])

    counts: dict[str, int] = {}
    failed = []
    for name, code, output, _seconds in results:
        summary = output.strip().splitlines()[-1] if output.strip() else ""
        for number, what in re.findall(r"(\d+) (passed|failed|skipped|errors?)\b", summary):
            counts[what] = counts.get(what, 0) + int(number)
        for line in re.findall(r"^SKIPPED .*", output, re.MULTILINE):
            print(line)
        if code not in (0, NO_TESTS):
            failed.append(name)
            print(f"===== {name}\n{output}", flush=True)
    slowest = max(results, key=lambda r: r[3], default=("", 0, "", 0.0))
    print(f"{len(results)} files, {', '.join(f'{n} {what}' for what, n in counts.items())}, "
          f"{time.monotonic() - start:.0f} s, slowest {slowest[0]} with {slowest[3]:.0f} s")
    if failed:
        print("FAILED:", ", ".join(failed))
    return 1 if failed or not counts.get("passed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
