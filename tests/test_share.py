"""Unit-order acquisition sharing, through the real GraphQL client and cards."""
import contextlib
import copy
import io
import json
import os
import re
import sys
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import ghwidgets_share as share
from tests import test_render, test_impact_fallback, test_responsiveness
from tests import _ghw_temp

profile = test_render.render
impact = test_impact_fallback.render_impact
resp = test_responsiveness.resp


def item(node_id, owner="other", *, issue=False, merged=True):
    node = {
        "id": node_id, "number": 1, "url": f"https://github.com/{owner}/repo/1",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "closedAt": "2026-01-02T00:00:00Z" if merged else None,
        "state": "CLOSED" if issue else "MERGED" if merged else "OPEN",
        "repository": {"id": f"R_{owner}", "nameWithOwner": f"{owner}/repo",
                       "url": f"https://github.com/{owner}/repo",
                       "isPrivate": owner == "private",
                       "owner": {"login": owner}},
    }
    if issue:
        node["stateReason"] = "COMPLETED"
    else:
        node.update(merged=merged, mergedAt=node["closedAt"])
    return node


class CountingAPI(test_render.FakeAPI):
    """Strict transport: repeated reads return the same pages, never an empty default."""

    def __init__(self):
        super().__init__()
        self.renderer = ""
        self.counts = Counter()
        self.nodes = [item("live"), item("org", "MyOrg"),
                      item("private", "private"), item("extra", "Added")]
        self.archived = []
        self.issues = [item("I1", issue=True), item("I2", issue=True)]
        self.issues[1].update(state="OPEN", stateReason="REOPENED", closedAt=None)

    def __call__(self, request, **_kwargs):
        payload = json.loads(request.data)
        query, variables = payload["query"], payload.get("variables") or {}
        cursor = variables.get("cursor")
        if "databaseId" in query:
            kind = "identity"
            data = {"user": {"login": "me", "databaseId": 42,
                             "organizations": self.page(
                                 [{"login": "MyOrg" if cursor is None else "SecondOrg", "viewerCanAdminister": True}],
                                 "org-next" if cursor is None else None)}}
        elif "user(login:" in query and "pullRequests" in query:
            kind = "sweep" if "states: [MERGED]" in query else "prs"
            nodes = [] if "states: [OPEN, CLOSED]" in query else self.nodes
            if "states: [OPEN, CLOSED, MERGED]" in query:
                nodes = nodes[:2] if cursor is None else nodes[2:] + self.archived
                next_cursor = "pr-next" if cursor is None else None
            else:
                next_cursor = None
            data = {"user": {"pullRequests": self.page(nodes, next_cursor)}}
        elif "user(login:" in query and "issues" in query:
            kind = "issues"
            data = {"user": {"issues": self.page(
                [self.issues[0 if cursor is None else 1]],
                "issue-next" if cursor is None else None)}}
        elif "author { __typename }" in query:
            kind = "bots"
            data = {"repository": {"pullRequests": self.page([])}}
        elif "a0: repository" in query:
            kind = "totals"
            data = {alias: {"isPrivate": False, "defaultBranchRef": None,
                            "issues": {"totalCount": 10},
                            "pullRequests": {"totalCount": 10}}
                    for alias in re.findall(r"(a\d+): repository", query)}
        else:
            kinds = ("starredRepositories", "organizations", "repositories", "contributionCalendar")
            kind = next((name for name in kinds if name in query), None)
            if kind is None:
                raise AssertionError(f"unmodelled query: {query}")
            data = super().__call__("t", query, variables)
        self.counts[self.renderer, kind, cursor] += 1
        return contextlib.closing(io.BytesIO(json.dumps({"data": data}).encode()))

    @staticmethod
    def page(nodes, cursor=None):
        return {"nodes": nodes, "pageInfo": {
            "hasNextPage": cursor is not None, "endCursor": cursor}}


