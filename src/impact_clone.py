"""Git clone prefetch, kept bare copies and scratch ownership for the impact live-code pass."""

import contextlib
import functools
import itertools
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent import futures
from pathlib import Path
from typing import Any


common: Any = None
_CLONE_PROCESSES = set()
_CLONE_STARTING = set()
_CLONE_PROCESSES_LOCK = threading.Lock()
_CLONE_SHUTDOWN = False
# next(count) elects one handler in a single GIL-held C operation, so a nested signal callback returns instead of re-entering cleanup.
_SIGNAL_CLEANUP_CLAIMS = itertools.count()


def configure(common_module: Any) -> None:
    global common
    common = common_module
    # Untranslated git errors for impact_loc's scan; empty is unset.
    os.environ.update(LC_MESSAGES="C", LC_ALL="", LANGUAGE="")


def _signal_clone_process(proc, signum):
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signum)
        elif signum == signal.SIGTERM:
            if proc.poll() is None:
                proc.terminate()
        elif proc.poll() is None:
            proc.kill()
    except ProcessLookupError:
        pass


def _stop_clone_processes(processes, grace_s=1.0):
    processes = tuple(processes)
    for proc in processes:
        _signal_clone_process(proc, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    for proc in processes:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for proc in processes:
        if os.name == "posix":
            _signal_clone_process(proc, signal.SIGKILL)
        elif proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    for proc in processes:
        proc.wait()


class _CloneLaunch:
    """A clone spawn that has not reached process registration."""

    def __init__(self):
        self.registered = threading.Event()


def _run_clone_command(cmd, timeout=300):
    with common.timing.track('process', Path(cmd[0]).name):
        # Signals run on the main thread: keep Popen and its registry lock off it, so a signal can wait
        # for an atomic spawn/register without blocking the thread that must finish it.
        if threading.current_thread() is threading.main_thread():
            result = []
            failure = []

            def run_in_spawn_thread():
                try:
                    result.append(_run_clone_command_worker(cmd, timeout))
                except BaseException as exc:  # propagate the worker's exact error
                    failure.append(exc)

            worker = threading.Thread(target=run_in_spawn_thread,
                                      name="impact-clone-spawn")
            worker.start()
            worker.join()
            if failure:
                raise failure[0]
            return result[0]
        return _run_clone_command_worker(cmd, timeout)


def _run_clone_command_worker(cmd, timeout):
    launch = _CloneLaunch()
    # Publish the launch before the shutdown-gate check: a signal after it waits for this transition, one before it finds the gate closed.
    _CLONE_STARTING.add(launch)
    with _CLONE_PROCESSES_LOCK:
        try:
            if _CLONE_SHUTDOWN:
                raise RuntimeError("clone interrupted by renderer shutdown")
            # POSIX gets a private process group so signal cleanup also stops Git's helpers; Windows terminates the direct child.
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=os.name == "posix")
            _CLONE_PROCESSES.add(proc)
        finally:
            launch.registered.set()
            _CLONE_STARTING.discard(launch)
    try:
        with proc:
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _stop_clone_processes((proc,))
                raise
    finally:
        with _CLONE_PROCESSES_LOCK:
            _CLONE_PROCESSES.discard(proc)
    return subprocess.CompletedProcess(cmd, returncode)


def _wait_for_clone_launches():
    for launch in tuple(_CLONE_STARTING):
        launch.registered.wait()


def set_head(dest, head, source):
    # A force-push can leave the wanted commit out of the single-branch history, so ask the source once.
    for fetch_first in (False, True):
        if fetch_first:
            _run_clone_command(["git", "--git-dir", str(dest), "fetch", "--quiet", "--no-tags", source, head], timeout=300)
        r = _run_clone_command(["git", "--git-dir", str(dest), "update-ref", "--no-deref", "HEAD", f"{head}^{{commit}}"], timeout=300)
        if r.returncode == 0:
            return True
    return False


@functools.cache
def require_attr_source():
    # Without --attr-source (git 2.41) a bare copy reads no .gitattributes and would miscount.
    if common.run_process(["git", "--attr-source=HEAD", "version"], capture_output=True, timeout=60, check=False).returncode:
        raise SystemExit("error: the live-code pass needs git 2.41 or newer (git --attr-source)")


