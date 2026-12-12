#!/usr/bin/env python3
"""The committed counter baseline: its shape, and the envelope inside it."""
from __future__ import annotations

import importlib.util
import json
import math
import re
from pathlib import Path


def _load_counter():
    # scripts/ci has no __init__.py, so counter.py is loaded by path.
    path = Path(__file__).resolve().with_name("counter.py")
    spec = importlib.util.spec_from_file_location("ghw_counter_baseline",
                                                  path)
    if spec is None or spec.loader is None:
        raise ComparisonError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


counter = _load_counter()


SUPPORTED_SCHEMA = (3, 4, 5)
# The speed job's interpreter before documents recorded one.
LEGACY_INTERPRETER = "3.13"


class ComparisonError(RuntimeError):
    """The comparison could not be made at all."""


class MissingBaseline(ComparisonError):
    """The baseline file is absent: an expected first-run outcome (exit 0), not chained to the FileNotFoundError."""


REQUIRED_KEYS = ("schema", "basis", "cell", "measured_commit", "measured_at",
                 "populations")
POPULATION_KEYS = ("metric", "tolerance", "population", "entries", "wall",
                   "slopes", "seeds")
ENVELOPE_KEYS = ("min", "max", "n")
# One sample's "maximum" is a measurement, not a worst case: refuse it, since a
# PROVISIONAL marker in a key nobody reads would leave the file looking authoritative.
MIN_ENVELOPE_SAMPLES = 2


def _is_number(value) -> bool:
    # bool is an int subclass in Python.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_schema_keys(path: Path, name: str, population, schema: int) -> None:
    if not isinstance(population, dict):
        return
    if schema == 3 and "slopes" in population:
        raise ComparisonError(
            f"{path} populations[{name!r}] slopes requires schema 4")
    if schema == 5 and "slopes" in population:
        raise ComparisonError(
            f"{path} populations[{name!r}] slopes is retired by schema 5 "
            "(issue #269): the statement instrument records no slopes; "
            "declare the instrument reset's removals through `seeds`")
    if schema != 5 and "seeds" in population:
        raise ComparisonError(
            f"{path} populations[{name!r}] seeds requires schema 5")


def read_baseline(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        raise MissingBaseline(
            f"no baseline at {path} — a first push, or the file was deleted") \
            from None
    except (OSError, ValueError) as exc:
        raise ComparisonError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ComparisonError(f"{path} is not a JSON object")

    absent = [key for key in REQUIRED_KEYS if key not in document]
    if absent:
        raise ComparisonError(
            f"{path} is missing required key(s): " + ", ".join(absent))
    if document["schema"] not in SUPPORTED_SCHEMA:
        raise ComparisonError(
            f"{path} declares schema={document['schema']!r}; this script "
            "reads schema 3, 4 and 5")
    if not isinstance(document["basis"], str) or not document["basis"].strip():
        raise ComparisonError(
            f"{path} has no basis — the reason a counter baseline sits "
            "where it does belongs at the numbers, not in the pull request "
            "that moved them")
    for key in ("cell", "measured_commit", "measured_at"):
        value = document[key]
        if not isinstance(value, str) or not value.strip():
            raise ComparisonError(
                f"{path} {key}={value!r} is not a non-empty string")
    interpreter = document.get("interpreter", LEGACY_INTERPRETER)
    if not isinstance(interpreter, str) or not re.fullmatch(
            r"[0-9]+\.[0-9]+", interpreter):
        raise ComparisonError(
            f"{path} interpreter={interpreter!r} is not a MAJOR.MINOR "
            "version string")
    populations = document["populations"]
    if not isinstance(populations, dict) or not populations:
        raise ComparisonError(
            f"{path} populations={populations!r} is not a non-empty object; "
            "one metric and one tolerance for both populations is the shape "
            "this document was changed to remove")
    for name in sorted(populations):
        _check_schema_keys(path, name, populations[name], document["schema"])
        _check_population(path, name, populations[name])
    return document


def read_population(document: dict, name: str) -> dict:
    populations = document["populations"]
    if name not in populations:
        raise ComparisonError(
            f"this baseline has no population named {name!r}; it has "
            + ", ".join(repr(key) for key in sorted(populations))
            + ". Naming the population is how the right metric and the "
              "right tolerance are chosen.")
    return populations[name]


def _check_population(path: Path, name: str, population) -> None:
    where = f"{path} populations[{name!r}]"
    if not isinstance(population, dict):
        raise ComparisonError(f"{where} is not an object")
    absent = [key for key in POPULATION_KEYS
              if key not in ("slopes", "seeds") and key not in population]
    if absent:
        raise ComparisonError(
            f"{where} is missing required key(s): " + ", ".join(absent))
    if population["metric"] not in counter.METRICS:
        raise ComparisonError(
            f"{where} metric={population['metric']!r} is not an instrument "
            "counter.py defines")
    tolerance = population["tolerance"]
    if not _is_number(tolerance) or tolerance <= 0:
        raise ComparisonError(
            f"{where} tolerance={tolerance!r} is not a positive fraction")
    digest = population["population"]
    if (not isinstance(digest, str) or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)):
        raise ComparisonError(
            f"{where} population={digest!r} is not a sha256 digest of that "
            "population's node ids")
    _check_seeds(where, population.get("seeds"))
    # Slopes (schema 3/4) or seeds (schema 5) license an empty `entries` map.
    _check_entry_map(
        path, name, population["entries"], "entries",
        required=not ("seeds" in population or "slopes" in population))
    _check_entry_map(path, name, population["wall"], "wall", required=False)
    if "slopes" in population:
        slopes = population["slopes"]
        if not isinstance(slopes, dict) or not slopes:
            raise ComparisonError(
                f"{where} slopes must be a non-empty object")
        for node, slope in slopes.items():
            if not isinstance(node, str) or not node:
                raise ComparisonError(f"{where} slopes has an empty or non-string node id")
            if not _is_number(slope) or not math.isfinite(slope) or slope <= 0:
                raise ComparisonError(
                    f"{where} slopes[{node!r}]={slope!r} is not a finite "
                    "positive number")
        for node in population["entries"]:
            if node not in slopes:
                raise ComparisonError(f"{where} slopes is missing entry {node!r}")


