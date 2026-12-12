"""secrecy-check.sh from a linked worktree: .secrecy-literals and .env are gitignored, so they live only in the main checkout."""

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tests import _ghw_temp

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "secrecy-check.sh"

LITERAL = "glpat-abc123def456ghi789"
UPPERCASE_LITERAL = LITERAL.upper()
AUTH_DB = "authdb123"
ENV_LINE = ("DATABASE_URL_AUTH="
            "postgres://user:pass@db.example.com:5432/authdb123?sslmode=require\n")


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def git_output(*args, cwd):
    # check=False: callers query for an answer that is the empty string.
    return subprocess.run(["git", *args], cwd=cwd, text=True,
                          capture_output=True, check=False).stdout


PRE_PUSH = Path(__file__).resolve().parents[1] / "scripts" / "pre-push"
# Cases strip both spellings from the ambient environment.
OVERRIDE_NAMES = ("SKIP_SECRECY_CHECK", "GH_WIDGETS_SKIP_SECRECY_CHECK")


def run_script(cwd, script, *args, env=None):
    # Direct exec of the shebang script, as the pre-push hook does.
    return subprocess.run([str(script), *args], cwd=cwd, text=True, env=env,
                          capture_output=True, check=False)


def commit_all(repo):
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)


def make_fixture(prefix, with_script=True):
    # The committed script copy is what a pre-push hook would execute there, so cases run it, not the source tree's.
    # The caller rmtrees tmp.
    tmp = Path(_ghw_temp.mkdtemp(prefix=prefix))
    main = tmp / "main"
    main.mkdir()
    git("init", "-q", "-b", "main", cwd=main)
    git("config", "user.name", "T", cwd=main)
    git("config", "user.email", "t@example.com", cwd=main)
    (main / "tracked.txt").write_text("clean\n", encoding="utf-8")
    if with_script:
        (main / "scripts").mkdir()
        shutil.copy2(SCRIPT, main / "scripts" / "secrecy-check.sh")
    commit_all(main)
    return tmp, main


@unittest.skipIf(
    sys.platform == "win32",
    "the fixture drives the POSIX pre-push path -- a shebang script plus "
    "sed -- which CreateProcess cannot exec and which the runner's bash "
    "invocations fail silently on; the script had no Windows coverage "
    "before this change either")
class TestWorktreeLiterals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.main = make_fixture("ghw-secrecy-")
        (cls.main / ".secrecy-literals").write_text(
            LITERAL + "\n", encoding="utf-8")
        cls.wt = cls.tmp / "wt"
        git("worktree", "add", "-q", str(cls.wt), cwd=cls.main)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_worktree_finds_main_checkout_literals(self):
        proc = run_script(self.wt, self.wt / "scripts" / "secrecy-check.sh")
        self.assertEqual(proc.returncode, 0,
                         f"worktree run failed: {proc.stderr}")
        self.assertIn("clean", proc.stdout)

    def test_worktree_tree_scan_still_covers_the_worktree(self):
        # git grep covers tracked files only: an untracked file is never pushed
        # and a committed one is caught by the history scan.
        (self.wt / "leak.txt").write_text(
            f"token = {LITERAL}\n", encoding="utf-8")
        git("add", "leak.txt", cwd=self.wt)
        try:
            proc = run_script(self.wt,
                              self.wt / "scripts" / "secrecy-check.sh")
        finally:
            git("rm", "-q", "--cached", "leak.txt", cwd=self.wt)
            (self.wt / "leak.txt").unlink()
        self.assertEqual(proc.returncode, 1, "a literal in the worktree "
                         "tree must fail the check")
        self.assertIn("working tree", proc.stderr)

    def test_main_checkout_run_unchanged(self):
        proc = run_script(self.main,
                          self.main / "scripts" / "secrecy-check.sh")
        self.assertEqual(proc.returncode, 0,
                         f"main-checkout run failed: {proc.stderr}")
        self.assertIn("clean", proc.stdout)


@unittest.skipIf(
    sys.platform == "win32",
    "the fixture drives the POSIX pre-push path -- a shebang script plus "
    "sed -- which CreateProcess cannot exec and which the runner's bash "
    "invocations fail silently on; the script had no Windows coverage "
    "before this change either")