def clone_source(repo, branch):
    # GH_WIDGETS_CLONE_SOURCE_DIR holds local <owner>__<name> mirrors for offline runs.
    source_dir = common.env("GH_WIDGETS_CLONE_SOURCE_DIR")
    local_repo = Path(source_dir) / repo.replace("/", "__") if source_dir else None
    if local_repo is not None and local_repo.is_dir():
        return str(local_repo), []  # No --branch: the mirror's advertised HEAD is honored.
    return f"https://github.com/{repo}.git", ["--branch", branch] if branch else []


def fresh_clone(repo, branch, dest, head):
    # Bare, with full history and blobs, since a partial clone would change blame results.
    # No byte quota: the 300s deadline bounds network and scratch-disk growth without truncating data.
    # Later git path/blame commands have a 600s deadline and a stdout cap (GH_WIDGETS_GIT_OUTPUT_CAP_MB, default 512 MiB).
    # A --resync's peak memory is dominated by concurrent clones, so cap each index-pack: the
    # throughput of more threads or a bigger delta window is already provided by
    # GH_WIDGETS_CLONE_LOOKAHEAD concurrent clones, and each thread holds its own window.
    source, branch_args = clone_source(repo, branch)
    # Persisted: no gc outlives the run, and fetches land in fsynced packs.
    cmd = ["git",
           "-c", f"pack.threads={common.env_float('GH_WIDGETS_CLONE_PACK_THREADS', 1):.0f}",
           "-c", f"pack.windowMemory={int(common.env_float('GH_WIDGETS_CLONE_WINDOW_MB', 32))}m",
           "clone", "--bare", "--single-branch", "--config", "gc.auto=0", "--config", "maintenance.auto=false", "--config", "fetch.unpackLimit=1",
           *branch_args, source, str(dest)]
    r = _run_clone_command(cmd, timeout=300)
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError("clone_failed")
    if head and not set_head(dest, head, source):
        raise SystemExit(f"error: pinned commit {head} is unreachable in {dest}")


def fast_forwarded(repo, branch, kept, head):
    # A copy is kept only if its branch resolves, fast-forwards and reaches the wanted head.
    git, ref = ["git", "--git-dir", str(kept)], f"refs/heads/{branch}"
    old = common.run_process([*git, "rev-parse", "--verify", "--quiet", ref + "^{commit}"], capture_output=True, text=True, timeout=300, check=False)
    source = clone_source(repo, branch)[0]
    return (not old.returncode
            and not _run_clone_command([*git, "fetch", "--quiet", "--no-tags", source, f"+{ref}:{ref}"], timeout=300).returncode
            and not common.run_process([*git, "merge-base", "--is-ancestor", old.stdout.strip(), ref], capture_output=True, timeout=300, check=False).returncode
            and set_head(kept, head or ref, source))


def clone_repo(repo, branch, dest, head=None):
    # Returns the clone duration.
    require_attr_source()
    t0 = time.monotonic()
    if dest not in _KEPT_LOCKS:
        fresh_clone(repo, branch, dest, head)
    elif FRESH_CLONES or not fast_forwarded(repo, branch, dest, head):
        discard_kept(dest, lambda scratch: fresh_clone(repo, branch, scratch, head))
    return time.monotonic() - t0


def recount_on_failure(t, count, repo, dest, *args, **kwargs):
    # A kept copy that fails its count is cloned afresh once and counted again.
    try:
        return count(repo, dest, *args, **kwargs)
    except Exception as exc:  # pylint: disable=broad-except
        if dest not in _KEPT_LOCKS:
            raise
        print(f"kept-copy: {repo} failed its count ({str(exc)[:60]}); cloning it afresh", flush=True)
    discard_kept(dest, lambda scratch: fresh_clone(repo, t["branch"], scratch, t.get("head")))
    return count(repo, dest, *args, **kwargs)


def discard_kept(kept, rebuild=None):
    # Renames only, through registered scratch, so an interruption leaves the copy whole or absent.
    scratch = new_scratch_dir(kept.parent)
    try:
        with contextlib.suppress(FileNotFoundError):
            os.rename(kept, scratch / "old")
        if rebuild is not None:
            rebuild(scratch / "new")
            os.rename(scratch / "new", kept)
    finally:
        remove_scratch_dir(scratch)


def clone_lookahead():
    # Room above the measured depth-8 workflow, bounding transfers and scratch space against a huge env value.
    return min(16, max(1, int(common.env_float("GH_WIDGETS_CLONE_LOOKAHEAD", 3))))


_SCRATCH_DIRS = set()
_SCRATCH_LOCKS = {}
_KEPT_LOCKS = {}
# --resync, set by update_loc.
FRESH_CLONES = False
_SIGNAL_HANDLERS_INSTALLED = False
_SCRATCH_OWNER_LOCK_SUFFIX = ".owner.lock"


