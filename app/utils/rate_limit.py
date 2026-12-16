"""Thread-safe login rate limiter with sliding failure window and cooldown."""

from collections import deque
import threading
import time


class LoginRateLimiter:
    """Enforces attempt caps per (client_ip, identifier) and per client_ip with cooldown."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 300,
        cooldown_seconds: int = 120,
    ):
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(1, int(window_seconds))
        self.cooldown_seconds = max(1, int(cooldown_seconds))
        self._lock = threading.Lock()
        self._account_failures: dict[str, deque[float]] = {}
        self._ip_failures: dict[str, deque[float]] = {}
        self._blocked_until: dict[str, float] = {}

    @staticmethod
    def _prune(bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

    def _keys(self, client_ip: str, identifier: str) -> tuple[str, str]:
        ip = (client_ip or "unknown").strip() or "unknown"
        ident = (identifier or "").strip().lower()
        return f"acct:{ip}:{ident}", f"ip:{ip}"

    def check(self, client_ip: str, identifier: str) -> tuple[bool, int]:
        """Return (is_allowed, retry_after_seconds)."""
        acct_key, ip_key = self._keys(client_ip, identifier)
        now = time.monotonic()
        with self._lock:
            for key in (acct_key, ip_key):
                until = self._blocked_until.get(key, 0.0)
                if until > now:
                    return False, max(1, int(until - now))
                if key in self._blocked_until and until <= now:
                    self._blocked_until.pop(key, None)
            return True, 0

    def _maybe_prune_stale(self, now: float) -> None:
        """Bound in-memory dictionaries under brute-force IP rotation."""
        if (
            len(self._account_failures) < 1024
            and len(self._ip_failures) < 1024
            and len(self._blocked_until) < 1024
        ):
            return
        cutoff = now - self.window_seconds
        for store in (self._account_failures, self._ip_failures):
            empty_keys = []
            for key, q in store.items():
                self._prune(q, cutoff)
                if not q:
                    empty_keys.append(key)
            for key in empty_keys:
                store.pop(key, None)
        expired_blocks = [k for k, until in self._blocked_until.items() if until <= now]
        for k in expired_blocks:
            self._blocked_until.pop(k, None)

    def record_failure(self, client_ip: str, identifier: str) -> tuple[bool, int]:
        """Record a failed login attempt; returns (now_blocked, retry_after_seconds)."""
        acct_key, ip_key = self._keys(client_ip, identifier)
        now = time.monotonic()
        cutoff = now - self.window_seconds
        ip_limit = self.max_attempts * 2

        with self._lock:
            self._maybe_prune_stale(now)
            acct_q = self._account_failures.setdefault(acct_key, deque())
            self._prune(acct_q, cutoff)
            acct_q.append(now)

            ip_q = self._ip_failures.setdefault(ip_key, deque())
            self._prune(ip_q, cutoff)
            ip_q.append(now)

            if len(acct_q) >= self.max_attempts:
                self._blocked_until[acct_key] = now + self.cooldown_seconds
            if len(ip_q) >= ip_limit:
                self._blocked_until[ip_key] = now + self.cooldown_seconds

            until = max(
                self._blocked_until.get(acct_key, 0.0),
                self._blocked_until.get(ip_key, 0.0),
            )
            if until > now:
                return True, max(1, int(until - now))
            return False, 0

    def reset(self, client_ip: str, identifier: str) -> None:
        """Clear account failure counters after successful authentication."""
        acct_key, ip_key = self._keys(client_ip, identifier)
        with self._lock:
            self._account_failures.pop(acct_key, None)
            self._blocked_until.pop(acct_key, None)
            self._ip_failures.pop(ip_key, None)
            self._blocked_until.pop(ip_key, None)
