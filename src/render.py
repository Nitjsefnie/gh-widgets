#!/usr/bin/env python3
"""Render self-hosted GitHub stat SVGs (stdlib only, Python 3.9+)."""
import argparse
import importlib.util
import itertools
import math
import os
import sys
import unicodedata
import urllib.error
from calendar import monthrange
from collections import namedtuple
from concurrent import futures
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional


def _load_common():
    # By path: deployment renames this file to render-gh-widgets.py, so a
    # name import would depend on the script's filename and sys.path.
    path = Path(__file__).resolve().with_name("ghwidgets_common.py")
    if not path.exists():
        raise SystemExit(
            f"error: {path} is missing — it must sit beside this script "
            f"(install.sh copies both; a partial copy is not usable)")
    spec = importlib.util.spec_from_file_location("ghwidgets_common", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"error: cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


common = _load_common()

# A mismatch means one file was copied without the other; fail here rather
# than render wrong numbers from a stale module.
REQUIRED_COMMON = 22
common.check_version(REQUIRED_COMMON)

# Re-exported; call sites resolve them through module globals so tests can patch `gql`.
FONT = common.FONT
THEMES = common.THEMES
gql = common.gql
save_cache = common.save_cache
fmt_short = common.fmt_short
xml_escape = common.xml_escape
xml_color = common.xml_color
atomic_write_text = common.atomic_write_text
base_card = common.base_card
stamp_cache_notice = common.stamp_cache_notice
CacheFallback = common.CacheFallback

# v4: cached org nodes carry the admin flag; older caches are refetched.
CACHE_VERSION = 4
DEFAULT_CACHE_FILE = "/var/lib/gh-widgets/cache.json"

# WCAG non-text contrast.
LANGUAGE_MIN_CONTRAST = 3.0
# CIE76 distance 20 separates the neighboring blues (distance about 16).
LANGUAGE_MIN_DELTA_E = 20.0
LANGUAGE_LIGHTNESS_STEP = 2
LANGUAGE_MAX_STEPS = 50
# Both neutrals pass 3:1 on all themes; their L* span exceeds twice delta-E 20,
# so at least one is separated from any single finalized predecessor.
LANGUAGE_FALLBACK_COLORS = ("#888888", "#ffffff")
LANGUAGE_GAP = 2
LANGUAGE_MIN_VISIBLE = 1
# Reserve two pixels before distributing proportional space: even vanishing
# shares can spare half a pixel per side for a visible one-pixel split.
LANGUAGE_MIN_SEGMENT = 2


def load_cache(path):
    # The impact renderer keeps its own cache version, hence the version parameter.
    return common.load_cache(path, CACHE_VERSION)


def cache_complete(cache):
    return all(k in cache
               for k in ("fetched_at", "user", "calendar_days", "prs", "issues"))


def one_year_ago(now):
    # Shared by prune_days and the cold backfill so the fetched and kept periods match.
    try:
        return now.date().replace(year=now.year - 1)
    except ValueError:  # Feb 29 -> Feb 28
        return now.date().replace(year=now.year - 1, day=28)


def prune_days(days, now):
    cutoff = one_year_ago(now)
    return {d: c for d, c in days.items() if date.fromisoformat(d) >= cutoff}


def calendar_from_days(days):
    # Weeks start on Sunday, matching GitHub's payload.
    weeks = []
    week = None
    for d in sorted(days):
        if week is None or date.fromisoformat(d).weekday() == 6:
            week = {"contributionDays": []}
            weeks.append(week)
        week["contributionDays"].append(
            {"date": d, "contributionCount": days[d]})
    return {"totalContributions": sum(days.values()), "weeks": weeks}


def monthly_windows(now):
    # GitHub counts `to` exclusively and consecutive windows share the boundary
    # instant, so every contribution lands in exactly one window.
    start = one_year_ago(now)
    bounds = []
    for i in range(13):
        m = start.month - 1 + i
        y, m = start.year + m // 12, m % 12 + 1
        bounds.append(datetime(y, m, min(start.day, monthrange(y, m)[1]),
                               tzinfo=now.tzinfo))
    bounds[-1] = now
    return list(zip(bounds, bounds[1:]))


# An org left out of the membership walk makes the account's own work there count as external.
ORG_QUERY = """
query($login: String!, $cursor: String, $self: Boolean = false) {
  viewer { login }
  user(login: $login) {
    login
    name
    followers { totalCount }
    organizations(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { login viewerCanAdminister @include(if: $self) }
    }
  }
}
"""

# The filters (owned, non-fork, public) keep private repository names out of a public SVG.
REPO_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    repositories(first: 100, after: $cursor, ownerAffiliations: OWNER,
                 isFork: false, privacy: PUBLIC) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        nameWithOwner
        stargazerCount
        forkCount
        languages(first: 100, orderBy: {field: SIZE, direction: DESC}) {
          totalSize
          edges { size node { name color } }
        }
      }
    }
  }
}
"""

# Org repositories count toward stats only: no languages, so they cannot change the languages card.
ORG_REPO_QUERY = """
query($login: String!, $cursor: String) {
  organization(login: $login) {
    repositories(first: 100, after: $cursor, isFork: false, privacy: PUBLIC) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes { nameWithOwner stargazerCount forkCount }
    }
  }
}
"""

# One on a repository the stats card counts is not a star received.
STARRED_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    starredRepositories(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { nameWithOwner }
    }
  }
}
"""

