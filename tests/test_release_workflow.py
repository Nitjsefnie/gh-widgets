"""release.yml's gates, run as the shell they ship as, against a stubbed `gh`."""
# Issue #79's cases took this module past pylint's 1000-line ceiling. The
# checks they buy are the ones that need the `gh` stub below to exist, and
# the stub cannot be shared with another module without inventing the
# cross-module helper convention this file deliberately has none of. Split
# when the module next grows; do not split to satisfy a counter.
import json
import re
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tests import _ghw_temp


# Duplicated from test_ci_workflows.py: this repo has no shared-helper convention between test modules.
REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


requires_bash = unittest.skipIf(
    sys.platform == "win32",
    "runs bash, which resolves to WSL bash.exe without an installed "
    "distribution on Windows; the release job only ever runs on ubuntu "
    "runners in production, and the block-text assertions in "
    "test_release_workflow.py — "
    "test_manifest_names_the_workflows_a_version_push_schedules, "
    "test_the_self_exclusion_names_the_job_instead_of_a_prefix, "
    "test_tag_guards_are_identical_in_both_steps, "
    "test_the_shipped_wait_budget_is_the_documented_one and "
    "test_no_dispatch_input_is_inlined_into_a_run_block — run on every OS",
)


class _ReleaseWorkflowFixture(unittest.TestCase):
    """Constants, the `gh` stub and helpers; a TestCase so pyright and pylint see `addCleanup`."""

    REPO = "Nitjsefnie/gh-widgets"
    SHA = "9c1f2d3e4a5b6c7d8e9f0a1b2c3d4e5f60718293a"
    OTHER_SHA = "1111111111111111111111111111111111111111"
    TAG = "v9.9.9"
    MANIFEST = ["lint", "pyright", "speed", "pip-audit", "analyze",
                "plan", "test", "report", "aggregate", "gitleaks",
                "size-baseline"]

    # The manifest as the check-runs API reports it; `analyze` and `test`
    # carry matrix names, and the "name (" form is load-bearing for the matrix cases.
    ALL_GREEN = [
        ("completed", "success", "lint"),
        ("completed", "success", "pyright"),
        ("completed", "success", "speed"),
        ("completed", "success", "pip-audit"),
        ("completed", "success", "analyze (python)"),
        ("completed", "success", "plan"),
        ("completed", "success", "test (ubuntu-latest, 3.14, 1/1)"),
        ("completed", "success", "test (ubuntu-latest, 3.15, 1/1)"),
        ("completed", "success", "test (macos-latest, 3.14, 1/1)"),
        ("completed", "success", "test (macos-latest, 3.15, 1/1)"),
        ("completed", "success", "test (windows-latest, 3.14, 1/1)"),
        ("completed", "success", "test (windows-latest, 3.15, 1/1)"),
        ("completed", "success", "report"),
        ("completed", "success", "aggregate"),
        ("completed", "success", "gitleaks"),
        ("completed", "success", "size-baseline"),
    ]

    # A stand-in for `gh` whose whole world is the files beside it in the
    # step's working directory:
    #
    #   check-runs           JSON the workflow's own --jq program is run over
    #   polls-remaining      how many more polls still answer from check-runs
    #   check-runs-after     what to answer once that counter runs out
    #   tag-sha              the commit a release tag resolves to
    #   tag-wrong            on create, resolve the tag to this instead
    #   resolve-error        answer the commits read with this, and exit 1
    #   resolve-error-after  how many reads still answer normally first
    #   release-exists       its presence means a release is already published
    #   create.log           each `gh release create` invocation, verbatim
    #
    # The workflow's own --jq program runs under a real jq, so what ships
    # decides the answer, not this file's guess at it.
    #
    # An unmodelled invocation exits non-zero: a check-runs read without
    # --paginate (it would silently truncate to one page of 30) and a commits
    # read without `--jq .sha` are refused.
    #
    # `gh release create` reuses a tag that already exists and never moves it
    # to --target (#35).
    #
    # "No such tag" is a 422, not a 404, read off the live API:
    #
    #   $ gh api "repos/Nitjsefnie/gh-widgets/commits/v99.99.99"
    #   gh: No commit found for SHA: v99.99.99 (HTTP 422)
    GH_STUB = r"""#!/bin/sh
jq_prog=""
paginate=no
prev=""
for arg in "$@"; do
  if [ "$prev" = "--jq" ]; then jq_prog="$arg"; fi
  if [ "$arg" = "--paginate" ]; then paginate=yes; fi
  prev="$arg"
done

if [ "$1" = "release" ]; then
  case "$2" in
    view)
      if [ -f release-exists ]; then exit 0; fi
      echo "release not found" >&2
      exit 1
      ;;
    create)
      echo "$*" >> create.log
      if [ ! -f tag-sha ]; then
        target=""
        while [ "$#" -gt 0 ]; do
          if [ "$1" = "--target" ]; then target="$2"; fi
          shift
        done
        if [ -f tag-wrong ]; then
          cat tag-wrong
        else
          printf '%s\n' "$target"
        fi > tag-sha
      fi
      exit 0
      ;;
  esac
  echo "unstubbed gh release $2" >&2
  exit 1
fi

if [ "$1" = "api" ]; then
  for arg in "$@"; do
    case "$arg" in
      */compare/*)
        echo "$arg" >> compare.log
        if [ "$paginate" != yes ]; then exit 1; fi
        window="${arg##*...}"
        if [ ! -f "window-$window" ]; then exit 1; fi
        cat "window-$window"
        exit 0
        ;;
      */check-runs)
        sha="${arg%/check-runs}"
        sha="${sha##*/}"
        runs_file=check-runs
        if [ -f "check-runs-$sha" ]; then runs_file="check-runs-$sha"; fi
        if [ "$paginate" != yes ]; then
          echo "unstubbed gh check-runs read: --paginate is missing" >&2
          exit 1
        fi
        polls_file=polls-remaining
        if [ -f "polls-remaining-$sha" ]; then polls_file="polls-remaining-$sha"; fi
        if [ -f "$polls_file" ]; then
          left="$(cat "$polls_file")"
          if [ "$left" -gt 0 ]; then
            left=$(( left - 1 ))
            printf '%s\n' "$left" > "$polls_file"
            if [ "$left" -eq 0 ] && [ -f "$runs_file-after" ]; then
              exec jq -r "$jq_prog" < "$runs_file-after"
            fi
          fi
        fi
        if [ -f "$runs_file" ]; then
          exec jq -r "$jq_prog" < "$runs_file"
        fi
        exit 0
        ;;
      repos/*/commits/*)
        if [ "$jq_prog" = ".parents[0].sha" ]; then
          echo "$arg" >> parent.log
          sha="${arg##*/}"
          if [ -f "parent-$sha" ]; then cat "parent-$sha"; exit 0; fi
          exit 1
        fi
        if [ "$jq_prog" != ".sha" ]; then
          echo "unstubbed gh commits read: --jq is '$jq_prog', wanted .sha" >&2
          exit 1
        fi
        # "Could not ask" and "asked, and there is no such ref" are two
        # different answers, and this is the distinction the whole
        # fail-open finding was about — so the stub can produce both.
        if [ -f resolve-error ]; then
          left=0
          if [ -f resolve-error-after ]; then
            left="$(cat resolve-error-after)"
          fi
          if [ "$left" -gt 0 ]; then
            printf '%s\n' "$(( left - 1 ))" > resolve-error-after
          else
            cat resolve-error >&2
            exit 1
          fi
        fi
        if [ -f tag-sha ]; then cat tag-sha; exit 0; fi
        echo "gh: No commit found for SHA: not-a-real-ref (HTTP 422)" >&2
        exit 1
        ;;
    esac
  done
fi
echo "unstubbed gh invocation: $*" >&2
exit 1
"""

    def setUp(self):
        # Not a `with`: subTest cases re-enter setUp to get a clean stub
        # world, and a cleanup stack is the only thing that survives that.
        # pylint: disable=consider-using-with
        self.tmp = _ghw_temp.tempdir(prefix="ghw-release-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "gh"
        stub.write_text(self.GH_STUB, encoding="utf-8")
        stub.chmod(0o755)
        self._window(self.SHA, self.OTHER_SHA, ["src/render.py"])

    @staticmethod
    def _job_block(text, job):
        lines = text.splitlines()
        start = next(index for index, line in enumerate(lines)
                     if line.rstrip() == f"  {job}:")
        body = []
        for line in lines[start + 1:]:
            if line.startswith("  ") and not line.startswith("   "):
                break
            body.append(line)
        return body

    @classmethod
    def _own_check_name(cls):
        # The check-runs API reports a job's own `name:` when it has one and
        # its job id otherwise (`analyze (python)`, `lint`); there is no
        # `workflow / job` form. Read from the workflow so a job rename
        # follows the tests.
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        step = "      - name: Wait for the other gates on this commit"
        # The job is found by the step inside it, so a second job added here is no mass failure.
        owners = [job for job in re.findall(
            r"(?m)^  ([A-Za-z_][A-Za-z0-9_-]*):$",
            text.split("\njobs:\n", 1)[-1])
            if step in "\n".join(cls._job_block(text, job))]
        if len(owners) != 1:
            raise AssertionError(
                f"{len(owners)} jobs in release.yml contain the wait step "
                f"({owners}); its own check run is not a single name")
        job = owners[0]
        job_block = "\n".join(cls._job_block(text, job))
        # A name override or a matrix would break the exact match callers need, so both are refused.
        override = re.search(r"(?m)^ {4}name:\s*(\S.*)$", job_block)
        if override:
            raise AssertionError(
                f"release.yml's job {job} renames itself to "
                f"{override.group(1)!r}; ${{{{ github.job }}}} would no "
                "longer be the name its check runs report")
        if re.search(r"(?m)^ {4,6}strategy:", job_block):
            raise AssertionError(
                f"release.yml's job {job} became a matrix, so its check runs "
                f"report as {job!r} (…) rather than {job!r} and the exact "
                "match in the wait step needs the decorated form too")
        return job

    def _env(self, **overrides):
        env = dict(os.environ)
        for name in ("POLL_INTERVAL_SECONDS", "WAIT_DEADLINE_SECONDS",
                     "GH_WIDGETS_WAIVE", "GITHUB_STEP_SUMMARY",
                     "GH_WIDGETS_SELF"):
            env.pop(name, None)
        env.update({
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "GH_TOKEN": "stub-token",
            "GH_WIDGETS_REPO": self.REPO,
            "GH_WIDGETS_SHA": self.SHA,
            "GH_WIDGETS_TAG": self.TAG,
            "GH_WIDGETS_WAIVE": "",
            "GITHUB_STEP_SUMMARY": str(self.root / "summary.md"),
            # What the workflow's `${{ github.job }}` renders to.
            "GH_WIDGETS_SELF": self._own_check_name(),
        })
        env.update(overrides)
        return env

    @classmethod
    def _run_block(cls, step_name, workflow=None):
        lines = ((workflow or (WORKFLOWS / "release.yml")).read_text(
            encoding="utf-8").splitlines())
        start = lines.index(f"      - name: {step_name}")
        run_line = next(index for index in range(start + 1, len(lines))
                        if lines[index].startswith("        run: |"))
        body = []
        for line in lines[run_line + 1:]:
            if line.startswith("      - "):
                break
            if line.startswith("          "):
                body.append(line[10:])
            elif not line.strip():
                body.append("")
            else:
                break
        block = "\n".join(body) + "\n"
        # bash cannot parse `${{ }}`.
        return block.replace("${{ github.repository }}", cls.REPO)

    def _execute(self, step_name, **overrides):
        # A wait loop that never ends is 45 minutes of CI: fail loudly, and
        # suppress the chained TimeoutExpired, whose argv is the whole block.
        # A tick must not skip poll 1 (#237).
        clock = self.root / "clock-tick.sh"
        clock.write_text(
            'trap \'case "$BASH_COMMAND" in missing=*) '
            'SECONDS=$(( SECONDS + 1 )); trap - DEBUG;; esac\' DEBUG\n',
            encoding="utf-8")
        overrides["BASH_ENV"] = str(clock)
        try:
            return subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c",
                 self._run_block(step_name)],
                cwd=self.root, env=self._env(**overrides),
                capture_output=True, text=True, check=False, timeout=120)
        except subprocess.TimeoutExpired:
            raise AssertionError(
                f"the {step_name!r} block never exited") from None

    @staticmethod
    def _check_runs(runs):
        return json.dumps({"check_runs": [
            {"name": name, "status": status, "conclusion": conclusion}
            for status, conclusion, name in runs]})

    def _write_runs(self, runs, **extra):
        (self.root / "check-runs").write_text(
            self._check_runs(runs), encoding="utf-8")
        for name, value in extra.items():
            (self.root / name).write_text(value, encoding="utf-8")

    def _window(self, sha, parent, paths):
        (self.root / f"parent-{sha}").write_text(parent, encoding="utf-8")
        (self.root / f"window-{sha}").write_text(json.dumps([{
            "status": "ahead", "files": [
                {"filename": path, "status": "modified"} for path in paths],
        }]), encoding="utf-8")

    def _without(self, *names):
        return [run for run in self.ALL_GREEN if run[2] not in names]

    def _summary(self):
        return (self.root / "summary.md").read_text(encoding="utf-8")

    def _created(self):
        log = self.root / "create.log"
        return log.read_text(encoding="utf-8") if log.exists() else None

    # Long enough that a step which should not wait does not, short enough that one which should give up does.
    NO_WAIT = {"POLL_INTERVAL_SECONDS": "1", "WAIT_DEADLINE_SECONDS": "3"}


