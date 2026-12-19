"""Impact pins and audit shards."""

import json
import os
from pathlib import Path
from typing import Any


common: Any = None


def configure(common_module: Any) -> None:
    global common
    common = common_module


def load_repo_pins():
    # Empty means production's "blame the default branch tips". A named manifest fails fatally, never
    # degrading to live HEAD, which would leave two comparison arms blaming different trees unnoticed.
    path = common.env("GH_WIDGETS_IMPACT_REPO_PINS", "").strip()
    if not path:
        return {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: GH_WIDGETS_IMPACT_REPO_PINS={path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit(f"error: GH_WIDGETS_IMPACT_REPO_PINS={path}: not an object")
    pins = {}
    for repo, entry in raw.items():
        head = entry.get("head") if isinstance(entry, dict) else None
        branch = entry.get("branch") or "" if isinstance(entry, dict) else None
        if not isinstance(head, str) or not head:
            raise SystemExit(
                f"error: GH_WIDGETS_IMPACT_REPO_PINS={path}: {repo} has no head commit")
        if not isinstance(branch, str):
            raise SystemExit(
                f"error: GH_WIDGETS_IMPACT_REPO_PINS={path}: {repo} has a non-string branch")
        shard = entry.get("shard", 0)
        if isinstance(shard, bool) or not isinstance(shard, int) or shard < 0:
            raise SystemExit(f"error: GH_WIDGETS_IMPACT_REPO_PINS={path}: "
                             f"{repo} has a shard that is not a non-negative integer")
        pins[repo] = {"branch": branch, "head": head, **({"shard": shard} if "shard" in entry else {})}
    return pins


def selected_shard(pins):
    # A shard no pin carries, or any shard while some pin has none, is fatal rather than a guessed subset.
    raw = os.environ.get("GH_WIDGETS_IMPACT_SHARD", "").strip()
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit()):
        raise SystemExit(f"error: GH_WIDGETS_IMPACT_SHARD={raw!r} is not a non-negative integer")
    shards = {pin.get("shard") for pin in pins.values()}
    if None in shards or int(raw) not in shards:
        raise SystemExit(f"error: GH_WIDGETS_IMPACT_SHARD={raw} needs a GH_WIDGETS_IMPACT_REPO_PINS "
                         "manifest that gives every repo a shard and this shard at least one")
    return int(raw)