def _check_seeds(where: str, seeds) -> None:
    if seeds is None:
        return
    if not isinstance(seeds, list):
        raise ComparisonError(
            f"{where} seeds={seeds!r} is not a list of entry ids")
    if not seeds:
        raise ComparisonError(
            f"{where} seeds must be a non-empty list; an empty seeds list "
            "declares a blind window nothing will ever leave")
    seen = set()
    for node in seeds:
        if not isinstance(node, str) or not node:
            raise ComparisonError(
                f"{where} seeds has an empty or non-string entry id")
        if node in seen:
            raise ComparisonError(
                f"{where} seeds names {node!r} more than once")
        seen.add(node)


def _check_entry_map(path: Path, name: str, mapping, key: str,
                     required: bool) -> None:
    # `wall` is an envelope too: wall time on this cell spreads 52-63% min-to-max
    # across dispatches, so SMOKE_FACTOR is a multiple of the worst wall observed.
    where = f"{path} populations[{name!r}]"
    if not isinstance(mapping, dict):
        raise ComparisonError(f"{where} {key}={mapping!r} is not an object")
    if required and not mapping:
        raise ComparisonError(
            f"{where} {key} is empty — a baseline with no entries in it "
            "compares nothing and reports that as a pass")
    for node, value in mapping.items():
        if not isinstance(node, str) or not node:
            raise ComparisonError(f"{where} {key} has a non-string node id")
        _check_envelope(where, node, value, key=key)


def _check_envelope(where: str, node: str, envelope, key: str = "entries") -> None:
    slot = f"{where} {key}[{node!r}]"
    if not isinstance(envelope, dict):
        raise ComparisonError(
            f"{slot}={envelope!r} is not an envelope; this schema records "
            "the observed RANGE of an entry ("
            f"{', '.join(ENVELOPE_KEYS)}), not a single value")
    absent = [name for name in ENVELOPE_KEYS if name not in envelope]
    if absent:
        raise ComparisonError(f"{slot} is missing " + ", ".join(absent))
    for bound in ("min", "max"):
        if not _is_number(envelope[bound]) or envelope[bound] < 0:
            raise ComparisonError(
                f"{slot}.{bound}={envelope[bound]!r} is not a non-negative "
                "number")
    count = envelope["n"]
    if not isinstance(count, int) or isinstance(count, bool):
        raise ComparisonError(f"{slot}.n={count!r} is not an integer")
    if envelope["min"] > envelope["max"]:
        raise ComparisonError(
            f"{slot} has min {envelope['min']} above max "
            f"{envelope['max']}, which is not a range")
    if count < MIN_ENVELOPE_SAMPLES:
        raise ComparisonError(
            f"{slot} was recorded from {count} observation(s); an envelope "
            f"needs at least {MIN_ENVELOPE_SAMPLES}, because one sample's "
            "maximum is a measurement rather than a worst case. Re-measure, "
            "do not widen the number by hand")