class UnitSharing(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(_ghw_temp.tempdir()))
        self.api = CountingAPI()
        self.output = io.StringIO()
        self.profile_cache = self.root / "cache.json"
        self.impact_cache = self.root / "impact-cache.json"
        self.environment = {
            "GH_WIDGETS_SHARE_DIR": str(self.root / "share"),
            "GH_WIDGETS_CACHE_FILE": str(self.profile_cache),
            "GH_WIDGETS_GH_EXTRA_ORGS": "",
            "GH_WIDGETS_GH_EXTRA_INSIDERS": "Added",
            "GH_WIDGETS_GH_EXTRA_EMAILS": "extra@example.org",
            "GH_WIDGETS_RESP_MIN_PRS": "1", "INVOCATION_ID": "unit-run-one",
        }

    def run_renderer(self, module, *, resync=False):
        self.api.renderer = module.__name__
        argv = [module.__file__, "--user", "me", "--token", "t",
                "--out-dir", str(self.root / "out")]
        if module is not profile:
            argv += ["--cache-file", str(self.impact_cache)]
        if resync and module is not resp:
            argv.append("--resync")
        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(sys, "argv", argv), \
                mock.patch("urllib.request.urlopen", self.api), \
                mock.patch.object(impact, "update_loc", return_value={}), \
                mock.patch.object(module.common, "DEBUG_TIMING", True), \
                contextlib.redirect_stdout(self.output):
            module.main()

    def test_three_renderers_share_pages_and_preserve_both_pr_caches(self):
        for resync in (False, True):
            with self.subTest(resync=resync):
                self.api.counts.clear()
                cached = test_render.complete_cache()
                cached["prs"] = {"profile-only": item("profile-only")}
                profile.save_cache(self.profile_cache, cached)
                impact.save_cache(self.impact_cache, {
                    "version": 1, "prs": {"impact-only": item("impact-only")}})
                for module in (profile, impact, resp):
                    self.run_renderer(module, resync=resync)
                counts = self.api.counts
                self.assertEqual(sum(n for (_, kind, _), n in counts.items()
                                     if kind == "issues"), 2)
                self.assertEqual(counts[profile.__name__, "issues", None], 1)
                self.assertEqual(counts[profile.__name__, "issues", "issue-next"], 1)
                self.assertEqual(sum(n for (_, kind, cursor), n in counts.items()
                                     if kind == "prs" and cursor is None), 1)
                self.assertEqual(counts[profile.__name__, "sweep", None], 0 if resync else 1)
                # Only the visibility batch: a shared node's isPrivate can be stale.
                self.assertEqual({key: n for key, n in counts.items() if key[0] == resp.__name__ and n},
                                 {(resp.__name__, "totals", None): 1})
                self.assertEqual(sum(n for (_, kind, _), n in counts.items()
                                     if kind == "identity"), 2)
                for path in (self.profile_cache, self.impact_cache):
                    self.assertEqual(set(json.loads(path.read_text())["prs"]),
                                     {"profile-only", "impact-only", "live",
                                      "org", "private", "extra"})
                    self.assertEqual(json.loads(path.read_text())["issues"][1]["state"], "OPEN")
                svg = (self.root / "out" / "responsiveness.svg").read_text()
                self.assertIn("other/repo", svg)
                self.assertNotIn("MyOrg/repo", svg)
                self.assertNotIn("Added/repo", svg)
                self.assertNotIn("private/repo", svg)
                text = self.output.getvalue().split("=== render-responsiveness timing ===")[-1]
                self.assertIn("graphql: count=1 ", text)

    def test_standalone_renderers_still_fetch_live(self):
        self.environment["GH_WIDGETS_SHARE_DIR"] = ""
        for module in (profile, impact, resp):
            self.run_renderer(module)
            self.assertGreater(sum(n for (renderer, _, _), n in self.api.counts.items()
                                   if renderer == module.__name__), 0)
        self.assertIn((resp.__name__, "identity", None), self.api.counts)
        self.assertIn((resp.__name__, "prs", None), self.api.counts)

    def test_cold_unit_pages_prs_once_and_shares_the_complete_set(self):
        for module in (profile, impact, resp):
            self.run_renderer(module)
        self.assertEqual(self.api.counts[profile.__name__, "prs", None], 1)
        self.assertEqual(self.api.counts[profile.__name__, "prs", "pr-next"], 1)
        self.assertEqual(sum(n for (renderer, kind, _), n in self.api.counts.items()
                             if renderer in (impact.__name__, resp.__name__)
                             and kind in ("prs", "sweep", "identity", "issues")), 0)
        for path in (self.profile_cache, self.impact_cache):
            self.assertEqual(set(json.loads(path.read_text())["prs"]),
                             {"live", "org", "private", "extra"})

    def test_timestamp_repair_is_shared_without_another_acquisition(self):
        cached = test_render.complete_cache()
        cached["prs"] = {"repair": {**item("repair", merged=False), "merged": True}}
        profile.save_cache(self.profile_cache, cached)
        self.api.archived = [item("repair")]
        for module in (profile, impact, resp):
            self.run_renderer(module)
        self.assertEqual(self.api.counts[profile.__name__, "sweep", None], 1)
        self.assertEqual(self.api.counts[profile.__name__, "prs", None], 2)
        for path in (self.profile_cache, self.impact_cache):
            node = json.loads(path.read_text())["prs"]["repair"]
            self.assertTrue(node["merged"])
            self.assertEqual(node["mergedAt"], "2026-01-02T00:00:00Z")

    def test_invalid_shares_fetch_live_and_name_the_failed_acquisition(self):
        self.run_renderer(profile)
        path = self.root / "share" / "authored.json"
        valid = path.read_text()
        invalid = json.loads(valid)
        invalid["identity"]["databaseId"] = True
        for contents, reason in ((None, "artifact absent"),
                                 ('{"identity":', "bad share JSON"),
                                 (json.dumps(invalid), "validation failure")):
            for module in (impact, resp):
                with self.subTest(reason=reason, renderer=module.__name__):
                    if contents is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_text(contents)
                    self.api.counts.clear()
                    self.output.truncate(0)
                    self.output.seek(0)
                    self.run_renderer(module)
                    self.assertIn(reason, self.output.getvalue())
                    self.assertIn((module.__name__, "identity", None), self.api.counts)
                    self.assertIn("other/repo", (self.root / "out" / (
                        "impact.svg" if module is impact else "responsiveness.svg")).read_text())
                    # The share rejection must not mask the actual network failure.
                    with mock.patch.object(module, "fetch_pull_requests",
                                           side_effect=RuntimeError("offline")):
                        self.run_renderer(module)
                    self.assertIn("fetch failed at fetch_pull_requests: offline",
                                  self.output.getvalue())

    def test_failed_producer_invalidates_previous_share_and_keeps_timestamp(self):
        self.run_renderer(profile)
        cache_before = self.profile_cache.read_bytes()
        timestamp = json.loads(cache_before)["fetched_at"]
        with mock.patch.object(profile, "fetch_issues", side_effect=RuntimeError("offline")):
            self.run_renderer(profile)
        self.assertFalse((self.root / "share" / "authored.json").exists())
        self.assertEqual(self.profile_cache.read_bytes(), cache_before)
        self.assertIn("fetch failed at fetch_issues: offline", self.output.getvalue())
        self.assertEqual((self.root / "out" / "last-updated.txt").read_text(), timestamp)

    def test_shared_identity_uses_writer_environment_without_rederiving(self):
        self.run_renderer(profile)
        self.environment.update(GH_WIDGETS_GH_EXTRA_INSIDERS="",
                                GH_WIDGETS_GH_EXTRA_EMAILS="")
        with mock.patch.object(impact, "update_loc", return_value={}) as update:
            with mock.patch.dict(os.environ, self.environment), \
                    mock.patch("urllib.request.urlopen", self.api):
                insiders, *_rest = impact.fetch_all("t", "me", {}, False)
            self.assertIn("extra@example.org", update.call_args.args[-1])
        self.assertIn("added", insiders)
        self.assertIn("secondorg", insiders)
        self.run_renderer(resp)
        self.assertNotIn("Added/repo", (self.root / "out" / "responsiveness.svg").read_text())

    def test_both_units_opt_in_to_separate_share_directories(self):
        root = Path(__file__).resolve().parents[1]
        for unit in ("gh-widgets.service", "gh-widgets-resync.service"):
            self.assertIn("Environment=GH_WIDGETS_SHARE_DIR=/var/lib/gh-widgets/share/%n",
                          (root / "units" / unit).read_text().splitlines())


