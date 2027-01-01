"""Private unit-run sharing with a process-wide request cap of 2."""
import functools
import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

import ghwidgets_cache


# Two slots limit exposure to GitHub's secondary CPU budget; nested pools share them and cursor pages stay serial.
MAX_IN_FLIGHT = 2
_REQUEST_SLOTS = threading.BoundedSemaphore(MAX_IN_FLIGHT)


def limited_request(request):
    @functools.wraps(request)
    def run(*args, **kwargs):
        with _REQUEST_SLOTS:
            return request(*args, **kwargs)
    return run


def public_now(token, repos, gql_fn, pace_fn, fields="", dropped_from="the card"):
    """{repo: node with `fields`} for repos public now; cached isPrivate can be stale."""
    def group(chunk):
        parts = [f'a{j}: repository(owner:{json.dumps(r.split("/")[0])},'
                 f'name:{json.dumps(r.split("/", 1)[1])}){{ isPrivate {fields} }}'
                 for j, r in enumerate(chunk)]
        data = gql_fn(token, "query{ " + " ".join(parts) + " }", allow_missing_aliases=True)
        return [(r, data.get(f"a{j}")) for j, r in enumerate(chunk)]

    chunks = [repos[i:i + 15] for i in range(0, len(repos), 15)]
    # One batch inline: no pool import, no pacing.
    batches = [group(chunk) for chunk in chunks] if len(chunks) < 2 else _pooled(group, chunks, pace_fn)
    public = {}
    for repo, node in (pair for batch in batches for pair in batch):
        if node and not node["isPrivate"]:
            public[repo] = node
        else:
            print(f"repository {repo} {'is private' if node else 'did not resolve'}; "
                  f"dropped from {dropped_from}", flush=True)
    return public


def merge_nodes(known, fresh):
    """``known`` updated by ``fresh``, every node of one repository id carrying that repository's newest record."""
    # A rename or transfer keeps the id, but nodes read before it hold the old name and owner.
    def repo_id(node):
        return node.get("repository", {}).get("id")

    current = {repo_id(node): node["repository"] for node in [*known.values(), *fresh] if repo_id(node)}
    return {key: {**node, "repository": current[repo_id(node)]} if repo_id(node) else node
            for key, node in {**known, **{node["id"]: node for node in fresh}}.items()}


def _pooled(group, chunks, pace_fn):
    from concurrent.futures import ThreadPoolExecutor  # pylint: disable=import-outside-toplevel
    with ThreadPoolExecutor(MAX_IN_FLIGHT) as pool:
        futures = []
        for chunk in chunks:
            futures.append(pool.submit(group, chunk))
            pace_fn(0.3, 'pacing')
        return [future.result() for future in futures]


def _keys(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() \
            or value.keys() - set(required) - set(optional):
        raise ValueError("unexpected or missing shared fields")


def _string(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("shared string must be non-empty")


def _strings(value):
    if not isinstance(value, list):
        raise ValueError("shared strings must be a list")
    for entry in value:
        _string(entry)


def _positive(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("shared integer must be positive")


def _timestamp(value, *, nullable):
    if nullable and value is None:
        return
    _string(value)
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value):
        raise ValueError("shared timestamp must be RFC 3339")
    datetime.fromisoformat(value.replace("Z", "+00:00"))


def _repository(repo):
    _keys(repo, ("nameWithOwner", "isPrivate", "owner"), ("id", "url"))
    for field in ("nameWithOwner", "id", "url"):
        if field in repo:
            _string(repo[field])
    if not isinstance(repo["isPrivate"], bool):
        raise ValueError("shared isPrivate must be boolean")
    _keys(repo["owner"], ("login",))
    _string(repo["owner"]["login"])


def _items(items, *, issues=False):
    if not isinstance(items, list):
        raise ValueError("shared items must be a list")
    seen = set()
    for node in items:
        # Legacy cached merges can lack timestamps and retain their pre-merge state.
        _keys(node, ("id", "repository", "state", "stateReason" if issues else "merged"),
              ("number", "url", "createdAt", "updatedAt", "closedAt")
              + (() if issues else ("mergedAt",)))
        _string(node["id"])
        if node["id"] in seen:
            raise ValueError("duplicate shared item id")
        seen.add(node["id"])
        if node["state"] not in ("OPEN", "CLOSED") + (() if issues else ("MERGED",)):
            raise ValueError("invalid shared item state")
        if issues:
            if node["stateReason"] is not None:
                _string(node["stateReason"])
        elif not isinstance(node["merged"], bool):
            raise ValueError("shared merged must be boolean")
        for field in ("createdAt", "updatedAt", "closedAt", "mergedAt"):
            if field in node:
                _timestamp(node[field], nullable=field in ("closedAt", "mergedAt"))
        if "number" in node:
            _positive(node["number"])
        if "url" in node:
            _string(node["url"])
        _repository(node["repository"])


def validate(payload):
    _keys(payload, ("version", "invocation_id", "identity", "issues", "prs"))
    if type(payload["version"]) is not int or payload["version"] != 1:  # pylint: disable=unidiomatic-typecheck
        raise ValueError("unsupported shared version")
    if not isinstance(payload["invocation_id"], str):
        raise ValueError("shared invocation_id must be a string")
    me = payload["identity"]
    _keys(me, ("login", "databaseId", "orgs", "insiders", "emails"))
    _string(me["login"])
    _positive(me["databaseId"])
    for field in ("orgs", "insiders", "emails"):
        _strings(me[field])
    _items(payload["issues"], issues=True)
    _items(payload["prs"])


def share_path():
    directory = os.environ.get("GH_WIDGETS_SHARE_DIR")
    return Path(directory) / "authored.json" if directory else None


def begin():
    # Runs before the producer can fall back, so a stale artifact is never consumed.
    path = share_path()
    if path is not None:
        with ghwidgets_cache.cache_lock(path) as locked:
            if not locked:
                raise TimeoutError(f"share lock unavailable for {path}")
            path.unlink(missing_ok=True)
    return path


def write(path, identity, issues, prs):
    payload = {
        "version": 1, "invocation_id": os.environ.get("INVOCATION_ID", ""),
        "identity": {"login": identity.login, "databaseId": identity.database_id,
                     "orgs": identity.orgs, "insiders": sorted(identity.insiders),
                     "emails": sorted(identity.emails)},
        "issues": issues, "prs": prs,
    }
    validate(payload)
    ghwidgets_cache.save_cache(path, payload)


def load(login):
    path = share_path()
    reason = "GH_WIDGETS_SHARE_DIR unset"
    if path is not None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            reason = "share artifact absent"
        except OSError as exc:
            reason = f"share artifact unreadable: {exc}"
        except (ValueError, UnicodeError):
            reason = "bad share JSON"
        else:
            try:
                validate(payload)
                if payload["identity"]["login"].casefold() != login.casefold():
                    raise ValueError("share account mismatch")
                if payload["invocation_id"] != os.environ.get("INVOCATION_ID", ""):
                    raise ValueError("share unit invocation mismatch")
            except ValueError as exc:
                reason = f"share validation failure: {exc}"
            else:
                return payload
    print(f"share: live fetch ({reason})", flush=True)
    return None