def _scratch_owner_lock_path(scratch):
    # Adjacent, so the Git destination stays empty.
    path = Path(scratch)
    return path.with_name(path.name + _SCRATCH_OWNER_LOCK_SUFFIX)


def _acquire_scratch_owner_lock(scratch, create):
    lock_path = _scratch_owner_lock_path(scratch)
    try:
        # The handle stays open while this process owns the scratch; the caller's cleanup closes it.
        stream = lock_path.open("a+b" if create else "r+b")  # pylint: disable=consider-using-with
    except FileNotFoundError:
        if create:
            raise
        return None
    try:
        if os.name == "nt":
            import msvcrt  # pylint: disable=import-outside-toplevel
            if lock_path.stat().st_size == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # pylint: disable=import-outside-toplevel
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        stream.close()
        raise
    return stream


def _release_scratch_owner_lock(stream):
    if stream is None:
        return
    try:
        if os.name == "nt":
            import msvcrt  # pylint: disable=import-outside-toplevel
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl  # pylint: disable=import-outside-toplevel
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        stream.close()


def register_scratch_dir(path):
    scratch = Path(path)
    _SCRATCH_DIRS.add(scratch)
    try:
        _SCRATCH_LOCKS[scratch] = _acquire_scratch_owner_lock(
            scratch, create=True)
    except OSError:
        _SCRATCH_DIRS.discard(scratch)
        raise


def _retry_readonly_scratch_removal(func, path, error):
    # Git object files are read-only.
    if isinstance(error, tuple):
        error = error[1]
    is_permission_error = isinstance(error, PermissionError)
    is_removal = func in (os.unlink, os.rmdir)
    if not is_permission_error or not is_removal:
        raise error
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
        func(path)
    except FileNotFoundError:
        pass


def remove_scratch_dir(path):
    scratch = Path(path)
    if scratch in _KEPT_LOCKS:
        # A kept copy outlives the pass; the stamp orders eviction.
        with contextlib.suppress(OSError):
            os.utime(scratch)
        _release_scratch_owner_lock(_KEPT_LOCKS.pop(scratch))
        return
    _release_scratch_owner_lock(_SCRATCH_LOCKS.pop(scratch, None))
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(scratch, onexc=_retry_readonly_scratch_removal)
        else:
            # Python 3.10 and 3.11 require the legacy callback argument.
            shutil.rmtree(  # pylint: disable=deprecated-argument
                scratch, onerror=_retry_readonly_scratch_removal)
    except FileNotFoundError:
        pass
    try:
        _scratch_owner_lock_path(scratch).unlink()
    except FileNotFoundError:
        pass
    _SCRATCH_DIRS.discard(scratch)


def new_scratch_dir(parent=None):
    scratch = Path(tempfile.mkdtemp(prefix="impact-fame-", dir=parent))
    try:
        register_scratch_dir(scratch)
    except OSError:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return scratch


def kept_root():
    # Unset or empty: every clone is scratch (the audit workflow's mode).
    root = (common.env("GH_WIDGETS_IMPACT_CLONE_DIR") or "").strip()
    return Path(root) if root else None


def claim_clone_dir(repo):
    # A copy whose lock another run holds is left alone, and its repo cloned to scratch.
    if (root := kept_root()) is not None:
        kept = root / f"{repo.replace('/', '__')}.git"
        with contextlib.suppress(OSError):
            root.mkdir(parents=True, exist_ok=True)
            _KEPT_LOCKS[kept] = _acquire_scratch_owner_lock(kept, create=True)
            return kept
    return new_scratch_dir()


def evict_kept_copies(counted):
    # Uncounted copies first, then least recently used; a locked copy is another run's.
    if (root := kept_root()) is None:
        return
    budget = common.env_float("GH_WIDGETS_IMPACT_CLONE_BUDGET_MB", 4096) * 1024 * 1024
    names = {repo.replace("/", "__") + ".git" for repo in counted}
    copies = []
    for kept in root.glob("*.git"):
        with contextlib.suppress(OSError):
            size = sum(os.lstat(os.path.join(top, name)).st_size for top, _dirs, files in os.walk(kept) for name in files)
            copies.append((kept.name in names, kept.stat().st_mtime, size, kept))
    total = sum(copy[2] for copy in copies)
    for _counted, _used, size, kept in sorted(copies):
        if total <= budget:
            break
        try:
            lock = _acquire_scratch_owner_lock(kept, create=True)
        except OSError:
            continue
        try:
            discard_kept(kept)
            total -= size
        except OSError as exc:
            print(f"kept-copy: could not evict {kept.name}: {exc}", flush=True)
        finally:
            _release_scratch_owner_lock(lock)


