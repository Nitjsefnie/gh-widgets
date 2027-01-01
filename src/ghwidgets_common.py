#!/usr/bin/env python3
"""gh-widgets code shared by render.py and render-impact.py: themes, GraphQL client, paging, caches, SVG chrome, identity."""
# Identity is derived from the API; the environment can only add to it, since an override would reintroduce drift.
# fetch_identity must not request `user.email`: it needs `read:user`, which the production token lacks, and
# one field-level scope failure rejects the whole query. Unknown addresses go in GH_WIDGETS_GH_EXTRA_EMAILS.
# Both scripts load this file by path relative to their own __file__, because deployment renames render.py.
# Each asserts COMMON_VERSION, so copying one file without the other fails at startup.
# Stdlib only; Python 3.9+.
import importlib.util
import contextlib
import functools
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


def _load_sibling(name):
    # Without _ModuleLockManager, shared per-name threading locks serialize by-path loads; during
    # that fallback a None registration makes normal imports fail, and it cannot coordinate imports already in progress.
    lock_manager = getattr(getattr(importlib, "_bootstrap", None), "_ModuleLockManager", None)
    if lock_manager is None:
        # importlib is shared even when donors are loaded under new aliases.
        locks = importlib.__dict__.setdefault("_ghwidgets_sibling_locks", {})
        lock = locks.setdefault(name, threading.Lock())
    else:
        lock = lock_manager(name)
    with lock:
        if name in sys.modules:
            module = sys.modules[name]
            if module is None or getattr(getattr(module, "__spec__", None), "_initializing", False):
                raise ImportError(f"module {name} is not ready", name=name)
            return module
        path = Path(__file__).resolve().with_name(f"{name}.py")
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise SystemExit(f"error: cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        # Normal imports must see initializing before they see registration.
        setattr(spec, "_initializing", True)
        registration = module if lock_manager is not None else None
        # None is Python's import-halted sentinel, omitted by typeshed.
        sys.modules[name] = registration  # type: ignore
        try:
            spec.loader.exec_module(module)
        except BaseException:
            if name in sys.modules and sys.modules[name] is registration:
                del sys.modules[name]
            raise
        finally:
            setattr(spec, "_initializing", False)
        if lock_manager is None:
            sys.modules[name] = module
        return sys.modules[name]


ghwidgets_cache = _load_sibling("ghwidgets_cache")
ghwidgets_journal = _load_sibling("ghwidgets_journal")
share = _load_sibling("ghwidgets_share")
# Keeps ghwidgets_common's importable cache surface.
CACHE_LOCK_TIMEOUT = ghwidgets_cache.CACHE_LOCK_TIMEOUT
CacheShapeError = ghwidgets_cache.CacheShapeError
_lock_once = getattr(ghwidgets_cache, "_lock_once")
_lock_until = getattr(ghwidgets_cache, "_lock_until")
_open_lock_file = getattr(ghwidgets_cache, "_open_lock_file")
_validate_count = getattr(ghwidgets_cache, "_validate_count")
_validate_impact_map = getattr(ghwidgets_cache, "_validate_impact_map")
_write_cache = getattr(ghwidgets_cache, "_write_cache")
cache_lock = ghwidgets_cache.cache_lock
load_cache = ghwidgets_cache.load_cache
merge_cache = ghwidgets_cache.merge_cache
save_cache = ghwidgets_cache.save_cache
validate_cache_shape = ghwidgets_cache.validate_cache_shape
CacheFallback = ghwidgets_journal.CacheFallback
http_error_text = ghwidgets_journal.http_error_text
_LAST_ACQUISITION = getattr(ghwidgets_journal, "_LAST_ACQUISITION")
_XML_FORBIDDEN = getattr(ghwidgets_journal, "_XML_FORBIDDEN")
acquisition = ghwidgets_journal.acquisition
take_last_acquisition = ghwidgets_journal.take_last_acquisition


# Bumped on an interface change; each script pins the version it expects.
COMMON_VERSION = 22


# One import-time switch, shared by all instrumentation in this renderer.
# Timings never enter SVGs or caches; the journal is their only destination.
DEBUG_TIMING = bool(os.environ.get("GH_WIDGETS_DEBUG_TIMING"))


class TimingRecorder:
    """Count direct calls and attribute main-thread time exactly once.

    Worker durations are kept apart from the main thread's wall budget: summing them would count
    overlapping work twice, and concurrent seconds may exceed wall time. CPU excludes children.
    Only the main thread advances ``named``; an enclosing phase subtracts its children's increment.
    The lock is never held across network I/O, process waits or user code.
    """

    def __init__(self):
        self.wall = time.monotonic() if DEBUG_TIMING else 0.0
        self.cpu = time.process_time() if DEBUG_TIMING else 0.0
        self.totals = {}
        self.named = 0.0
        self.lock = threading.Lock()
        self.processes = threading.local()

    @contextlib.contextmanager
    def track(self, kind, name):
        if not DEBUG_TIMING:
            yield
            return
        concurrent = threading.current_thread() is not threading.main_thread()
        start, named = time.monotonic(), self.named
        launched = True
        try:
            yield
        except OSError:
            # A failed spawn starts no child; HTTP failures and a started child failing its check still count.
            launched = kind != 'process'
            raise
        finally:
            stop = time.monotonic()
            elapsed = stop - start
            if kind == 'phase' and not concurrent:
                elapsed = max(0.0, elapsed - (self.named - named))
            if launched:
                with self.lock:
                    row = self.totals.setdefault((kind, name), [0, 0.0, 0.0])
                    row[0] += 1
                    row[2 if concurrent else 1] += elapsed
                    if not concurrent:
                        self.named += elapsed
                    group = getattr(self.processes, 'group', None)
                    if concurrent and group is not None and kind in ('process', 'rest'):
                        group.append((kind, name, start, stop))

    @contextlib.contextmanager
    def collect_processes(self, samples):
        if not DEBUG_TIMING:
            yield
            return
        previous = getattr(self.processes, 'group', None)
        self.processes.group = samples
        try:
            yield
        finally:
            self.processes.group = previous

    def reattribute_wait(self, samples, start, stop):
        if not DEBUG_TIMING:
            return
        assert threading.current_thread() is threading.main_thread()
        cursor = start
        with self.lock:
            # Shutdown can wait on several children; charge their union once.
            for kind, program, begin, end in sorted(samples, key=lambda sample: sample[2]):
                blocked = max(0.0, min(stop, end) - max(cursor, begin))
                cursor = max(cursor, min(stop, end))
                row = self.totals[(kind, program)]
                assert row[2] + 1e-9 >= blocked, 'worker wait precedes its completed timing'
                row[1] += blocked
                row[2] = max(0.0, row[2] - blocked)
                self.named += blocked
            samples.clear()

    def report(self, renderer):
        if not DEBUG_TIMING:
            return
        wall, cpu = time.monotonic() - self.wall, time.process_time() - self.cpu
        print(f'=== {renderer} timing ===\n  wall={wall:.3f}s cpu={cpu:.3f}s', flush=True)
        for kind in ('graphql', 'rest', 'process', 'retry-sleep', 'pacing', 'phase'):
            rows = [(name, row) for (category, name), row in self.totals.items()
                    if category == kind]
            if not rows:
                print(f'  {kind}: count=0 blocked=0.000s concurrent=0.000s', flush=True)
            for name, (count, blocked, concurrent) in sorted(rows):
                label = f'{kind} {name}' if name else kind
                print(f'  {label}: count={count} blocked={blocked:.3f}s '
                      f'concurrent={concurrent:.3f}s', flush=True)
        print(f'  attributed={self.named:.3f}s wall={wall:.3f}s '
              f'gap={wall - self.named:.3f}s unattributed', flush=True)


timing = TimingRecorder()


def timed_run(renderer):
    def decorate(function):
        @functools.wraps(function)
        def run(*args, **kwargs):
            global timing
            if not DEBUG_TIMING:
                return function(*args, **kwargs)
            timing = TimingRecorder()
            try:
                return function(*args, **kwargs)
            finally:
                timing.report(renderer)
        return run
    return decorate


def endpoint_shape(url):
    path = urllib.parse.urlsplit(url).path
    path = re.sub(r'^/repos/[^/]+/[^/]+', '/repos/{owner}/{repo}', path)
    for family, field in (('users', 'user'), ('orgs', 'org')):
        path = re.sub(r'^/' + family + r'/[^/]+', '/' + family + '/{' + field + '}', path)
    return path


def timing_sleep(seconds, kind='retry-sleep'):
    with timing.track(kind, ''):
        time.sleep(seconds)


def run_process(command, *, check=False, **kwargs):
    program = 'git-fame' if command[:2] == ['git', 'fame'] else Path(command[0]).name
    with timing.track('process', program):
        return subprocess.run(command, check=check, **kwargs)


def _read_repo_version() -> str:
    # Names a release (release.yml tags when VERSION changes), unlike COMMON_VERSION. "unknown" is the
    # normal deployed case: install.sh copies the scripts without the repo, and raising would break the deploy over a cosmetic field.
    directory = Path(__file__).resolve().parent
    if directory.name == "src":
        directory = directory.parent
    try:
        text = (directory / "VERSION").read_text(
            encoding="utf-8"
        )
    except OSError:
        return "unknown"
    return text.strip() or "unknown"


REPO_VERSION = _read_repo_version()


def check_version(required):
    # A mismatch means one file was copied without the other.
    if COMMON_VERSION != required:
        raise SystemExit(
            f"error: ghwidgets_common.py is version {COMMON_VERSION}, "
            f"this script needs {required} — copy both files together")


FONT = ('font-family="JetBrains Mono, ui-monospace, '
        'SFMono-Regular, Menlo, monospace"')

THEMES = {
    "tokyonight": {
        "bg":     "#1a1b26", "bg2":   "#16161e", "border": "#2a2e42",
        "fg":     "#c0caf5", "dim":   "#7a82a2",
        "blue":   "#7aa2f7", "cyan":  "#7dcfff", "purple": "#bb9af7",
        "pink":   "#f7768e", "green": "#9ece6a", "gold":   "#e0af68",
    },
    "catppuccin": {
        "bg":     "#1e1e2e", "bg2":   "#181825", "border": "#313244",
        "fg":     "#cdd6f4", "dim":   "#81859d",
        "blue":   "#89b4fa", "cyan":  "#94e2d5", "purple": "#cba6f7",
        "pink":   "#f5c2e7", "green": "#a6e3a1", "gold":   "#f9e2af",
    },
    "gruvbox": {
        "bg":     "#282828", "bg2":   "#1d2021", "border": "#3c3836",
        "fg":     "#ebdbb2", "dim":   "#9a8c7e",
        "blue":   "#83a598", "cyan":  "#8ec07c", "purple": "#d3869b",
        "pink":   "#fb4934", "green": "#b8bb26", "gold":   "#fabd2f",
    },
    "github-dark": {
        "bg":     "#0d1117", "bg2":   "#010409", "border": "#30363d",
        "fg":     "#e6edf3", "dim":   "#7d8590",
        "blue":   "#58a6ff", "cyan":  "#39c5cf", "purple": "#bc8cff",
        "pink":   "#ff7b72", "green": "#3fb950", "gold":   "#d29922",
    },
}


def env(name, default=None):
    # The GH_WIDGETS_-prefixed name wins, the bare name falls back.
    if name in os.environ:
        return os.environ[name]
    return os.environ.get(name.removeprefix("GH_WIDGETS_"), default)


def env_list(name, default=""):
    # env(name, "") is never None; or-"" settles pyright's Optional read.
    return [s.strip() for s in (env(name, default) or "").split(",") if s.strip()]


def env_float(name, default):
    # An unparseable value is fatal, not a fallback: a typo in a tuning knob would otherwise render wrong numbers silently.
    raw = env(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        source = name if name in os.environ else name.removeprefix("GH_WIDGETS_")
        raise SystemExit(f"error: {source}={raw!r} is not a number") from exc


@share.limited_request
def gql(token, query, variables=None, retries=3, timeout=20, allow_errors_in=None, allow_missing_aliases=False):
    """POST a GraphQL query, retrying transient server-side conditions.

    GitHub intermittently answers with RESOURCE_LIMITS_EXCEEDED under load.
    Transient conditions get a few retries; real errors fail fast. A response
    carrying data and at least one error is accepted, each error printed with
    its path, only when every error is strictly inside the ``allow_errors_in``
    path prefix or, under ``allow_missing_aliases``, a NOT_FOUND naming one
    whole top-level alias whose data is null; the default raises on any error.
    """
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        method="POST",
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "gh-widgets/1.0 (+https://github.com/Nitjsefnie/gh-widgets)",
        },
    )
    for attempt in range(retries + 1):
        try:
            with timing.track('graphql', '/graphql'), \
                    urllib.request.urlopen(req, timeout=timeout) as r:
                body = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == retries:
                raise
            timing_sleep(5 * (attempt + 1))
            continue
        except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.IncompleteRead, http.client.BadStatusLine):
            if attempt == retries:
                raise
            timing_sleep(5 * (attempt + 1))
            continue
        if "errors" in body:
            transient = all(
                e.get("type") in ("RESOURCE_LIMITS_EXCEEDED", "SERVICE_UNAVAILABLE")
                for e in body["errors"]
            )
            if transient and attempt < retries:
                timing_sleep(5 * (attempt + 1))
                continue
            prefix = list(allow_errors_in or ())
            tolerated = body.get("data") is not None and bool(body["errors"]) and all(
                isinstance(e.get("path"), list) and (
                    allow_errors_in is not None and e["path"][:len(prefix)] == prefix
                    and len(e["path"]) > len(prefix)
                    or allow_missing_aliases and e.get("type") == "NOT_FOUND"
                    and len(e["path"]) == 1 and body["data"].get(e["path"][0], 0) is None)
                for e in body["errors"])
            if not tolerated:
                raise RuntimeError(f"GraphQL errors: {body['errors']}")
            for e in body["errors"]:
                print(f"GraphQL partial response: error at "
                      f"{'.'.join(str(p) for p in e['path'])}: "
                      f"{e.get('type', 'UNKNOWN')}: {e.get('message', '')}", flush=True)
        return body["data"]
    raise RuntimeError("unreachable: gql retry loop exhausted")


