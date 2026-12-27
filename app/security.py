"""Protection for the web interface: sign-in throttling and response headers."""

from __future__ import annotations

import math
import threading
import time


FREE_ATTEMPTS = 5
FIRST_PAUSE_SECONDS = 5
LONGEST_PAUSE_SECONDS = 300

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
}
PAGE_POLICY = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)


def is_cross_site_change(method: str, fetch_site: str | None) -> bool:
    """Return whether another website is trying to change something in LocalSync.

    Browsers add ``Sec-Fetch-Site`` themselves and pages cannot forge it. Scripts
    and older clients do not send it and are covered by the session cookie.
    """

    return method in UNSAFE_METHODS and fetch_site == "cross-site"


class LoginThrottle:
    """Make password guessing slow without locking the administrator out for good."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}

    def seconds_to_wait(self, client: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self._guard:
            _, blocked_until = self._failures.get(client, (0, 0.0))
        return max(0, math.ceil(blocked_until - now))

    def failed(self, client: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._guard:
            count = self._failures.get(client, (0, 0.0))[0] + 1
            extra = count - FREE_ATTEMPTS
            pause = (
                min(LONGEST_PAUSE_SECONDS, FIRST_PAUSE_SECONDS * 2 ** min(extra, 10))
                if extra >= 0
                else 0
            )
            if len(self._failures) > 1000:
                self._failures.clear()
            self._failures[client] = (count, now + pause)

    def succeeded(self, client: str) -> None:
        with self._guard:
            self._failures.pop(client, None)
