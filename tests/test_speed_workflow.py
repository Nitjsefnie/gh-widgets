"""Runs each tests.yml speed-job step's `run:` body, since text assertions cannot fail on a wrong-root path."""
import contextlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
import xml.etree.ElementTree as ET


from scripts.bench.bench_platform import REQUIRES_BENCH, REQUIRES_POSIX_SHELL
from scripts.ci.speed_workflow_steps import WORKFLOWS, StepRunner
from tests._ghw_git import _config
from tests.test_e2e_bench import REQUIRES_STATEMENT
from tests import _ghw_temp
REPO_ROOT = Path(__file__).resolve().parents[1]
STEP_EXEC_SENTINEL = "GHW_SPEED_UNIT_STEP_EXEC_ACTIVE"


def _arm_step_exec_env(env):
    # A full copy of the repository in head/ would make the inner discover re-run
    # the step-exec tests recursively; fail loudly instead.
    if STEP_EXEC_SENTINEL in os.environ:
        raise AssertionError(
            "step-exec cascade guard tripped: "
            f"{STEP_EXEC_SENTINEL} is already set; the measured unit-suite "
            "discover re-entered this step-exec control")
    env[STEP_EXEC_SENTINEL] = "1"


def envelope(value, samples=6):
    # An observed range: a single stored value covering a 33-49% spread would need a
    # tolerance above 1.0, a gate that cannot fire.
    return {"min": round(value * 0.8, 6), "max": value, "n": samples}