class Identity(namedtuple(
        "Identity",
        "login database_id orgs insiders emails public_orgs")):
    """``orgs`` and ``insiders`` hold the orgs the token's account administers (every visible org
    when the token is another viewer's); only ``public_orgs``, their public subset, may enter a public snapshot.
    """

    __slots__ = ()

    def __new__(cls, login, database_id, orgs, insiders, emails, public_orgs=None):
        public_orgs = [] if public_orgs is None else public_orgs
        return super().__new__(cls, login, database_id, orgs, insiders, emails, public_orgs)


class PaginationLimitError(RuntimeError):
    """Raised when a bounded pagination run cannot reach its final page."""


IDENTITY_QUERY = """
query($login: String!, $cursor: String, $self: Boolean = false) {
  viewer { login }
  user(login: $login) {
    login
    databaseId
    organizations(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { login viewerCanAdminister @include(if: $self) }
    }
  }
}
"""


def account_query(g, token, query, variables, login):
    # viewerCanAdminister speaks for the token's account only: ask it ($self) once the viewer is `login`.
    data = g(token, query, {**variables, "self": False})
    if ((data.get("viewer") or {}).get("login") or "").casefold() == login.casefold():
        data = g(token, query, {**variables, "self": True})
    return data


def admin_orgs(nodes):
    # Drops the orgs the account is only a plain member of; unflagged nodes (not requested) stay.
    return [node for node in nodes if node.get("viewerCanAdminister") is not False]