class TestEnvOnlyLiterals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.main = make_fixture("ghw-secrecy-env-")
        (cls.main / ".env").write_text(ENV_LINE, encoding="utf-8")
        cls.wt = cls.tmp / "wt"
        git("worktree", "add", "-q", str(cls.wt), cwd=cls.main)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_worktree_finds_env_auth_db(self):
        proc = run_script(self.wt, self.wt / "scripts" / "secrecy-check.sh")
        self.assertEqual(proc.returncode, 0,
                         f"worktree run failed: {proc.stderr}")
        self.assertIn("clean", proc.stdout)

    def test_env_auth_db_leak_in_worktree_fails(self):
        (self.wt / "leak.txt").write_text(
            f"db = {AUTH_DB}\n", encoding="utf-8")
        git("add", "leak.txt", cwd=self.wt)
        try:
            proc = run_script(self.wt,
                              self.wt / "scripts" / "secrecy-check.sh")
        finally:
            git("rm", "-q", "--cached", "leak.txt", cwd=self.wt)
            (self.wt / "leak.txt").unlink()
        self.assertEqual(proc.returncode, 1, "the auth-DB name in the "
                         "worktree tree must fail the check")
        self.assertIn("working tree", proc.stderr)


@unittest.skipIf(
    sys.platform == "win32",
    "the fixture drives the POSIX pre-push path -- a shebang script plus "
    "sed -- which CreateProcess cannot exec and which the runner's bash "
    "invocations fail silently on; the script had no Windows coverage "
    "before this change either")