class TestSpeedWorkflowRendererGate(unittest.TestCase):
    """Synthetic and offline: the instrument comes from `metric=`, not the test kernel."""

    # pylint: disable=too-many-public-methods
    steps = StepRunner()

    workflow = WORKFLOWS / "tests.yml"

    UNIT_NODE = "counter::unit-suite"
    # These names are the baseline's keys and must match the tests.yml speed job.
    UNIT_POPULATION = "unit-suite"
    RENDERER_POPULATION = "renderer-workloads"
    UNIT_METRIC = "cpu_time"
    RENDERER_METRIC = "cpu_time_ratio"
    WORKLOADS = (("bench.render", 1000.0, 2.0),
                 ("bench.render-impact", 200.0, 1.0),
                 ("bench.render-responsiveness", 50.0, 0.5))
    # The digest is over the set, so only a stable membership matters.
    POPULATION = ["test_alpha.TestOne.test_a", "test_beta.TestTwo.test_b"]

    @staticmethod
    def _run_block(step_name):
        lines = StepRunner.job_lines()
        step_line = f"      - name: {step_name}"
        start = lines.index(step_line)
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
        return "\n".join(body) + "\n"

    @staticmethod
    def _write_report(path, classname, cases, metric, wall=None):
        """One <testsuite> whose `time` is the COUNTER, not seconds."""
        path.parent.mkdir(parents=True, exist_ok=True)
        suite = ET.Element("testsuite", {
            "name": "fixture",
            "tests": str(len(cases)),
            "failures": "0",
            "errors": "0",
            "skipped": "0",
            "time": str(sum(value for _, value in cases)),
            "gh-metric": metric,
        })
        for name, value in cases:
            ET.SubElement(suite, "testcase", {
                "classname": classname,
                "name": name,
                "time": str(value),
                "gh-wall": str((wall or {}).get(name, value)),
            })
        ET.ElementTree(suite).write(path, encoding="utf-8",
                                    xml_declaration=True)

    def _install_counter(self, head):
        path = head / "scripts" / "ci" / "counter.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / "scripts" / "ci" / "counter.py", path)
        spec = importlib.util.spec_from_file_location("ghw_counter_gate_test",
                                                      path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["ghw_counter_gate_test"] = module
        spec.loader.exec_module(module)
        return module

    def _write_tree(self, root, unit_counter=10.0, workload_counter=None,
                    omit_renderer=None, metric=RENDERER_METRIC, wall=None,
                    baseline=True, population=True, tolerance=0.25,
                    unit_metric=UNIT_METRIC):
        head = root / "head"
        (head / "gate").mkdir(parents=True, exist_ok=True)
        for relative in ("scripts/ci/compare_counters.py",
                         "scripts/ci/counter.py",
                         "scripts/ci/baseline.py",
                         "scripts/bench/e2e_bench.py"):
            self._install(head, REPO_ROOT / relative)
        self._install_counter(head)
        reports = root / "reports"          # == $GH_WIDGETS_REPORTS, outside
        self._write_reports(reports, unit_counter, workload_counter,
                            omit_renderer, metric, wall, unit_metric)
        if population:
            (reports / "unit-population.txt").write_text(
                "\n".join(sorted(self.POPULATION)) + "\n", encoding="utf-8")
        self._write_workload_population(root)
        if baseline:
            self._write_baseline(root, metric=metric, tolerance=tolerance,
                                 wall=wall, population=population,
                                 unit_metric=unit_metric)
        return head

    def _write_reports(self, reports, unit_counter, workload_counter,
                       omit_renderer, metric, wall, unit_metric=UNIT_METRIC):
        # omit_renderer drops one workload: the gate must catch one fewer shipped
        # renderer being measured.
        counts = workload_counter or {}
        cases = [(name, counts.get(name, value))
                 for name, value, _ in self.WORKLOADS
                 if name != omit_renderer]
        walls = wall or {name: seconds for name, _, seconds in self.WORKLOADS
                         if name != omit_renderer}
        unit_wall = walls.get("unit-suite", 5.0)
        for round_number in (1, 2):
            # A document-wide `metric` could not serve two instruments.
            self._write_report(reports / f"unit-{round_number}.xml", "counter",
                               [("unit-suite", unit_counter)], unit_metric,
                               {"unit-suite": unit_wall})
            self._write_report(reports / f"bench-head-{round_number}.xml",
                               "e2e", cases, metric, walls)

    def _write_workload_population(self, root):
        # From the installed harness, as the workflow does: hand-written names would
        # leave a stale id after a workload is retired, and the comparator refuses it.
        harness = root / "head" / "scripts" / "bench" / "e2e_bench.py"
        listing = subprocess.run([sys.executable, str(harness),
                                  "--list-workloads"],
                                 capture_output=True, text=True, check=True)
        target = root / "reports" / "renderer-population.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(listing.stdout, encoding="utf-8")

    def _ratchet_commit(self, checkout, message, push=False):
        git = ["git", "-C", str(checkout)]
        for args in (["config", "user.email", "bench@example.invalid"],
                     ["config", "user.name", "bench"]):
            subprocess.run(git + args, check=True)
        subprocess.run(git + ["add", "gate/speed-baseline.json",
                              "scripts/ci/compare_counters.py",
                              "scripts/ci/counter.py",
                              "scripts/ci/baseline.py",
                              "scripts/bench/e2e_bench.py"], check=True)
        subprocess.run(git + ["commit", "-qm", message], check=True)
        if push:
            subprocess.run(git + ["push", "-q", "origin",
                                  "HEAD:refs/heads/main"], check=True)
        return git

    def _rederive_renderer_population(self, root):
        counter = self._install_counter(root / "head")
        listing = subprocess.run(
            [sys.executable, str(root / "head" / "scripts" / "bench" /
                                 "e2e_bench.py"), "--list-workloads"],
            capture_output=True, text=True, check=True).stdout.split()
        path = root / "head" / "gate/speed-baseline.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["populations"][self.RENDERER_POPULATION]["population"] = \
            counter.population_digest(listing)
        path.write_text(json.dumps(document, indent=2), encoding="utf-8")

    @staticmethod
    def _install(head, source):
        destination = head / source.relative_to(REPO_ROOT)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        return destination

    def _write_baseline(self, root, metric=RENDERER_METRIC, tolerance=0.25,
                        wall=None, population=True,
                        unit_metric=UNIT_METRIC, unit_tolerance=0.25,
                        unit_wall=None):
        counter = self._install_counter(root / "head")
        digest = counter.population_digest(self.POPULATION)
        workloads = {f"e2e::{name}": envelope(value)
                     for name, value, _ in self.WORKLOADS}
        unit_walls = ({self.UNIT_NODE: envelope(5.0)}
                      if unit_wall is None else unit_wall)
        document = {
            "schema": 4,
            "basis": "fixture baseline for the workflow tests",
            "cell": "ubuntu-latest / 3.15",
            "measured_commit": "0" * 40,
            "measured_at": "2026-10-01T00:00:00Z",
            "populations": {
                self.UNIT_POPULATION: {
                    "metric": unit_metric,
                    "tolerance": unit_tolerance,
                    "population": digest if population else "0" * 64,
                    "entries": {self.UNIT_NODE: envelope(10.0)},
                    "wall": unit_walls,
                },
                self.RENDERER_POPULATION: {
                    "metric": metric,
                    "tolerance": tolerance,
                    # Digest over the workload node ids, which the closed-set
                    # check already guards.
                    "population": counter.population_digest(
                        [f"e2e::{name}" for name, _, _ in self.WORKLOADS]),
                    "entries": workloads,
                    "wall": ({name: envelope(seconds, samples=3)
                              for name, seconds in wall.items()}
                             if wall else {}),
                },
            },
        }
        # Inside the checkout, where the job puts repository files.
        (root / "head" / "gate/speed-baseline.json").write_text(
            json.dumps(document, indent=2), encoding="utf-8")
        return document

    def _execute_compare(self, root, allowed_removals="", env_extra=None,
                         block=None):
        # Merged job+step env and working-directory as cwd, so a path that leaves the
        # checkout fails here rather than on a dispatch.
        declared, working_dir, step_block = self.steps.step_run("Compare")
        env = self.steps.env_for(
            declared, root,
            GH_WIDGETS_ALLOWED_WORKLOAD_REMOVALS=allowed_removals,
            **(env_extra or {}))
        completed = self.steps.bash(block or step_block, root, working_dir, env)
        summary = root / "summary.md"
        return completed, (summary.read_text(encoding="utf-8")
                           if summary.is_file() else "")

    def _temp_root(self, prefix):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        return Path(stack.enter_context(
            _ghw_temp.tempdir(prefix=prefix)))

    def _run_with_tree(self, prefix, **tree):
        root = self._temp_root(prefix)
        self._write_tree(root, **tree)
        return root

    def _execute_probe(self, root):
        declared, working_dir, block = self.steps.step_run(
            "Probe the counter instrument")
        completed = self.steps.bash(block, root, working_dir,
                                    self.steps.env_for(declared, root))
        return completed, (root / "output.txt").read_text(encoding="utf-8")

    @REQUIRES_BENCH
    def test_probe_records_the_instrument_and_the_kernel_settings(self):
        # One instrument, so the step chooses nothing; it records which instrument
        # the gate counts and that the CPU-side alternatives were measured.
        root = self._run_with_tree("ghw-speed-probe-")
        completed, output = self._execute_probe(root)

        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        self.assertIn("metric=statement_count", output)
        self.assertIn("metric_reason=", output)
        self.assertIn("perf_event_paranoid=", output)
        self.assertIn("ptrace_scope=", output)

    def test_both_measurement_steps_pin_the_instrument(self):
        # Pinned, not inherited, so the workflow shows each population's instrument.
        self.assertEqual(
            self.steps.step_run("Measure the unit suite")[0]
            ["GH_WIDGETS_GH_COUNTER_METRIC"], "statement_count")
        renderer_env = self.steps.step_run("Run renderer workloads")[0]
        self.assertEqual(renderer_env["GH_WIDGETS_GH_COUNTER_METRIC"],
                         "statement_count")
        self.assertNotIn("GH_WIDGETS_OBSERVE_RENDERER_RATIO", renderer_env)

    def test_the_unit_suite_step_carries_no_retired_flag(self):
        # The retired flag would ask measure() for a foreign label.
        _env, _wd, block = self.steps.step_run("Measure the unit suite")
        self.assertNotIn("--calibrated", block)
        self.assertIn("-- python3 -m unittest discover", block)

    def _edit_harness(self, root, old, new):
        harness = root / "head" / "scripts" / "bench" / "e2e_bench.py"
        source = harness.read_text(encoding="utf-8")
        self.assertIn(old, source)
        harness.write_text(source.replace(old, new), encoding="utf-8")

    @REQUIRES_BENCH
    def test_a_population_measured_under_another_instrument_refuses(self):
        # Guards the next instrument: a count under one instrument compared with a
        # baseline under another reads as a speedup or regression and is neither.
        root = self._run_with_tree("ghw-speed-metric-mismatch-")
        for round_number in (1, 2):
            self._write_report(
                root / "reports" / f"bench-head-{round_number}.xml", "e2e",
                [(name, value) for name, value, _ in self.WORKLOADS],
                "syscalls")
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertIn("COULD NOT COMPARE", summary)
        self.assertIn("metric mismatch", summary)
        self.assertIn("cpu_time", summary)
        self.assertIn("syscalls", summary)

    @REQUIRES_BENCH
    def test_a_different_collected_population_refuses(self):
        root = self._run_with_tree("ghw-speed-population-mismatch-")
        (root / "reports" / "unit-population.txt").write_text(
            "test_newly_added.TestThing.test_new\n", encoding="utf-8")
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertIn("different unit suite", summary)
        self.assertIn("Re-derive the baseline", summary)

    @REQUIRES_BENCH
    def test_missing_baseline_exits_zero_with_the_measured_values(self):
        root = self._run_with_tree("ghw-speed-no-baseline-", baseline=False)
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        # A green gate with an empty summary is the defect; the measured counters
        # must be in it.
        self.assertIn("No baseline to compare against", summary)
        self.assertIn(self.UNIT_NODE, summary)
        self.assertIn("cpu_time", summary)

    @REQUIRES_BENCH
    def test_a_counter_above_tolerance_is_red_and_one_below_is_green(self):
        # +26% is inside the 30% total budget but outside the unit population's 25%
        # tolerance: the per-entry ratchet is not the total restated.
        over = self._run_with_tree("ghw-speed-over-tolerance-",
                                   unit_counter=12.6)
        completed, summary = self._execute_compare(over)
        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertIn("down-only tolerance", completed.stderr)
        self.assertIn("past the down-only tolerance", summary)
        self.assertIn("within budget", summary)

        under = self._run_with_tree("ghw-speed-under-tolerance-",
                                    unit_counter=11.0)
        completed, summary = self._execute_compare(under)
        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        self.assertIn("within budget", summary)
        self.assertNotIn("down-only tolerance", summary)

    @REQUIRES_BENCH
    def test_the_smoke_gate_fires_on_a_gross_outlier_without_a_number(self):
        # The bound is the recorded wall MAXIMUM times the factor. The baseline
        # recorded 5 s and this run 600 s: the smoke gate is a cliff detector that
        # reports a verdict, not a number.
        root = self._run_with_tree("ghw-speed-smoke-", baseline=False,
                                   wall={"unit-suite": 600.0})
        # Keyed by node id, shaped as an envelope, in the population that measured it.
        self._write_baseline(root, unit_wall={self.UNIT_NODE: envelope(5.0)})
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertIn("SMOKE FAIL", summary)
        self.assertIn(self.UNIT_NODE, summary)
        # 600 is the fixture's wall seconds.
        self.assertNotIn("600", summary)
        self.assertIn("Elapsed time is not reported", summary)

    def test_the_baseline_ratchet_refuses_a_raised_entry_and_allows_a_lower(self):
        root = self._temp_root("ghw-speed-ratchet-")
        self._write_tree(root, baseline=True)
        comparator = root / "head" / "scripts" / "ci" / "compare_counters.py"
        target = root / "head" / "gate/speed-baseline.json"

        def run(old_render_entries):
            document = json.loads(target.read_text(encoding="utf-8"))
            document["populations"][self.RENDERER_POPULATION]["entries"] = \
                old_render_entries
            old = root / "old.json"
            old.write_text(json.dumps(document), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(comparator),
                 "--ratchet-baselines", str(old), str(target)],
                capture_output=True, text=True, check=False)

        current = {f"e2e::{name}": envelope(value)
                   for name, value, _ in self.WORKLOADS}

        # The merge base recorded 800 and the head records 1200.
        raised = run({**current,
                      "e2e::bench.render": envelope(800.0)})
        self.assertEqual(raised.returncode, 1, raised.stdout + raised.stderr)
        self.assertIn("went UP", raised.stderr)
        self.assertIn("e2e::bench.render", raised.stderr)
        self.assertIn(self.RENDERER_POPULATION, raised.stderr)

        lowered = run({**current,
                       "e2e::bench.render": envelope(1200.0)})
        self.assertEqual(lowered.returncode, 0,
                         lowered.stdout + lowered.stderr)

    def test_the_baseline_ratchet_honours_a_declared_raise(self):
        # When the suite grows past its envelope every observation lands above the old
        # maximum, and a strict down-only rule would refuse the re-derivation the
        # baseline prescribes. A raise is allowed only when declared per slot, and the
        # declaration is checked against the documents.
        root = self._temp_root("ghw-speed-raise-")
        self._write_tree(root, baseline=True)
        comparator = root / "head" / "scripts" / "ci" / "compare_counters.py"
        target = root / "head" / "gate/speed-baseline.json"

        def run(old_unit_max, extra=()):
            document = json.loads(target.read_text(encoding="utf-8"))
            document["populations"][self.UNIT_POPULATION]["entries"] = {
                self.UNIT_NODE: envelope(old_unit_max)}
            old = root / "old.json"
            old.write_text(json.dumps(document), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(comparator),
                 "--ratchet-baselines", str(old), str(target), *extra],
                capture_output=True, text=True, check=False)

        declared = ["--ratchet-allow-raise",
                    f"{self.UNIT_POPULATION}:entries:{self.UNIT_NODE}"]

        ok = run(1.0, extra=declared)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

        refused = run(1.0)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("went UP", refused.stderr)
        self.assertIn(self.UNIT_NODE, refused.stderr)

        # The old maximum is HIGHER, so the head lowered the ceiling and the
        # declaration lies.
        stale = run(99.0, extra=declared)
        self.assertEqual(stale.returncode, 2, stale.stdout + stale.stderr)
        self.assertIn("declared raised but is not a raise", stale.stderr)

        # Opposite verdicts for one slot are refused before anything is judged.
        conflict = run(
            1.0,
            extra=declared + [
                "--ratchet-allow-removal",
                f"{self.UNIT_POPULATION}:entries:{self.UNIT_NODE}"])
        self.assertEqual(conflict.returncode, 2,
                         conflict.stdout + conflict.stderr)
        self.assertIn("declared removed and declared raised",
                      conflict.stderr)

    @REQUIRES_BENCH
    def test_an_envelope_from_one_observation_is_refused(self):
        # A single sample's maximum is not a worst case. Refused rather than marked:
        # a PROVISIONAL key nobody reads would look authoritative.
        root = self._run_with_tree("ghw-speed-envelope-n1-")
        document = json.loads((root / "head" / "gate/speed-baseline.json").read_text(
            encoding="utf-8"))
        document["populations"][self.UNIT_POPULATION]["entries"][
            self.UNIT_NODE]["n"] = 1
        (root / "head" / "gate/speed-baseline.json").write_text(
            json.dumps(document, indent=2), encoding="utf-8")
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertIn("at least 2", summary)
        self.assertIn("COULD NOT COMPARE", summary)

    @REQUIRES_BENCH
    def test_an_entry_with_min_above_max_is_refused(self):
        root = self._run_with_tree("ghw-speed-envelope-inverted-")
        document = json.loads((root / "head" / "gate/speed-baseline.json").read_text(
            encoding="utf-8"))
        document["populations"][self.UNIT_POPULATION]["entries"][
            self.UNIT_NODE] = {"min": 20.0, "max": 10.0, "n": 6}
        (root / "head" / "gate/speed-baseline.json").write_text(
            json.dumps(document, indent=2), encoding="utf-8")
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertIn("not a range", summary)

    @REQUIRES_BENCH
    def test_the_gate_is_measured_against_the_recorded_maximum(self):
        # The budget is over the recorded max: the observed spread is already inside
        # it, so a mid-range budget would fire on noise.
        root = self._run_with_tree("ghw-speed-envelope-ceiling-",
                                   unit_counter=12.5)
        # max 10.0 x 1.25 = 12.5 exactly, so this is the boundary.
        completed, summary = self._execute_compare(root)
        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        self.assertIn("step-change detector", summary.lower())

        above = self._run_with_tree("ghw-speed-envelope-over-",
                                    unit_counter=12.6)
        completed, summary = self._execute_compare(above)
        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertIn("past the down-only tolerance", summary)

    @REQUIRES_BENCH
    def test_compare_runs_once_for_each_report_family(self):
        root = self._run_with_tree("ghw-speed-compare-shape-")
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        self.assertIn("committed baseline, unit suite", summary)
        self.assertIn("committed baseline, renderer workloads", summary)

    @REQUIRES_BENCH
    def test_each_population_is_judged_by_its_own_metric(self):
        # One document, two instruments: a comparison reading the other's contract
        # would refuse, so both halves passing shows each uses its own.
        root = self._run_with_tree("ghw-speed-two-instruments-")
        self.assertIn(f"Metric: **{self.RENDERER_METRIC}**",
                      self._execute_compare(root)[1])
        self.assertIn(f"Metric: **{self.UNIT_METRIC}**",
                      self._execute_compare(root)[1])

    def _small_checkout(self, root):
        # The job's shape with minimal contents: a full copy would make the inner
        # discover run the real suite, including the step-exec tests, recursively.
        # The population pin below catches a test module leaking into head/.
        head = root / "head"
        head.mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO_ROOT / "scripts", head / "scripts",
                        copy_function=shutil.copy2)
        (head / "tests").mkdir()
        (head / "tests/__init__.py").write_text("", encoding="utf-8")
        (head / "tests/test_one.py").write_text(
            "import unittest\n\n\n"
            "class TestOne(unittest.TestCase):\n"
            "    def test_a(self):\n"
            "        self.assertTrue(True)\n", encoding="utf-8")
        return head

    # A running step added to the speed job must be added here, or the enumeration
    # stops covering the file.
    REPOSITORY_STEPS = (
        "Install the test toolchain",
        "Probe the counter instrument",
        "Build renderer fixtures",
        "Measure the unit suite",
        "Collect the unit-test population",
        "Run renderer workloads",
        "Compare",
        "Stage a tightened speed baseline",
        "The committed baseline only ratchets down",
    )

    def _steps(self):
        lines = self.steps.job_lines()
        steps = []
        name = None
        working_dir = False
        body = []
        for line in lines:
            if line.startswith("      - name: "):
                if name:
                    steps.append((name, working_dir, "\n".join(body)))
                name = line.split(": ", 1)[1]
                working_dir = False
                body = []
                continue
            if line.startswith("      - ") and name:
                steps.append((name, working_dir, "\n".join(body)))
                name = None
                continue
            if name is None:
                continue
            if line.startswith("        working-directory:"):
                working_dir = True
            if line.startswith("        run:") or body:
                body.append(line)
        if name:
            steps.append((name, working_dir, "\n".join(body)))
        return steps

    def test_every_repository_step_declares_the_working_directory(self):
        # Checked by NAME: a substring match on `python3 scripts/` stays green when a
        # step drops its working-directory and rewrites the call as
        # `python3 ./scripts/...`.
        steps = dict((n, (w, b)) for n, w, b in self._steps())
        running = {n for n, (w, b) in steps.items() if "run:" in b}
        self.assertEqual(running, set(self.REPOSITORY_STEPS),
                         "the speed job's running steps and REPOSITORY_STEPS have "
                         f"drifted: only in the file {sorted(running - set(self.REPOSITORY_STEPS))}, "
                         f"only in the list {sorted(set(self.REPOSITORY_STEPS) - running)}. "
                         "A step added or removed must be reflected here or "
                         "this enumeration stops covering the file.")
        for name in self.REPOSITORY_STEPS:
            with self.subTest(step=name):
                self.assertTrue(
                    steps[name][0],
                    f"{name!r} runs repository code and does not declare "
                    "working-directory: head, so its paths resolve against "
                    "the workspace one level above the checkout")

    def test_step_exec_env_guard_refuses_reentry_without_arming(self):
        for value in ("1", ""):
            with self.subTest(value=value):
                env = {}
                with patch.dict(os.environ, {STEP_EXEC_SENTINEL: value}):
                    with self.assertRaisesRegex(
                            AssertionError, STEP_EXEC_SENTINEL):
                        _arm_step_exec_env(env)
                self.assertNotIn(STEP_EXEC_SENTINEL, env)

    def test_speed_job_installs_the_pinned_test_toolchain(self):
        _declared, working_dir, block = self.steps.step_run(
            "Install the test toolchain")

        self.assertEqual(working_dir, "head")
        self.assertEqual(block.strip().splitlines(), [
            "python -m pip install --require-hashes --only-binary=:all: "
            "--retries 8 --timeout 60 -r requirements/test.txt",
        ])

    def test_small_checkout_pins_unit_discovery_population(self):
        root = self._temp_root("ghw-speed-unit-population-pin-")
        self._small_checkout(root)
        collected = subprocess.run(
            [sys.executable, "scripts/ci/compare_counters.py",
             "--print-population", "tests"], cwd=root / "head",
            capture_output=True, text=True, check=False)
        self.assertEqual(collected.returncode, 0, collected.stderr)
        self.assertEqual(set(collected.stdout.splitlines()),
                         {"tests.test_one.TestOne.test_a"})

    @REQUIRES_BENCH
    @REQUIRES_STATEMENT
    def test_step_exec_sentinel_reaches_measured_unit_suite(self):
        root = self._temp_root("ghw-speed-unit-step-sentinel-")
        head = self._small_checkout(root)
        (head / "tests/test_step_exec_probe.py").write_text(
            "import os\n"
            "import unittest\n\n\n"
            "class TestStepExecProbe(unittest.TestCase):\n"
            "    def test_sentinel_is_in_the_measured_process(self):\n"
            "        self.assertEqual(\n"
            "            os.environ.get(\"GHW_SPEED_UNIT_STEP_EXEC_ACTIVE\"),\n"
            "            \"1\")\n", encoding="utf-8")
        declared, working_dir, block = self.steps.step_run(
            "Measure the unit suite")
        self.assertEqual(working_dir, "head")
        env = self.steps.env_for(declared, root)
        env.update({"GH_WIDGETS_GH_COUNTER_METRIC": "statement_count", "GH_WIDGETS_ROUNDS": "1"})
        _arm_step_exec_env(env)
        completed = self.steps.bash(block, root, working_dir, env)
        self.assertEqual(completed.returncode, 0,
                         completed.stdout[-2000:] + completed.stderr[-2000:])
        report = ET.parse(
            Path(env["GH_WIDGETS_REPORTS"]) / "unit-1.xml").getroot()
        failure = report.find(".//failure")
        self.assertEqual(report.get("failures"), "0",
                         failure.text if failure is not None
                         else "the measured probe test must pass")
        self.assertIn("Ran 2 tests", completed.stdout + completed.stderr)

    @REQUIRES_BENCH
    @REQUIRES_STATEMENT
    def test_the_unit_suite_step_WRITES_where_the_next_step_READS(self):
        # A step without working-directory runs discovery above the checkout, finds
        # no tests, and the counter measures interpreter startup; only running the
        # step and finding its JUnit where the next step looks catches that.
        root = self._temp_root("ghw-speed-unit-step-exec-")
        self._small_checkout(root)
        declared, working_dir, block = self.steps.step_run(
            "Measure the unit suite")
        self.assertEqual(working_dir, "head")
        env = self.steps.env_for(declared, root)
        env.update({"GH_WIDGETS_GH_COUNTER_METRIC": "statement_count", "GH_WIDGETS_ROUNDS": "1"})
        _arm_step_exec_env(env)
        reports = Path(env["GH_WIDGETS_REPORTS"])
        completed = self.steps.bash(block, root, working_dir, env)
        self.assertEqual(completed.returncode, 0,
                         completed.stdout[-2000:] + completed.stderr[-2000:])
        written = sorted(p.name for p in reports.glob("unit-*.xml"))
        self.assertEqual(written, ["unit-1.xml"],
                         "the step must write its JUnit into "
                         "$GH_WIDGETS_REPORTS, where "
                         "the Compare step looks for it")

    @REQUIRES_BENCH
    @REQUIRES_STATEMENT
    def test_the_unit_suite_step_would_write_nothing_without_its_directory(self):
        # The same step from the workspace cannot find the counter and reports
        # nothing: proof the control can fail.
        root = self._temp_root("ghw-speed-unit-step-mutation-")
        self._small_checkout(root)
        declared, working_dir, block = self.steps.step_run(
            "Measure the unit suite")
        self.assertEqual(working_dir, "head")
        env = self.steps.env_for(declared, root)
        env.update({"GH_WIDGETS_GH_COUNTER_METRIC": "statement_count", "GH_WIDGETS_ROUNDS": "1"})
        _arm_step_exec_env(env)
        broken = self.steps.bash(block, root, None, env)
        self.assertNotEqual(broken.returncode, 0)
        written = sorted(p.name for p in
                         Path(env["GH_WIDGETS_REPORTS"]).glob("unit-*.xml"))
        self.assertEqual(written, [])

    @REQUIRES_BENCH
    def test_the_compare_step_FINDS_the_baseline_in_the_checkout(self):
        # `--baseline "$GH_WIDGETS_BASELINE"` is repository-relative: a step rooted at
        # the workspace finds nothing and the comparator takes its missing-baseline
        # path, a legitimate green with the baseline unread. Requires a verdict.
        root = self._run_with_tree("ghw-speed-baseline-found-")
        baseline = root / "head" / "gate/speed-baseline.json"
        self.assertTrue(baseline.is_file(),
                        "the fixture puts the baseline INSIDE the checkout, "
                        "which is where the job's convention puts it")
        # A decoy at the workspace root that no step should read.
        (root / "gate").mkdir()
        (root / "gate/speed-baseline.json").write_text("{}", encoding="utf-8")

        completed, summary = self._execute_compare(root)

        # Before the exit code, so a regression reports the comparator finding no
        # baseline.
        self.assertNotIn("No baseline to compare against",
                         completed.stdout + completed.stderr,
                         "the step could not reach the baseline: its path is "
                         "repository-relative, so this step's working "
                         "directory must be the checkout")
        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        self.assertNotIn("No baseline to compare against", summary)
        self.assertIn("within budget", summary)
        self.assertIn("committed baseline, unit suite", summary)
        self.assertIn("committed baseline, renderer workloads", summary)

    @REQUIRES_BENCH
    def test_the_compare_step_would_miss_a_baseline_it_cannot_reach(self):
        # With the baseline inside the checkout and the cwd one level up, the
        # comparator finds nothing and exits 0: proof the test above can fail.
        root = self._run_with_tree("ghw-speed-baseline-mutation-")
        declared, working_dir, block = self.steps.step_run("Compare")
        self.assertEqual(working_dir, "head")
        # Scripts reachable from the workspace let the step reach the comparison;
        # otherwise it dies on the first missing script and proves nothing about the
        # baseline.
        shutil.copytree(root / "head" / "scripts", root / "scripts")
        broken = self.steps.bash(block, root, None,
                                 self.steps.env_for(declared, root))
        self.assertEqual(broken.returncode, 0,
                         broken.stdout + broken.stderr)
        self.assertIn("No baseline to compare against", broken.stdout)

    @REQUIRES_BENCH
    def test_a_missing_baseline_with_a_failed_suite_is_still_clean(self):
        # `_no_baseline` reads the head reports and that read can fail; escaping as a
        # traceback would land on exit 1 by accident.
        root = self._run_with_tree("ghw-speed-missing-and-failed-",
                                   baseline=False)
        for round_number in (1, 2):
            suite = ET.Element("testsuite", {
                "name": "counter", "tests": "1", "failures": "1",
                "errors": "0", "skipped": "0", "time": "0.05",
                "gh-metric": "cpu_time"})
            case = ET.SubElement(suite, "testcase", {
                "classname": "counter", "name": "unit-suite",
                "time": "0.05", "gh-wall": "0.6"})
            ET.SubElement(case, "failure", {
                "message": "command exited with code 5",
                "type": "CommandFailure"})
            ET.ElementTree(suite).write(
                root / "reports" / f"unit-{round_number}.xml",
                encoding="utf-8", xml_declaration=True)
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 1,
                         completed.stdout + completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)
        self.assertIn("COULD NOT COMPARE", summary)

    @REQUIRES_BENCH
    def test_a_missing_baseline_prints_no_traceback(self):
        # Output, not just the code: a handler that raises can still exit right.
        root = self._run_with_tree("ghw-speed-missing-baseline-",
                                   baseline=False)
        completed, summary = self._execute_compare(root)
        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        for stream in (completed.stdout, completed.stderr):
            self.assertNotIn("Traceback", stream)
            self.assertNotIn("MissingBaseline", stream)
        self.assertIn("No baseline to compare against", summary)

    def test_the_total_budget_is_not_named_like_the_threshold(self):
        # `tolerance` in the baseline is the gate; an env var named like a maximum
        # would be misread as the threshold.
        text = self.steps.job_text()
        self.assertNotIn("      MAX_REGRESSION:", text)
        self.assertIn('GH_WIDGETS_TOTAL_BUDGET: "0.30"', text)
        self.assertIn("NOT THE THRESHOLD", text)

    @REQUIRES_BENCH
    def test_workload_listing_that_fails_stops_the_compare_step(self):
        # bash -e cannot see a process substitution's exit status, so an unguarded
        # broken listing would leave no --require-test and the run would report green.
        root = self._run_with_tree("ghw-speed-compare-broken-listing-")
        self._edit_harness(root, 'if "--list-workloads" in argv:',
                           'if "--list-workloads-v2" in argv:')
        completed, _ = self._execute_compare(root)

        self.assertNotEqual(completed.returncode, 0,
                            completed.stdout + completed.stderr)
        self.assertIn("workload listing", completed.stderr)

    @REQUIRES_BENCH
    def test_empty_workload_listing_stops_the_compare_step(self):
        root = self._run_with_tree("ghw-speed-compare-empty-listing-")
        self._edit_harness(root, "        print(workload_node_id(workload[0]))",
                           "        pass  # deliberately empty listing")
        completed, _ = self._execute_compare(root)

        self.assertNotEqual(completed.returncode, 0,
                            completed.stdout + completed.stderr)
        self.assertIn("workload listing is empty", completed.stderr)

    @REQUIRES_BENCH
    def test_exempting_every_workload_stops_the_compare_step(self):
        # Naming every workload empties the required list: a false green by
        # configuration.
        root = self._run_with_tree("ghw-speed-compare-all-allowed-",
                                   omit_renderer="bench.render-impact")
        completed, _ = self._execute_compare(
            root, allowed_removals=",".join(
                f"e2e::{name}" for name, _, _ in self.WORKLOADS))

        self.assertNotEqual(completed.returncode, 0,
                            completed.stdout + completed.stderr)
        self.assertIn("every workload is an allowed removal",
                      completed.stderr)

    @REQUIRES_BENCH
    def test_a_baseline_without_a_population_is_refused(self):
        # One document carries several contracts; guessing which applies is what the
        # gate refuses.
        root = self._run_with_tree("ghw-speed-no-population-")
        # The step's own block minus the flag, still with its env and working
        # directory, so the refusal under test is the comparator's, not a quoting
        # accident.
        stripped = "".join(
            line for line in self.steps.step_run("Compare")[2].splitlines(True)
            if "--population unit-suite" not in line)
        stripped = stripped.replace(
            "--population renderer-workloads \\\n", "")
        completed, _ = self._execute_compare(root, block=stripped)
        self.assertNotEqual(completed.returncode, 0,
                            completed.stdout + completed.stderr)
        self.assertIn("needs --population", completed.stderr)

    @REQUIRES_BENCH
    def test_unit_regression_still_runs_renderer_comparison(self):
        root = self._run_with_tree("ghw-speed-compare-failure-shape-",
                                   unit_counter=20.0)
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 1)
        self.assertIn("committed baseline, unit suite", summary)
        self.assertIn("committed baseline, renderer workloads", summary)

    @REQUIRES_BENCH
    def test_missing_renderer_workload_fails_the_compare_step(self):
        root = self._run_with_tree("ghw-speed-compare-missing-renderer-",
                                   omit_renderer="bench.render-impact")
        completed, summary = self._execute_compare(root)

        self.assertNotEqual(completed.returncode, 0,
                            completed.stdout + completed.stderr)
        self.assertIn("e2e::bench.render-impact", summary)

    @REQUIRES_BENCH
    def test_declared_workload_removal_passes_the_compare_step(self):
        # The only state GH_WIDGETS_ALLOWED_WORKLOAD_REMOVALS reaches: the harness
        # still measures the workload and the gate is told not to require it. A real
        # retirement is test_retiring_a_workload_from_workloads_needs_no_exemption.
        root = self._run_with_tree("ghw-speed-compare-allowed-removal-",
                                   omit_renderer="bench.render-impact")
        completed, summary = self._execute_compare(
            root, allowed_removals="e2e::bench.render-impact")

        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        self.assertIn("renderer workloads", summary)

    @REQUIRES_BENCH
    def test_retiring_a_workload_from_workloads_needs_no_exemption(self):
        # Dropped from WORKLOADS, no exemption: the harness measures neither side, so
        # the closed-set check has nothing unexplained to flag.
        def retire_impact(source):
            return source.replace(
                '    ("render-impact", "src/render-impact.py", ("impact.svg",),\n'
                '     "impact-cache.json"),\n', "")

        root = self._temp_root("ghw-speed-compare-retired-workload-")
        head = self._write_tree(root)
        harness = head / "scripts" / "bench" / "e2e_bench.py"
        harness.write_text(
            retire_impact(harness.read_text(encoding="utf-8")),
            encoding="utf-8")
        # Regenerated from the EDITED harness, as the workflow does. The baseline
        # records the population, so retiring a workload re-derives the renderer
        # digest in the same commit; the ratchet does not object because a digest
        # describes what was measured, not a ceiling.
        self._write_workload_population(root)
        self._rederive_renderer_population(root)
        self._write_report(
            root / "reports" / "bench-head-1.xml", "e2e",
            [("bench.render", 1000.0), ("bench.render-responsiveness", 50.0)],
            self.RENDERER_METRIC)
        shutil.copyfile(root / "reports" / "bench-head-1.xml",
                        root / "reports" / "bench-head-2.xml")
        # The retired workload's baseline entry goes with it; this test covers only
        # the compare half.
        document = json.loads((root / "head" / "gate/speed-baseline.json").read_text(
            encoding="utf-8"))
        document["populations"]["renderer-workloads"]["entries"].pop(
            "e2e::bench.render-impact")
        (root / "head" / "gate/speed-baseline.json").write_text(
            json.dumps(document, indent=2), encoding="utf-8")
        completed, summary = self._execute_compare(root)

        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        self.assertIn("renderer workloads", summary)