def _handle_scratch_signal(signum, _frame):
    global _CLONE_SHUTDOWN
    if next(_SIGNAL_CLEANUP_CLAIMS):
        return
    # Never take _CLONE_PROCESSES_LOCK here: the interrupted main thread may hold it inside Popen.
    # Closing the gate, then waiting on pre-published launch records, preserves registration without it.
    _CLONE_SHUTDOWN = True
    _wait_for_clone_launches()
    processes = tuple(_CLONE_PROCESSES)
    _stop_clone_processes(processes)
    for scratch in tuple(_SCRATCH_DIRS):
        remove_scratch_dir(scratch)
    os._exit(128 + signum)


def install_scratch_signal_handlers():
    global _SIGNAL_HANDLERS_INSTALLED
    if _SIGNAL_HANDLERS_INSTALLED \
            or threading.current_thread() is not threading.main_thread():
        return
    signal.signal(signal.SIGTERM, _handle_scratch_signal)
    signal.signal(signal.SIGINT, _handle_scratch_signal)
    _SIGNAL_HANDLERS_INSTALLED = True


def scavenge_scratch_dirs():
    # Age is the cheap stale gate; the cross-process owner lock keeps a live sibling render untouched.
    max_age = max(0, common.env_float(
        "GH_WIDGETS_IMPACT_SCRATCH_MAX_AGE_HOURS", 24))
    cutoff = time.time() - max_age * 60 * 60
    active = set(_SCRATCH_DIRS)
    roots = {Path(tempfile.gettempdir()), kept_root() or Path(tempfile.gettempdir())}
    for scratch in itertools.chain.from_iterable(root.glob("impact-fame-*") for root in roots):
        if scratch in active or scratch.is_symlink() or not scratch.is_dir():
            continue
        try:
            if scratch.stat().st_mtime >= cutoff:
                continue
            owner_lock = _acquire_scratch_owner_lock(scratch, create=False)
        except OSError:
            continue
        _release_scratch_owner_lock(owner_lock)
        remove_scratch_dir(scratch)


def prefetched_clones(moved, depth=None, *, clone_fn=None, lookahead_fn=None):  # pylint: disable=too-many-locals
    clone_fn = clone_fn or clone_repo
    lookahead_fn = lookahead_fn or clone_lookahead
    depth = lookahead_fn() if depth is None else depth
    pool = futures.ThreadPoolExecutor(max_workers=depth,
                                      thread_name_prefix="prefetch")
    pending = {}
    dirs = {}
    processes = {}

    def run_clone(repo, branch, dest, head, samples):
        with common.timing.collect_processes(samples):
            return clone_fn(repo, branch, dest, head)

    def start(idx):
        if idx < len(moved) and idx not in pending:
            repo, t = moved[idx]
            dirs[idx] = claim_clone_dir(repo)
            processes[idx] = []
            pending[idx] = pool.submit(run_clone, repo, t["branch"], dirs[idx],
                                       t.get("head"), processes[idx])

    try:
        for i, entry in enumerate(moved):
            # Top up before blocking, so waiting for repo i is also clone time for i+1..i+depth.
            for ahead in range(i, i + depth + 1):
                start(ahead)
            t0 = time.monotonic()
            try:
                with common.timing.track('phase', 'clone_wait'):
                    started = time.monotonic()
                    future = pending[i]
                    try:
                        clone_s = future.result()
                    finally:
                        # Only a settled future exposes complete child intervals.
                        if future.done():
                            common.timing.reattribute_wait(
                                processes.pop(i), started, time.monotonic())
                            pending.pop(i)
                err = None
            except Exception as e:  # pylint: disable=broad-except
                clone_s, err = 0.0, e
            yield (entry[0], entry[1], dirs.pop(i), clone_s,
                   time.monotonic() - t0, err)
    finally:
        for fut in pending.values():
            fut.cancel()
        with common.timing.track('phase', 'clone_shutdown'):
            started = time.monotonic()
            pool.shutdown(wait=True)
            common.timing.reattribute_wait(
                [sample for group in processes.values() for sample in group],
                started, time.monotonic())
        for scratch in dirs.values():
            remove_scratch_dir(scratch)
