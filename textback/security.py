"""Request authentication: Twilio signatures, dashboard Basic auth, brute-force throttle."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import math
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterable


def compute_signature(token: str, url: str, params: Iterable[tuple[str, str]]) -> str:
    """Twilio's scheme: HMAC-SHA1(token, url + sorted(key + value ...)), base64.
    SHA-1 is mandated by Twilio's protocol, not our choice."""
    payload = url + "".join(k + v for k, v in sorted(params))
    digest = hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()  # noqa: S324
    return base64.b64encode(digest).decode()


def valid_signature(token: str, url: str, params: Iterable[tuple[str, str]], header: str) -> bool:
    """Constant-time check. A missing header or empty token never validates."""
    if not token or not header:
        return False
    return hmac.compare_digest(compute_signature(token, url, params), header)


def check_basic_auth(header: str, user: str, password: str) -> bool:
    if not header.lower().startswith("basic ") or not password:
        return False
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    given_user, _, given_password = decoded.partition(":")
    # Evaluate both comparisons so timing does not reveal which one failed.
    user_ok = hmac.compare_digest(given_user.encode(), user.encode())
    password_ok = hmac.compare_digest(given_password.encode(), password.encode())
    return user_ok and password_ok


class AuthThrottle:
    """Blocks a client after too many failed dashboard logins in a window."""

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._max = max_failures
        self._window = window_seconds
        self._clock = clock
        self._failures: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, client: str) -> deque[float]:
        queue = self._failures[client]
        cutoff = self._clock() - self._window
        while queue and queue[0] < cutoff:
            queue.popleft()
        return queue

    def blocked(self, client: str) -> bool:
        with self._lock:
            return len(self._prune(client)) >= self._max

    def retry_after(self, client: str) -> int:
        with self._lock:
            queue = self._prune(client)
            if len(queue) < self._max:
                return 0
            remaining = (queue[0] + self._window) - self._clock()
            return max(1, math.ceil(remaining))

    def record_failure(self, client: str) -> None:
        with self._lock:
            self._prune(client).append(self._clock())

    def reset(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)