class TestReleaseWorkflowGates(_ReleaseWorkflowFixture):
    """Issue #34 — the wait step must not release on a subset of the gates."""
    # pylint: disable=too-many-public-methods

    def _comment_share_tip(self, stacked=False):
        anchor = "2" * 40
        self._window(self.SHA, self.OTHER_SHA,
                     [".github/comment-share.json"])
        if stacked:
            self._window(self.OTHER_SHA, anchor,
                         [".github/comment-share.json"])
            (self.root / f"check-runs-{self.OTHER_SHA}").write_text(
                self._check_runs([]), encoding="utf-8")
        else:
            anchor = self.OTHER_SHA
        self._window(anchor, "3" * 40, ["src/render.py"])
        (self.root / f"check-runs-{anchor}").write_text(
            self._check_runs(self.ALL_GREEN), encoding="utf-8")
        runs = [(status, "skipped" if name.split(" ", maxsplit=1)[0] not in
                 ("aggregate", "gitleaks", "size-baseline") else conclusion, name)
                for status, conclusion, name in self.ALL_GREEN]
        self._write_runs(runs)
        return anchor

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_tip_uses_the_nearest_code_gates(self):
        for stacked in (False, True):
            with self.subTest(stacked=stacked):
                self.setUp()
                self._comment_share_tip(stacked)
                done = self._execute("Wait for the other gates on this commit",
                                     **self.NO_WAIT)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_tip_requires_its_unconditional_gates(self):
        for gate in ("aggregate", "gitleaks"):
            for state in ("missing", "pending", "skipped", "failure", "cancelled"):
                with self.subTest(gate=gate, state=state):
                    self.setUp()
                    self._comment_share_tip()
                    runs = self._without(gate)
                    if state != "missing":
                        runs.append(("in_progress" if state == "pending" else
                                     "completed", "" if state == "pending" else
                                     state, gate))
                    self._write_runs(runs)
                    done = self._execute(
                        "Wait for the other gates on this commit",
                        **self.NO_WAIT)
                    self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                    if state in ("missing", "pending"):
                        self.assertIn("Timed out", done.stderr)
                        self.assertIn("no check run" if state == "missing" else
                                      "still running", done.stdout)
                        if state == "missing":
                            self.assertIn(
                                f"no check run has reported yet for: {gate}",
                                done.stdout)
                        else:
                            self.assertIn(f"\t{gate}", done.stdout)
                    else:
                        self.assertIn("did not reach", done.stderr)
                        self.assertNotIn("Timed out", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_complete_comment_share_tip_needs_no_ancestor_checks(self):
        anchor = self._comment_share_tip()
        self._write_runs(self.ALL_GREEN)
        (self.root / f"check-runs-{anchor}").write_text(
            self._check_runs([]), encoding="utf-8")
        (self.root / f"parent-{anchor}").write_text("null", encoding="utf-8")
        (self.root / f"parent-{self.SHA}").write_text("null", encoding="utf-8")
        (self.root / f"window-{self.SHA}").write_text("null", encoding="utf-8")
        done = self._execute("Wait for the other gates on this commit",
                             **self.NO_WAIT)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn(f"Checking gates on {anchor}", done.stdout)
        self.assertFalse((self.root / "parent.log").exists())
        self.assertFalse((self.root / "compare.log").exists())

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_tip_cannot_inherit_an_empty_ancestor_manifest(self):
        anchor = self._comment_share_tip()
        (self.root / f"check-runs-{anchor}").write_text(
            self._check_runs([]), encoding="utf-8")
        done = self._execute("Wait for the other gates on this commit",
                             **self.NO_WAIT)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("never reported", done.stderr)
        self.assertIn("never reported a check run: lint", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_tolerance_preserves_failures_and_code_gate_rules(self):
        for location in ("tip", "anchor"):
            for conclusion in ("failure", "cancelled", "skipped", "missing"):
                with self.subTest(location=location, conclusion=conclusion):
                    self.setUp()
                    anchor = self._comment_share_tip(stacked=True)
                    runs = self._without("speed")
                    if conclusion != "missing":
                        runs += [("completed", conclusion, "speed")]
                    if location == "tip":
                        self._write_runs(runs)
                    else:
                        (self.root / f"check-runs-{anchor}").write_text(
                            self._check_runs(runs), encoding="utf-8")
                    done = self._execute(
                        "Wait for the other gates on this commit",
                        **self.NO_WAIT)
                    expected = 0 if location == "tip" and conclusion == "skipped" else 1
                    self.assertEqual(done.returncode, expected,
                                     done.stdout + done.stderr)
                    if conclusion == "missing":
                        self.assertIn("Timed out", done.stderr)
                        self.assertIn("no check run has reported yet for: speed",
                                      done.stdout)
                    elif expected:
                        self.assertIn("did not reach", done.stderr)
                        self.assertNotIn("Timed out", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_waits_for_the_code_ancestors_running_checks(self):
        anchor = self._comment_share_tip(stacked=True)
        (self.root / f"polls-remaining-{anchor}").write_text("2", encoding="utf-8")
        (self.root / f"check-runs-{anchor}").write_text(self._check_runs(
            [("in_progress", "", "speed")] + self._without("speed")),
            encoding="utf-8")
        (self.root / f"check-runs-{anchor}-after").write_text(
            self._check_runs(self.ALL_GREEN), encoding="utf-8")
        done = self._execute("Wait for the other gates on this commit",
                             **{**self.NO_WAIT, "WAIT_DEADLINE_SECONDS": "5"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("still running", done.stdout)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_tolerance_requires_an_exclusive_window(self):
        for paths in ([".github/comment-share.json", "src/render.py"],
                      [".github/ci-thresholds.json"],
                      ["gate/speed-baseline.json"]):
            with self.subTest(paths=paths):
                self.setUp()
                self._comment_share_tip()
                self._window(self.SHA, self.OTHER_SHA, paths)
                done = self._execute("Wait for the other gates on this commit",
                                     **self.NO_WAIT)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("did not reach", done.stderr)
                self.assertNotIn("Timed out", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_walk_refuses_unknown_windows(self):
        for location in (self.SHA, self.OTHER_SHA):
            for value in ("unavailable", "null", '[{"status":"ahead"}]',
                          '[{"status":"ahead","files":[{}]}]'):
                with self.subTest(location=location, value=value):
                    self.setUp()
                    self._comment_share_tip(stacked=True)
                    (self.root / f"check-runs-{self.OTHER_SHA}").write_text(
                        self._check_runs(self.ALL_GREEN), encoding="utf-8")
                    (self.root / f"window-{location}").write_text(
                        value, encoding="utf-8")
                    done = self._execute(
                        "Wait for the other gates on this commit",
                        **self.NO_WAIT)
                    self.assertNotEqual(done.returncode, 0,
                                        done.stdout + done.stderr)
                    self.assertRegex(done.stderr,
                                     r"parse error|Unknown landed window")

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "the gh stub runs jq")
    def test_comment_share_walk_refuses_an_unknown_first_parent(self):
        self._comment_share_tip(stacked=True)
        (self.root / f"parent-{self.OTHER_SHA}").write_text("null", encoding="utf-8")
        done = self._execute("Wait for the other gates on this commit",
                             **self.NO_WAIT)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Unknown first parent", done.stderr)
        self.assertNotIn("Timed out", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"),
                         "the gh stub runs the workflow's own --jq program, "
                         "which is how the workflow's own --jq program is "
                         "proven to be what reads these check runs")
    def test_every_manifest_gate_present_and_passing_releases(self):
        self._write_runs(self.ALL_GREEN)
        done = self._execute("Wait for the other gates on this commit")

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("expected gates: lint pyright speed pip-audit analyze "
                      "plan test report", done.stdout)
        self.assertIn("required gates: lint pyright speed pip-audit analyze "
                      "plan test report", done.stdout)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_all_green_gates_release_even_at_a_zero_deadline(self):
        self._write_runs(self.ALL_GREEN)
        done = self._execute("Wait for the other gates on this commit",
                             WAIT_DEADLINE_SECONDS="0")

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_failed_gate_is_refused_even_at_a_zero_deadline(self):
        self._write_runs([("completed", "failure", "speed")]
                         + self._without("speed"))
        done = self._execute("Wait for the other gates on this commit",
                             WAIT_DEADLINE_SECONDS="0")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("did not reach", done.stderr)
        self.assertNotIn("Timed out", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_decorated_check_run_name_still_matches_its_entry(self):
        # The manifest says `test`, the check runs `test (ubuntu-latest, 3.14, 1/1)`;
        # codeql's `analyze (python)` is the same shape, and a bare job id must match too.
        for entry, name in (("test", "test (ubuntu-latest, 3.14, 1/1)"),
                            ("test", "test"),
                            ("analyze", "analyze (python)"),
                            ("analyze", "analyze")):
            with self.subTest(entry=entry, check_run=name):
                self.setUp()
                # One leg per entry, so only the name under test differs.
                runs, replaced = [], False
                for run in self.ALL_GREEN:
                    if run[2].split(" ", maxsplit=1)[0] != entry:
                        runs.append(run)
                    elif not replaced:
                        runs.append(("completed", "success", name))
                        replaced = True
                self._write_runs(runs)
                done = self._execute(
                    "Wait for the other gates on this commit", **self.NO_WAIT)

                self.assertEqual(done.returncode, 0,
                                 done.stdout + done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_gate_that_never_reported_stops_the_release(self):
        # Five green gates and one that never registered must not release (#34).
        self._write_runs(self._without("speed"))
        done = self._execute("Wait for the other gates on this commit",
                             **self.NO_WAIT)

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("speed", done.stdout + done.stderr)
        self.assertIn("never reported", done.stderr)
        self.assertIn("never reported a check run: speed", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_still_running_gate_is_waited_for_until_it_passes(self):
        self._write_runs(
            [("in_progress", "", "test (ubuntu-latest, 3.14, 1/1)")]
            + self._without("test (ubuntu-latest, 3.14, 1/1)"),
            **{"polls-remaining": "2",
               "check-runs-after": self._check_runs(self.ALL_GREEN)})
        done = self._execute("Wait for the other gates on this commit",
                             **{**self.NO_WAIT, "WAIT_DEADLINE_SECONDS": "5"})

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("still running", done.stdout)
        self.assertIn("test (ubuntu-latest, 3.14, 1/1)", done.stdout)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_failed_or_cancelled_gate_stops_the_release(self):
        # Each is a COMPLETED run with a conclusion outside the acceptance set;
        # an in-flight run has none and is waited for (a separate case below).
        # A required gate and an incidental check are refused by different code
        # with different messages, so both are driven.
        for conclusion in ("failure", "cancelled", "timed_out",
                           "action_required", "startup_failure"):
            for check_run, message in (
                    ("speed", "did not reach"),
                    ("some-other-gate", "did not pass")):
                with self.subTest(check_run=check_run,
                                  conclusion=conclusion):
                    self.setUp()
                    self._write_runs(
                        [("completed", conclusion, check_run)]
                        + self._without("speed"))
                    done = self._execute(
                        "Wait for the other gates on this commit")
                    out = done.stdout + done.stderr

                    self.assertEqual(done.returncode, 1, out)
                    self.assertIn(message, done.stderr)
                    self.assertIn(conclusion, done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_required_gate_must_reach_success_and_an_incidental_check_may_not(self):
        # `skipped` on a required gate means it did not run (#34's hole one
        # level down); the wider set stays for checks the manifest does not name.
        for check_run, conclusion, expected in (
                ("speed", "success", 0),
                ("speed", "skipped", 1),
                ("speed", "neutral", 1),
                ("other-gate", "skipped", 0),
                ("other-gate", "neutral", 0)):
            with self.subTest(check_run=check_run, conclusion=conclusion):
                self.setUp()
                base = (self._without("speed")
                        if check_run in self.MANIFEST else self.ALL_GREEN)
                self._write_runs([("completed", conclusion, check_run)]
                                 + base)
                done = self._execute(
                    "Wait for the other gates on this commit")

                self.assertEqual(done.returncode, expected,
                                 done.stdout + done.stderr)
                if expected == 0:
                    self.assertIn("Every expected gate reported", done.stdout)
                else:
                    self.assertIn("did not reach", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_waived_gate_is_not_judged_at_all(self):
        # A waived gate leaves the required set, or waiving a broken one would
        # still refuse, and the PENDING count, or a slow one would hold the
        # release to the full deadline and fail it. Completed and running
        # statuses reach this by different code, so both are driven.
        for status, conclusion in (("completed", "failure"),
                                   ("completed", "skipped"),
                                   ("completed", "cancelled"),
                                   ("in_progress", ""),
                                   ("queued", ""),
                                   ("waiting", "")):
            with self.subTest(status=status, conclusion=conclusion):
                self.setUp()
                self._write_runs([(status, conclusion, "speed")]
                                 + self._without("speed"))
                done = self._execute(
                    "Wait for the other gates on this commit",
                    GH_WIDGETS_WAIVE="speed")

                self.assertEqual(done.returncode, 0,
                                 done.stdout + done.stderr)
                self.assertNotIn("Timed out", done.stdout + done.stderr)
                self.assertIn("WAIVED: speed", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_red_matrix_leg_refuses_and_every_red_leg_is_named(self):
        # `test` is six legs under one manifest entry, and the naming fixtures
        # above collapse an entry to one name, so only this case catches a
        # gate that judges the first leg alone. Two red legs, so a scan that
        # names only the first bad one is caught too.
        red = ("test (ubuntu-latest, 3.14, 1/1)", "test (windows-latest, 3.15, 1/1)")
        runs = [("completed", "failure", name) for name in red] + [
            (status, conclusion, name)
            for status, conclusion, name in self.ALL_GREEN
            if name not in red]
        self._write_runs(runs)
        done = self._execute("Wait for the other gates on this commit")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        for name in red:
            self.assertIn(name, done.stderr)
        self.assertNotIn("test (macos-latest, 3.14, 1/1)", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_gate_that_has_not_started_is_waited_for_not_refused(self):
        # queued/waiting/pending/requested carry no conclusion; reading that as
        # a failure would turn every wait into a red release, as mutating
        # either `$1 == "completed"` guard to `$1 != "in_progress"` would.
        # A REQUIRED gate and an INCIDENTAL check are judged by different code
        # (only the incidental one goes through the bad-scan), so both are driven.
        for status in ("queued", "waiting", "pending", "requested",
                       "waiting_for_deployment"):
            for queued, runs in (
                    ("speed", [(status, "", run[2]) if run[2] == "speed"
                               else run for run in self.ALL_GREEN]),
                    ("other-gate", [(status, "", "other-gate")]
                     + self.ALL_GREEN)):
                with self.subTest(status=status, check_run=queued):
                    self.setUp()
                    self._write_runs(runs)
                    done = self._execute(
                        "Wait for the other gates on this commit",
                        **self.NO_WAIT)
                    out = done.stdout + done.stderr

                    self.assertEqual(done.returncode, 1, out)
                    self.assertIn("Timed out", out)
                    self.assertIn("still running", done.stdout)
                    self.assertIn(f"\t{queued}", done.stdout)
                    self.assertNotIn("did not pass", out)
                    self.assertNotIn("did not reach", out)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_this_jobs_own_check_run_is_never_waited_on(self):
        # Matched against the name GitHub reports for this job, which `_own_check_name` reads.
        own = self._own_check_name()
        self._write_runs([("in_progress", "", own)] + self.ALL_GREEN)
        done = self._execute("Wait for the other gates on this commit",
                             **self.NO_WAIT)

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn(own, done.stdout)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_check_sharing_this_jobs_name_prefix_is_not_excluded(self):
        # Issue #79: the exclusion was `startswith("release")`, so a gate named
        # `release-notes-lint` left the evidence and the release shipped past
        # it. Only this job's own check run is excluded, matched exactly; a
        # red one is refused and a running one waited for.
        own = self._own_check_name()
        # Bare prefix, decorated form, and the matrix form of the job's own
        # name (this job is not a matrix): the same dropped-gate bug one delimiter down.
        for other in (f"{own}-notes-lint", f"{own}-notes-lint (lint)",
                      f"{own} (waived)"):
            with self.subTest(check_run=other):
                self.setUp()
                self._write_runs([("completed", "failure", other)]
                                 + self.ALL_GREEN)
                done = self._execute("Wait for the other gates on this commit")

                self.assertEqual(done.returncode, 1,
                                 done.stdout + done.stderr)
                self.assertIn("did not pass", done.stderr)
                self.assertIn(other, done.stderr)

                self.setUp()
                self._write_runs([("in_progress", "", other)]
                                 + self.ALL_GREEN)
                done = self._execute("Wait for the other gates on this commit",
                                     **self.NO_WAIT)
                out = done.stdout + done.stderr

                self.assertEqual(done.returncode, 1, out)
                self.assertIn("still running", done.stdout)
                self.assertNotIn("did not pass", out)
                self.assertNotIn("did not reach", out)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_waive_removes_exactly_the_named_gate(self):
        cases = [
            # (waive input, gates still missing a check run, returncode)
            ("speed", (), 0),
            ("speed,test", (), 0),
            ("speed, test", (), 0),
            # A name that is not in the manifest waives nothing at all.
            ("speed, lint-docs", (), 0),
            # Waiving speed must not also waive lint.
            ("speed", ("lint",), 1),
            ("speed, lint-docs", ("lint",), 1),
            ("lint-docs", ("speed",), 1),
        ]
        for waive, missing, expected in cases:
            with self.subTest(waive=waive, missing=missing):
                self.setUp()
                self._write_runs(self._without("speed", *missing))
                done = self._execute(
                    "Wait for the other gates on this commit",
                    GH_WIDGETS_WAIVE=waive, **self.NO_WAIT)
                out = done.stdout + done.stderr

                self.assertEqual(done.returncode, expected, out)
                for name in missing:
                    self.assertIn(name, out)
                    self.assertNotIn(f"WAIVED: {name}", out)
                    self.assertIn(f"never reported a check run: {name}",
                                  done.stderr)
                requested = [word.strip() for word in waive.split(",")]
                required_line = next(
                    line for line in done.stdout.splitlines()
                    if line.startswith("required gates: "))
                self.assertEqual(
                    required_line.removeprefix("required gates: ").split(),
                    [name for name in self.MANIFEST
                     if name not in requested])
                if not missing:
                    self.assertIn("Waived gates", self._summary())
                    for name in self.MANIFEST:
                        if name in requested:
                            self.assertIn(name, self._summary())
                    self.assertNotIn("lint-docs", self._summary())

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_giving_up_names_the_gate_that_never_reported(self):
        self._write_runs(
            [("in_progress", "", "test (ubuntu-latest, 3.14, 1/1)")]
            + self._without("speed", "test (ubuntu-latest, 3.14, 1/1)"),
            **{"polls-remaining": "1"})
        done = self._execute("Wait for the other gates on this commit",
                             **self.NO_WAIT)

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Timed out", done.stderr)
        self.assertIn("speed", done.stderr)

    @requires_bash
    @unittest.skipUnless(shutil.which("jq"), "see above")
    def test_a_prefix_collision_does_not_satisfy_a_manifest_entry(self):
        # `lint` must not be satisfied by `lint-docs`: the missing-gate bug one delimiter down.
        self._write_runs(
            [("completed", "success", "lint-docs")]
            + self._without("lint"))
        done = self._execute("Wait for the other gates on this commit",
                             **self.NO_WAIT)

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("never reported a check run: lint", done.stderr)

    def test_the_repository_slug_is_the_real_remote(self):
        # A nonexistent org in this string would be inert (the stub matches
        # `repos/*/commits/*`), so only this literal catches a drift back to one.
        self.assertEqual(self.REPO, "Nitjsefnie/gh-widgets")

    def test_waive_is_a_dispatch_input_a_push_cannot_set(self):
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        self.assertRegex(
            text,
            r"workflow_dispatch:\n    inputs:\n(?:.*\n)*?      waive:\n"
            r"        description: [^\n]*\n        required: false\n"
            r"        type: string\n        default: ''\n")
        self.assertRegex(
            text,
            r"  push:\n    branches: \[main\]\n    paths:\n"
            r"      - 'VERSION'\n  workflow_dispatch:")
        self.assertIn("GH_WIDGETS_WAIVE: ${{ inputs.waive }}", text)

    def test_manifest_names_the_workflows_a_version_push_schedules(self):
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        entries = re.findall(r"^ {12}([a-z][a-z-]*)\s+# (\S+\.yml), job "
                             r"`([a-z][a-z-]*)`(?: \([^)]*\))?$", text,
                             re.MULTILINE)
        self.assertEqual([name for name, _, _ in entries], self.MANIFEST)

        # Deliberately NOT in the manifest: the workflows a VERSION push does
        # not schedule, the tighten-only comment-share push, and this one,
        # which cannot wait on itself.
        excluded = {"claim.yml", "pr-gate.yml", "codeql.yml",
                    "targeted-blame-audit.yml", "gitfame-pool-probe.yml",
                    "gitfame-resync-memory.yml", "release.yml",
                    "scorecard.yml", "test-ratchet-comment.yml",
                    "ratchet-push.yml", "comment-share.yml", "pin-guard.yml"}

        for name, workflow_file, job in entries:
            with self.subTest(gate=name):
                text_wf = (WORKFLOWS / workflow_file).read_text(
                    encoding="utf-8")
                self.assertIn(f"\n  {job}:\n", text_wf,
                              f"{workflow_file} has no job {job}")
                # A renamed job reports under the new name, so the manifest
                # entry must be a prefix of it or the release waits out the deadline.
                job_block = self._job_block(text_wf, job)
                # The job's own `name:` key, at four spaces; a step's and an artifact's are deeper.
                override = next((match.group(1) for line in job_block
                                 if (match := re.match(r"^ {4}name:\s*(\S.*)$",
                                                       line))), None)
                if override:
                    # `${{ matrix.x }}` renders to a value, so the part before it must match.
                    rendered = override.split("${{")[0].strip()
                    self.assertTrue(
                        rendered == name or rendered.startswith(f"{name} ("),
                        f"{workflow_file}: job {job} renames itself to "
                        f"{rendered!r}, which manifest entry {name!r} "
                        f"would never match")
                push = self._push_block(text_wf)
                self.assertRegex(text_wf, r"(?m)^  push:\s*$",
                                 f"{workflow_file} has no push trigger")
                # A paths-ignore that omits VERSION makes the workflow fire on a
                # VERSION push, and so does an unfiltered push; neither may have an allow-list.
                self.assertNotIn("paths:", "\n".join(push))
                self.assertNotIn("VERSION", "\n".join(push))

        for workflow_file in excluded - {"release.yml", "comment-share.yml"}:
            with self.subTest(excluded=workflow_file):
                path = WORKFLOWS / workflow_file
                self.assertTrue(path.is_file(), f"missing excluded {workflow_file}")
                text_wf = path.read_text(encoding="utf-8")
                self.assertEqual(self._push_block(text_wf), [],
                                 f"{workflow_file} gained a push trigger")
                self.assertEqual(self._pull_request_block(text_wf), [],
                                 f"{workflow_file} gained a pull_request trigger")
        # Every workflow is a manifest entry or a named exclusion, so a new
        # push-triggered gate cannot be invisible to both (#34's failure mode).
        self.assertEqual(
            {path.name for path in WORKFLOWS.glob("*.yml")},
            {workflow_file for _, workflow_file, _ in entries} | excluded,
            "a workflow is neither a manifest entry nor a named exclusion; "
            "add it to release.yml's manifest or to `excluded` here, "
            "deliberately")

    def test_the_shipped_wait_budget_is_the_documented_one(self):
        # Every executing test overrides both, so nothing else pins production's
        # wait; a 5-minute deadline would fail every real release when `speed` is slow.
        block = self._run_block("Wait for the other gates on this commit")
        self.assertIn(": \"${POLL_INTERVAL_SECONDS:=20}\"", block)
        self.assertIn(": \"${WAIT_DEADLINE_SECONDS:=$(( 45 * 60 ))}\"", block)

    def test_no_dispatch_input_is_inlined_into_a_run_block(self):
        # `${{ inputs.waive }}` inside a run: is a script-injection vector
        # (dispatch inputs are attacker-supplied); inputs reach the shell through `env:`.
        for step in ("Refuse to re-release an existing tag",
                     "Wait for the other gates on this commit",
                     "Create the release"):
            with self.subTest(step=step):
                self.assertNotIn("inputs.", self._run_block(step))

    def test_the_self_exclusion_names_the_job_instead_of_a_prefix(self):
        # Issue #79's fix as text: the excluded name comes from the workflow
        # context, so no second literal can drift and no gate sharing a prefix is dropped.
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        own = self._own_check_name()
        block = self._run_block("Wait for the other gates on this commit")

        self.assertIn("GH_WIDGETS_SELF: ${{ github.job }}", text)
        self.assertIn('-v self="$GH_WIDGETS_SELF"', block)
        self.assertNotIn(f'self="{own}"', block)
        # A hard-coded literal beside the real one would satisfy every other
        # assertion while pinning the name again.
        self.assertNotIn("select(", block)
        # Spelled out, not derived from `own`: `startswith("release")` was the bug.
        self.assertNotIn("startswith", block)

    @staticmethod
    def _push_block(text):
        lines = text.splitlines()
        start = next(index for index, line in enumerate(lines)
                     if line.startswith("on:"))
        body = []
        for line in lines[start + 1:]:
            if line.strip() and not line[0].isspace():
                break
            body.append(line)
        block, inside = [], False
        for line in body:
            if line.startswith("  ") and not line.startswith("   "):
                inside = line.rstrip() == "  push:"
                continue
            if inside and line.strip():
                block.append(line)
        return block

    @staticmethod
    def _pull_request_block(text):
        lines = text.splitlines()
        start = next(index for index, line in enumerate(lines)
                     if line.startswith("on:"))
        body = []
        for line in lines[start + 1:]:
            if line.strip() and not line[0].isspace():
                break
            body.append(line)
        block, inside = [], False
        for line in body:
            if line.startswith("  ") and not line.startswith("   "):
                inside = line.rstrip() == "  pull_request:"
                continue
            if inside and line.strip():
                block.append(line)
        return block


class TestReleaseWorkflowTagGuards(_ReleaseWorkflowFixture):
    """Issue #35 — a tag that already exists must never be published over."""

    @requires_bash
    def test_a_free_tag_passes(self):
        done = self._execute("Refuse to re-release an existing tag")

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"{self.TAG} is free", done.stdout)

    @requires_bash
    def test_an_existing_release_is_refused(self):
        (self.root / "release-exists").write_text("", encoding="utf-8")
        done = self._execute("Refuse to re-release an existing tag")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("already exists", done.stderr)

    @requires_bash
    def test_a_tag_pointing_elsewhere_is_refused(self):
        (self.root / "tag-sha").write_text(self.OTHER_SHA + "\n",
                                           encoding="utf-8")
        done = self._execute("Refuse to re-release an existing tag")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(self.OTHER_SHA, done.stderr)
        self.assertIn(self.SHA, done.stderr)
        self.assertIn("tag-protection", done.stderr)

    @requires_bash
    def test_a_tag_already_at_this_sha_is_the_rerun_case(self):
        (self.root / "tag-sha").write_text(self.SHA + "\n", encoding="utf-8")
        done = self._execute("Refuse to re-release an existing tag")

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("rerun after a partial failure", done.stdout)

    @requires_bash
    def test_publish_refuses_a_tag_that_moved_while_it_waited(self):
        (self.root / "tag-sha").write_text(self.OTHER_SHA + "\n",
                                           encoding="utf-8")
        done = self._execute("Create the release")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(self.OTHER_SHA, done.stderr)
        self.assertIsNone(self._created(), "the release was cut anyway")

    @requires_bash
    def test_publish_cuts_the_release_at_this_sha(self):
        done = self._execute("Create the release")

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self._created(),
                         f"release create {self.TAG} --target {self.SHA} "
                         f"--title {self.TAG} --generate-notes\n")
        self.assertEqual((self.root / "tag-sha").read_text(encoding="utf-8"),
                         self.SHA + "\n")
        self.assertIn("Released", done.stdout)

    @requires_bash
    def test_publish_fails_loudly_when_the_tag_resolved_elsewhere(self):
        # The race the post-create assertion catches: gh ignored --target because the tag already existed.
        (self.root / "tag-wrong").write_text(self.OTHER_SHA + "\n",
                                             encoding="utf-8")
        done = self._execute("Create the release")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(self.OTHER_SHA, done.stderr)
        self.assertIn("wrong commit", done.stderr)

    @requires_bash
    def test_the_guard_refuses_when_it_cannot_ask_about_the_tag(self):
        # A stale tag is on the remote and the API is failing; reading that
        # as "free" is #35 live, so the guard must refuse rather than guess.
        (self.root / "tag-sha").write_text(self.OTHER_SHA + "\n",
                                           encoding="utf-8")
        (self.root / "resolve-error").write_text(
            "gh: HTTP 500 (https://api.github.com/repos/x/y/commits/z)\n",
            encoding="utf-8")
        done = self._execute("Refuse to re-release an existing tag")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Could not resolve", done.stderr)
        self.assertIn("500", done.stderr)
        self.assertNotIn("is free", done.stdout)

    @requires_bash
    def test_publish_refuses_when_the_tag_read_fails_outright(self):
        # Only the re-read fails, so this run has no evidence the release is
        # bad and must not tell anyone to delete it.
        self._write_runs([], **{"resolve-error": "gh: HTTP 500 (oops)\n",
                                "resolve-error-after": "1\n"})
        done = self._execute("Create the release")

        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Could not re-resolve", done.stderr)
        self.assertNotIn("delete it by hand", done.stderr)
        self.assertNotIn("wrong commit", done.stderr)
        self.assertIsNotNone(self._created(), "the release was never cut")
        self.assertIn(f"--target {self.SHA}", self._created() or "")
        self.assertEqual((self.root / "tag-sha").read_text(encoding="utf-8"),
                         self.SHA + "\n")

    def test_tag_guards_are_identical_in_both_steps(self):
        # The publish step repeats the guard verbatim, and a drifted copy is
        # worse than none; the refusal messages differ on purpose, so the
        # comparison stops at the shared `if`.
        def guard(step_name):
            lines = self._run_block(step_name).splitlines()
            start = next(index for index, line in enumerate(lines)
                         if line.startswith('existing="$(gh api'))
            end = next(index for index, line in enumerate(lines)
                       if line.startswith('if [ -n "$existing" ]'))
            return lines[start:end + 1]

        self.assertEqual(guard("Refuse to re-release an existing tag"),
                         guard("Create the release"))
        self.assertIn(
            'gh api "repos/$GH_WIDGETS_REPO/commits/$GH_WIDGETS_TAG" --jq .sha',
            guard("Create the release")[0])


if __name__ == "__main__":
    unittest.main()