def insider_set(login, orgs, extra=None):
    # Additive only: no way to remove a fetched org, so stale configuration cannot make an owned repo look external.
    if extra is None:
        extra = env_list("GH_WIDGETS_GH_EXTRA_INSIDERS")
    return frozenset(n.casefold() for n in [login, *orgs, *extra] if n)


def noreply_addresses(login, database_id):
    # GitHub rewrites the author on merge to the ID-prefixed form (75166987+octocat@users.noreply.github.com);
    # the bare form predates user IDs and persists in old history. Building both gives an exact match, not a substring test on an attacker-controllable field.
    out = {f"{login}@users.noreply.github.com".lower()}
    if database_id:
        out.add(f"{database_id}+{login}@users.noreply.github.com".lower())
    return out


def our_emails(login, database_id, extra=None):
    if extra is None:
        extra = env_list("GH_WIDGETS_GH_EXTRA_EMAILS")
    return frozenset(noreply_addresses(login, database_id)
                     | {e.strip().lower() for e in extra if e.strip()})


def fetch_public_organizations(login, request_fn=None):
    # Unauthenticated on purpose: the authenticated GraphQL organization connection includes concealed
    # memberships, which must never enter a public snapshot.
    request_fn = request_fn or urllib.request.urlopen
    page = 1
    public_orgs = []
    while True:
        encoded_login = urllib.parse.quote(login, safe="")
        url = (f"https://api.github.com/users/{encoded_login}/orgs"
               f"?per_page=100&page={page}")
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": (
                    "gh-widgets/1.0 (+https://github.com/Nitjsefnie/gh-widgets)"
                ),
            },
        )
        try:
            with timing.track('rest', endpoint_shape(url)), \
                    request_fn(req, timeout=20) as response:
                body = json.loads(response.read())
                link = response.headers.get("Link", "")
        except (urllib.error.URLError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"could not retrieve public organization memberships for {login}"
            ) from exc
        if not isinstance(body, list):
            raise RuntimeError(f"invalid public organization response for {login}")
        public_orgs.extend(
            org["login"] for org in body
            if isinstance(org, dict) and org.get("login"))
        if 'rel="next"' not in link:
            break
        page += 1
    return public_orgs