class TestNoLiteralsFails(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.main = make_fixture("ghw-secrecy-nolit-",
                                         with_script=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_no_literals_errors(self):
        proc = run_script(self.main, SCRIPT)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no literals available", proc.stderr)


@unittest.skipIf(
    sys.platform == "win32",
    "the fixture drives the POSIX pre-push path -- a shebang script plus "
    "sed -- which CreateProcess cannot exec and which the runner's bash "
    "invocations fail silently on; the script had no Windows coverage "
    "before this change either")
class TestHistoryScanIsCaseInsensitive(unittest.TestCase):
    """Only the history arm can fire: the uppercase leak is committed then removed, and the lowercase needle is in no commit."""

    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.main = make_fixture("ghw-secrecy-hist-")
        (cls.main / "leak.txt").write_text(
            f"token = {UPPERCASE_LITERAL}\n", encoding="utf-8")
        commit_all(cls.main)
        git("rm", "-q", "leak.txt", cwd=cls.main)
        commit_all(cls.main)
        # Untracked, so the needle stays out of history.
        (cls.main / ".secrecy-literals").write_text(
            LITERAL + "\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_history_scan_finds_the_uppercase_spelling(self):
        proc = run_script(self.main,
                          self.main / "scripts" / "secrecy-check.sh")
        self.assertEqual(proc.returncode, 1,
                         "an uppercase literal in committed history must "
                         f"fail the check; stdout={proc.stdout!r} "
                         f"stderr={proc.stderr!r}")
        self.assertIn("is in committed history:", proc.stderr)
        self.assertNotIn("working tree", proc.stderr,
                         "the catch must come from the history arm alone")

    def test_fixture_tree_is_clean(self):
        proc = run_script(self.main,
                          self.main / "scripts" / "secrecy-check.sh", "--tree")
        self.assertEqual(proc.returncode, 0,
                         f"the fixture's tree must be clean: {proc.stderr}")

    def test_lowercase_needle_appears_in_no_commit(self):
        found = git_output("log", "--all", "--oneline",
                           f"-S{LITERAL}", "--format=%H", cwd=self.main)
        self.assertEqual(found.strip(), "",
                         "the lowercase needle must not appear in any "
                         f"commit, or the case-sensitive pickaxe would "
                         f"find it too: {found.strip()}")


@unittest.skipIf(
    sys.platform == "win32",
    "the fixture drives the POSIX pre-push path -- a shebang script plus "
    "sed -- which CreateProcess cannot exec and which the runner's bash "
    "invocations fail silently on; the script had no Windows coverage "
    "before this change either")
class TestTreeScanIsCaseInsensitive(unittest.TestCase):
    """Only the tree arm can fire: the uppercase leak is staged, uncommitted, and no commit holds either spelling."""

    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.main = make_fixture("ghw-secrecy-tree-")
        (cls.main / ".secrecy-literals").write_text(
            LITERAL + "\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_tree_scan_finds_the_uppercase_spelling(self):
        # `git grep` with no tree-ish walks only tracked files: staging puts
        # the leak in the index, untracked it would be invisible.
        (self.main / "leak.txt").write_text(
            f"token = {UPPERCASE_LITERAL}\n", encoding="utf-8")
        git("add", "leak.txt", cwd=self.main)
        try:
            proc = run_script(self.main,
                              self.main / "scripts" / "secrecy-check.sh")
        finally:
            git("rm", "-q", "--cached", "leak.txt", cwd=self.main)
            (self.main / "leak.txt").unlink()
        self.assertEqual(proc.returncode, 1,
                         "an uppercase literal in the tree must fail the "
                         f"check; stdout={proc.stdout!r} "
                         f"stderr={proc.stderr!r}")
        self.assertIn("is in the working tree:", proc.stderr)
        self.assertNotIn("committed history", proc.stderr,
                         "the catch must come from the tree arm alone")

    def test_fixture_history_is_clean(self):
        # Ask git directly: --tree skips the history pass, and a full run
        # can only be judged by the stderr the catch already reads.
        found = git_output("log", "--branches", "--tags", "--oneline",
                           "--regexp-ignore-case", f"-S{LITERAL}",
                           "--format=%H", cwd=self.main)
        self.assertEqual(found.strip(), "",
                         "no commit in this fixture may hold the needle, or "
                         "a case-sensitive history pickaxe would find it too "
                         f"and the catch would not be attributable: "
                         f"{found.strip()}")


@unittest.skipIf(
    sys.platform == "win32",
    "the fixture drives the POSIX pre-push path -- a shebang script plus "
    "sed -- which CreateProcess cannot exec and which the runner's bash "
    "invocations fail silently on; the script had no Windows coverage "
    "before this change either")
class TestPrePushOverride(unittest.TestCase):
    """The prefixed name decides when set (even empty means off), else the bare one, as the runner's ${GH_WIDGETS_X-$BARE}."""

    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.main = make_fixture("ghw-secrecy-prepush-")
        (cls.main / ".secrecy-literals").write_text(
            LITERAL + "\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_hook(self, overrides):
        # With a leak staged, exit 0 is possible only through the override and
        # a refusal names BLOCKED, so exit 1 cannot be a broken hook.
        (self.main / "leak.txt").write_text(
            f"token = {LITERAL}\n", encoding="utf-8")
        git("add", "leak.txt", cwd=self.main)
        try:
            env = {name: value for name, value in os.environ.items()
                   if name not in OVERRIDE_NAMES}
            env.update(overrides)
            return run_script(self.main, PRE_PUSH, env=env)
        finally:
            git("rm", "-q", "--cached", "leak.txt", cwd=self.main)
            (self.main / "leak.txt").unlink()

    def test_bare_one_alone_still_overrides(self):
        proc = self.run_hook({"SKIP_SECRECY_CHECK": "1"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("BLOCKED", proc.stderr)

    def test_prefixed_one_wins_over_bare_zero(self):
        proc = self.run_hook({"GH_WIDGETS_SKIP_SECRECY_CHECK": "1",
                              "SKIP_SECRECY_CHECK": "0"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("BLOCKED", proc.stderr)

    def test_prefixed_zero_wins_over_bare_one(self):
        proc = self.run_hook({"GH_WIDGETS_SKIP_SECRECY_CHECK": "0",
                              "SKIP_SECRECY_CHECK": "1"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("BLOCKED", proc.stderr)
        self.assertIn("GH_WIDGETS_SKIP_SECRECY_CHECK=1 to override.",
                      proc.stderr)

    def test_prefixed_set_but_empty_is_off(self):
        proc = self.run_hook({"GH_WIDGETS_SKIP_SECRECY_CHECK": "",
                              "SKIP_SECRECY_CHECK": "1"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("BLOCKED", proc.stderr)

    def test_nothing_set_refuses_and_names_the_prefixed_override(self):
        proc = self.run_hook({})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("BLOCKED", proc.stderr)
        self.assertIn("GH_WIDGETS_SKIP_SECRECY_CHECK=1 to override.",
                      proc.stderr)
        self.assertNotIn("SKIP_SECRECY_CHECK=1 to override.",
                         proc.stderr.replace(
                             "GH_WIDGETS_SKIP_SECRECY_CHECK=1 to override.",
                             ""))

    def test_clean_tree_with_no_override_pushes(self):
        # Shows the refusals above are the check's verdict, not a hook that always refuses.
        proc = run_script(self.main, PRE_PUSH)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("BLOCKED", proc.stderr)


if __name__ == "__main__":
    unittest.main()