class CarrierFixture:
    """A linear repository fixture; it never runs nested discovery."""

    SLOT = "unit-suite:entries:counter::unit-suite"
    WALL_SLOT = "unit-suite:wall:counter::unit-suite"
    MESSAGE = ("feat: grow the suite and raise its envelope\n\n"
               "Measured on dispatch 37188224043")

    def __init__(self, root, old_doc=None):
        self.root = root
        self.head = root / "head"
        scripts = self.head / "scripts" / "ci"
        scripts.mkdir(parents=True)
        for name in ("compare_counters.py", "baseline.py", "counter.py",
                     "ratchet_declarations.py"):
            source = REPO_ROOT / "scripts" / "ci" / name
            shutil.copyfile(source, scripts / name)
        self.old = {
            "schema": 4, "basis": "fixture envelope", "cell": "fixture",
            "measured_commit": "0" * 40, "measured_at": "2026-10-04",
            "populations": {"unit-suite": {
                "metric": "cpu_time", "tolerance": 0.4,
                "population": "a" * 64,
                "entries": {"counter::unit-suite": envelope(10)},
                "wall": {"counter::unit-suite": envelope(40)},
            }},
        }
        if old_doc is not None:
            self.old = old_doc
        self.new = json.loads(json.dumps(self.old))
        self.new["populations"]["unit-suite"]["entries"][
            "counter::unit-suite"] = envelope(14)
        self.git("init", "-q")
        _config(self.head)
        (self.head / "gate").mkdir()
        (self.head / "gate/speed-baseline.json").write_text(
            json.dumps(self.old), encoding="utf-8")
        self.git("add", "scripts", "gate/speed-baseline.json")
        self.git("commit", "-qm", "Seed program and baseline")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.base_path = root / "base-baseline.json"
        self.base_path.write_text(json.dumps(self.old), encoding="utf-8")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.head,
                              capture_output=True, text=True, check=True)

    def commit(self, message, doc=None, extra=None):
        paths = []
        if doc is not None:
            (self.head / "gate").mkdir(exist_ok=True)
            (self.head / "gate/speed-baseline.json").write_text(
                json.dumps(doc), encoding="utf-8")
            paths.append("gate/speed-baseline.json")
        for path, content in (extra or {}).items():
            (self.head / path).write_text(content, encoding="utf-8")
            paths.append(path)
        if paths:
            self.git("add", *paths)
        self.git("commit", "--allow-empty", "-qm", message)

    def declarations(self, base=None):
        return subprocess.run(
            [sys.executable, str(self.head / "scripts" / "ci" /
                                 "ratchet_declarations.py"),
             str(self.base_path), "gate/speed-baseline.json",
             "--base", self.base if base is None else base, "--head", "HEAD"],
            cwd=self.head, capture_output=True, text=True, check=False)


