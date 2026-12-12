"""Cache validation, locking, atomic writes and the REST conditional-GET store."""
import contextlib
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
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


def save_cache(path, payload, timeout=CACHE_LOCK_TIMEOUT):
    # Raises TimeoutError without the lock and propagates write failures, so a failed save is never silent.
    with cache_lock(path, timeout) as locked:
        if not locked:
            raise TimeoutError(f"cache lock unavailable for {path}")
        _write_cache(path, payload)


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
