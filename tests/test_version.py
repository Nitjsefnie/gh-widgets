"""The root VERSION file and the REPO_VERSION constant that reads it."""
import importlib.util
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tests import _ghw_temp


REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_PATH = REPO_ROOT / "VERSION"

# No leading `v`: release.yml prefixes the tag itself, so one here gives `vv0.1.0`.
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def assert_no_path_ignored(test, proc, what):
    # Exit 1 alone means "no path ignored"; 0 means a match, anything else means no rules were evaluated.
    if proc.returncode != 1:
        test.fail(
            f"{what}: expected exit 1 (no path ignored), got "
            f"{proc.returncode}: "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}")


def load_common(path=REPO_ROOT / "src/ghwidgets_common.py"):
    # By path, not name: the deploy renames files, as the renderers also assume.
    spec = importlib.util.spec_from_file_location("ghwidgets_common_v", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def copy_common_with_siblings(directory):
    for name in ("ghwidgets_common", "ghwidgets_cache", "ghwidgets_journal",
                 "ghwidgets_share"):
        shutil.copyfile(REPO_ROOT / "src" / f"{name}.py", directory / f"{name}.py")
    return directory / "ghwidgets_common.py"


def isolate_sibling_modules(test):
    names = ("ghwidgets_cache", "ghwidgets_journal", "ghwidgets_share")
    saved = {name: sys.modules[name] for name in names if name in sys.modules}

    def restore():
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)

    test.addCleanup(restore)
    for name in names:
        sys.modules.pop(name, None)


class VersionFileTests(unittest.TestCase):
    def test_version_file_exists(self):
        self.assertTrue(VERSION_PATH.is_file(),
                        "VERSION is the release machinery's input")

    def test_version_file_is_one_bare_semver_line(self):
        lines = [ln for ln in
                 VERSION_PATH.read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
        self.assertEqual(len(lines), 1,
                         f"VERSION must hold exactly one line, got {lines!r}")
        self.assertRegex(lines[0], SEMVER,
                         "VERSION must be bare semver with no leading 'v'")

    def test_version_file_ends_with_a_newline(self):
        # Shows up as "\ No newline at end of file" in every release diff.
        self.assertTrue(VERSION_PATH.read_bytes().endswith(b"\n"))

    def test_git_can_see_it(self):
        # The deny-by-default .gitignore names files back one at a time; a VERSION git cannot see
        # would let release.yml tag a version the repo never records.
        # --no-index tests the working tree's rules, not the index, so the probe can fail.
        proc = subprocess.run(["git", "check-ignore", "-q", "--no-index", "VERSION"],
                              cwd=REPO_ROOT, check=False, capture_output=True)
        assert_no_path_ignored(self, proc, ".gitignore hides VERSION from git")

    def test_no_tracked_file_is_ignored(self):
        # Covers every named-back path, not VERSION alone.
        tracked = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT,
                                 check=True, capture_output=True)
        proc = subprocess.run(["git", "check-ignore", "-q", "--no-index",
                               "-z", "--stdin"], cwd=REPO_ROOT,
                              input=tracked.stdout, check=False,
                              capture_output=True)
        assert_no_path_ignored(
            self, proc, "one or more tracked files are ignored by .gitignore")


class RepoVersionConstantTests(unittest.TestCase):
    def test_matches_the_file(self):
        common = load_common()
        self.assertEqual(
            common.REPO_VERSION,
            VERSION_PATH.read_text(encoding="utf-8").strip(),
        )

    def test_is_distinct_from_common_version(self):
        # COMMON_VERSION marks interface compatibility with the renderers; REPO_VERSION names a release.
        common = load_common()
        self.assertIsInstance(common.COMMON_VERSION, int)
        self.assertIsInstance(common.REPO_VERSION, str)

    def test_missing_file_degrades_to_unknown(self):
        # Normal in a deploy: install.sh copies the renderers to /usr/local/bin/ with no VERSION beside them.
        with _ghw_temp.tempdir() as tmp:
            copied = copy_common_with_siblings(Path(tmp))
            isolate_sibling_modules(self)
            common = load_common(copied)
            # _load_sibling prefers sys.modules: check this copy's siblings were the ones loaded.
            self.assertEqual(Path(common.ghwidgets_cache.__file__).resolve(),
                             copied.with_name("ghwidgets_cache.py").resolve())
            self.assertEqual(Path(common.ghwidgets_journal.__file__).resolve(),
                             copied.with_name("ghwidgets_journal.py").resolve())
            self.assertEqual(common.REPO_VERSION, "unknown")

    def test_blank_file_degrades_to_unknown(self):
        with _ghw_temp.tempdir() as tmp:
            copied = copy_common_with_siblings(Path(tmp))
            isolate_sibling_modules(self)
            (Path(tmp) / "VERSION").write_text("   \n", encoding="utf-8")
            common = load_common(copied)
            # _load_sibling prefers sys.modules: check this copy's siblings were the ones loaded.
            self.assertEqual(Path(common.ghwidgets_cache.__file__).resolve(),
                             copied.with_name("ghwidgets_cache.py").resolve())
            self.assertEqual(Path(common.ghwidgets_journal.__file__).resolve(),
                             copied.with_name("ghwidgets_journal.py").resolve())
            self.assertEqual(common.REPO_VERSION, "unknown")


if __name__ == "__main__":
    unittest.main()