# Runaway guard, the bound fetch_pull_requests and fetch_issues also use: 5000 is past any
# real account. Reaching it raises, because a partial profile silently under-reports.
PROFILE_MAX_PAGES = 50


def _next_pagination_cursor(
        field, cursor, pages, max_pages, seen_cursors,
        page_info: Optional[dict] = None, before_request=False):
    if before_request:
        if max_pages is not None and pages >= max_pages:
            raise common.PaginationLimitError(
                f"{field} pagination limit {max_pages} reached after cursor "
                f"{cursor!r}")
        return None

    if page_info is None or "hasNextPage" not in page_info:
        raise common.PaginationLimitError(
            f"{field} pagination missing pageInfo or hasNextPage after "
            f"cursor {cursor!r}")
    if not page_info.get("hasNextPage"):
        return None
    return common.advance_cursor(field, page_info, cursor, seen_cursors)


def page_profile_connection(token, query, field, login, max_pages):
    # A missing pageInfo, a hasNextPage without endCursor, or a repeated cursor raises
    # PaginationLimitError: the walk cannot prove it reached the end.
    nodes = []
    head = None
    cursor = None
    seen_cursors = {None}
    pages = 0
    while True:
        _next_pagination_cursor(field, cursor, pages, max_pages, seen_cursors, before_request=True)
        user = common.account_query(gql, token, query, {"login": login, "cursor": cursor}, login)["user"]
        pages += 1
        connection = user.get(field) or {}
        if head is None:
            head = user
            head[field] = {k: v for k, v in connection.items() if k != "pageInfo"}
        nodes.extend(connection.get("nodes") or [])
        page_info = connection.get("pageInfo")
        next_cursor = _next_pagination_cursor(
            field, cursor, pages, max_pages, seen_cursors, page_info)
        if next_cursor is None:
            break
        cursor = next_cursor
    head[field]["nodes"] = nodes
    return head, head[field]


def page_organization_repositories(token, login, max_pages=PROFILE_MAX_PAGES):
    # A missing organization raises so an inaccessible login cannot silently undercount.
    nodes = []
    head = None
    cursor = None
    seen_cursors = {None}
    pages = 0
    field = f"organization {login!r} repositories"
    while True:
        _next_pagination_cursor(field, cursor, pages, max_pages, seen_cursors, before_request=True)
        response = gql(token, ORG_REPO_QUERY, {"login": login, "cursor": cursor})
        organization = response.get("organization")
        if organization is None:
            raise RuntimeError(f"organization {login!r} was not returned by GitHub")
        connection = organization.get("repositories") or {}
        pages += 1
        if head is None:
            head = {k: v for k, v in connection.items() if k != "pageInfo"}
        nodes.extend(connection.get("nodes") or [])
        page_info = connection.get("pageInfo")
        next_cursor = _next_pagination_cursor(
            field, cursor, pages, max_pages, seen_cursors, page_info)
        if next_cursor is None:
            break
        cursor = next_cursor
    head["nodes"] = nodes
    return head


def extra_org_logins():
    logins = []
    seen = set()
    for login in common.env_list("GH_WIDGETS_GH_EXTRA_ORGS"):
        key = login.casefold()
        if key not in seen:
            seen.add(key)
            logins.append(login)
    return logins