def envelope_maxima(entries: dict) -> dict:
    return {node: float(envelope["max"]) for node, envelope in entries.items()}


def _refuse_contradictory_declarations(allowed, raises):
    conflict = set(allowed) & set(raises)
    if conflict:
        raise ComparisonError(
            "these slots are both declared removed and declared raised: "
            + ", ".join(sorted(conflict))
            + " — that asks for two opposite verdicts at once; pick one")


def _is_seed_addition(old: dict, name: str, key: str, node: str,
                      after: dict, now) -> bool:
    # Seeding: the base lists the node in `seeds`, the map is `entries` (wall never
    # seeds), and the envelope is seed-shaped (observed value as min, enough samples).
    if now is None or key != "entries" or now < 0 or not math.isfinite(now):
        return False
    seeds = old.get("populations", {}).get(name, {}).get("seeds", ())
    declared = node in seeds
    shape = (after[node]["min"] == now
             and isinstance(after[node]["n"], int)
             and after[node]["n"] >= MIN_ENVELOPE_SAMPLES)
    return declared and shape


def raised_entries(old: dict, new: dict,
                   allowed_removals=frozenset(),
                   allowed_raises=frozenset()) -> dict:
    # A commit could edit the baseline upward in the same push, switching the gate
    # off from inside, so both maps (`entries` and the smoke ceilings in `wall`)
    # are diffed against the base tip. A deleted entry is a raise too, unless the
    # caller declares its removal; a declared removal still present in `new` is
    # refused, because compare() intersects and would drop it silently. Only
    # `allowed_raises` slots may rise, and each is checked against the documents.
    # The seeding path (_is_seed_addition) is the ratchet commit after an
    # instrument reset (issues #240, #269).
    _refuse_contradictory_declarations(allowed_removals, allowed_raises)
    moved = {}
    declared_seen = set()
    for name in sorted(set(old.get("populations", {}))
                       | set(new.get("populations", {}))):
        for key in ("entries", "wall"):
            before = old.get("populations", {}).get(name, {}).get(key, {})
            after = new.get("populations", {}).get(name, {}).get(key, {})
            for node in sorted(set(before) | set(after)):
                slot = f"{name}:{key}:{node}"
                if slot in allowed_removals:
                    if node in after:
                        raise ComparisonError(
                            f"{slot} was declared removed but is still "
                            "recorded in the head document — a workload "
                            "retired from WORKLOADS still leaves its entry "
                            "behind here, and compare() intersects, so the "
                            "entry would be silently dropped from the "
                            "comparison rather than compared")
                    continue
                was = before.get(node, {}).get("max")
                now = after.get(node, {}).get("max")
                if slot in allowed_raises:
                    declared_seen.add(slot)
                if now is None:
                    moved[slot] = (was, None)
                    continue
                if (was is None and _is_seed_addition(old, name, key, node,
                                                      after, now)):
                    continue
                if was is None or now > was:
                    if slot in allowed_raises:
                        continue
                    moved[slot] = (was, now)
                elif slot in allowed_raises:
                    raise ComparisonError(
                        f"{slot} was declared raised but is not a raise "
                        f"({was} -> {now}): a declaration that contradicts "
                        "the documents is refused rather than honoured")
    if set(allowed_raises) - declared_seen:
        raise ComparisonError(
            "these slots were declared raised but name no slot that exists "
            "in either document: "
            + ", ".join(sorted(set(allowed_raises) - declared_seen))
            + " — a declaration is checked against the documents, and a "
              "declaration nothing resolves to is refused rather than "
              "silently ignored")
    return moved
