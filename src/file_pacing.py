"""Share an adaptive file-transfer rate across data sockets for one peer."""

import threading
import time


BURST_BYTES = 32 * 1024
INITIAL_RATE = 8 * 1024 * 1024
MAX_RATE = 128 * 1024 * 1024
MIN_RATE = 64 * 1024
STALE_RATE = 256 * 1024
SAMPLE_MAX_AGE = 6.0


class FilePacer:
    """Pace outbound file data based on the peer's control connection RTT."""

    def __init__(self, health):
        self._health = health
        self._lock = threading.Lock()
        self._rate = None
        self._tokens = BURST_BYTES
        self._updated_at = time.monotonic()
        self._sample_at = None
        self._baseline_ms = None
        self._healthy_samples = 0

    def take(self, remaining_bytes):
        """Wait for a bounded send allowance shared by the active transfers."""
        while True:
            with self._lock:
                now = time.monotonic()
                if self._rate is not None:
                    self._tokens = min(BURST_BYTES, self._tokens + (now - self._updated_at) * self._rate)
                self._updated_at = now
                self._update_rate()
                if self._rate is None:
                    return remaining_bytes

                amount = min(remaining_bytes, BURST_BYTES)
                if self._tokens >= amount:
                    self._tokens -= amount
                    return amount
                wait = (amount - self._tokens) / self._rate
            time.sleep(wait)

    def _update_rate(self):
        sample_at, rtt, jitter = self._health.latest_sample(max_age=SAMPLE_MAX_AGE)
        if sample_at is None:
            # Old peers never send pong messages. Keep their existing throughput.
            if self._rate is not None:
                self._rate = min(self._rate, STALE_RATE)
                self._healthy_samples = 0
            return
        if sample_at == self._sample_at:
            return
        self._sample_at = sample_at
        if self._baseline_ms is None:
            self._baseline_ms = rtt
            self._rate = INITIAL_RATE
        else:
            self._baseline_ms = min(self._baseline_ms, rtt)

        extra_delay = rtt - self._baseline_ms
        jitter = jitter or 0.0
        if rtt >= 120 or extra_delay >= 40 or jitter >= 25:
            self._rate = max(MIN_RATE, self._rate * 0.25)
            self._healthy_samples = 0
        elif rtt >= 60 or extra_delay >= 15 or jitter >= 10:
            self._rate = max(MIN_RATE, self._rate * 0.5)
            self._healthy_samples = 0
        elif extra_delay <= 8 and jitter <= 5:
            self._healthy_samples += 1
            if self._healthy_samples >= 2:
                self._rate = min(MAX_RATE, self._rate + max(128 * 1024, self._rate * 0.25))
                self._healthy_samples = 0
        else:
            self._healthy_samples = 0