class ShareValidation(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "version": 1, "invocation_id": "run",
            "identity": {"login": "me", "databaseId": 42, "orgs": ["org"],
                         "insiders": ["me", "org"], "emails": ["me@example.org"]},
            "issues": [item("I1", issue=True)], "prs": [item("P1")],
        }

    def test_each_identity_field_is_validated(self):
        for field, values in {
                "login": ("", " ", None, 42), "databaseId": (True, 0, -1, "42", None),
                "orgs": ({}, [None], [""]), "insiders": (None, [1], [" "]),
                "emails": ("me@example.org", [False], [""])}.items():
            for value in values:
                payload = copy.deepcopy(self.payload)
                payload["identity"][field] = value
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    share.validate(payload)
            payload = copy.deepcopy(self.payload)
            del payload["identity"][field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                share.validate(payload)

    def test_nested_inputs_and_schema_are_validated(self):
        corruptions = (
            (("version",), True), (("invocation_id",), None),
            (("identity", "unknown"), "extra"), (("issues",), {}), (("prs",), None),
            (("prs", 0, "id"), ""), (("prs", 0, "merged"), 1),
            (("issues", 0, "state"), "MERGED"), (("issues", 0, "stateReason"), 1),
            (("prs", 0, "createdAt"), "yesterday"), (("prs", 0, "number"), True),
            (("prs", 0, "repository", "isPrivate"), 0),
            (("prs", 0, "repository", "owner", "login"), None),
            (("prs", 0, "repository", "nameWithOwner"), ""),
        )
        for path, value in corruptions:
            payload = copy.deepcopy(self.payload)
            parent: dict = payload
            for key in path[:-1]:
                parent = parent[key]
            parent[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                share.validate(payload)
        self.payload["prs"] *= 2
        with self.assertRaises(ValueError):
            share.validate(self.payload)

    def test_account_and_unit_mismatches_fetch_live(self):
        with _ghw_temp.tempdir() as directory, \
                mock.patch.dict(os.environ, {"GH_WIDGETS_SHARE_DIR": directory,
                                             "INVOCATION_ID": "run"}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            Path(directory, "authored.json").write_text(json.dumps(self.payload), encoding="utf-8")
            self.assertIsNone(share.load("someone-else"))
            self.payload["invocation_id"] = "previous-run"
            Path(directory, "authored.json").write_text(json.dumps(self.payload), encoding="utf-8")
            self.assertIsNone(share.load("me"))
            with mock.patch.object(share.Path, "read_text", side_effect=PermissionError("denied")):
                self.assertIsNone(share.load("me"))
            Path(directory, "authored.json").write_bytes(b"\xff")
            self.assertIsNone(share.load("me"))
        self.assertIn("account mismatch", output.getvalue())
        self.assertIn("unit invocation mismatch", output.getvalue())
        self.assertIn("artifact unreadable", output.getvalue())
        self.assertIn("bad share JSON", output.getvalue())

    def test_locked_atomic_write_and_invalid_input_preserve_previous_artifact(self):
        identity = profile.common.Identity("me", 42, ["org"], {"me", "org"}, {"email"})
        with _ghw_temp.tempdir() as directory, \
                mock.patch.dict(os.environ, {"GH_WIDGETS_SHARE_DIR": directory,
                                             "INVOCATION_ID": "run"}):
            path = share.begin()
            assert path is not None
            share.write(path, identity, self.payload["issues"], self.payload["prs"])
            before = path.read_bytes()
            with mock.patch.object(share.ghwidgets_cache, "cache_lock") as lock:
                lock.return_value.__enter__.return_value = False
                with self.assertRaises(TimeoutError):
                    share.write(path, identity, [], [])
                with self.assertRaises(TimeoutError):
                    share.begin()
            with mock.patch.object(share.ghwidgets_cache.os, "replace",
                                   side_effect=OSError("disk full")), self.assertRaises(OSError):
                share.write(path, identity, [], [])
            with self.assertRaises(ValueError):
                share.write(path, identity._replace(database_id=0), [], [])
            self.assertEqual(path.read_bytes(), before)
            loaded = share.load("ME")
            assert loaded is not None
            self.assertEqual(loaded["prs"][0]["id"], "P1")


class PullRequestCache(unittest.TestCase):
    def big_numbers(self, svg):
        # The six 36px figures on external.svg, in render order:
        # PR opened/merged/repos, then issue opened/accepted/repos.
        return re.findall(r'font-size="36"[^>]*>([^<]+)</text>', svg)

    def test_open_to_merged_transition_counts_exactly_once(self):
        with _ghw_temp.tempdir() as td:
            cache_file = Path(td) / "cache.json"
            out = Path(td) / "out"
            api = test_render.FakeAPI()
            api.full_calendar = test_render.recent_days(3)
            pr = {"id": "P1", "merged": False, "repository": test_render.EXTERNAL_REPO}

            api.pr_pages = [[pr]]
            test_render.run_main(api, out, cache_file)
            nums = self.big_numbers((out / "external.svg").read_text())
            self.assertEqual(nums[:3], ["1", "0", "1"])

            # Run 2 (warm): the merged PR no longer comes back from the OPEN/CLOSED
            # query, so it must move to the cached half and count once.
            api.calls.clear()
            api.pr_pages = [[]]
            api.looked_up = {"P1": {**pr, "merged": True}}
            test_render.run_main(api, out, cache_file)
            nums = self.big_numbers((out / "external.svg").read_text())
            self.assertEqual(nums[:3], ["1", "1", "1"])

            pr_queries = [q for q, _ in api.calls if "pullRequests" in q]
            self.assertEqual(len(pr_queries), 2)
            self.assertIn("[OPEN, CLOSED]", pr_queries[0])
            self.assertNotIn("MERGED", pr_queries[0])
            # A warm run also makes one single-page MERGED sweep, so a PR opened and
            # merged between renders is not lost.
            self.assertIn("[MERGED]", pr_queries[1])
            self.assertTrue(profile.load_cache(cache_file)["prs"]["P1"]["merged"])

            # Run 3: the repository is gone, so its PR stays cached but leaves the card.
            api.gone_repos = {test_render.EXTERNAL_REPO["nameWithOwner"]}
            test_render.run_main(api, out, cache_file)
            self.assertEqual(self.big_numbers((out / "external.svg").read_text())[:3], ["0", "0", "0"])
            self.assertIn("P1", profile.load_cache(cache_file)["prs"])


class IssueCache(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(_ghw_temp.tempdir()))
        self.cache_file = self.root / "cache.json"
        self.api = test_render.FakeAPI()
        self.api.full_calendar = test_render.recent_days(3)

    def render(self, *issues):
        self.api.calls.clear()
        self.api.issues = list(issues)
        test_render.run_main(self.api, self.root / "out", self.cache_file)
        svg = (self.root / "out" / "external.svg").read_text()
        return re.findall(r'font-size="36"[^>]*>([^<]+)</text>', svg)[3:]

    def asked_since(self):
        return [variables["since"] for query, variables in self.api.calls if "issues(" in query]

    def issue(self, number, updated, reason=None, name="other/proj"):
        return {"id": f"I{number}", "updatedAt": updated, "state": "CLOSED" if reason else "OPEN",
                "stateReason": reason, "repository": {**test_render.EXTERNAL_REPO, "nameWithOwner": name}}

    def test_a_warm_run_reads_only_the_issues_changed_since_the_cached_ones(self):
        opened = self.issue(1, "2026-12-31T09:30:00Z")
        self.assertEqual(self.render(opened, self.issue(2, "2026-12-30T09:30:00Z", name="other/gone")), ["2", "0", "2"])
        self.assertEqual(self.asked_since(), [None])
        completed = self.issue(1, "2026-12-31T10:00:00Z", "COMPLETED")
        self.assertEqual(self.render(completed), ["2", "1", "2"])
        self.assertEqual(self.asked_since(), ["2026-12-31T08:30:00+00:00"])
        # A repository made private changes none of its issues, so only the public check sees it.
        self.api.gone_repos = {"other/gone"}
        self.assertEqual(self.render(), ["1", "1", "1"])
        self.assertEqual({node["id"] for node in profile.load_cache(self.cache_file)["issues"]}, {"I1", "I2"})

    def test_a_resync_reads_every_issue(self):
        self.render(self.issue(1, "2026-12-31T09:30:00Z"))
        self.api.calls.clear()
        self.api.issues = []
        with mock.patch.object(profile, "gql", self.api), mock.patch.dict(os.environ, {"GH_WIDGETS_SHARE_DIR": ""}):
            _user, _prs, issues, _fallback = profile.load_inputs(
                SimpleNamespace(user="me", resync=True), "t", self.cache_file)
        self.assertEqual((issues, self.asked_since()), ([], [None]))

    def test_a_standalone_impact_run_passes_its_cached_issues_unless_resyncing(self):
        cache = {"issues": [self.issue(1, "2026-12-31T09:30:00Z")]}
        for resync, expected in ((False, cache["issues"]), (True, None)):
            with self.subTest(resync=resync), \
                    mock.patch.dict(os.environ, {"GH_WIDGETS_SHARE_DIR": ""}), \
                    mock.patch.object(impact.common, "fetch_identity", return_value=mock.Mock(login="me", insiders=frozenset())), \
                    mock.patch.object(impact, "fetch_pull_requests", return_value=([], {})), \
                    mock.patch.object(impact, "fetch_issues", return_value=[]) as fetch:
                impact.fetch_all("t", "me", cache, resync)
            self.assertEqual(fetch.call_args.args[2], expected)


if __name__ == "__main__":
    unittest.main()
