"""The one place a test asks whether this platform can run the bench harness."""
import unittest

from scripts.ci.counter_platform import load_counter
from scripts.ci.speed_workflow_steps import shell_is_posix

counter = load_counter()

# Not folded into REQUIRES_BENCH: that one means "the instrument's facility
# exists", this one "a POSIX shell exists". On Windows `bash` is the WSL shim,
# which exits 1 when no distribution is installed. Merging them would widen
# a guard until it becomes a way to make CI green.
REQUIRES_POSIX_SHELL = unittest.skipUnless(
    shell_is_posix(),
    "this slices a `run:` body out of the tests.yml speed job and executes it under bash; "
    "on Windows `bash` is the WSL shim, which fails because no distribution "
    "is installed. That is a missing shell, not a missing instrument, and "
    "the two are guarded separately on purpose")

REQUIRES_BENCH = unittest.skipUnless(
    counter.BENCH_RUNNABLE,
    "this drives the bench harness, which measures CPU seconds with "
    "resource.getrusage(RUSAGE_CHILDREN); the instrument is POSIX-only by "
    "decision and refuses rather than falling back to wall time where that "
    "does not exist. This is a platform guard, not a defect.")
