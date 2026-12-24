"""Kept bare copies: fetched forward, replaced when untrusted, locked against the overlapping unit, and counted as a checkout."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import impact_clone
from tests import _ghw_temp
from tests._ghw_git import _config, _git
from tests.test_impact_loc import impact_loc

US = {"us@example.com"}
REPO = "outside/project"
METHODS = ("targeted", "fame", "both") if shutil.which("git-fame") or os.environ.get("GH_WIDGETS_REQUIRE_GIT_FAME") else ("targeted",)


def commit(repo, email, files):
    for name, data in files.items():
        (repo / name).write_bytes(data)
    _git(repo, "add", "--all")
    _git(repo, "-c", f"user.email={email}", "commit", "-qm", "fixture")
    return _git(repo, "rev-parse", "HEAD").strip()


@contextlib.contextmanager
def held_lock(path):
    # Held by another process, as the overlapping unit would hold it.
    code = "import sys, impact_clone; lock = impact_clone._acquire_scratch_owner_lock(sys.argv[1], True); print(flush=True); sys.stdin.read()"
    with subprocess.Popen([sys.executable, "-c", code, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env={**os.environ, "PYTHONPATH": str(Path(impact_clone.__file__).parent)}) as holder:
        holder.stdout.readline()  # pyright: ignore[reportOptionalMemberAccess]
        yield
        holder.communicate(b"")


class KeptCopies(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(_ghw_temp.tempdir(prefix="ghw-kept-")))
        self.src = self.tmp / "mirrors" / "outside__project"
        _git(self.tmp, "init", "-q", "-b", "main", str(self.src))
        _config(self.src)
        commit(self.src, "them@example.com", {".gitattributes": b"zero.dat diff\n", "plain.txt": b"a\nb\nc\n"})
        commit(self.src, "us@example.com", {"ours.txt": b"1\n2\n", "bin.txt": b"x\ny\n", "zero.dat": b"p\0q\nr\n"})
        # The pin predates the tip's binary rule and its .mailmap, so each must be read from the counted commit.
        self.pin = commit(self.src, "old@example.com", {"old.txt": b"o\n"})
        self.tip = commit(self.src, "them@example.com", {".gitattributes": b"zero.dat diff\nbin.txt binary\n", ".mailmap": b"Us <us@example.com> <old@example.com>\n"})
        self.kept, self.commands, self.entry = self.tmp / "kept" / "outside__project.git", [], {}
        env = {"GH_WIDGETS_CLONE_SOURCE_DIR": str(self.src.parent), "GH_WIDGETS_IMPACT_CLONE_DIR": str(self.kept.parent)}
        self.enterContext(mock.patch.dict(os.environ, env))
        self.enterContext(mock.patch.object(impact_loc, "BLAME_METHOD", "targeted"))

    def run_pass(self, head, cached=None, resync=False, pin=""):
        self.commands, real = [], getattr(impact_clone, "_run_clone_command")
        (manifest := self.tmp / "pins.json").write_text(json.dumps({REPO: {"head": pin, "branch": "main"}}), encoding="utf-8")
        totals = {REPO: {"branch": "main", "head": head, "issues": 0, "merged_prs": 1}}
        # Every clone, fetch and HEAD update runs under the clone deadline and process registry.
        with mock.patch.object(impact_clone, "_run_clone_command", side_effect=lambda cmd, timeout: self.assertEqual(timeout, 300) or self.commands.append(cmd) or real(cmd, timeout)), \
                mock.patch.dict(os.environ, {"GH_WIDGETS_IMPACT_REPO_PINS": str(manifest) if pin else ""}), contextlib.redirect_stdout(io.StringIO()):
            self.entry = impact_loc.update_loc({REPO}, totals, cached or {}, resync, US)[REPO]
        return (self.entry.get("ours"), self.entry.get("total")), [cmd for cmd in self.commands if "clone" in cmd]

    def kept_head(self):
        return _git(self.kept, "rev-parse", "HEAD").strip()

    def packed_objects(self):
        return int(dict(line.split(": ") for line in _git(self.kept, "count-objects", "-v").splitlines())["in-pack"])

    def test_bare_counts_match_a_checkout_at_the_tip_and_at_a_pin_and_a_pin_off_the_branch_is_fetched(self):
        for method in METHODS:
            for head, expected in ((self.tip, (5, 11)), (self.pin, (6, 11))):
                with self.subTest(method=method, head=head), mock.patch.object(impact_loc, "BLAME_METHOD", method):
                    tree = self.tmp / f"checkout-{head}"
                    if not tree.exists():
                        _git(self.tmp, "clone", "-q", str(self.src), str(tree))
                        _git(tree, "checkout", "-q", "--detach", head)
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual((self.run_pass(self.tip, pin=head)[0], self.kept_head()), (expected, head))
                        self.assertEqual(impact_loc.counts_for(REPO, tree, US), expected)
        _git(self.src, "checkout", "-q", "-b", "side", self.pin)
        side = commit(self.src, "us@example.com", {"side.txt": b"s\n"})
        # The kept copy predates the side commit, so only the fallback fetch can reach it, with no clone.
        self.assertEqual((self.run_pass(self.tip, pin=side), self.kept_head()), (((7, 12), []), side))
        self.assertRaisesRegex(SystemExit, "unreachable", self.run_pass, self.tip, pin="0" * 40)

    def test_a_moved_source_is_fetched_without_a_clone_and_only_its_commit_arrives(self):
        counts, clones = self.run_pass(self.tip)
        settings = [_git(self.kept, "config", key).strip() for key in ("gc.auto", "maintenance.auto", "fetch.unpackLimit")]
        self.assertEqual((counts, len(clones), settings), ((5, 11), 1, ["0", "false", "1"]))
        before, head = self.packed_objects(), commit(self.src, "us@example.com", {"more.txt": b"m\n"})
        cached = {REPO: {"ours": 5, "total": 11, "branch": "main", "head": self.tip}}
        self.assertEqual((self.run_pass(head, cached), self.kept_head()), (((6, 12), []), head))
        self.assertTrue(any("fetch" in cmd for cmd in self.commands))  # under the clone deadline and signal cleanup
        # The commit, its tree and blob, and at most a delta base completing the thin pack: not the 19-object history.
        self.assertLessEqual(self.packed_objects() - before, 4)
        counts, clones = self.run_pass(head, cached, resync=True)
        self.assertEqual((counts, len(clones), self.kept_head()), ((6, 12), 1, head))
        # A loose object emptied by a crash before writeback fails the count, which clones the copy afresh at once.
        head = commit(self.src, "us@example.com", {"last.txt": b"l\n"})
        _git(self.kept, "-c", "fetch.unpackLimit=100", "fetch", "-q", str(self.src), "+refs/heads/main:refs/heads/main")
        blob = _git(self.src, "rev-parse", "HEAD:last.txt").strip()
        (loose := self.kept / "objects" / blob[:2] / blob[2:]).chmod(0o644)
        loose.write_bytes(b"")
        counts, clones = self.run_pass(head, cached)
        self.assertEqual((counts, len(clones), self.kept_head()), ((7, 13), 1, head))

    def test_an_untrusted_copy_is_replaced_by_a_fresh_clone_in_the_same_run(self):
        self.run_pass(self.tip)
        _git(self.src, "reset", "-q", "--hard", self.pin)
        forced = commit(self.src, "us@example.com", {"forced.txt": b"f\n"})
        for damage in ((), ("update-ref", "-d", "refs/heads/main")):  # a force-push, then a copy missing its branch
            if damage:
                _git(self.kept, *damage)
            counts, clones = self.run_pass(forced)
            self.assertEqual((counts, len(clones), self.kept_head()), ((7, 12), 1, forced))
        # A source that no longer clones keeps the old count, as a failed clone always has, and leaves no copy.
        (self.src / ".git").rename(self.src / "gone")
        counts, clones = self.run_pass("f" * 40, {REPO: {"ours": 5, "total": 11, "branch": "main", "head": self.tip}})
        self.assertEqual((counts, len(clones), [path.name for path in self.kept.parent.iterdir()]), ((5, 11), 1, [self.kept.name + ".owner.lock"]))

    def test_a_copy_that_never_counts_is_recloned_once_and_then_fails_as_a_scratch_count_does(self):
        self.run_pass(self.tip)
        for cached in ({REPO: {"ours": 5, "total": 11, "branch": "main", "head": self.tip}}, None):
            with mock.patch.object(impact_loc, "counts_for", side_effect=RuntimeError("never counts")) as count:
                counts, clones = self.run_pass(self.pin, cached)
            expected = ((5, 11), False) if cached else ((None, None), True)  # the old count kept, else an error entry
            self.assertEqual((counts, "never counts" in self.entry.get("error", ""), len(clones), count.call_count), (*expected, 1, 2))

    def test_git_messages_stay_untranslated_and_a_fatal_line_fails_the_command(self):
        child = "import os, sys; print(sorted((k, v) for k, v in os.environ.items() if k in ('LC_ALL', 'LANGUAGE', 'LC_MESSAGES') and v)); sys.stderr.write('fatal: gone\\n')"
        with mock.patch.dict(os.environ, {"LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de", "LC_MESSAGES": "de_DE.UTF-8"}):
            impact_loc.configure(impact_loc.common)  # as the renderer does at start
            result = getattr(impact_loc, "_run_bounded")([sys.executable, "-c", child], timeout=60)
        self.assertEqual((result.returncode, result.stdout.strip()), (128, b"[('LC_MESSAGES', 'C')]"))

    def test_stderr_past_the_scan_cap_fails_the_command(self):
        with mock.patch.dict(os.environ, {"GH_WIDGETS_GIT_OUTPUT_CAP_MB": str(1 / 1024)}):  # 1 KiB
            for size, code in ((1024, 0), (1025, 128)):
                child = f"import os; os.write(2, b'x' * {size})"
                self.assertEqual(getattr(impact_loc, "_run_bounded")([sys.executable, "-c", child], timeout=60).returncode, code)

    def test_a_copy_the_other_unit_holds_is_left_alone_for_scratch(self):
        self.run_pass(self.pin)
        with held_lock(self.kept):
            counts, clones = self.run_pass(self.tip)
        self.assertEqual((counts, len(clones), str(self.kept) in clones[0], self.kept_head()), ((5, 11), 1, False, self.pin))

    def test_eviction_takes_uncounted_then_least_recently_used_and_skips_held_copies(self):
        root = self.kept.parent
        for age, name in enumerate(("o__c", "o__b", "o__d", "o__a")):
            (root / f"{name}.git").mkdir(parents=True)
            (root / f"{name}.git" / "pack").write_bytes(b"x" * 1024)
            os.utime(root / f"{name}.git", (age, age))
        with mock.patch.dict(os.environ, {"GH_WIDGETS_IMPACT_CLONE_BUDGET_MB": str(2048 / 1024 / 1024)}), held_lock(root / "o__c.git"):
            impact_clone.evict_kept_copies({"o/b", "o/c", "o/d"})
        self.assertEqual(sorted(path.name for path in root.glob("*.git")), ["o__c.git", "o__d.git"])
        # A copy that will not go is logged and kept, and the pass's counts still return.
        with mock.patch.dict(os.environ, {"GH_WIDGETS_IMPACT_CLONE_BUDGET_MB": "0"}), contextlib.redirect_stdout(io.StringIO()) as log, \
                mock.patch.object(impact_clone.os, "rename", side_effect=PermissionError("in use")):
            impact_clone.evict_kept_copies(set())
        self.assertEqual((len(list(root.glob("*.git"))), log.getvalue().count("could not evict")), (2, 2))

    def test_a_git_without_attr_source_is_refused(self):
        impact_clone.require_attr_source.cache_clear()
        with mock.patch.object(impact_clone.common, "run_process", return_value=subprocess.CompletedProcess([], 129)):
            self.assertRaisesRegex(SystemExit, "2.41", impact_clone.require_attr_source)


if __name__ == "__main__":
    unittest.main()
