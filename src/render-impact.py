#!/usr/bin/env python3
"""gh-widgets: render the self-hosted "External Impact" SVG."""
import argparse
import importlib.util
import math
import os
import sys
import urllib.error
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path


def _load_sibling(name, remedy):
    path = Path(__file__).resolve().with_name(name)
    if not path.exists():
        raise SystemExit(f"error: render-impact.py cannot find its {name} at {path} ({remedy})")
    spec = importlib.util.spec_from_file_location(Path(name).stem, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"error: cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


common = _load_sibling("ghwidgets_common.py", "install.sh copies both; a partial copy is not usable")

# GH_TOKEN needs `public_repo`; `read:user` is not needed since identity comes from login, databaseId and orgs.
REQUIRED_COMMON = 22
common.check_version(REQUIRED_COMMON)

CACHE_VERSION = 1
DEFAULT_CACHE_FILE = "/var/lib/gh-widgets/impact-cache.json"
TOP_N = 5
DECAY_GRACE_DAYS = 0.0
DECAY_HALF_LIFE_DAYS = 7.0
DECAY_FLOOR = 0.05
ImpactRow = namedtuple("ImpactRow", "score base share ours total repo")
# Re-exported so call sites stay short and patchable.
FONT = common.FONT
THEMES = common.THEMES
gql = common.gql
save_cache = common.save_cache
fmt_short = common.fmt_short
atomic_write_text = common.atomic_write_text
base_card = common.base_card
stamp_cache_notice = common.stamp_cache_notice


def metric_knobs():
    return {
        "z":           common.env_float("GH_WIDGETS_IMPACT_Z", 2.58),
        "pr_gamma":    common.env_float("GH_WIDGETS_IMPACT_PR_GAMMA", 1.0),
        "issue_gamma": common.env_float("GH_WIDGETS_IMPACT_ISSUE_GAMMA", 1.75),
        "loc_gamma":   common.env_float("GH_WIDGETS_IMPACT_LOC_GAMMA", 0.5),
    }


def count_bot_prs():
    name = "GH_WIDGETS_IMPACT_COUNT_BOT_PRS"
    value = os.environ.get(name, "")
    if value not in ("", "0", "1"):
        raise SystemExit(f"error: {name}={value!r} must be empty, 0 or 1")
    return value == "1"


# Validating entry point: the out-of-repo /root/oss-contrib/scripts/impact-picks.py depends on this check; removing it or switching to common.load_cache changes that consumer's behavior.
def load_cache(path):
    cache = common.load_cache(path, CACHE_VERSION)
    common.validate_cache_shape(cache)
    return cache


def cache_complete(cache):
    if not all(k in cache for k in ("fetched_at", "prs", "issues", "totals", "ourloc")):
        return False
    # An older cache cannot supply the default human-only denominator.
    return count_bot_prs() or all("bot_merged_prs" in entry
                                  for entry in cache["totals"].values())


PR_QUERY = common.PR_QUERY


def fetch_pull_requests(token, login, cached_prs=None, max_pages=1000):
    # Passes this module's `gql` so a test patch of it still intercepts the calls.
    return common.fetch_pull_requests(token, login, cached_prs, max_pages,
                                      gql_fn=gql)


def fetch_issues(token, login, cached=None, max_pages=1000):
    return common.fetch_issues(token, login, cached, max_pages, gql_fn=gql)


def fetch_repo_totals(token, repos):
    # The defaultBranchRef oid rides in the same query, so the LOC cache check is free.
    nodes = common.share.public_now(
        token, repos, gql, common.timing_sleep,
        "defaultBranchRef{ name target{ oid } } issues{totalCount} pullRequests(states:MERGED){totalCount}",
        "the PR, issue and LOC sections")
    totals = {}
    for r, node in nodes.items():
        ref = node.get("defaultBranchRef") or {}
        totals[r] = {
            "issues": node["issues"]["totalCount"],
            "merged_prs": node["pullRequests"]["totalCount"],
            "branch": ref.get("name", ""),
            "head": (ref.get("target") or {}).get("oid", ""),
        }
    return totals


BOT_PR_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { mergedAt author { __typename } }
    }
  }
}
"""


BOT_PR_SEARCH_QUERY = """
query($query: String!, $cursor: String) {
  search(query: $query, type: ISSUE, first: 100, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { mergedAt author { __typename } } }
  }
}
"""


def fetch_bot_pr_counts(token, totals, prior=None):
    # Unchanged totals cost no requests. Missing anchors and count drops walk the
    # whole connection, which also reconciles deleted authors and transfers.
    def walk(repo, waterline=""):
        owner, name = repo.split("/", 1)
        cursor, seen, bots, kept, newest = None, {None}, 0, 0, waterline
        while True:
            if waterline:
                page = gql(token, BOT_PR_SEARCH_QUERY, {
                    "query": f"repo:{repo} is:pr is:merged merged:>="
                             + waterline.replace("Z", "+0000"),
                    "cursor": cursor,
                })["search"]
            else:
                page = gql(token, BOT_PR_QUERY, {
                    "owner": owner, "name": name, "cursor": cursor,
                })["repository"]["pullRequests"]
            for node in page["nodes"]:
                # A missed boundary-second merge forces a mismatch recount on growth;
                # otherwise it waits for a drop, mismatch, missing anchor or resync.
                if node["mergedAt"] is None:
                    if not waterline:
                        kept += 1
                        bots += (node.get("author") or {}).get("__typename") == "Bot"
                    continue
                if node["mergedAt"] > waterline:
                    kept += 1
                    bots += (node.get("author") or {}).get("__typename") == "Bot"
                    newest = max(newest, node["mergedAt"])
            info = page["pageInfo"]
            if info["hasNextPage"] is False:
                return kept, bots, newest
            following = info.get("endCursor")
            if info["hasNextPage"] is not True or not following or following in seen:
                raise common.PaginationLimitError(f"bot PR pagination stalled for {repo}")
            seen.add(following)
            cursor = following

    def count(repo):
        saved = (prior or {}).get(repo) or {}
        fresh = totals[repo]["merged_prs"]
        if not fresh:
            return 0, ""
        if "bot_merged_prs" in saved and "bot_waterline" in saved:
            if fresh == saved["merged_prs"]:
                return saved["bot_merged_prs"], saved["bot_waterline"]
            if fresh > saved["merged_prs"]:
                kept, bots, newest = walk(repo, saved["bot_waterline"])
                if kept == fresh - saved["merged_prs"]:
                    return saved["bot_merged_prs"] + bots, newest
        _, bots, newest = walk(repo)
        return bots, newest

    with ThreadPoolExecutor(common.share.MAX_IN_FLIGHT) as pool:
        for repo, (bots, newest) in zip(totals, pool.map(count, totals)):
            totals[repo]["bot_merged_prs"] = bots
            if newest:
                totals[repo]["bot_waterline"] = newest


_LOC_MODULE = _load_sibling("impact_loc.py", "install both files together")
_LOC_MODULE.configure(common)

# Compatibility exports: live-code names stay importable from here, and the wrappers
# below route through this module's aliases so tests and callers can patch them.
DEBUG_TIMING = _LOC_MODULE.DEBUG_TIMING
_TIMINGS = getattr(_LOC_MODULE, "_TIMINGS")
_PHASES = getattr(_LOC_MODULE, "_PHASES")
_T0 = getattr(_LOC_MODULE, "_T0")
BLAME_METHOD = _LOC_MODULE.BLAME_METHOD
_DISAGREEMENTS = getattr(_LOC_MODULE, "_DISAGREEMENTS")

contextlib = _LOC_MODULE.contextlib
shutil = _LOC_MODULE.shutil
subprocess = _LOC_MODULE.subprocess
tempfile = _LOC_MODULE.tempfile
futures = _LOC_MODULE.futures

check_git_fame = _LOC_MODULE.check_git_fame
clone_repo = _LOC_MODULE.clone_repo
git_out = _LOC_MODULE.git_out
our_touched_files = _LOC_MODULE.our_touched_files
our_first_commit_date = _LOC_MODULE.our_first_commit_date
rename_closure = _LOC_MODULE.rename_closure
targeted_counts = _LOC_MODULE.targeted_counts
blamed_lines_for = _LOC_MODULE.blamed_lines_for
blame_repo = _LOC_MODULE.blame_repo
clone_lookahead = _LOC_MODULE.clone_lookahead


def _sync_loc_state():
    _LOC_MODULE.configure(common)
    setattr(_LOC_MODULE, "DEBUG_TIMING", DEBUG_TIMING)
    setattr(_LOC_MODULE, "BLAME_METHOD", BLAME_METHOD)
    setattr(_LOC_MODULE, "_TIMINGS", _TIMINGS)
    setattr(_LOC_MODULE, "_PHASES", _PHASES)
    setattr(_LOC_MODULE, "_T0", _T0)
    setattr(_LOC_MODULE, "_DISAGREEMENTS", _DISAGREEMENTS)


def timed_phase(name):
    _sync_loc_state()
    return _LOC_MODULE.timed_phase(name)


def _record_timing(repo, clone_s, fame_s, total, wait_s=0.0):
    _sync_loc_state()
    return getattr(_LOC_MODULE, "_record_timing")(
        repo, clone_s, fame_s, total, wait_s)


def print_timing_summary():
    _sync_loc_state()
    return _LOC_MODULE.print_timing_summary()


def counts_for(repo, dest, emails, clone_s=0.0, wait_s=0.0):
    _sync_loc_state()
    return _LOC_MODULE.counts_for(repo, dest, emails, clone_s, wait_s)


def print_method_comparison():
    _sync_loc_state()
    return _LOC_MODULE.print_method_comparison()


def check_method_agreement():
    # The fast path under-reports silently when wrong; the exit code is the only signal a scheduled run surfaces.
    disagreed = print_method_comparison()
    if disagreed:
        raise SystemExit(f"error: targeted disagreed with git-fame on "
                         f"{disagreed} repo(s)")


def prefetched_clones(moved, depth=None):
    _sync_loc_state()
    return _LOC_MODULE.prefetched_clones(
        moved, depth, clone_fn=clone_repo, lookahead_fn=clone_lookahead)


def blame_moved(moved, ourloc, emails):
    _sync_loc_state()
    return _LOC_MODULE.blame_moved(
        moved, ourloc, emails, prefetch_fn=prefetched_clones,
        count_fn=counts_for)


def update_loc(candidate_repos, totals, cached_ourloc, resync, emails):
    _sync_loc_state()
    return _LOC_MODULE.update_loc(
        candidate_repos, totals, cached_ourloc, resync, emails,
        blame_fn=blame_moved)


def wilson(w, n, z):
    if n == 0:
        return 0.0
    p = w / n
    d = 1 + z * z / n
    return (p + z * z / (2 * n) - z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / d


def contribution_freshness(stamps, now):
    def weight(stamp):
        if not stamp:
            raise ValueError("impact timestamp is missing")
        try:
            accepted = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(
                f"impact timestamp is invalid: {stamp!r}") from exc
        if accepted.tzinfo is None:
            raise ValueError(f"impact timestamp has no timezone: {stamp!r}")
        age_days = max(0.0, (now - accepted).total_seconds() / (24 * 60 * 60))
        if age_days <= DECAY_GRACE_DAYS:
            return 1.0
        remainder = 2 ** (-(age_days - DECAY_GRACE_DAYS) / DECAY_HALF_LIFE_DAYS)
        return DECAY_FLOOR + (1 - DECAY_FLOOR) * remainder

    return sum(weight(stamp) for stamp in stamps) / len(stamps) if stamps else 1.0


def impact_rows(our_counts, total_of, gamma, z, freshness_of=None):
    # Rows keep their undecayed base so normalisation cannot hide decay.
    rows = []
    for repo, w in our_counts.items():
        n = total_of(repo)
        if w and n:
            base_score = wilson(w, n, z) * (w ** gamma)
            freshness = freshness_of(repo) if freshness_of else 1.0
            rows.append(ImpactRow(base_score * freshness, base_score,
                                  w / n * 100, w, n, repo))
    rows.sort(reverse=True)
    return rows


def pr_table(prs, totals, insiders, knobs, now=None):
    include_bots = count_bot_prs()
    our_merged = {}
    merged_at = {}
    for pr in prs:
        if pr["merged"] and common.is_external(pr, insiders):
            r = pr["repository"]["nameWithOwner"]
            our_merged[r] = our_merged.get(r, 0) + 1
            merged_at.setdefault(r, []).append(
                pr.get("mergedAt") or pr.get("closedAt") or pr.get("updatedAt"))
    now = now or datetime.now(timezone.utc)
    return impact_rows(our_merged,
                       lambda r: (totals.get(r) or {}).get("merged_prs", 0)
                       - (0 if include_bots else
                          (totals.get(r) or {}).get("bot_merged_prs", 0)),
                       knobs["pr_gamma"], knobs["z"],
                       lambda r: contribution_freshness(merged_at[r], now))


def issue_table(issues, totals, insiders, knobs, now=None):
    our_completed = {}
    completed_at = {}
    for it in issues:
        if (it["state"] == "CLOSED" and it["stateReason"] == "COMPLETED"
                and common.is_external(it, insiders)):
            r = it["repository"]["nameWithOwner"]
            our_completed[r] = our_completed.get(r, 0) + 1
            completed_at.setdefault(r, []).append(it.get("closedAt"))
    now = now or datetime.now(timezone.utc)
    return impact_rows(our_completed,
                       lambda r: (totals.get(r) or {}).get("issues", 0),
                       knobs["issue_gamma"], knobs["z"],
                       lambda r: contribution_freshness(completed_at[r], now))


def loc_table(ourloc, knobs):
    our_lines = {r: v["ours"] for r, v in ourloc.items() if "ours" in v}
    return impact_rows(our_lines,
                       lambda r: (ourloc.get(r) or {}).get("total", 0),
                       knobs["loc_gamma"], knobs["z"])


CARD_W = 520


def render_section(C, y, title, rows, accent, top_n=TOP_N):
    parts = [f'<text x="20" y="{y}" fill="{accent}" font-size="11" '
             f'font-weight="600">{title}</text>']
    table_rows = [common.TableRow(
        row.repo, row.score, (fmt_short(row.ours), fmt_short(row.total), f'{common.fmt_sig(row.share)}%'))
        for row in rows]
    table, y = common.render_score_table(
        C, y + 16, table_rows,
        [(290, 'mine', C['cyan']), (340, 'total', C['dim']), (415, 'share', C['gold'])],
        score_label='impact score', accent=accent, empty='no external contributions yet',
        top_n=top_n, relative=True)
    return parts + table, y


def render_impact(C, pr_rows, issue_rows, loc_rows, top_n=TOP_N):
    y = 88
    body = f"""
  <text x="20" y="34" fill="{C['gold']}" font-size="14" font-weight="600">external impact</text>
  <text x="20" y="52" fill="{C['dim']}" font-size="11">contribution to repos outside my own account and orgs</text>
  <line x1="20" y1="64" x2="{CARD_W - 20}" y2="64" stroke="{C['border']}"/>"""
    for i, (title, rows, accent) in enumerate((
            ("Pull Requests", pr_rows, C["blue"]),
            ("Issues", issue_rows, C["green"]),
            ("Live Code", loc_rows, C["purple"]))):
        parts, y = render_section(C, y, title, rows, accent, top_n)
        body += "\n  " + "\n  ".join(parts)
        if i < 2:
            y += 12
            body += (f'\n  <line x1="20" y1="{y}" x2="{CARD_W - 20}" y2="{y}" '
                     f'stroke="{C["border"]}"/>')
            y += 24
    shown_repos = {row.repo for section in (pr_rows, issue_rows, loc_rows)
                   for row in section[:top_n]}
    if not shown_repos:
        return base_card(C, CARD_W, y + 10, body, card="impact", title="External impact",
                         desc="No external contributions to show.")
    if not loc_rows[:top_n]:
        return base_card(
            C, CARD_W, y + 10, body, card="impact", title="External impact",
            desc=f"Shown external repos: {len(shown_repos)}. No live-code rows.")
    return base_card(
        C, CARD_W, y + 10, body, card="impact", title="External impact",
        desc=(f"Shown external repos: {len(shown_repos)}. Top live-code repo "
              f"{loc_rows[0].repo}: {loc_rows[0].ours:,} of "
              f"{loc_rows[0].total:,} lines ({loc_rows[0].share:.1f}%)."))


def positive_int(raw):
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"{value} is not at least 1")
    return value


def score_growers(cache_file):
    """Rank repos by their summed change in the four 0-10 card scores (PR, issue, live code, responsiveness) since a copy about a week old."""
    def card_scores(cache, at):
        # Responsiveness keeps the repos the impact run found public, its offline stand-in for the live visibility check.
        knobs, insiders, prs, totals = metric_knobs(), frozenset(cache["insiders"]), list(cache["prs"].values()), cache["totals"]
        by_repo, _ = resp.turnaround_by_repo([n for n in prs if n["repository"]["nameWithOwner"] in totals], insiders, at)
        return {"pr": pr_table(prs, totals, insiders, knobs, at), "issue": issue_table(cache["issues"], totals, insiders, knobs, at),
                "loc": loc_table(cache["ourloc"], knobs), "responsiveness": resp.rescale(resp.responsiveness_rows(by_repo, resp.metric_knobs())[0])}
    resp = _load_sibling("render-responsiveness.py", "install.sh copies all of them")
    return common.ghwidgets_cache.score_growers(cache_file, load_cache, card_scores)


def parse_args():
    p = argparse.ArgumentParser(
        description="Render the self-hosted External Impact SVG.")
    p.add_argument("--user", default=common.env("GH_WIDGETS_GH_USER"),
                   help="GitHub username (env: GH_WIDGETS_GH_USER)")
    p.add_argument("--token", default=os.environ.get("GH_TOKEN"),
                   help="GitHub PAT (env: GH_TOKEN)")
    p.add_argument("--token-file",
                   default=common.env("GH_WIDGETS_GH_TOKEN_FILE"),
                   help="Read token from a file (env: GH_WIDGETS_GH_TOKEN_FILE)")
    p.add_argument("--out-dir",
                   default=common.env("GH_WIDGETS_OUT_DIR", "./widgets"),
                   help="Where to write the SVG (env: GH_WIDGETS_OUT_DIR)")
    p.add_argument("--theme",
                   default=common.env("GH_WIDGETS_THEME", "tokyonight"),
                   choices=list(THEMES),
                   help="Color theme (env: GH_WIDGETS_THEME)")
    p.add_argument("-n", "--top", type=positive_int, default=TOP_N,
                   metavar="N",
                   help=f"Rows to render per section (default: {TOP_N}). "
                        f"Ranking and the ten-point anchor are unchanged; "
                        f"only how many rows the card shows.")
    p.add_argument("--resync", action="store_true",
                   help="Discard the cache and refetch/re-blame everything")
    p.add_argument("--cache-file",
                   default=common.env("GH_WIDGETS_CACHE_FILE", DEFAULT_CACHE_FILE),
                   help="JSON cache path (env: GH_WIDGETS_CACHE_FILE)")
    p.add_argument("--score-growers", action="store_true", help="Print the repos whose card scores grew most over the last 7 days, from the cache's daily copies; offline, needs no user or token")
    args = p.parse_args()

    if not args.user and not args.score_growers:
        p.error("--user (or env GH_WIDGETS_GH_USER) is required")
    token = args.token
    if not token and args.token_file and not args.score_growers:
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
    if not token and not args.score_growers:
        p.error("--token, --token-file, GH_TOKEN, or GH_WIDGETS_GH_TOKEN_FILE required")
    return args, token


def fetch_all(token, user, cache, resync):  # pylint: disable=too-many-locals
    # Each of the six acquisitions is wrapped in `common.acquisition` so the caller's fallback line names the one that raised.
    with timed_phase("load_share"):
        shared = common.share.load(user)
    # Identity is derived from the token's own account, so joining an org needs no config change.
    if shared is not None:
        identity = shared["identity"]
        me = common.Identity(identity["login"], identity["databaseId"],
                             identity["orgs"], frozenset(identity["insiders"]),
                             frozenset(identity["emails"]))
        prs, issues = shared["prs"], shared["issues"]
        prs_by_id = {node["id"]: node for node in prs}
    else:
        with timed_phase("identity"), common.acquisition("fetch_identity"):
            me = common.fetch_identity(token, user, gql_fn=gql)
        with timed_phase("fetch_prs"), common.acquisition("fetch_pull_requests"):
            prs, prs_by_id = fetch_pull_requests(
                token, me.login, None if resync else cache.get("prs") or None)
        with timed_phase("fetch_issues"), common.acquisition("fetch_issues"):
            issues = fetch_issues(token, me.login, None if resync else cache.get("issues"))
    insiders = me.insiders
    repos = sorted({n["repository"]["nameWithOwner"]
                    for n in prs + issues
                    if common.is_external(n, insiders)})
    with timed_phase("fetch_totals"), common.acquisition("fetch_repo_totals"):
        totals = fetch_repo_totals(token, repos)
    with timed_phase("fetch_bots"), common.acquisition("fetch_bot_pr_counts"):
        if not count_bot_prs():
            fetch_bot_pr_counts(token, totals, {} if resync else cache.get("totals") or {})
        common.validate_cache_shape({"totals": totals})
    merged_repos = {n["repository"]["nameWithOwner"] for n in prs
                    if n["merged"] and common.is_external(n, insiders)}
    with common.acquisition("update_loc"):
        ourloc = update_loc(merged_repos, totals,
                            {} if resync else cache.get("ourloc") or {},
                            resync, me.emails)
    # update_loc keeps cached counts, so drop those for repos outside the totals.
    ourloc = {repo: entry for repo, entry in ourloc.items() if repo in totals}
    return insiders, prs, prs_by_id, issues, totals, ourloc


def write_card(C, out, prs, issues, totals, ourloc, insiders, stale,
               top_n=TOP_N):
    knobs = metric_knobs()
    pr_rows = pr_table(prs, totals, insiders, knobs)
    issue_rows = issue_table(issues, totals, insiders, knobs)
    loc_rows = loc_table(ourloc, knobs)

    with timed_phase("render_svg"):
        svg = render_impact(C, pr_rows, issue_rows, loc_rows, top_n)
        if stale:
            svg = stamp_cache_notice(C, svg, stale)
        atomic_write_text(out / "impact.svg", svg)
    return pr_rows, issue_rows, loc_rows


def print_summary(out, rows, fallback):
    if fallback:
        print(f"fetch failed at {fallback.phase}: {fallback.message}; rendered "
              f"{out}/impact.svg from cache (fetched_at={fallback.fetched_at})")
    else:
        print(f"wrote {out}/impact.svg "
              f"(pr repos={len(rows[0])} issue repos={len(rows[1])} "
              f"loc repos={len(rows[2])})")


@common.timed_run('render-impact')
def main():
    args, token = parse_args()
    if args.score_growers:
        common.ghwidgets_cache.print_score_growers(score_growers(args.cache_file), args.cache_file)
        return
    count_bot_prs()
    # Printed every run so a missing git-fame guard line means "not used" under `targeted`, not "guard broken".
    print(f"blame-method: {BLAME_METHOD}", flush=True)
    if BLAME_METHOD in ("fame", "both"):
        check_git_fame()

    C = THEMES[args.theme]
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    cache = {} if args.resync else load_cache(args.cache_file)

    fallback = None
    try:
        insiders, prs, prs_by_id, issues, totals, ourloc = fetch_all(
            token, args.user, cache, args.resync)
    except Exception as exc:
        # A failed fetch renders from cache and exits 0, but only with a complete cache.
        if not cache_complete(cache):
            # Nothing will carry the label, so drop it.
            common.take_last_acquisition()
            raise
        # "fetch_all" names a failure from outside all six acquisitions.
        fallback = common.CacheFallback(
            cache["fetched_at"], common.take_last_acquisition() or "fetch_all", exc)
        prs = list(cache["prs"].values())
        issues = cache["issues"]
        totals = cache["totals"]
        ourloc = cache["ourloc"]
        # A cache written before identity was cached falls back to the account itself,
        # which can over-report externals for one render.
        insiders = (frozenset(cache["insiders"]) if cache.get("insiders")
                    else common.insider_set(args.user, []))
    else:
        with timed_phase("save_cache"):
            save_cache(args.cache_file, {
                "version": CACHE_VERSION,
                "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "insiders": sorted(insiders),
                "prs": prs_by_id,
                "issues": issues,
                "totals": totals,
                "ourloc": ourloc,
            }, daily_copy=True)

    rows = write_card(C, out, prs, issues, totals, ourloc, insiders,
                      fallback.fetched_at if fallback else None, args.top)
    print_summary(out, rows, fallback)
    print_timing_summary()
    # Last, so a disagreement still leaves the full report in the log.
    check_method_agreement()


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(common.http_error_text(e), file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
