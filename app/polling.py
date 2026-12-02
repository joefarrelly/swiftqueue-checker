"""Poll timing shared by the checker (when to poll) and the web app (displaying it).

Every watched URL is polled once per CHECK_EVERY seconds at a fixed second within the
cycle (its "phase"). Phases come from a stable hash of the URL, so polls spread across
the minute instead of bursting together, and a URL keeps the same phase across restarts
and as other URLs come and go.
"""

import os
import zlib

CHECK_EVERY = 60
THROTTLE_PAUSE_MIN = 120
THROTTLE_PAUSE_MAX = 1800


def poll_phase(url: str) -> int:
    """Second within the cycle at which `url` is polled (0 <= phase < CHECK_EVERY)."""
    return zlib.crc32(url.encode()) % CHECK_EVERY


def next_poll_at(url: str, after: float) -> float:
    """First Unix time strictly after `after` that falls on `url`'s phase."""
    cycle_start = after - (after % CHECK_EVERY)
    candidate = cycle_start + poll_phase(url)
    return candidate if candidate > after else candidate + CHECK_EVERY


def throttle_pause(strikes: int) -> int:
    """Seconds to pause ALL polling after `strikes` throttled polls in a row (strikes >= 1).

    SwiftQueue's CDN blocks by IP, so one 403/429 means every request is blocked. Doubling
    the pause (2, 4, 8, 16, then 30 min) drops our traffic close to zero, which is what lets
    a rate-based block expire instead of being renewed by requests sent into it.
    """
    return min(THROTTLE_PAUSE_MIN * 2 ** (strikes - 1), THROTTLE_PAUSE_MAX)


def service_paused() -> bool:
    """True when SERVICE_PAUSED is set: no SwiftQueue requests, no new sign-ups.

    An operational kill switch for when SwiftQueue is unreachable for a long time. The
    checker keeps expiring subscriptions and linking Telegram; the web app shows a banner,
    refuses new registrations, and still lets existing subscribers view or unsubscribe.
    Flip it with an env change and a container restart, no deploy needed.
    """
    return os.environ.get("SERVICE_PAUSED", "").strip().lower() in ("1", "true", "yes")
