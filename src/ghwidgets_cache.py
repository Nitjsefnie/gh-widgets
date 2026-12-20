"""Cache validation, locking, atomic writes, daily cache copies with the score growth read from them, and the REST conditional-GET store."""
import contextlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Neither module exists everywhere; with neither, the lock is never held and cache writers fail the run.
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None


def load_cache(path, version):
    # A bad cache is not an error: it degrades to a full fetch.
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != version:
        return {}
    return data


class CacheShapeError(ValueError):
    """Raised when a populated impact-cache map no longer has its schema."""


def _validate_count(name, repo, field, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CacheShapeError(
            f"impact cache {name}[{repo!r}].{field!r} must be a "
            "non-negative integer")


def _validate_impact_map(cache, name, required_fields):
    # A missing or empty map is a legitimate no-contribution result; a missing field in a written entry is drift, never a ranking zero.
    if name not in cache:
        return
    entries = cache[name]
    if not isinstance(entries, dict):
        raise CacheShapeError(
            f"impact cache field {name!r} must be a map")
    for repo, entry in entries.items():
        if not isinstance(entry, dict):
            raise CacheShapeError(
                f"impact cache {name}[{repo!r}] must be a map")
        for field in required_fields:
            if field not in entry:
                raise CacheShapeError(
                    f"impact cache {name}[{repo!r}] missing field {field!r}")
            _validate_count(name, repo, field, entry[field])


def validate_cache_shape(cache):
    # ``ourloc`` entries without ``ours`` are failed-blame records, filtered later; with ``ours`` they need ``total``.
    _validate_impact_map(cache, "totals", ("merged_prs", "issues"))
    for repo, entry in cache.get("totals", {}).items():
        if "bot_merged_prs" in entry:
            _validate_count("totals", repo, "bot_merged_prs", entry["bot_merged_prs"])
            if entry["bot_merged_prs"] > entry["merged_prs"]:
                raise CacheShapeError(f"impact cache totals[{repo!r}] bots exceed merged_prs")
        if "bot_waterline" in entry:
            value = entry["bot_waterline"]
            if not isinstance(value, str) or not value:
                raise CacheShapeError(
                    f"impact cache totals[{repo!r}].bot_waterline must be a non-empty string")
    if "ourloc" not in cache:
        return
    entries = cache["ourloc"]
    if not isinstance(entries, dict):
        raise CacheShapeError("impact cache field 'ourloc' must be a map")
    for repo, entry in entries.items():
        if not isinstance(entry, dict):
            raise CacheShapeError(
                f"impact cache ourloc[{repo!r}] must be a map")
        if "ours" in entry and "total" not in entry:
            raise CacheShapeError(
                f"impact cache ourloc[{repo!r}] missing field 'total'")
        if "ours" in entry:
            _validate_count("ourloc", repo, "ours", entry["ours"])
            _validate_count("ourloc", repo, "total", entry["total"])


CACHE_LOCK_TIMEOUT = 60.0


def _open_lock_file(path):
    # None on failure: the write reports an unwritable cache directory itself, so this adds no second failure.
    lock = Path(str(path) + ".lock")
    try:
        lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as e:
        print(f"warning: could not open cache lock {lock}: {e}",
              file=sys.stderr)
        return None


def _lock_once(fd):
    # flock(2) on POSIX; on Windows a one-byte msvcrt.locking region, which needs no existing byte.
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            # msvcrt is real on Windows; the POSIX type stubs omit it.
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # pyright: ignore[reportAttributeAccessIssue]
        else:
            return False
        return True
    except OSError:
        return False


def _lock_until(fd, timeout):
    # Polled because a blocking lock has no timeout, and a render must never park behind another writer.
    deadline = time.monotonic() + timeout
    while True:
        if _lock_once(fd):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


@contextlib.contextmanager
def cache_lock(path, timeout=CACHE_LOCK_TIMEOUT):
    """Yield whether the lock is held; False (timeout or no lock file) is a failure for every caller.

    render-impact.py replaces the impact cache whole and render-responsiveness.py read-modify-writes
    its PR half; without one lock spanning that, a whole-file save between its read and write is
    lost, `ourloc` (expensive to rebuild) included.
    """
    fd = _open_lock_file(path)
    if fd is None:
        yield False
        return
    try:
        yield _lock_until(fd, timeout)
    finally:
        os.close(fd)  # closing the fd releases the flock


def _write_cache(path, payload):
    # The temp file sits beside the target so os.replace is atomic and no reader sees a half-written cache. Callers hold cache_lock.
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with stream:
            stream.write(json.dumps(payload))
        os.replace(tmp, path)
        # One-time migration cleanup of the pre-mkstemp temp name.
        try:
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)
        except OSError:
            pass
    finally:
        tmp.unlink(missing_ok=True)  # a no-op once os.replace has moved it


