"""Poll timing shared by the checker (when to poll) and the web app (displaying it).

Every watched URL is polled once per CHECK_EVERY seconds at a fixed second within the
cycle (its "phase"). Phases come from a stable hash of the URL, so polls spread across
the minute instead of bursting together, and a URL keeps the same phase across restarts
and as other URLs come and go.
"""

import zlib

CHECK_EVERY = 60
THROTTLE_BACKOFF_CYCLES = 2


def poll_phase(url: str) -> int:
    """Second within the cycle at which `url` is polled (0 <= phase < CHECK_EVERY)."""
    return zlib.crc32(url.encode()) % CHECK_EVERY


def next_poll_at(url: str, after: float) -> float:
    """First Unix time strictly after `after` that falls on `url`'s phase."""
    cycle_start = after - (after % CHECK_EVERY)
    candidate = cycle_start + poll_phase(url)
    return candidate if candidate > after else candidate + CHECK_EVERY