class TestPullRequestRatchet(unittest.TestCase):
    """Judge the merge ref against its fixed base, even after main tightens."""

    steps = StepRunner()

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(
            _ghw_temp.tempdir(prefix="ghw-pr-ratchet-")))
        self.fixture = CarrierFixture(self.root)
        self.fixture.base_path.unlink()
        bench = self.fixture.head / "scripts" / "bench"
        bench.mkdir()
        shutil.copyfile(REPO_ROOT / "scripts/bench/e2e_bench.py",
                        bench / "e2e_bench.py")
        renderer = {"metric": "cpu_time", "tolerance": 0.6,
                    "population": "b" * 64,
                    "entries": {"e2e::bench.render": envelope(1.0)},
                    "wall": {}}
        for doc in (self.fixture.old, self.fixture.new):
            doc["populations"]["renderer-workloads"] = renderer
        self.fixture.git("add", "scripts/bench/e2e_bench.py")
        self.fixture.commit("Seed workload listing", self.fixture.old)
        self.fixture.git("branch", "-M", "main")
        self.fixture.base = self.fixture.git("rev-parse", "HEAD").stdout.strip()

    def _merge_checkout(self, *, raise_baseline=False, shallow=False,
                        message="fix: PR change without a feature"):
        fixture = self.fixture
        fixture.git("checkout", "-qb", "pr")
        fixture.commit(message, fixture.new if raise_baseline else None,
                       None if raise_baseline else {"program.py": "pass\n"})
        fixture.git("checkout", "-qb", "merge", fixture.base)
        fixture.git("merge", "--no-ff", "-qm", "Merge PR", "pr")
        merge = fixture.git("rev-parse", "HEAD").stdout.strip()
        fixture.git("checkout", "-q", "main")
        tightened = json.loads(json.dumps(fixture.old))
        tightened["populations"]["unit-suite"]["entries"][
            "counter::unit-suite"] = envelope(9.0)
        fixture.commit("Tighten main after the merge ref was built", tightened)
        tip = fixture.git("rev-parse", "HEAD").stdout.strip()
        ancestry = fixture.git("rev-list", merge).stdout.splitlines()
        self.assertNotIn(tip, ancestry)
        fixture.git("checkout", "-q", "merge")
        remote = self.root / "remote.git"
        fixture.git("clone", "--bare", str(fixture.head), str(remote))
        _config(remote)
        subprocess.run(
            ["git", "--git-dir", str(remote), "config",
             "uploadpack.allowAnySHA1InWant", "true"],
            capture_output=True, check=True)
        if shallow:
            fixture.head.rename(self.root / "source")
            subprocess.run(
                ["git", "clone", "--depth", "1", "--branch", "merge",
                 remote.as_uri(), str(fixture.head)],
                capture_output=True, check=True)
            _config(fixture.head)
            self.assertEqual(fixture.git("rev-parse", "--is-shallow-repository")
                             .stdout.strip(), "true")
            parent = subprocess.run(
                ["git", "cat-file", "-e", fixture.base], cwd=fixture.head,
                capture_output=True, check=False)
            self.assertNotEqual(parent.returncode, 0)
        else:
            fixture.git("remote", "add", "origin", remote.as_uri())

    def _pr_step(self):
        declared, working_dir, block = self.steps.step_run(
            "The committed baseline only ratchets down")
        env = self.steps.env_for(declared, self.root,
                                 GH_WIDGETS_EVENT_NAME="pull_request")
        return self.steps.bash(block, self.root, working_dir, env)

    @REQUIRES_POSIX_SHELL
    def test_mid_run_main_tightening_does_not_raise_the_pr_baseline(self):
        self._merge_checkout()
        result = self._pr_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("raise refused", result.stdout + result.stderr)
        self.assertEqual(json.loads(self.fixture.base_path.read_text(
            encoding="utf-8")), self.fixture.old)

    @REQUIRES_POSIX_SHELL
    def test_pr_raise_without_a_feature_subject_is_refused(self):
        self._merge_checkout(raise_baseline=True)
        result = self._pr_step()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("no commit subject in", result.stderr)
        self.assertIn("trimming its own tests", result.stderr)
        self.assertNotIn("Declared unit-suite raises:", result.stdout)

    @REQUIRES_POSIX_SHELL
    def test_an_unreadable_head_baseline_fails_the_step_at_the_derivation(self):
        # Relies on `bash -e`: the n=1 envelope makes `read_baseline` raise and the
        # entry point exit 2 inside `raise_slots="$(...)"`; without `-e` the step would
        # carry on to the comparator.
        self.fixture.new["populations"]["unit-suite"]["entries"][
            "counter::unit-suite"]["n"] = 1
        self._merge_checkout(raise_baseline=True,
                             message=CarrierFixture.MESSAGE)
        result = self._pr_step()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("cannot derive unit-suite raises", result.stderr)
        # The comparator's own refusal of this document is "cannot compare".
        self.assertNotIn("cannot compare", result.stderr)

    @REQUIRES_POSIX_SHELL
    def test_shallow_merge_fetches_the_missing_fixed_base(self):
        self._merge_checkout(shallow=True)
        result = self._pr_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("raise refused", result.stdout + result.stderr)
        self.assertEqual(self.fixture.git("rev-parse", "--is-shallow-repository")
                         .stdout.strip(), "false")
        self.assertEqual(json.loads(self.fixture.base_path.read_text(
            encoding="utf-8")), self.fixture.old)

    @REQUIRES_POSIX_SHELL
    def test_shallow_merge_keeps_the_full_feature_window(self):
        self._merge_checkout(raise_baseline=True, shallow=True,
                             message=CarrierFixture.MESSAGE)
        result = self._pr_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Declared unit-suite raises:", result.stdout)
        self.assertIn("no entry raised", result.stdout)

    @REQUIRES_POSIX_SHELL
    def test_one_parent_pr_checkout_fails_closed(self):
        self._merge_checkout()
        self.fixture.git("checkout", "-q", "pr")
        result = self._pr_step()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("two parents", result.stderr)
        self.assertIn("failing closed", result.stderr)

    @REQUIRES_POSIX_SHELL
    def test_missing_shallow_origin_fails_closed(self):
        self._merge_checkout(shallow=True)
        self.fixture.git("remote", "set-url", "origin",
                         str(self.root / "missing.git"))
        result = self._pr_step()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Could not fetch", result.stderr)
        self.assertIn("failing closed", result.stderr)


