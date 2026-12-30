"""The built page in ``racelink/static/dist/`` belongs to the sources next to it.

A release ships the built page as it is committed. On ``npm run build`` Vite
writes a checksum of the sources beside it (``frontend/vite.config.ts``); this
test computes the same one. It needs nothing but Python, because the release
workflow runs it before it builds the package.
"""

import hashlib
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CHECKSUM = ROOT / "racelink" / "static" / "dist" / "sources.sha256"


def sources_checksum(frontend):
    """Same rules as ``sourcesChecksum`` in ``frontend/vite.config.ts``."""
    files = [frontend / name for name in ("index.html", "package-lock.json", "tsconfig.json", "vite.config.ts")]
    for folder in ("public", "src"):
        files += [p for p in (frontend / folder).rglob("*") if p.is_file() and not p.name.endswith(".test.ts")]
    digest = hashlib.sha256()
    for name, path in sorted((p.relative_to(frontend).as_posix(), p) for p in files):
        # Git may check out the same file with other line endings.
        digest.update(name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


class PageIsBuiltTests(unittest.TestCase):
    def test_built_page_belongs_to_the_sources(self):
        built_from = CHECKSUM.read_text(encoding="utf-8").strip() if CHECKSUM.is_file() else "nothing known"
        self.assertEqual(
            built_from, sources_checksum(ROOT / "frontend"),
            "The built page is not that of the sources. Run `npm run build` in frontend/ "
            "and commit racelink/static/dist/ with it.")

    def test_what_counts_as_a_change(self):
        with tempfile.TemporaryDirectory() as folder:
            frontend = pathlib.Path(folder)
            for name in ("index.html", "package-lock.json", "tsconfig.json", "vite.config.ts",
                         "public/icon.svg", "src/pages/Page.vue"):
                (frontend / name).parent.mkdir(parents=True, exist_ok=True)
                (frontend / name).write_bytes(b"one\ntwo\n")
            before = sources_checksum(frontend)
            (frontend / "src/pages/Page.test.ts").write_bytes(b"only a test")
            (frontend / "index.html").write_bytes(b"one\r\ntwo\r\n")
            self.assertEqual(sources_checksum(frontend), before)
            (frontend / "src/pages/Page.vue").write_bytes(b"one\nthree\n")
            self.assertNotEqual(sources_checksum(frontend), before)


if __name__ == "__main__":
    unittest.main()