# Pagination, visibility and derived sets stay together so membership data cannot leak.
# pylint: disable=too-many-locals
def fetch_identity(token, login, gql_fn=None, *, include_environment=True, include_public_orgs=False):
    # ``include_public_orgs`` is opt-in for the snapshot producer; other callers stay GraphQL-only.
    g = gql_fn or gql
    org_nodes = []
    cursor, seen_cursors = None, {None}
    canonical = database_id = None
    while True:
        data = account_query(g, token, IDENTITY_QUERY, {"login": login, "cursor": cursor}, login)
        user = data["user"]
        if not user:
            raise RuntimeError(f"no such GitHub user: {login}")
        if canonical is None:
            canonical = user["login"]
            database_id = user.get("databaseId")
        connection = user.get("organizations") or {}
        org_nodes.extend(admin_orgs(connection.get("nodes") or []))
        page_info = connection.get("pageInfo")
        if page_info is None or "hasNextPage" not in page_info:
            raise PaginationLimitError(
                "organizations pagination missing pageInfo or hasNextPage "
                f"after cursor {cursor!r}")
        if not page_info.get("hasNextPage"):
            break
        next_cursor = page_info.get("endCursor")
        if not next_cursor:
            raise PaginationLimitError(
                "organizations pagination stalled after cursor "
                f"{cursor!r}: hasNextPage=true but endCursor is missing")
        if next_cursor in seen_cursors:
            raise PaginationLimitError(
                "organizations pagination stalled after cursor "
                f"{cursor!r}: endCursor {next_cursor!r} repeats an earlier cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    orgs = [o["login"] for o in org_nodes]
    public_orgs = []
    if include_public_orgs:
        explicit_visibility = all("isPublic" in node for node in org_nodes)
        if g is gql and not (explicit_visibility and org_nodes):
            # Only the snapshot producer opts into this unauthenticated view.
            ours = insider_set(canonical, orgs, extra=())
            public_orgs = [o for o in fetch_public_organizations(canonical) if o.casefold() in ours]
        else:
            # A custom transport without an explicit marker fails closed, never treating memberships as public.
            public_orgs = [node["login"] for node in org_nodes
                           if node.get("isPublic") is True]
    extras = None if include_environment else ()
    return Identity(
        login=canonical,
        database_id=database_id,
        orgs=orgs,
        insiders=insider_set(canonical, orgs, extra=extras),
        emails=our_emails(canonical, database_id, extra=extras),
        public_orgs=public_orgs,
    )
# pylint: enable=too-many-locals


def is_external(node, insiders):
    # Private repos are excluded everywhere: a viewer of the SVG cannot verify them.
    r = node["repository"]
    return not r["isPrivate"] and r["owner"]["login"].casefold() not in insiders


# The timestamps serve render-responsiveness.py and live here so a PR node means the same thing
# whichever renderer wrote it to the shared cache. They are immutable once merged; closedAt is
# selected because a node cached while open and later inferred merged has no mergedAt.
PR_FIELDS = """
        id number url merged state updatedAt createdAt mergedAt closedAt
        repository { id nameWithOwner url isPrivate owner { login } }
"""

PR_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    pullRequests(first: 100, after: $cursor,
                 states: %s,
                 orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {""" + PR_FIELDS + """      }
    }
  }
}
"""

PR_NODES_QUERY = "query($ids: [ID!]!) { nodes(ids: $ids) { ... on PullRequest {" + PR_FIELDS + "} } }"

ISSUE_QUERY = """
query($login: String!, $cursor: String, $since: DateTime) {
  user(login: $login) {
    issues(first: 100, after: $cursor,
           states: [OPEN, CLOSED], filterBy: {since: $since},
           orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        number
        url
        createdAt
        updatedAt
        closedAt
        state
        stateReason
        repository {
          id
          nameWithOwner
          url
          isPrivate
          owner { login }
        }
      }
    }
  }
}
"""


def fetch_pull_request_nodes(g, token, ids):
    # GitHub caps nodes(ids:) at 100.
    found = []
    for start in range(0, len(ids), 100):
        found += g(token, PR_NODES_QUERY, {"ids": ids[start:start + 100]}, allow_errors_in=("nodes",))["nodes"]
    return [node for node in found if node]


# One function so the live/cached/sweep state transitions stay atomic.
# pylint: disable=too-many-locals,too-many-branches
def fetch_pull_requests(token, login, cached_prs=None, max_pages: Optional[int] = 1000, gql_fn=None):
    """Return (prs, prs_by_id), the union list and the keyed mapping to persist.

    MERGED is the only one-way state, so a warm cache queries [OPEN, CLOSED] and unions the cached
    set by PR id; an unmerged one now absent is looked up by id, and one GitHub no longer resolves
    keeps its cached state. A cold cache or --resync queries all three states. A null node is dropped.

    A PR opened and merged between two renders never shows in [OPEN, CLOSED], so a warm run also
    fetches one page of recent MERGED PRs; paging further would walk the whole merged history each
    run. Known bound: PRs beyond that page since the last run are
    missed until --resync.

    No server-side org filter exists, so callers filter with is_external. Reaching ``max_pages``
    raises ``PaginationLimitError`` rather than returning a partial result.
    """
    g = gql_fn or gql
    q = PR_QUERY % ("[OPEN, CLOSED]" if cached_prs is not None else "[OPEN, CLOSED, MERGED]")
    live = []
    cursor = None
    seen_cursors = {None}
    pages = 0
    while True:
        if max_pages is not None and pages >= max_pages:
            raise PaginationLimitError(
                f"pullRequests pagination limit {max_pages} reached after "
                f"cursor {cursor!r}")
        page = g(token, q, {"login": login, "cursor": cursor},
                 allow_errors_in=("user", "pullRequests", "nodes"))["user"]["pullRequests"]
        pages += 1
        live.extend(node for node in page["nodes"] if node is not None)
        if not page["pageInfo"]["hasNextPage"]:
            break
        next_cursor = page["pageInfo"].get("endCursor")
        if not next_cursor:
            raise PaginationLimitError(
                "pullRequests pagination stalled after cursor "
                f"{cursor!r}: hasNextPage=true but endCursor is missing")
        if next_cursor in seen_cursors:
            raise PaginationLimitError(
                "pullRequests pagination stalled after cursor "
                f"{cursor!r}: endCursor {next_cursor!r} repeats an earlier "
                "cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    known = dict(cached_prs or {})
    repair_ids = {
        pid for pid, node in known.items()
        if node.get("merged")
        and any(key in node for key in ("mergedAt", "closedAt", "updatedAt"))
        and not (node.get("mergedAt") or node.get("closedAt"))
    }
    live_ids = set()
    for node in live:
        live_ids.add(node["id"])
        known[node["id"]] = node
    if cached_prs is not None:
        sweep = g(token, PR_QUERY % "[MERGED]", {"login": login, "cursor": None},
                  allow_errors_in=("user", "pullRequests", "nodes"))["user"]["pullRequests"]
        known.update({node["id"]: node
                      for node in sweep["nodes"] if node is not None})
        absent = [pid for pid, node in known.items() if not node["merged"] and pid not in live_ids]
        known.update({node["id"]: node for node in fetch_pull_request_nodes(g, token, absent)})
        if repair_ids:
            # An incomplete cached merge is replaced by the cold-cache query before persisting.
            return fetch_pull_requests(token, login, None, max_pages, gql_fn=g)
    return list(known.values()), known
# pylint: enable=too-many-locals,too-many-branches


def fetch_issues(token, login, cached=None, max_pages: Optional[int] = 1000, gql_fn=None):
    # With ``cached``, only issues updated since its newest are read (reopening counts; a deleted one stays
    # until --resync), an hour over for late listings. Reaching ``max_pages`` raises PaginationLimitError.
    g = gql_fn or gql
    since = None
    if cached and all(node.get("id") and node.get("updatedAt") for node in cached):
        newest = datetime.fromisoformat(max(node["updatedAt"] for node in cached))
        since = (newest - timedelta(hours=1)).isoformat()
    issues = []
    cursor = None
    seen_cursors = {None}
    pages = 0
    while True:
        if max_pages is not None and pages >= max_pages:
            raise PaginationLimitError(
                f"issues pagination limit {max_pages} reached after "
                f"cursor {cursor!r}")
        page = g(token, ISSUE_QUERY, {"login": login, "cursor": cursor, "since": since})["user"][
            "issues"]
        pages += 1
        issues.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        next_cursor = page["pageInfo"].get("endCursor")
        if not next_cursor:
            raise PaginationLimitError(
                "issues pagination stalled after cursor "
                f"{cursor!r}: hasNextPage=true but endCursor is missing")
        if next_cursor in seen_cursors:
            raise PaginationLimitError(
                "issues pagination stalled after cursor "
                f"{cursor!r}: endCursor {next_cursor!r} repeats an earlier "
                "cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    if since is None:
        return issues
    return list({node["id"]: node for node in [*(cached or []), *issues]}.values())


def fmt_sig(value):
    # At three significant digits, 999.5 rounds to 1000.
    size, unit = (1, "") if abs(value) < 999.5 else (1000, "k") if abs(value) < 999_500 else (1_000_000, "M")
    value /= size
    return f"{value:.{max(0, 2 - int(f'{value:.2e}'[-3:]))}f}{unit}"


def fmt_short(n):
    n = int(n)
    return str(n) if abs(n) < 1000 else fmt_sig(n)


def xml_escape(s):
    s = _XML_FORBIDDEN.sub("", str(s))
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def xml_color(value, fallback="#888888"):
    # GitHub language colors are hex, so anything else is hostile or corrupt.
    return (value if re.fullmatch(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", str(value)) else fallback)


TableRow = namedtuple("TableRow", "repo score values")


def render_score_table(C, y, rows, columns, *, score_label, accent, empty, top_n=None, relative=False):
    # Columns are (x, heading, color). Relative scores anchor to every input row, before the top-N cut.
    parts = [
        f'<text x="20" y="{y}" fill="{C["dim"]}" font-size="10">repo</text>'
        + ''.join(f'<text x="{x}" y="{y}" text-anchor="end" fill="{C["dim"]}" font-size="10">{xml_escape(label)}</text>'
                  for x, label, _ in columns)
        + f'<text x="500" y="{y}" text-anchor="end" fill="{C["dim"]}" font-size="10">{xml_escape(score_label)}</text>']
    y += 17
    top = rows if top_n is None else rows[:top_n]
    if not top:
        parts.append(f'<text x="20" y="{y}" fill="{C["dim"]}" font-size="11">{xml_escape(empty)}</text>')
        return parts, y + 16
    best = (max(row.score for row in rows) or 1) if relative else 10.0
    for row in top:
        scaled = row.score / best * 10.0 if relative else row.score
        label = row.repo if len(row.repo) <= 34 else row.repo[:33] + "…"
        parts.append(
            f'<text x="20" y="{y}" fill="{C["fg"]}" font-size="11">{xml_escape(label)}</text>'
            + ''.join(f'<text x="{x}" y="{y}" text-anchor="end" fill="{color}" font-size="11">{xml_escape(value)}</text>'
                      for (x, _, color), value in zip(columns, row.values))
            + f'<text x="500" y="{y}" text-anchor="end" fill="{accent}" font-size="11" font-weight="500">{fmt_sig(scaled)}</text>'
            f'<rect x="20" y="{y + 5}" width="480" height="3" rx="1.5" fill="{C["border"]}" fill-opacity="0.35"/>'
            f'<rect x="20" y="{y + 5}" width="{max(row.score / best * 480, 2):.1f}" height="3" rx="1.5" fill="{accent}"/>')
        y += 22
    return parts, y


def base_card(C, w, h, body, *, card, title, desc):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-labelledby="{card}-title {card}-desc" {FONT}>
  <title id="{card}-title">{xml_escape(title)}</title>
  <desc id="{card}-desc">{xml_escape(desc)}</desc>
  <defs>
    <linearGradient id="bgGrad" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{C['bg']}"/>
      <stop offset="1" stop-color="{C['bg2']}"/>
    </linearGradient>
    <pattern id="grain" patternUnits="userSpaceOnUse" width="3" height="3">
      <rect width="3" height="1" fill="white" fill-opacity="0.012"/>
    </pattern>
  </defs>
  <rect width="{w}" height="{h}" rx="8" fill="url(#bgGrad)"/>
  <rect width="{w}" height="{h}" rx="8" fill="url(#grain)"/>
  <rect width="{w}" height="{h}" rx="8" fill="none" stroke="{C['border']}" stroke-width="1"/>
  {body}
</svg>"""


def stamp_cache_notice(C, svg, fetched_at):
    # A post-pass, so the renderer signatures stay unchanged.
    m = re.search(r'height="(\d+)"', svg)
    y = int(m.group(1)) - 8 if m else 12
    note = (f'<text x="10" y="{y}" fill="{C["dim"]}" font-size="10">'
            f'cached data from {xml_escape(fetched_at)}</text>')
    return svg.replace("</svg>", f"  {note}\n</svg>")


def atomic_write_text(path, text):
    # Mode 0644 whatever the umask or prior mode; on Windows only the read-only attribute matters, and 0644 keeps it writable.
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = None
            stream.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o666)
        except OSError:
            pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