class TestFeatureRaiseCLI(unittest.TestCase):
    """The entry point over real git windows: only a feat: subject admits."""

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(
            _ghw_temp.tempdir(prefix="ghw-carrier-")))
        self.fixture = CarrierFixture(self.root)

    def assert_admits(self, result, slots):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), slots)

    def assert_refuses(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("no commit subject in", result.stderr)
        self.assertEqual(result.stdout, "")

    def fixture_with(self, name, old):
        (self.root / name).mkdir()
        return CarrierFixture(self.root / name, old)

    def test_a_feat_subject_admits_the_raise_and_prints_its_slot(self):
        fixture = self.fixture
        fixture.commit(fixture.MESSAGE, fixture.new)
        self.assert_admits(fixture.declarations(), [fixture.SLOT])

    def test_a_scoped_breaking_feat_subject_on_any_window_commit_admits(self):
        fixture = self.fixture
        fixture.commit("feat(speed)!: add the measured cases")
        fixture.commit("fix: raise the envelope", fixture.new)
        self.assert_admits(fixture.declarations(), [fixture.SLOT])

    def test_a_subject_wrapped_inside_its_scope_is_admitted(self):
        fixture = self.fixture
        fixture.commit("feat(sp\need): grow the envelope", fixture.new)
        self.assert_admits(fixture.declarations(), [fixture.SLOT])

    def test_a_line_separator_beyond_lf_in_a_subject_still_refuses(self):
        fixture = self.fixture
        fixture.commit("fix: x\u2028feat: y", fixture.new)
        self.assert_refuses(fixture.declarations())

    def test_a_subject_after_a_blank_first_line_is_admitted(self):
        fixture = self.fixture
        (fixture.head / "gate/speed-baseline.json").write_text(
            json.dumps(fixture.new), encoding="utf-8")
        fixture.git("add", "gate/speed-baseline.json")
        fixture.git("commit", "-q", "--cleanup=verbatim", "--allow-empty",
                    "-m", "\nfeat: grow the envelope")
        self.assert_admits(fixture.declarations(), [fixture.SLOT])

    def test_a_folded_nonfeature_first_line_still_refuses(self):
        fixture = self.fixture
        fixture.commit("fix: grow\nfeat: second line", fixture.new)
        self.assert_refuses(fixture.declarations())

    def test_no_feat_subject_refuses_with_the_trim_remedy(self):
        fixture = self.fixture
        fixture.commit("fix: grow the suite\n\nfeat: not a subject line",
                       fixture.new)
        result = fixture.declarations()
        self.assert_refuses(result)
        self.assertIn(f"{fixture.base}..HEAD", result.stderr)
        self.assertIn(f"- {fixture.SLOT}: 10 -> 14", result.stderr)
        self.assertIn("trimming its own tests", result.stderr)
        self.assertIn("renderer ceilings stay strictly down-only",
                      result.stderr)

    def test_a_feat_subject_before_the_window_cannot_admit(self):
        fixture = self.fixture
        fixture.commit(fixture.MESSAGE)
        base = fixture.git("rev-parse", "HEAD").stdout.strip()
        fixture.commit("fix: raise without a feature", fixture.new)
        self.assert_refuses(fixture.declarations(base=base))

    def test_a_feat_subject_only_on_the_advanced_base_cannot_admit(self):
        fixture = self.fixture
        fixture.git("branch", "base-tip")
        fixture.commit("fix: raise without a feature", fixture.new)
        head = fixture.git("rev-parse", "HEAD").stdout.strip()
        fixture.git("checkout", "-q", "base-tip")
        fixture.commit("feat: a base-side feature")
        base = fixture.git("rev-parse", "HEAD").stdout.strip()
        fixture.git("checkout", "-q", "--detach", head)
        self.assert_refuses(fixture.declarations(base=base))

    def test_a_renderer_only_raise_with_a_feat_subject_emits_nothing(self):
        old = json.loads(json.dumps(self.fixture.old))
        old["populations"]["renderer-workloads"] = {
            "metric": "cpu_time", "tolerance": 0.6, "population": "b" * 64,
            "entries": {"e2e::bench.render": envelope(1.0)}, "wall": {}}
        fixture = self.fixture_with("renderer", old)
        new = json.loads(json.dumps(old))
        new["populations"]["renderer-workloads"]["entries"][
            "e2e::bench.render"] = envelope(2.0)
        fixture.commit(fixture.MESSAGE, new)
        self.assert_admits(fixture.declarations(), [])

    def test_no_raise_emits_nothing_whatever_the_subjects(self):
        fixture = self.fixture
        fixture.commit(fixture.MESSAGE, fixture.old)
        self.assert_admits(fixture.declarations(), [])

    def test_a_seed_shaped_addition_passes_without_a_feature(self):
        old = json.loads(json.dumps(self.fixture.old))
        old["schema"] = 5
        old["populations"]["unit-suite"]["entries"] = {}
        old["populations"]["unit-suite"]["seeds"] = ["counter::unit-suite"]
        fixture = self.fixture_with("seed", old)
        new = json.loads(json.dumps(old))
        new["populations"]["unit-suite"]["entries"] = {
            "counter::unit-suite": {"min": 14.0, "max": 14.0, "n": 2}}
        fixture.commit("chore(speed): seed the reset entry", new)
        self.assert_admits(fixture.declarations(), [])

    def test_invalid_base_ref_is_a_setup_failure(self):
        result = self.fixture.declarations(base="missing-ref")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("cannot derive unit-suite raises", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_shallow_history_is_refused_instead_of_skipping_messages(self):
        fixture = self.fixture
        fixture.commit(fixture.MESSAGE, fixture.new)
        (fixture.head / ".git" / "shallow").write_text(
            fixture.git("rev-parse", "HEAD").stdout, encoding="utf-8")
        result = fixture.declarations()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("full history", result.stderr)