def save_cache(path, payload, timeout=CACHE_LOCK_TIMEOUT, daily_copy=False):
    # Raises TimeoutError without the lock and propagates write failures, so a failed save is never silent.
    with cache_lock(path, timeout) as locked:
        if not locked:
            raise TimeoutError(f"cache lock unavailable for {path}")
        _write_cache(path, payload)
        if daily_copy:
            _keep_daily_copy(Path(path))


HISTORY_DAYS = 7
SCORE_MAX = 10.0
SCORE_NAMES = ("pr", "issue", "loc", "responsiveness")
Grower = namedtuple("Grower", "repo scaled raw pr issue loc responsiveness new baseline_days")


def history_dir(path):
    path = Path(path)
    return path.with_name(path.stem + "-history")


def _dated_copies(directory):
    copies = []
    for copy in directory.glob("????-??-??.json"):
        try:
            copies.append((date.fromisoformat(copy.stem), copy))
        except ValueError:
            continue
    return sorted(copies)


def _keep_daily_copy(path):
    # The first save of each UTC day is kept, then the newest HISTORY_DAYS + 2 copies dated up to today:
    # the week plus a baseline at least HISTORY_DAYS old, even across gaps. A copy dated after today
    # (a clock that ran ahead) is neither counted nor pruned. Callers hold the lock, so a .tmp left here
    # is a killed copy's. A failure only warns.
    directory = history_dir(path)
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        today = datetime.now(timezone.utc).date()
        target = directory / f"{today.isoformat()}.json"
        if not target.exists():
            fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=target.name + ".", suffix=".tmp")
            os.close(fd)
            try:
                shutil.copyfile(path, tmp_name)
                os.replace(tmp_name, target)
            finally:
                Path(tmp_name).unlink(missing_ok=True)
        dated = [copy for day, copy in _dated_copies(directory) if day <= today]
        for stale in dated[:-(HISTORY_DAYS + 2)] + list(directory.glob("*.tmp")):
            stale.unlink()
    except OSError as exc:
        print(f"warning: could not keep a daily copy of {path} in {directory}: {exc}",
              file=sys.stderr)


def _leader_scaled(rows):
    # The cards' anchor: each table's leader reads SCORE_MAX, the rest in proportion.
    best = max((row.score for row in rows), default=0) or 1
    return {row.repo: row.score / best * SCORE_MAX for row in rows}


def rank_growers(then, now, baseline_days):
    """Rank every repo on either side by its summed score change, min-max scaled to 0-SCORE_MAX.

    `then` and `now` map each SCORE_NAMES entry to {repo: displayed score}; a missing score is 0.
    No spread (no repo, one repo, all equal) is no ranking.
    """
    repos = {repo for side in (then, now) for name in SCORE_NAMES for repo in side.get(name, {})}
    deltas = {repo: [now.get(name, {}).get(repo, 0) - then.get(name, {}).get(repo, 0)
                     for name in SCORE_NAMES] for repo in repos}
    raws = {repo: sum(values) for repo, values in deltas.items()}
    low, high = min(raws.values(), default=0), max(raws.values(), default=0)
    if high == low:
        return []
    rows = [Grower._make([repo, (raw - low) / (high - low) * SCORE_MAX, raw, *deltas[repo],
                          not any(repo in then.get(name, {}) for name in SCORE_NAMES), baseline_days])
            for repo, raw in raws.items()]
    return sorted(rows, key=lambda row: (-row.scaled, row.repo))


def _scored_record(path, load, card_scores):
    # An unreadable or unscorable record is skipped with a warning; the ranking reads the rest.
    try:
        if not Path(path).exists():
            return None
        cache = load(path)
        if not cache:
            raise ValueError("not a readable impact cache of this version")
        at = datetime.fromisoformat(cache["fetched_at"])
        if at.tzinfo is None:
            raise ValueError(f"fetched_at {cache['fetched_at']!r} has no timezone")
        return at, {name: _leader_scaled(rows) for name, rows in card_scores(cache, at).items()}
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        print(f"warning: skipping {path}: {exc}", file=sys.stderr)
        return None


