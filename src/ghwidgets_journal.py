"""Acquisition and cache-fallback observability shared by the renderers."""
import contextlib
import re
from collections import namedtuple


# Control characters XML 1.0 forbids, ESC among them (a terminal reads it as an ANSI/OSC start).
# TAB, LF and CR are legal and handled where they matter.
_XML_FORBIDDEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class CacheFallback(namedtuple("CacheFallback", "fetched_at phase error")):
    """A run drawing from cache; its one journal line must name phase and cause, or different failures print identically.

    ``fetched_at`` is the cache timestamp the cards are stamped with; ``phase`` is the raising
    acquisition's name as the renderer's source spells it.
    """

    __slots__ = ()

    @property
    def message(self):
        # One line (a GraphQL error body can span several) without terminal control characters.
        text = " ".join(_XML_FORBIDDEN.sub("", str(self.error)).split())
        return text or type(self.error).__name__


def http_error_text(exc):
    # Reads the body once, so call it once per exception. Shows only the retry and rate-limit headers, no request data.
    text = ""
    if exc.fp is not None:
        try:
            text = " ".join(
                _XML_FORBIDDEN.sub("", exc.read().decode(errors="replace")).split())
        except (OSError, ValueError):
            text = "body unreadable"
    if len(text) > 2000:
        text = f"{text[:2000]} [truncated]"
    elif not text:
        text = "(empty body)"
    shown = [f"{name}: {exc.headers.get(name)}" for name in (
        "retry-after", "x-ratelimit-remaining", "x-ratelimit-reset")
        if exc.headers is not None and exc.headers.get(name) is not None]
    return f"HTTP {exc.code}: {text}" + (f" [{', '.join(shown)}]" if shown else "")


# A one-key dict, not a `global`: lets the caller of a fetch entry point wrapping several acquisitions learn which one failed.
_LAST_ACQUISITION = {"phase": None}


@contextlib.contextmanager
def acquisition(phase):
    # The exception is neither wrapped nor annotated: each main()'s handlers dispatch on its type.
    previous = _LAST_ACQUISITION["phase"]
    _LAST_ACQUISITION["phase"] = phase
    yield
    # Reached only when the body completed; a failure leaves the label set.
    _LAST_ACQUISITION["phase"] = previous


def take_last_acquisition():
    # Cleared on read, on both exits of a failure, so a leftover never names this run's acquisition to the next in the process.
    phase = _LAST_ACQUISITION["phase"]
    _LAST_ACQUISITION["phase"] = None
    return phase
