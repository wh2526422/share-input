"""Heartbeat timing and application-level round-trip measurements."""

import threading
import time


HEARTBEAT_INTERVAL = 2.0
DEGRADED_TIMEOUT = 6.0
DISCONNECT_TIMEOUT = 12.0


class ConnectionHealth:
    """Tracks measurements for a single control connection."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sequence = 0
        self._pending = {}
        self._rtt_ms = None
        self._measured_at = None
        self._jitter_ms = None

    def ping(self):
        with self._lock:
            self._sequence += 1
            self._pending[self._sequence] = time.monotonic()
            if len(self._pending) > 8:
                del self._pending[next(iter(self._pending))]
            return {'ping': self._sequence}

    def receive(self, data):
        """Record a pong or return the reply to a ping. Old peers send {}."""
        if not isinstance(data, dict):
            return None

        pong = data.get('pong')
        if type(pong) is int:
            with self._lock:
                sent_at = self._pending.pop(pong, None)
                if sent_at is not None:
                    self._measured_at = time.monotonic()
                    rtt_ms = (self._measured_at - sent_at) * 1000
                    if self._rtt_ms is not None:
                        variation = abs(rtt_ms - self._rtt_ms)
                        if self._jitter_ms is None:
                            self._jitter_ms = variation
                        else:
                            self._jitter_ms += (variation - self._jitter_ms) * 0.25
                    self._rtt_ms = rtt_ms

        ping = data.get('ping')
        if type(ping) is int and ping > 0:
            return {'pong': ping}
        return None

    def snapshot(self):
        """Return the latest RTT and smoothed consecutive RTT variation in ms."""
        _, rtt, jitter = self.latest_sample()
        return rtt, jitter

    def latest_sample(self, max_age=None):
        """Return (monotonic timestamp, RTT in ms, jitter in ms)."""
        with self._lock:
            if max_age is not None and (self._measured_at is None
                                        or time.monotonic() - self._measured_at > max_age):
                return None, None, None
            return self._measured_at, self._rtt_ms, self._jitter_ms