def score_growers(path, load, card_scores):
    """Growers between the live cache and its baseline copy; reads only, never writes.

    The baseline is the newest daily copy fetched at least HISTORY_DAYS before the live cache,
    else the oldest. `card_scores(cache, at)` returns each SCORE_NAMES table's rows at time `at`.
    """
    live = _scored_record(path, load, card_scores)
    if live is None:
        return []
    target = live[0] - timedelta(days=HISTORY_DAYS)
    baseline = None
    for _, copy in reversed(_dated_copies(history_dir(path))):
        record = _scored_record(copy, load, card_scores)
        if record is not None:
            baseline = record
            if record[0] <= target:
                break
    if baseline is None:
        return []
    return rank_growers(baseline[1], live[1], (live[0] - baseline[0]).total_seconds() / 86400)


def print_score_growers(rows, path):
    if not rows and not _dated_copies(history_dir(path)):
        print(f"no score ranking: no score snapshot yet in {history_dir(path)}")
        return
    if not rows:
        print("no score ranking: no readable live cache, or no two repos' summed changes differ")
        return
    days = rows[0].baseline_days
    print(f"score growth over {days:.1f} days"
          + ("" if days >= HISTORY_DAYS else f" (oldest snapshot; {HISTORY_DAYS} days not kept yet)"))
    print(f"{'scaled':>6} {'raw':>7} {'pr':>6} {'issue':>6} {'loc':>6} {'resp':>6}  repo")
    for row in rows:
        print(f"{row.scaled:6.2f} {row.raw:+7.2f} {row.pr:+6.2f} {row.issue:+6.2f} {row.loc:+6.2f} "
              f"{row.responsiveness:+6.2f}  {row.repo}{'  new' if row.new else ''}")


def merge_cache(path, version, updates, timeout=CACHE_LOCK_TIMEOUT):
    """Replace only `updates`' keys and return the payload written; raises TimeoutError without the lock.

    Load and write share one lock hold, so the whole-file writer cannot slip in between and have
    its expensive sections (`ourloc`) reverted to what this writer read.
    """
    with cache_lock(path, timeout) as locked:
        if not locked:
            raise TimeoutError(f"cache lock unavailable for {path}")
        payload = {**load_cache(path, version), **updates,
                   "version": version}
        _write_cache(path, payload)
        return payload


REST_CACHE_VERSION = 1


class RestCache:
    """Per-URL conditional-GET store; GitHub charges no primary rate limit for a 304.

    Each save keeps only the URLs that run used. `path` None is an inert store.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.requests = 0
        self.not_modified = 0
        self.updates = {}
        self.used = {}
        self.entries = load_cache(path, REST_CACHE_VERSION) if path else {}

    def entry(self, url):
        # A bad entry degrades to a full fetch; a served entry counts as used, so the run's save keeps it.
        with self.lock:
            entry = self.updates.get(url) or self.entries.get(url)
            if not (isinstance(entry, dict)
                    and isinstance(entry.get("etag"), str)
                    and entry["etag"]
                    and isinstance(entry.get("body"), str)
                    and isinstance(entry.get("link"), str)):
                return None
            try:
                json.loads(entry["body"])
            except ValueError:
                return None
            self.used.setdefault(url, entry)
            return entry

    def remember(self, url, etag, body, link):
        try:
            text = body.decode("utf-8")
        except (AttributeError, UnicodeDecodeError):
            return  # a body that cannot round-trip as text is not stored
        with self.lock:
            self.updates[url] = {"etag": etag, "body": text, "link": link}

    def save(self):
        # A failed save warns and never fails the render.
        if not self.path:
            return
        with self.lock:
            payload = {**self.used, **self.updates}
        if not payload:
            return
        try:
            save_cache(self.path, {**payload, "version": REST_CACHE_VERSION})
        except (OSError, TimeoutError) as exc:
            print(f"warning: could not save REST cache {self.path}: {exc}",
                  file=sys.stderr)


def conditional_get(url, request, send, store):
    """Return (body, link); a 304 is the success path, answered from the stored entry and never retried.

    Only a 200 body with an ETag is stored. A non-200 status raises before anything is read or
    stored. `store` None is a pass-through. The caller owns retries, timing and parsing.
    """
    entry = store.entry(url) if store is not None else None
    if entry:
        request.add_unredirected_header("If-None-Match", entry["etag"])
    if store is not None:
        with store.lock:
            store.requests += 1
    try:
        with send(request) as result:
            status = getattr(result, "status", None)
            if isinstance(status, int) and status != 200:
                raise urllib.error.HTTPError(url, status, "expected HTTP 200",
                                             result.headers, None)
            body = result.read()
            link = result.headers.get("Link", "")
            etag = result.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        if exc.code != 304 or entry is None:
            raise
        if store is not None:
            with store.lock:
                store.not_modified += 1
        return entry["body"], entry["link"]
    if store is not None and etag:
        store.remember(url, etag, body, link)
    return body, link