def fetch_extra_org_stats(token, org_logins, max_pages=PROFILE_MAX_PAGES):
    total_count = 0
    nodes = []
    with futures.ThreadPoolExecutor(common.share.MAX_IN_FLIGHT) as pool:
        walks = [pool.submit(page_organization_repositories, token, login, max_pages)
                 for login in org_logins]
        for walk in walks:
            repositories = walk.result()
            total_count += repositories["totalCount"]
            nodes += repositories["nodes"]
    return {
        "orgs": org_logins,
        "totalCount": total_count,
        "totalStars": sum(repo["stargazerCount"] for repo in nodes),
        "totalForks": sum(repo["forkCount"] for repo in nodes),
        "names": [repo["nameWithOwner"] for repo in nodes],
    }


def fetch(token, login, cached_days=None, max_pages=PROFILE_MAX_PAGES):
    # GitHub's GraphQL node-limit estimator rejects the combined repos x languages and
    # calendar query (RESOURCE_LIMITS_EXCEEDED), and the full-year calendar alone exceeds
    # it, so the calendar is fetched in monthly windows: all 12 on a cold cache or --resync,
    # on a warm one those from the last cached day (its count was partial), at least 7 days back.
    # Returns (user, days); `days` is the date -> count map to cache.
    #
    # Three connections, each walked to its own end: a combined query would re-send all
    # of one connection on every page of another. ORG_QUERY's payload has no repositories
    # key, so the second walk's result is grafted on.
    with futures.ThreadPoolExecutor(common.share.MAX_IN_FLIGHT) as pool:
        tasks = [pool.submit(page_profile_connection,
                             token, ORG_QUERY, "organizations", login, max_pages),
                 pool.submit(page_profile_connection,
                             token, REPO_QUERY, "repositories", login, max_pages),
                 pool.submit(fetch_extra_org_stats, token, extra_org_logins(), max_pages),
                 pool.submit(page_profile_connection,
                             token, STARRED_QUERY, "starredRepositories", login, max_pages)]
        user = tasks[0].result()[0]
        user["repositories"] = tasks[1].result()[1]
        user["extraOrgStats"] = tasks[2].result()
        # The names only match stars to counted repositories; the cache keeps the totals.
        user["selfStars"] = len({repo["nameWithOwner"].casefold() for repo in tasks[3].result()[1]["nodes"]}
                                & {name.casefold() for name in user["extraOrgStats"].pop("names")
                                   + [repo["nameWithOwner"] for repo in user["repositories"]["nodes"]]})
    now = datetime.now(timezone.utc)
    q_window = """
    query($login: String!, $from: DateTime!, $to: DateTime!) {
      user(login: $login) {
        contributionsCollection(from: $from, to: $to) {
          contributionCalendar {
            totalContributions
            weeks { contributionDays { date contributionCount } }
          }
        }
      }
    }
    """
    windows = monthly_windows(now)
    if cached_days is not None:
        start = min([now - timedelta(days=7), *(
            datetime.fromisoformat(d).replace(tzinfo=timezone.utc) for d in sorted(cached_days)[-1:])])
        windows = [(max(from_, start), to) for from_, to in windows if to > start]
    # Merged oldest-first, so a boundary day reported twice keeps the newer window's count.
    days = dict(cached_days or {})
    for from_, to in windows:
        for w in gql(token, q_window, {
            "login": login, "from": from_.isoformat(timespec="seconds"), "to": to.isoformat(timespec="seconds"),
        })["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]:
            days.update((d["date"], d["contributionCount"]) for d in w["contributionDays"])
    days = prune_days(days, now)
    user["contributionsCollection"] = {"contributionCalendar": calendar_from_days(days)}
    return user, days


PR_QUERY = common.PR_QUERY


def fetch_pull_requests(token, login, cached_prs=None, max_pages=1000):
    # Passes this module's `gql` so the test suite's patch of it intercepts the calls.
    return common.fetch_pull_requests(token, login, cached_prs, max_pages, gql_fn=gql)


def fetch_issues(token, login, cached=None, max_pages=1000):
    return common.fetch_issues(token, login, cached, max_pages, gql_fn=gql)


def external_contributions(prs, login, orgs):
    # Private repos are excluded: a viewer of the SVG can't verify them. The insider
    # predicate is shared with the impact renderer so the cards agree on "external".
    insiders = common.insider_set(login, orgs)
    opened = merged = 0
    repos = set()
    for pr in prs:
        if not common.is_external(pr, insiders):
            continue
        opened += 1
        merged += bool(pr["merged"])
        repos.add(pr["repository"]["nameWithOwner"])
    return opened, merged, len(repos)


def external_issues(issues, login, orgs):
    # "accepted" means the maintainer closed it as completed (the issue analog of a
    # merged PR, unlike NOT_PLANNED), not that the author did the fixing.
    insiders = common.insider_set(login, orgs)
    opened = accepted = 0
    repos = set()
    for issue in issues:
        if not common.is_external(issue, insiders):
            continue
        opened += 1
        repos.add(issue["repository"]["nameWithOwner"])
        if issue["state"] == "CLOSED" and issue["stateReason"] == "COMPLETED":
            accepted += 1
    return opened, accepted, len(repos)


def compute_streak(weeks):
    days = []
    for w in weeks:
        for d in w["contributionDays"]:
            days.append((d["date"], d["contributionCount"]))
    days.sort()
    counts = [c for _, c in reversed(days)]
    # One zero is forgiven at the newest end (today may not be logged yet, or the
    # calendar's UTC day is ahead of yours); a second zero is a real gap.
    if counts and counts[0] == 0:
        counts = counts[1:]
    current = 0
    for count in counts:
        if count == 0:
            break
        current += 1
    longest = 0
    run = 0
    for _, count in days:
        if count > 0:
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return current, longest


def aggregate_languages(repos):
    totals, colors, grand = {}, {}, 0
    for r in repos:
        # totalSize also counts languages past the 100 listed; a cache from before it was fetched lacks it.
        grand += r["languages"].get("totalSize") or sum(e["size"] for e in r["languages"]["edges"])
        for e in r["languages"]["edges"]:
            name = e["node"]["name"]
            totals[name] = totals.get(name, 0) + e["size"]
            colors[name] = e["node"]["color"] or "#888888"
    return sorted(((n, s, s / (grand or 1) * 100, colors[n])
                   for n, s in totals.items()),
                  key=lambda x: -x[1])


def shorten(text, columns):
    # A wide (CJK, emoji) character takes two columns of the monospace font.
    ends = list(itertools.accumulate(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text))
    return text if not ends or ends[-1] <= columns else text[:sum(end < columns for end in ends)].rstrip() + "…"


def render_stats(C, user, total_repos, total_stars, total_forks,
                 year_contribs, orgs_counted=False):
    full_name = user.get("name") or user["login"]
    name = shorten(full_name, 39)
    body = f"""
  <text x="20" y="34" fill="{C['blue']}" font-size="16" font-weight="600">{xml_escape(name)}</text>
  <text x="20" y="52" fill="{C['dim']}" font-size="11">@{xml_escape(user['login'])} · github stats</text>
  <line x1="20" y1="64" x2="400" y2="64" stroke="{C['border']}"/>
  <g font-size="13">
    <text x="20"  y="92"  fill="{C['dim']}">followers</text>
    <text x="200" y="92"  fill="{C['gold']}" font-weight="500">{fmt_short(user['followers']['totalCount'])}</text>
    <text x="20"  y="115" fill="{C['dim']}">public repos</text>
    <text x="200" y="115" fill="{C['gold']}" font-weight="500">{fmt_short(total_repos)}</text>
    <text x="20"  y="138" fill="{C['dim']}">stars received</text>
    <text x="200" y="138" fill="{C['gold']}" font-weight="500">{fmt_short(total_stars)}</text>
    <text x="20"  y="161" fill="{C['dim']}">forks received</text>
    <text x="200" y="161" fill="{C['gold']}" font-weight="500">{fmt_short(total_forks)}</text>
    <text x="20"  y="184" fill="{C['dim']}">contributions (1y)</text>
    <text x="200" y="184" fill="{C['gold']}" font-weight="500">{fmt_short(year_contribs)}</text>
  </g>"""
    desc = (f"Followers: {user['followers']['totalCount']}; public repositories: "
            f"{total_repos}; stars received: "
            f"{total_stars}; forks received: {total_forks}; contributions "
            f"in the last year: {year_contribs:,}.")
    if orgs_counted:
        desc += " Followers count the account only; organization followers are not included."
    if name != full_name:
        desc = f"{full_name}. {desc}"
    return base_card(C, 420, 203, body, card="stats", title="GitHub stats", desc=desc)


def render_streak(C, current, longest, total):
    col_centers = (84, 210, 336)
    sep_xs = (147, 273)

    def big(x_center, label, value, color):
        return f"""
    <text x="{x_center}" y="112" text-anchor="middle" fill="{color}" font-size="36" font-weight="600">{value}</text>
    <text x="{x_center}" y="138" text-anchor="middle" fill="{C['dim']}" font-size="11">{label}</text>"""

    body = f"""
  <text x="20" y="34" fill="{C['purple']}" font-size="14" font-weight="600">contribution streak</text>
  <text x="20" y="52" fill="{C['dim']}" font-size="11">rolling 365 days</text>
  <line x1="20" y1="64" x2="400" y2="64" stroke="{C['border']}"/>
  {big(col_centers[0], 'current', fmt_short(current), C['green'])}
  {big(col_centers[1], 'longest', fmt_short(longest), C['pink'])}
  {big(col_centers[2], 'total',   fmt_short(total),   C['cyan'])}
  <line x1="{sep_xs[0]}" y1="90" x2="{sep_xs[0]}" y2="135" stroke="{C['border']}"/>
  <line x1="{sep_xs[1]}" y1="90" x2="{sep_xs[1]}" y2="135" stroke="{C['border']}"/>"""
    desc = (f"Current streak: {current} days; longest streak: {longest} days; "
            f"total contributions: {total:,}.")
    return base_card(C, 420, 170, body, card="streak", title="Contribution streak", desc=desc)


def render_external(C, pr_opened, pr_merged, pr_repos, iss_opened, iss_accepted, iss_repos):
    col_centers = (84, 210, 336)
    sep_xs = (147, 273)
    merge_rate = f"{common.fmt_sig(pr_merged / pr_opened * 100)}% merged" if pr_opened else "no external PRs yet"
    accept_rate = (f"{common.fmt_sig(iss_accepted / iss_opened * 100)}% maintainer-accepted"
                   if iss_opened else "no external issues yet")
    footer = f"{merge_rate}  ·  {accept_rate}"

    def big(x_center, label, value, color, vy):
        return f"""
    <text x="{x_center}" y="{vy}" text-anchor="middle" fill="{color}" font-size="36" font-weight="600">{value}</text>
    <text x="{x_center}" y="{vy + 26}" text-anchor="middle" fill="{C['dim']}" font-size="11">{label}</text>"""

    def seps(y1, y2):
        # Ends above the label row so a wide label ("maintainer-accepted") never crosses a divider.
        return f"""
  <line x1="{sep_xs[0]}" y1="{y1}" x2="{sep_xs[0]}" y2="{y2}" stroke="{C['border']}"/>
  <line x1="{sep_xs[1]}" y1="{y1}" x2="{sep_xs[1]}" y2="{y2}" stroke="{C['border']}"/>"""

    body = f"""
  <text x="20" y="34" fill="{C['gold']}" font-size="14" font-weight="600">external contributions</text>
  <text x="20" y="52" fill="{C['dim']}" font-size="11">to repos outside my own account and orgs</text>
  <line x1="20" y1="64" x2="400" y2="64" stroke="{C['border']}"/>
  <text x="20" y="86" fill="{C['dim']}" font-size="11" font-weight="600">pull requests</text>
  {big(col_centers[0], 'opened', fmt_short(pr_opened), C['blue'], 124)}
  {big(col_centers[1], 'merged', fmt_short(pr_merged), C['green'], 124)}
  {big(col_centers[2], 'repos', fmt_short(pr_repos), C['purple'], 124)}
  {seps(98, 136)}
  <text x="20" y="182" fill="{C['dim']}" font-size="11" font-weight="600">issues</text>
  {big(col_centers[0], 'opened', fmt_short(iss_opened), C['blue'], 220)}
  {big(col_centers[1], 'maintainer-accepted', fmt_short(iss_accepted), C['green'], 220)}
  {big(col_centers[2], 'repos', fmt_short(iss_repos), C['purple'], 220)}
  {seps(194, 232)}
  <line x1="20" y1="262" x2="400" y2="262" stroke="{C['border']}"/>
  <text x="210" y="282" text-anchor="middle" fill="{C['dim']}" font-size="11">{footer}</text>"""
    return base_card(C, 420, 298, body, card="external",
                     title="External contributions",
                     desc=(f"Pull requests: {pr_opened} opened, "
                           f"{pr_merged} merged, {pr_repos} repos "
                           f"({merge_rate}); issues: {iss_opened} opened, "
                           f"{iss_accepted} maintainer-accepted, "
                           f"{iss_repos} repos ({accept_rate})."))


def language_rgb(color):
    channels = [int(color[i:i+2], 16) / 255 for i in (1, 3, 5)]
    return [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4
            for c in channels]


def language_contrast(first, second):
    values = [sum(c * w for c, w in zip(language_rgb(color), (.2126, .7152, .0722)))
              for color in (first, second)]
    return (max(values) + .05) / (min(values) + .05)


def language_lab(color):
    r, g, b = language_rgb(color)
    xyz = ((.4124564*r + .3575761*g + .1804375*b) / .95047,
           .2126729*r + .7151522*g + .0721750*b,
           (.0193339*r + .1191920*g + .9503041*b) / 1.08883)
    x, y, z = [v ** (1/3) if v > (6/29) ** 3
               else v / (3 * (6/29) ** 2) + 4/29 for v in xyz]
    return 116*y - 16, 500*(x-y), 200*(y-z)


def language_hex(lightness, a, b):
    # Callers validate the quantized hex this returns, not the float colour.
    y = (lightness + 16) / 116
    xyz = [v ** 3 if v > 6/29 else 3 * (6/29) ** 2 * (v - 4/29)
           for v in (y + a/500, y, y - b/200)]
    x, y, z = [v * white for v, white in zip(xyz, (.95047, 1, 1.08883))]
    linear = (3.2404542*x - 1.5371385*y - .4985314*z,
              -.9692660*x + 1.8760108*y + .0415560*z,
              .0556434*x - .2040259*y + 1.0572252*z)
    channels = [12.92*c if c <= .0031308 else 1.055*c ** (1/2.4) - .055
                for c in linear]
    return '#' + ''.join(f'{round(min(1, max(0, c)) * 255):02x}' for c in channels)


def language_color_ok(C, color, previous):
    return (all(language_contrast(color, C[key]) >= LANGUAGE_MIN_CONTRAST
                for key in ('border', 'bg', 'bg2'))
            and (previous is None or math.dist(language_lab(color),
                                               language_lab(previous)) >= LANGUAGE_MIN_DELTA_E))


def language_colors(C, top):
    # Left to right, never changing a validated predecessor: a candidate must pass both
    # checks before it is committed, so improving contrast cannot invalidate the pair behind it.
    result = []
    previous = None
    for name, size, pct, raw in top:
        color = xml_color(raw)[:7]
        if not language_color_ok(C, color, previous):
            lightness, a, b = language_lab(color)
            candidates = (language_hex(min(100, max(0, lightness + sign * step * LANGUAGE_LIGHTNESS_STEP)), a, b)
                          for step in range(1, LANGUAGE_MAX_STEPS + 1)
                          for sign in (1, -1))
            reference = language_lab(previous or color)
            fallback = max(LANGUAGE_FALLBACK_COLORS,
                           key=lambda c, ref=reference: math.dist(language_lab(c), ref))
            color = next((c for c in candidates if language_color_ok(C, c, previous)),
                         fallback)
        result.append((name, size, pct, color))
        previous = color
    return result


def language_legend(C, top):
    legend = []
    ly = 124
    for name, _, pct, color in top:
        legend.append(
            f'<rect x="20" y="{ly-9}" width="9" height="9" fill="{xml_color(color)}"/>'
            f'<text x="34" y="{ly}" fill="{C["fg"]}" font-size="12">{xml_escape(name)}</text>'
            f'<text x="400" y="{ly}" text-anchor="end" fill="{C["dim"]}" font-size="11">{common.fmt_sig(pct)}%</text>'
        )
        ly += 18
    return "".join(legend)


def language_bar_widths(top, width):
    positive = [(pct, color) for _, _, pct, color in top if pct > 0]
    pct_sum = sum(pct for pct, _ in positive) or 1
    remainder = width - LANGUAGE_MIN_SEGMENT * len(positive)
    return [(LANGUAGE_MIN_SEGMENT + pct / pct_sum * remainder, color)
            for pct, color in positive]


def render_languages(C, langs):
    top = language_colors(C, langs[:5])
    bar_x, bar_w, y = 20, 380, 88
    rects = []
    rect_x = bar_x
    segments = []
    for seg, color in language_bar_widths(top, bar_w):
        rects.append(f'<rect x="{rect_x:.3f}" y="{y}" width="{seg:.3f}" height="10" fill="{xml_color(color)}"/>')
        segments.append((rect_x, seg))
        rect_x += seg
    # Each neighbor contributes at most half its spare width to this split.
    # Two splits therefore leave MIN_VISIBLE, and each stays inside the track.
    for left, right in zip(segments, segments[1:]):
        seg = min(LANGUAGE_GAP, left[1] - LANGUAGE_MIN_VISIBLE,
                  right[1] - LANGUAGE_MIN_VISIBLE)
        rects.append(f'<rect x="{right[0] - seg/2:.3f}" y="{y}" width="{seg:.3f}" height="10" fill="{C["bg"]}"/>')
    chart = f"""<rect x="{bar_x}" y="{y}" width="{bar_w}" height="10" rx="2" fill="{C['border']}"/>
  {''.join(rects)}
  {language_legend(C, top)}""" if top else f'<text x="20" y="{y}" fill="{C["dim"]}" font-size="11">no language data yet</text>'
    body = f"""
  <text x="20" y="34" fill="{C['cyan']}" font-size="14" font-weight="600">top languages</text>
  <text x="20" y="52" fill="{C['dim']}" font-size="11">by bytes of code, public repos</text>
  <line x1="20" y1="64" x2="400" y2="64" stroke="{C['border']}"/>
  {chart}"""
    return base_card(C, 420, 140 + 18 * len(top) if top else 108, body, card="languages",
                     title="Top languages",
                     desc=(f"Top language: {top[0][0]} "
                           f"({top[0][2]:.1f}% of code bytes)."
                           if top else "No language data available."))


def parse_args():
    p = argparse.ArgumentParser(description="Render self-hosted GitHub stat SVGs.")
    p.add_argument("--user", default=common.env("GH_WIDGETS_GH_USER"),
                   help="GitHub username (env: GH_WIDGETS_GH_USER)")
    p.add_argument("--token", default=os.environ.get("GH_TOKEN"),
                   help="GitHub PAT (env: GH_TOKEN)")
    p.add_argument("--token-file",
                   default=common.env("GH_WIDGETS_GH_TOKEN_FILE"),
                   help="Read token from a file (env: GH_WIDGETS_GH_TOKEN_FILE)")
    p.add_argument("--out-dir",
                   default=common.env("GH_WIDGETS_OUT_DIR", "./widgets"),
                   help="Where to write SVGs (env: GH_WIDGETS_OUT_DIR)")
    p.add_argument("--theme",
                   default=common.env("GH_WIDGETS_THEME", "tokyonight"),
                   choices=list(THEMES),
                   help="Color theme (env: GH_WIDGETS_THEME)")
    p.add_argument("--resync", action="store_true",
                   help="Discard the cache and refetch everything")
    args = p.parse_args()

    if not args.user:
        p.error("--user (or env GH_WIDGETS_GH_USER) is required")
    token = args.token
    if not token and args.token_file:
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
    if not token:
        p.error("--token, --token-file, GH_TOKEN, or GH_WIDGETS_GH_TOKEN_FILE required")
    return args, token


def public_nodes(token, user, prs, issues):
    # Both stay cached after their repository is deleted or made private.
    insiders = common.insider_set(user["login"], [o["login"] for o in common.admin_orgs(user["organizations"]["nodes"])])
    repos = sorted({pr["repository"]["nameWithOwner"] for pr in prs + issues if common.is_external(pr, insiders)})
    gone = set(repos) - set(common.share.public_now(token, repos, gql, common.timing_sleep, dropped_from="the external card"))
    return [[node for node in nodes if node["repository"]["nameWithOwner"] not in gone] for nodes in (prs, issues)]


def load_inputs(args, token, cache_file):
    share_path = common.share.begin()
    cache = {} if args.resync else load_cache(cache_file)
    prs_by_id = {}
    if share_path is not None:
        # Both unit caches contribute history before the one warm acquisition.
        prs_by_id = common.load_cache(
            Path(cache_file).with_name("impact-cache.json"), 1).get("prs") or {}
        prs_by_id = {**prs_by_id, **(load_cache(cache_file).get("prs") or {})}
    phase = "fetch"
    try:
        with futures.ThreadPoolExecutor(common.share.MAX_IN_FLIGHT) as pool:
            tasks = {
                "fetch": pool.submit(fetch, token, args.user,
                                     cache.get("calendar_days") or None),
                "fetch_pull_requests": pool.submit(
                    fetch_pull_requests, token, args.user,
                    None if args.resync else (prs_by_id or cache.get("prs") or None)),
                "fetch_issues": pool.submit(fetch_issues, token, args.user, cache.get("issues")),
            }
            if share_path is not None:
                tasks["fetch_identity"] = pool.submit(
                    common.fetch_identity, token, args.user, gql_fn=gql)
            results = {}
            # The coordinator owns phase; workers never race on the failure label.
            for phase, task in tasks.items():
                results[phase] = task.result()
        user = results["fetch"][0]
        prs = results["fetch_pull_requests"][0]
        issues = results["fetch_issues"]
        if share_path is not None:
            prs_by_id = {**prs_by_id, **results["fetch_pull_requests"][1]}
            prs = list(prs_by_id.values())
        else:
            prs_by_id = results["fetch_pull_requests"][1]
        phase = "fetch_public_repos"
        results[phase] = public_nodes(token, user, prs, issues)
    except Exception as exc:
        # A failed fetch (after gql's retries) renders from cache, but only a complete one.
        if not cache_complete(cache):
            raise
        user = dict(cache["user"])
        user["contributionsCollection"] = {
            "contributionCalendar": calendar_from_days(cache["calendar_days"])}
        prs = list(cache["prs"].values())
        issues = cache["issues"]
        return user, prs, issues, CacheFallback(cache["fetched_at"], phase, exc)
    if share_path is not None:
        common.share.write(share_path, results["fetch_identity"], issues, prs)
    save_cache(cache_file, {
        "version": CACHE_VERSION,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "user": {k: v for k, v in user.items() if k != "contributionsCollection"},
        "calendar_days": results["fetch"][1],
        "prs": prs_by_id,
        "issues": issues,
    })
    return user, *results["fetch_public_repos"], None


ExternalCounts = namedtuple(
    "ExternalCounts",
    "pr_opened pr_merged pr_repos iss_opened iss_accepted iss_repos")


def external_counts(user, prs, issues):
    orgs = [o["login"] for o in common.admin_orgs(user["organizations"]["nodes"])]
    opened, merged, repos = external_contributions(prs, user["login"], orgs)
    iss_opened, iss_accepted, iss_repos = external_issues(issues, user["login"], orgs)
    return ExternalCounts(opened, merged, repos, iss_opened, iss_accepted, iss_repos)


def build_svgs(C, user, prs, issues):
    extra_org_stats = user.get("extraOrgStats") or {}
    total_repos = (user["repositories"]["totalCount"]
                   + extra_org_stats.get("totalCount", 0))
    total_stars = (sum(r["stargazerCount"]
                       for r in user["repositories"]["nodes"])
                   + extra_org_stats.get("totalStars", 0) - user.get("selfStars", 0))
    total_forks = (sum(r["forkCount"] for r in user["repositories"]["nodes"])
                   + extra_org_stats.get("totalForks", 0))
    cal = user["contributionsCollection"]["contributionCalendar"]
    year_contribs = cal["totalContributions"]
    current, longest = compute_streak(cal["weeks"])
    langs = aggregate_languages(user["repositories"]["nodes"])
    ext = external_counts(user, prs, issues)
    svgs = {
        "stats.svg": render_stats(
            C, user, total_repos, total_stars, total_forks, year_contribs,
            bool(extra_org_stats.get("orgs"))),
        "streak.svg": render_streak(C, current, longest, year_contribs),
        "languages.svg": render_languages(C, langs),
        "external.svg": render_external(C, *ext),
    }
    return svgs, (total_stars, total_forks, year_contribs, current, longest, ext)


def write_cards(C, out, user, prs, issues, fallback):
    svgs, (total_stars, total_forks, year_contribs, current, longest, ext) = \
        build_svgs(C, user, prs, issues)
    for name, svg in svgs.items():
        if fallback:
            svg = stamp_cache_notice(C, svg, fallback.fetched_at)
        atomic_write_text(out / name, svg)
    atomic_write_text(
        out / "last-updated.txt",
        (fallback.fetched_at if fallback
         else datetime.now(timezone.utc).isoformat(timespec="seconds")))

    if fallback:
        print(f"fetch failed at {fallback.phase}: {fallback.message}; "
              f"rendered {out}/{{stats,streak,languages,external}}.svg from "
              f"cache (fetched_at={fallback.fetched_at})")
    else:
        print(f"wrote {out}/{{stats,streak,languages,external}}.svg "
              f"(stars={total_stars} forks={total_forks} contribs={year_contribs} "
              f"streak={current}/{longest} "
              f"external={ext.pr_merged}/{ext.pr_opened} in {ext.pr_repos} repos "
              f"issues={ext.iss_accepted}/{ext.iss_opened} in {ext.iss_repos} repos)")


@common.timed_run('render-gh-widgets')
def main():
    # Net shared API waits out of input and publication phases.
    args, token = parse_args()

    C = THEMES[args.theme]
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    cache_file = common.env("GH_WIDGETS_CACHE_FILE", DEFAULT_CACHE_FILE)
    with common.timing.track('phase', 'load_inputs'):
        user, prs, issues, fallback = load_inputs(args, token, cache_file)
    with common.timing.track('phase', 'write_cards'):
        write_cards(C, out, user, prs, issues, fallback)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(common.http_error_text(e), file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
