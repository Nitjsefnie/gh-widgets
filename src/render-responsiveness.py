#!/usr/bin/env python3
"""gh-widgets: render the self-hosted "External Responsiveness" SVG."""
import argparse
import importlib.util
import os
import statistics
import sys
import urllib.error
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _load_common():
    path = Path(__file__).resolve().with_name("ghwidgets_common.py")
    if not path.exists():
        raise SystemExit(
            f"error: render-responsiveness.py cannot find its "
            f"ghwidgets_common.py at {path} (install.sh copies all of them; "
            f"a partial copy is not usable)")
    spec = importlib.util.spec_from_file_location("ghwidgets_common", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"error: cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


common = _load_common()

REQUIRED_COMMON = 21
common.check_version(REQUIRED_COMMON)

# The cache is shared with render-impact.py and this is the schema version it writes; writing a
# newer layout's keys into an older one would corrupt it instead of failing.
IMPACT_CACHE_VERSION = 1
DEFAULT_CACHE_FILE = "/var/lib/gh-widgets/impact-cache.json"

TOP_N = 10
STALE_AFTER_H = 24        # cache older than this earns the stamp

# Re-exported so call sites stay short and patchable.
FONT = common.FONT
THEMES = common.THEMES
gql = common.gql
atomic_write_text = common.atomic_write_text
base_card = common.base_card
stamp_cache_notice = common.stamp_cache_notice

Row = namedtuple("Row", "raw n hours repo")
Scored = namedtuple("Scored", "score n hours repo")


def metric_knobs():
    return {
        "gamma":     common.env_float("GH_WIDGETS_RESP_GAMMA", 0.5),
        "half_life": common.env_float("GH_WIDGETS_RESP_HALF_LIFE_H", 24.0),
        "min_prs":   int(common.env_float("GH_WIDGETS_RESP_MIN_PRS", 3)),
    }


def fetch_pull_requests(token, login, cached_prs=None, max_pages=1000):
    # Passes this module's `gql` so a test patch of it still intercepts the calls.
    return common.fetch_pull_requests(token, login, cached_prs, max_pages,
                                      gql_fn=gql)


def fetch_prs(token, user, cached_prs):
    # The insider set is derived from the token's account, so this script need not wait for render-impact.py to cache one.
    # prs_by_id is what gets persisted, matching render-impact.py's key.
    with common.timing.track("phase", "load_share"):
        shared = common.share.load(user)
    if shared is not None:
        prs = shared["prs"]
        return (frozenset(shared["identity"]["insiders"]), prs,
                {node["id"]: node for node in prs})
    # Each acquisition is wrapped so the caller's fallback line names the one that raised.
    with common.acquisition("fetch_identity"):
        me = common.fetch_identity(token, user, gql_fn=gql)
    with common.acquisition("fetch_pull_requests"):
        prs, prs_by_id = fetch_pull_requests(token, me.login, cached_prs)
    return me.insiders, prs, prs_by_id


def parse_ts(s):
    # fromisoformat reads a trailing Z only from 3.11 and this repo supports 3.9+.
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def turnaround_hours(node, now):
    # An open PR counts at its current age: scoring merges alone would make a repo that never answers look perfect.
    # closedAt stands in for a missing mergedAt: fetch_pull_requests infers a merge from the PR
    # leaving the OPEN/CLOSED set, leaving both timestamps unset until the next MERGED sweep or --resync.
    created = node.get("createdAt")
    if not created:
        return None
    if node.get("merged"):
        end = node.get("mergedAt") or node.get("closedAt")
        if not end:
            return None
        end = parse_ts(end)
    else:
        end = now
    hours = (end - parse_ts(created)).total_seconds() / 3600
    return max(hours, 0.0)  # clock skew


def turnaround_by_repo(prs, insiders, now=None):
    # Closed-unmerged PRs are excluded: they were answered, so their wait says nothing about hanging work.
    # Merged PRs frozen in a cache from before timestamps existed have none until `render-impact.py --resync`; they are counted as skipped.
    now = now or datetime.now(timezone.utc)
    by_repo = {}
    skipped = 0
    for node in prs:
        live = node.get("state") == "OPEN" and not node.get("merged")
        if not (node.get("merged") or live):
            continue
        if not common.is_external(node, insiders):
            continue
        hours = turnaround_hours(node, now)
        if hours is None:
            skipped += 1
            continue
        by_repo.setdefault(node["repository"]["nameWithOwner"], []).append(hours)
    return by_repo, skipped


def _percentile(sorted_values, q):
    # Matches numpy.percentile(..., method="linear"); q is in [0, 1].
    n = len(sorted_values)
    if n == 0:
        raise ValueError("percentile of empty sequence")
    if n == 1:
        return sorted_values[0]
    idx = (n - 1) * q
    low = int(idx)
    high = low + 1
    if high >= n:
        return sorted_values[-1]
    weight = idx - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def trimmed_mean(values):
    if len(values) < 4:
        return sum(values) / len(values)
    sorted_values = sorted(values)
    p10 = _percentile(sorted_values, 0.1)
    p90 = _percentile(sorted_values, 0.9)
    included = [v for v in sorted_values if p10 <= v <= p90]
    if not included:
        return sum(values) / len(values)
    return sum(included) / len(included)


def volume(n, knobs):
    # Diminishing returns, like the live-code gamma in render-impact.py.
    return n ** knobs["gamma"]


def speed(hours, knobs):
    # Hyperbolic rather than exponential so a slow repo still scores something.
    return 1.0 / (1.0 + hours / knobs["half_life"])


def responsiveness_rows(by_repo, knobs):
    # Trimmed mean (p10..p90) drops holiday-weekend outliers; under 4 PRs it is the plain mean.
    # Repos below the floor are unranked: one or two samples estimate nothing.
    rows, excluded_repos, excluded_prs = [], 0, 0
    for repo, hours in by_repo.items():
        if len(hours) < knobs["min_prs"]:
            excluded_repos += 1
            excluded_prs += len(hours)
            continue
        t = trimmed_mean(hours)
        rows.append(Row(volume(len(hours), knobs) * speed(t, knobs),
                        len(hours), t, repo))
    # Total order on ties, so a re-render cannot reshuffle equal rows.
    rows.sort(key=lambda r: (-r.raw, -r.n, r.repo))
    return rows, excluded_repos, excluded_prs


def rescale(rows):
    if not rows:
        return []
    best = rows[0].raw or 1
    return [Scored(r.raw / best * SCORE_MAX, r.n, r.hours, r.repo)
            for r in rows]


def fmt_duration(hours):
    # Boundaries use the rounded value, so the card never prints '60 min' or '24.0 h'.
    minutes = round(hours * 60)
    if minutes < 60:
        return f"{minutes} min" if minutes else "<1 min"
    if round(hours, 1) < 24:
        return f"{common.fmt_sig(max(hours, 1))} h"
    return f"{common.fmt_sig(max(hours / 24, 1))} d"


CARD_W = 520
SCORE_MAX = 10.0  # displayed score of the leader; the rest scale to it


def plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def render_rows(C, y, scored):
    rows = [common.TableRow(row.repo, row.score, (common.fmt_short(row.n), fmt_duration(row.hours)))
            for row in scored]
    return common.render_score_table(
        C, y, rows, [(300, 'PRs', C['cyan']), (390, 'avg wait', C['gold'])],
        score_label='responsiveness', accent=C['green'], empty='no external PRs yet')


def render_responsiveness(C, scored):
    # The floor and top-N cut are deliberately not on the card; main() prints them.
    y = 88
    body = f"""
  <text x="20" y="34" fill="{C['gold']}" font-size="14" font-weight="600">external responsiveness</text>
  <text x="20" y="52" fill="{C['dim']}" font-size="11">how fast my work lands outside my own account</text>
  <line x1="20" y1="64" x2="{CARD_W - 20}" y2="64" stroke="{C['border']}"/>"""
    parts, y = render_rows(C, y, scored)
    body += "\n  " + "\n  ".join(parts)
    if scored:
        measured_prs = sum(row.n for row in scored)
        median_wait = statistics.median(row.hours for row in scored)
        desc = (f"Measured external PRs: {measured_prs} across "
                f"{len(scored)} shown repos; median per-repo average wait: "
                f"{fmt_duration(median_wait)}.")
    else:
        desc = "No external PRs yet."
    return base_card(C, CARD_W, y + 10, body,
                     card="responsiveness",
                     title="External responsiveness", desc=desc)


def parse_args():
    p = argparse.ArgumentParser(
        description="Render the self-hosted External Responsiveness SVG.")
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
    p.add_argument("--cache-file",
                   default=common.env("GH_WIDGETS_CACHE_FILE",
                                      DEFAULT_CACHE_FILE),
                   help="JSON cache path, shared with render-impact.py "
                        "(env: GH_WIDGETS_CACHE_FILE)")
    args = p.parse_args()

    if not args.user:
        p.error("--user (or env GH_WIDGETS_GH_USER) is required")
    token = args.token
    if not token and args.token_file:
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
    if not token:
        p.error("--token, --token-file, GH_TOKEN, or "
                "GH_WIDGETS_GH_TOKEN_FILE required")
    return args, token


def read_impact_cache(path, user):
    # Degraded path only. Returns None rather than raising so the caller re-raises the fetch's own error.
    # A cache with no insider set degrades to the account itself for one render, which can over-report externals.
    cache = common.load_cache(path, IMPACT_CACHE_VERSION)
    if not cache or not cache.get("prs"):
        return None
    insiders = (frozenset(cache["insiders"]) if cache.get("insiders")
                else common.insider_set(user, []))
    return list(cache["prs"].values()), insiders, cache.get("prs_fetched_at") or cache.get("fetched_at")


def update_pr_cache(path, insiders, prs_by_id):
    # Only the PR half is written; `ourloc` (the git-blame result render-impact.py cannot cheaply rebuild) and the other keys pass through.
    # `fetched_at` stays render-impact.py's: moving it would make a stale `ourloc` look fresh, so this script stamps `prs_fetched_at`.
    return common.merge_cache(path, IMPACT_CACHE_VERSION, {
        "prs_fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "insiders": sorted(insiders),
        "prs": prs_by_id,
    })


def cache_is_stale(fetched_at, now=None):
    # PR data refreshes hourly, so a day-old cache means a real outage, not a blip.
    # A stamp ahead of now (clock set back) is stale at once, else the badge stays off while the clock is wrong.
    if not fetched_at:
        return False
    try:
        stamped = datetime.fromisoformat(fetched_at)
    except ValueError:
        return True
    now = now or datetime.now(stamped.tzinfo)
    return stamped > now or (now - stamped) > timedelta(hours=STALE_AFTER_H)


def build_card(C, prs, insiders, knobs):
    # `notes` carries out to stdout what the card deliberately does not say.
    by_repo, skipped = turnaround_by_repo(prs, insiders)  # ages open PRs to now
    rows, excluded_repos, excluded_prs = responsiveness_rows(by_repo, knobs)
    scored = rescale(rows)[:TOP_N]
    notes = {"shown": len(scored), "ranked": len(rows),
             "excluded_repos": excluded_repos, "excluded_prs": excluded_prs,
             "skipped": skipped, "min_prs": knobs["min_prs"]}
    return render_responsiveness(C, scored), notes


def load_inputs(args, token):
    cache = common.load_cache(args.cache_file, IMPACT_CACHE_VERSION)
    try:
        insiders, prs, prs_by_id = fetch_prs(token, args.user, cache.get("prs") or None)
        with common.acquisition("fetch_public_repos"):  # a cached node's isPrivate can be stale
            public = common.share.public_now(token, sorted({n["repository"]["nameWithOwner"] for n in prs if common.is_external(n, insiders)}),
                                             gql, common.timing_sleep, dropped_from="the responsiveness card")
        prs = [n for n in prs if n["repository"]["nameWithOwner"] in public]
    except Exception as exc:
        # A failed fetch renders from the cache and exits 0, but only with a usable one.
        # The cache is never written on this path: it holds the only data there is.
        cached = read_impact_cache(args.cache_file, args.user)
        if cached is None:
            # Nothing will carry the label, so drop it.
            common.take_last_acquisition()
            raise
        prs, insiders, stale = cached
        # "fetch_prs" names a failure from outside both acquisitions.
        fallback = common.CacheFallback(stale, common.take_last_acquisition() or "fetch_prs", exc)
    else:
        update_pr_cache(args.cache_file, insiders, prs_by_id)
        fallback = None
    return prs, insiders, fallback


@common.timed_run('render-responsiveness')
def main():
    args, token = parse_args()

    C = THEMES[args.theme]
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    with common.timing.track('phase', 'load_inputs'):
        prs, insiders, fallback = load_inputs(args, token)
    stale = fallback.fetched_at if fallback else None
    with common.timing.track('phase', 'render_svg'):
        svg, notes = build_card(C, prs, insiders, metric_knobs())
    if stale and cache_is_stale(stale):
        # The stamp is a caveat shown only when the data is old enough to mislead.
        svg = stamp_cache_notice(C, svg, stale)
    atomic_write_text(out / "responsiveness.svg", svg)

    if fallback:
        print(f"fetch failed at {fallback.phase}: {fallback.message}; rendered "
              f"{out}/responsiveness.svg from cache "
              f"(fetched_at={stale}, showing {notes['shown']} of "
              f"{notes['ranked']} ranked)")
    else:
        print(f"wrote {out}/responsiveness.svg "
              f"(showing {notes['shown']} of {notes['ranked']} ranked)")
    # Tells an operator of a thin board whether repos fell below the floor or lacked a cached merge time.
    if notes["excluded_repos"]:
        print(f"  {plural(notes['excluded_repos'], 'repo')} "
              f"({plural(notes['excluded_prs'], 'PR')}) below the "
              f"n >= {notes['min_prs']} floor")
    if notes["skipped"]:
        print(f"  {plural(notes['skipped'], 'merged PR')} skipped: no cached "
              f"merge time (run render-impact.py --resync)")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(common.http_error_text(e), file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
