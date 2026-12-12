"""Load scripts/ci/counter.py by path, once, for the test suite."""
import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def load_counter():
    # scripts/ci has no __init__.py; one shared loader so no module grows its own.
    cached = sys.modules.get("ghw_counter_shared")
    if cached is not None:
        return cached
    path = REPO_ROOT / "scripts" / "ci" / "counter.py"
    spec = importlib.util.spec_from_file_location("ghw_counter_shared", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["ghw_counter_shared"] = module
    spec.loader.exec_module(module)
    return module
