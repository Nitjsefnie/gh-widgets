#!/usr/bin/env python3
"""Daily impact-cache copies and the score-growth ranking read from them."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests import _ghw_temp
from tests.test_impact_fallback import fake_gql

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("render_impact_growers", ROOT / "src" / "render-impact.py")
if spec is None or spec.loader is None:
    raise SystemExit("error: cannot load render-impact.py")
render_impact = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render_impact)
ghwidgets_cache = render_impact.common.ghwidgets_cache

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
NAMES = ("pr", "issue", "loc", "responsiveness")


def stamp(when):
    return when.isoformat(timespec="seconds")


def repo_node(repo):
    return {"nameWithOwner": repo, "isPrivate": False, "owner": {"login": repo.split("/")[0]}}


def impact_cache(fetched_at, merges, completed=None, ourloc=None, totals=None, opened=None):
    prs = {f"{repo}#open{i}": {"id": f"{repo}#open{i}", "merged": False, "state": "OPEN", "createdAt": stamp(created),
                               "repository": repo_node(repo)}
           for repo, times in (opened or {}).items() for i, created in enumerate(times)}
    for repo, times in merges.items():
        for index, merged in enumerate(times):
            prs[f"{repo}#{index}"] = {
                "id": f"{repo}#{index}", "merged": True, "state": "MERGED",
                "createdAt": stamp(merged - timedelta(hours=index + 1)),
                "mergedAt": stamp(merged), "closedAt": stamp(merged),
                "repository": repo_node(repo)}
    issues = [{"state": "CLOSED", "stateReason": "COMPLETED", "closedAt": stamp(closed),
               "repository": repo_node(repo)}
              for repo, times in (completed or {}).items() for closed in times]
    repos = set(merges) | set(completed or {}) | set(ourloc or {}) | set(opened or {})
    return {"version": 1, "fetched_at": stamp(fetched_at), "insiders": ["me"], "prs": prs,
            "issues": issues, "ourloc": {r: {"ours": n, "total": 1000} for r, n in (ourloc or {}).items()},
            "totals": totals if totals is not None else {
                r: {"merged_prs": 40, "issues": 40, "bot_merged_prs": 0} for r in repos}}


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class RankGrowers(unittest.TestCase):
    def test_summed_delta_is_min_max_scaled_over_every_repo_on_either_side(self):
        then = {"pr": {"old/x": 10}, "issue": {"old/x": 8}, "loc": {"old/x": 4},
                "responsiveness": {"old/x": 6, "gone/z": 2}}
        now = {"pr": {"old/x": 10, "new/y": 9, "mid/m": 4.5}, "issue": {"old/x": 4, "new/y": 3},
               "loc": {"old/x": 5, "new/y": 5}, "responsiveness": {"old/x": 6, "new/y": 1}}
        rows = ghwidgets_cache.rank_growers(then, now, 8.0)
        by_repo = {row.repo: row for row in rows}
        self.assertEqual([row.repo for row in rows], ["new/y", "mid/m", "gone/z", "old/x"])
        self.assertEqual(by_repo["new/y"].raw, 18)
        self.assertEqual((by_repo["new/y"].pr, by_repo["new/y"].issue, by_repo["new/y"].loc,
                          by_repo["new/y"].responsiveness), (9, 3, 5, 1))
        self.assertEqual(by_repo["old/x"].raw, -3)
        self.assertEqual((by_repo["old/x"].pr, by_repo["old/x"].issue, by_repo["old/x"].loc,
                          by_repo["old/x"].responsiveness), (0, -4, 1, 0))
        self.assertEqual(by_repo["gone/z"].raw, -2)
        self.assertEqual(by_repo["new/y"].scaled, 10)
        self.assertEqual(by_repo["old/x"].scaled, 0)
        self.assertAlmostEqual(by_repo["mid/m"].scaled, (4.5 + 3) / 21 * 10)
        self.assertAlmostEqual(by_repo["gone/z"].scaled, (-2 + 3) / 21 * 10)
        self.assertEqual({row.repo for row in rows if row.new}, {"new/y", "mid/m"})
        self.assertEqual({row.baseline_days for row in rows}, {8.0})

    def test_no_spread_gives_no_ranking(self):
        empty = dict.fromkeys(NAMES, {})
        self.assertEqual(ghwidgets_cache.rank_growers(empty, empty, 7.0), [])
        one = {**empty, "pr": {"a/x": 3}}
        self.assertEqual(ghwidgets_cache.rank_growers(empty, one, 7.0), [])
        same = {**empty, "pr": {"a/x": 3, "b/y": 3}}
        self.assertEqual(ghwidgets_cache.rank_growers(empty, same, 7.0), [])


class DailyCopy(unittest.TestCase):
    def setUp(self):
        self.tmp = _ghw_temp.tempdir(prefix="ghw-growers-")
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "impact-cache.json"
        self.history = Path(self.tmp.name) / "impact-cache-history"
        self.today = datetime.now(timezone.utc).date()

    def test_one_copy_per_utc_day_of_the_first_save(self):
        ghwidgets_cache.save_cache(self.cache, {"version": 1, "run": 1}, daily_copy=True)
        ghwidgets_cache.save_cache(self.cache, {"version": 1, "run": 2}, daily_copy=True)
        copies = sorted(self.history.iterdir())
        self.assertEqual([p.name for p in copies], [f"{self.today}.json"])
        self.assertEqual(json.loads(copies[0].read_text(encoding="utf-8"))["run"], 1)
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8"))["run"], 2)
        if os.name == "posix":
            self.assertEqual(self.history.stat().st_mode & 0o777, 0o700)
            self.assertEqual(copies[0].stat().st_mode & 0o777, 0o600)

    def test_prune_keeps_the_week_and_the_newest_older_baseline(self):
        for age in range(1, 15):
            write(self.history / f"{self.today - timedelta(days=age)}.json", {"age": age})
        (self.history / "notes.txt").write_text("kept", encoding="utf-8")
        (self.history / f"{self.today}.json.killed.tmp").write_text("{", encoding="utf-8")
        ghwidgets_cache.save_cache(self.cache, {"version": 1}, daily_copy=True)
        kept = sorted(p.name for p in self.history.iterdir())
        expected = sorted([f"{self.today - timedelta(days=age)}.json" for age in range(0, 9)] + ["notes.txt"])
        self.assertEqual(kept, expected)

    def test_a_copy_from_a_clock_ahead_prunes_no_real_copy(self):
        real = {f"{self.today - timedelta(days=age)}.json" for age in range(0, 9)}
        for name in real - {f"{self.today}.json"}:
            write(self.history / name, {})
        ahead = type("Ahead", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime.now(tz) + timedelta(days=30))})
        with mock.patch.object(ghwidgets_cache, "datetime", ahead):
            ghwidgets_cache.save_cache(self.cache, {"version": 1}, daily_copy=True)
        ghwidgets_cache.save_cache(self.cache, {"version": 1}, daily_copy=True)
        names = {p.name for p in self.history.iterdir()}
        self.assertEqual((names & real, len(names)), (real, 10))

    def render(self, **patches):
        argv = ["render-impact.py", "--user", "me", "--token", "t", "--out-dir", self.tmp.name,
                "--cache-file", str(self.cache)]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(render_impact, "gql", fake_gql), \
                contextlib.ExitStack() as stack, contextlib.redirect_stdout(io.StringIO()):
            for name, effect in patches.items():
                stack.enter_context(mock.patch.object(render_impact, name, side_effect=effect))
            render_impact.main()

    def test_a_render_copies_only_the_cache_it_fetched(self):
        write(self.cache, impact_cache(NOW, {}))
        self.render(fetch_all=RuntimeError("down"))
        self.assertFalse(self.history.exists())
        self.render()
        self.assertTrue(self.history.is_dir())
        self.assertEqual([p.read_bytes() for p in self.history.iterdir()], [self.cache.read_bytes()])

    def test_a_failed_copy_warns_and_leaves_the_save_intact(self):
        self.history.write_text("not a directory", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ghwidgets_cache.save_cache(self.cache, {"version": 1, "run": 3}, daily_copy=True)
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8"))["run"], 3)
        self.assertIn("warning: could not keep a daily copy", err.getvalue())


class ScoreGrowers(unittest.TestCase):
    def setUp(self):
        self.tmp = _ghw_temp.tempdir(prefix="ghw-growers-")
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "impact-cache.json"
        self.history = Path(self.tmp.name) / "impact-cache-history"

    def snapshot(self, when, payload):
        write(self.history / f"{when.date()}.json", payload)

    def test_growth_compares_the_card_scores_of_both_records(self):
        merges = {"a/old": [NOW - timedelta(days=30 + i) for i in range(4)]}
        self.snapshot(NOW - timedelta(days=8), impact_cache(NOW - timedelta(days=8), merges, ourloc={"a/old": 50}))
        merges["b/new"] = [NOW - timedelta(days=1 + i) for i in range(4)]
        write(self.cache, impact_cache(NOW, merges, completed={"b/new": [NOW]},
                                       ourloc={"a/old": 50, "b/new": 80}))
        before = sorted((str(p), p.stat().st_mtime_ns) for p in Path(self.tmp.name).rglob("*"))
        rows = render_impact.score_growers(self.cache)
        self.assertEqual(sorted((str(p), p.stat().st_mtime_ns) for p in Path(self.tmp.name).rglob("*")), before)
        self.assertEqual([row.repo for row in rows], ["b/new", "a/old"])
        new, old = rows
        self.assertTrue(new.new)
        self.assertFalse(old.new)
        self.assertEqual((new.scaled, old.scaled), (10, 0))
        self.assertAlmostEqual(new.issue, 10)
        self.assertAlmostEqual(new.responsiveness, 10)
        self.assertAlmostEqual(new.pr, 10)
        self.assertAlmostEqual(new.raw, new.pr + new.issue + new.loc + new.responsiveness)
        self.assertLess(old.pr, 0)
        self.assertEqual(new.baseline_days, 8.0)

    def test_each_record_is_scored_at_its_own_fetch_time(self):
        # Identical data scored at one clock would leave every delta zero and no ranking.
        ages = {"a/x": [NOW - timedelta(days=9)], "b/y": [NOW - timedelta(days=20)]}
        merges = {**ages, "d/fast": [NOW - timedelta(days=100)] * 3}
        extra = {"completed": ages, "opened": {"c/open": [NOW - timedelta(days=10)] * 3}}
        self.snapshot(NOW - timedelta(days=8), impact_cache(NOW - timedelta(days=8), merges, **extra))
        write(self.cache, impact_cache(NOW, merges, **extra))
        rows = {row.repo: row for row in render_impact.score_growers(self.cache)}
        self.assertGreater(abs(rows["b/y"].pr), 0.1)
        self.assertGreater(rows["b/y"].issue, 0.1)
        self.assertEqual(rows["a/x"].issue, 0)
        self.assertLess(rows["c/open"].responsiveness, -0.1)
        self.snapshot(NOW, impact_cache(NOW, merges, **extra))
        for path in self.history.iterdir():
            if path.name != f"{NOW.date()}.json":
                path.unlink()
        self.assertEqual(render_impact.score_growers(self.cache), [])

    def test_baseline_is_the_newest_week_old_record_else_the_oldest(self):
        merges = {"a/x": [NOW - timedelta(days=40)]}
        for age in (10, 8, 3):
            when = NOW - timedelta(days=age)
            self.snapshot(when, impact_cache(when, merges, ourloc={"b/y": age * 10, "c/z": 50}))
        write(self.history / f"{(NOW - timedelta(days=5)).date()}.json", {"version": 1, "fetched_at": stamp(NOW - timedelta(days=5))})
        write(self.history / f"{(NOW - timedelta(days=4)).date()}.json", {**impact_cache(NOW, {}), "fetched_at": "2026-12-16T12:00:00"})
        (self.history / f"{(NOW - timedelta(days=6)).date()}.json").write_text("{", encoding="utf-8")
        write(self.cache, impact_cache(NOW, merges, ourloc={"b/y": 10, "c/z": 50}))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual({row.baseline_days for row in render_impact.score_growers(self.cache)}, {8.0})
            self.assertEqual(err.getvalue().count("warning: skipping"), 3)
            for age in (10, 8):
                (self.history / f"{(NOW - timedelta(days=age)).date()}.json").unlink()
            self.assertEqual({row.baseline_days for row in render_impact.score_growers(self.cache)}, {3.0})

    def test_insiders_and_repos_outside_the_totals_stay_out(self):
        merges = {"me/own": [NOW - timedelta(days=i + 1) for i in range(4)],
                  "c/gone": [NOW - timedelta(days=i + 1) for i in range(4)],
                  "a/x": [NOW - timedelta(days=i + 1) for i in range(4)]}
        totals = {r: {"merged_prs": 40, "issues": 40, "bot_merged_prs": 0} for r in ("me/own", "a/x")}
        self.snapshot(NOW - timedelta(days=7), impact_cache(NOW - timedelta(days=7), {}, ourloc={"b/y": 9}))
        write(self.cache, impact_cache(NOW, merges, totals=totals, ourloc={"b/y": 9}))
        rows = {row.repo: row for row in render_impact.score_growers(self.cache)}
        self.assertEqual(set(rows), {"a/x", "b/y"})
        self.assertAlmostEqual(rows["a/x"].responsiveness, 10)

    def run_report(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_TOKEN", "GH_WIDGETS_GH_USER", "GH_WIDGETS_GH_TOKEN_FILE")}
        env.update({"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"})
        return subprocess.run([sys.executable, str(ROOT / "src" / "render-impact.py"), "--score-growers",
                               "--cache-file", str(self.cache)],
                              env=env, capture_output=True, text=True, check=False, timeout=60)

    def test_report_prints_the_ranking_offline_without_a_token(self):
        result = self.run_report()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("no score snapshot", result.stdout)
        when = NOW - timedelta(days=2)
        self.snapshot(when, impact_cache(when, {}, ourloc={"a/x": 5}))
        write(self.cache, impact_cache(NOW, {}, ourloc={"a/x": 5, "b/y": 9}))
        result = self.run_report()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        lines = result.stdout.splitlines()
        self.assertIn("2.0 days", lines[0])
        self.assertIn("oldest", lines[0])
        self.assertRegex(lines[2], r"^\s*10\.00\s+\+10\.00\s.*\bb/y\b.*\bnew\b")
        self.assertRegex(lines[3], r"^\s*0\.00\s+-\d+\.\d\d\s.*\ba/x$")


if __name__ == "__main__":
    unittest.main()
