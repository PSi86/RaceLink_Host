import pathlib
import os
import shutil
import tarfile
import tempfile
import unittest
import zipfile

from racelink import _build_backend
from racelink._version import VERSION


ROOT = pathlib.Path(__file__).resolve().parents[1]


class PackagingAssetsTests(unittest.TestCase):
    def test_artifact_filenames_are_stable(self):
        # Track the canonical version rather than hardcoding it -- the
        # packaging contract is "name follows VERSION", not "name is 0.1.0".
        self.assertEqual(
            _build_backend._wheel_name(),
            f"racelink_host-{VERSION}-py3-none-any.whl",
        )
        self.assertEqual(
            _build_backend._sdist_name(),
            f"racelink-host-{VERSION}.tar.gz",
        )

    def test_iter_sources_includes_webui_assets(self):
        # Phase 1 PoC moved the WebUI to a Vite-built SPA: the canonical
        # shell lives at ``racelink/static/dist/index.html`` and the
        # hashed JS/CSS bundles under ``racelink/static/dist/assets/``.
        # Asset filenames change per build (content-hashed), so assert
        # the shell + at least one JS and one CSS bundle.
        rel_paths = {
            rel_path
            for _src, rel_path in _build_backend._iter_sources(include_build_backend=True)
        }

        self.assertIn("racelink/static/dist/index.html", rel_paths)
        asset_paths = {p for p in rel_paths if p.startswith("racelink/static/dist/assets/")}
        self.assertTrue(any(p.endswith(".js") for p in asset_paths), asset_paths)
        self.assertTrue(any(p.endswith(".css") for p in asset_paths), asset_paths)

    def test_built_wheel_contains_webui_assets(self):
        build_dir = ROOT / ".wheel-test"
        if build_dir.exists():
            shutil.rmtree(build_dir)
        build_dir.mkdir()
        try:
            wheel_name = _build_backend.build_wheel(str(build_dir))
            wheel_path = build_dir / wheel_name
            with zipfile.ZipFile(wheel_path) as archive:
                names = set(archive.namelist())
        finally:
            shutil.rmtree(build_dir)

        self.assertIn("racelink/static/dist/index.html", names)
        asset_paths = {p for p in names if p.startswith("racelink/static/dist/assets/")}
        self.assertTrue(any(p.endswith(".js") for p in asset_paths), asset_paths)
        self.assertTrue(any(p.endswith(".css") for p in asset_paths), asset_paths)

    def test_built_sdist_contains_packaged_webui_assets(self):
        build_dir = ROOT / ".sdist-test"
        if build_dir.exists():
            shutil.rmtree(build_dir)
        build_dir.mkdir()
        try:
            sdist_name = _build_backend.build_sdist(str(build_dir))
            sdist_path = build_dir / sdist_name
            with tarfile.open(sdist_path, "r:gz") as archive:
                names = {member.name for member in archive.getmembers()}
        finally:
            shutil.rmtree(build_dir)

        prefix = f"{_build_backend.NAME}-{_build_backend.VERSION}"
        self.assertIn(f"{prefix}/racelink/static/dist/index.html", names)
        asset_paths = {p for p in names if p.startswith(f"{prefix}/racelink/static/dist/assets/")}
        self.assertTrue(any(p.endswith(".js") for p in asset_paths), asset_paths)
        self.assertTrue(any(p.endswith(".css") for p in asset_paths), asset_paths)

    def test_built_sdist_remains_self_buildable(self):
        # ``python -m build`` builds the wheel *from the sdist*, which
        # re-imports ``racelink._build_backend`` (pyproject's build-backend).
        # The sdist must therefore carry the backend module, otherwise the
        # wheel-from-sdist step fails with
        # ``BackendUnavailable: Cannot import 'racelink._build_backend'``.
        build_dir = ROOT / ".sdist-backend-test"
        if build_dir.exists():
            shutil.rmtree(build_dir)
        build_dir.mkdir()
        try:
            sdist_name = _build_backend.build_sdist(str(build_dir))
            sdist_path = build_dir / sdist_name
            with tarfile.open(sdist_path, "r:gz") as archive:
                names = {member.name for member in archive.getmembers()}
        finally:
            shutil.rmtree(build_dir)

        prefix = f"{_build_backend.NAME}-{_build_backend.VERSION}"
        self.assertIn(f"{prefix}/pyproject.toml", names)
        self.assertIn(f"{prefix}/racelink/_build_backend.py", names)

    def test_built_sdist_has_the_metadata_file(self):
        """``python -m build`` refuses an sdist without PKG-INFO, and with it the release."""
        with tempfile.TemporaryDirectory() as folder:
            sdist = _build_backend.build_sdist(folder)
            with tarfile.open(pathlib.Path(folder) / sdist) as archive:
                info = archive.extractfile(f"{_build_backend.NAME}-{_build_backend.VERSION}/PKG-INFO")
                self.assertEqual(info.read().decode("utf-8"), _build_backend._metadata_text())

    def test_built_wheel_excludes_build_backend(self):
        # The wheel is the deployed runtime install; the build-time backend
        # must not bloat it. (Asymmetry with the sdist is intentional --
        # see ``test_built_sdist_remains_self_buildable``.)
        build_dir = ROOT / ".wheel-backend-test"
        if build_dir.exists():
            shutil.rmtree(build_dir)
        build_dir.mkdir()
        try:
            wheel_name = _build_backend.build_wheel(str(build_dir))
            with zipfile.ZipFile(build_dir / wheel_name) as archive:
                names = set(archive.namelist())
        finally:
            shutil.rmtree(build_dir)

        self.assertNotIn("racelink/_build_backend.py", names)

    def test_builds_are_reproducible_with_fixed_source_date_epoch(self):
        build_root = ROOT / ".repro-build-test"
        if build_root.exists():
            shutil.rmtree(build_root)
        first_dir = build_root / "first"
        second_dir = build_root / "second"
        first_dir.mkdir(parents=True)
        second_dir.mkdir(parents=True)
        original_epoch = os.environ.get("SOURCE_DATE_EPOCH")
        os.environ["SOURCE_DATE_EPOCH"] = "1713446400"
        try:
            first_wheel = first_dir / _build_backend.build_wheel(str(first_dir))
            first_sdist = first_dir / _build_backend.build_sdist(str(first_dir))
            second_wheel = second_dir / _build_backend.build_wheel(str(second_dir))
            second_sdist = second_dir / _build_backend.build_sdist(str(second_dir))
            first_wheel_bytes = first_wheel.read_bytes()
            first_sdist_bytes = first_sdist.read_bytes()
            second_wheel_bytes = second_wheel.read_bytes()
            second_sdist_bytes = second_sdist.read_bytes()
        finally:
            if original_epoch is None:
                os.environ.pop("SOURCE_DATE_EPOCH", None)
            else:
                os.environ["SOURCE_DATE_EPOCH"] = original_epoch
            shutil.rmtree(build_root)

        self.assertEqual(first_wheel_bytes, second_wheel_bytes)
        self.assertEqual(first_sdist_bytes, second_sdist_bytes)


if __name__ == "__main__":
    unittest.main()
