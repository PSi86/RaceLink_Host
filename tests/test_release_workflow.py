import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


class ReleaseWorkflowTests(unittest.TestCase):
    def test_release_workflow_uses_manual_dispatch_and_builds_artifacts(self):
        source = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

        self.assertIn("workflow_dispatch:", source)
        self.assertIn('description: "Optional host version override. Leave empty to auto-increment."', source)
        self.assertIn('description: "Branch to release from"', source)
        self.assertIn("python -m build", source)
        self.assertIn("softprops/action-gh-release@v3", source)
        self.assertIn("dist/*.whl", source)
        self.assertIn("dist/*.tar.gz", source)
        self.assertIn("dist/*-sha256.txt", source)
        self.assertIn("SOURCE_DATE_EPOCH", source)
        self.assertIn("python scripts/bump_host_version.py --version", source)

    def test_release_workflow_checks_the_built_page_first(self):
        source = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

        check = source.index("python -m unittest tests.test_page_is_built")
        self.assertLess(check, source.index("python scripts/bump_host_version.py --version"))

    def test_nothing_is_released_before_all_tests_have_passed(self):
        source = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        jobs = source[source.index("\njobs:\n"):]

        self.assertEqual(re.findall(r"^  ([\w-]+):$", jobs, re.MULTILINE), ["tests", "build-release"])
        tests, release = jobs.split("\n  build-release:\n")
        self.assertIn("uses: ./.github/workflows/tests.yml", tests)
        self.assertIn("ref: ${{ inputs.target_branch }}", tests)
        self.assertIn("    needs: tests\n", release)
        self.assertNotIn("    if:", release.split("    steps:\n")[0])

    def test_the_test_workflow_runs_everything_on_the_oldest_python_too(self):
        source = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        oldest = re.search(r'requires-python = ">=([\d.]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        self.assertIn("  workflow_call:\n", source)
        self.assertIn("run: python scripts/run_tests.py\n", source)
        self.assertIn("run: npm test\n", source)
        self.assertIn(f'python: ["{oldest[1]}", ', source)
        self.assertEqual(source.count("ref: ${{ inputs.ref }}"), source.count("uses: actions/checkout@"))
        self.assertNotIn("continue-on-error", source)

    def test_no_workflow_asks_for_an_editable_install(self):
        """Our build backend has no `build_editable`: pip ends with an error."""
        from racelink import _build_backend

        self.assertFalse(hasattr(_build_backend, "build_editable"))
        for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
            with self.subTest(workflow.name):
                self.assertNotRegex(workflow.read_text(encoding="utf-8"), r"pip install .*(-e|--editable)\b")

    def test_release_workflow_commits_tags_and_releases_computed_version(self):
        source = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

        self.assertIn('echo "tag=v${version}" >> "$GITHUB_OUTPUT"', source)
        self.assertIn('git commit -m "Release v${{ steps.host_version.outputs.version }}"', source)
        self.assertIn('git tag "${{ steps.host_version.outputs.tag }}"', source)
        self.assertIn('git push origin "HEAD:${{ inputs.target_branch }}" --follow-tags', source)
        self.assertIn("tag_name: ${{ steps.host_version.outputs.tag }}", source)
        self.assertIn("target_commitish: ${{ inputs.target_branch }}", source)
        self.assertIn('version = "${{ steps.host_version.outputs.version }}"', source)


if __name__ == "__main__":
    unittest.main()
