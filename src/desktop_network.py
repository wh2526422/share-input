"""Adjust viewer quality using distinct samples from the desktop latency probe."""

from desktop_stream import FPS_PROFILES, RESOLUTION_PROFILES


RESOLUTION_ORDER = tuple(RESOLUTION_PROFILES)
MAX_SAMPLE_AGE = 4
MAX_SAMPLE_GAP = 2.5
CONGESTED_SAMPLES = 3
HEALTHY_SAMPLES = 8
MIN_ADJUSTMENT_INTERVAL = 3


class DesktopQuality:
    """Treat negotiated settings or the latest manual choices as ceilings."""

    def __init__(self, session):
        self.session = session
        self.fps_limit = session.fps
        self.resolution_limit = self._profile()
        self.auto_resolution = False
        self._baseline = None
        self._last_sample = None
        self._congested = 0
        self._healthy = 0
        self._adjust_after = 0.0

    def _profile(self):
        return next(name for name, size in RESOLUTION_PROFILES.items()
                    if size == self.session.resolution)

    def select(self, kind, value, now):
        if kind == 'auto_resolution':
            self.auto_resolution = value
        elif kind == 'fps':
            if value != self.session.fps and not self.session.request_fps(value):
                return
            self.fps_limit = value
        else:
            if value != self._profile() and not self.session.request_resolution(value):
                return
            self.resolution_limit = value
        self._congested = self._healthy = 0
        self._adjust_after = now + MIN_ADJUSTMENT_INTERVAL

    @property
    def reduced(self):
        return (self.session.fps < self.fps_limit
                or (self.auto_resolution
                    and self.session.resolution < RESOLUTION_PROFILES[self.resolution_limit]))

    def update(self, rtt, sampled_at, now):
        session = self.session
        if not session.first_frame.is_set():
            return
        # When switching back to fixed resolution, wait for any in-flight
        # change to finish, then restore the user's choice even without RTT.
        if (not self.auto_resolution and session.live_resolution
                and session.resolution != RESOLUTION_PROFILES[self.resolution_limit]):
            if session.pending_resolution is None and session.pending_display is None:
                session.request_resolution(self.resolution_limit)
            return
        if rtt is None or sampled_at is None or now - sampled_at >= MAX_SAMPLE_AGE:
            self._congested = self._healthy = 0
            return
        if self._last_sample is not None:
            if sampled_at <= self._last_sample:
                return
            if sampled_at - self._last_sample > MAX_SAMPLE_GAP:
                self._congested = self._healthy = 0
        self._last_sample = sampled_at
        self._baseline = rtt if self._baseline is None else min(self._baseline, rtt)

        # Leave a gap between the thresholds and use an absolute ceiling so
        # congestion is recognized when the first samples are already slow.
        congested_limit = min(100, max(40, 2.5 * self._baseline, self._baseline + 25))
        healthy_limit = min(60, max(20, 1.35 * self._baseline, self._baseline + 10))
        self._congested = self._congested + 1 if rtt >= congested_limit else 0
        self._healthy = self._healthy + 1 if rtt <= healthy_limit else 0

        if (now < self._adjust_after or session.pending_display is not None
                or session.pending_fps is not None or session.pending_resolution is not None):
            return
        if self._congested >= CONGESTED_SAMPLES:
            changed = self._reduce()
        elif self._healthy >= HEALTHY_SAMPLES:
            changed = self._restore()
        else:
            return
        if changed:
            self._congested = self._healthy = 0
            self._adjust_after = now + MIN_ADJUSTMENT_INTERVAL

    def _reduce(self):
        session = self.session
        fps_step = FPS_PROFILES.index(session.fps)
        if session.live_fps and fps_step > 0:
            return session.request_fps(FPS_PROFILES[fps_step - 1])
        resolution_step = RESOLUTION_ORDER.index(self._profile())
        if self.auto_resolution and session.live_resolution and resolution_step > 0:
            return session.request_resolution(RESOLUTION_ORDER[resolution_step - 1])
        return False

    def _restore(self):
        session = self.session
        resolution_step = RESOLUTION_ORDER.index(self._profile())
        if (self.auto_resolution and session.live_resolution
                and resolution_step < RESOLUTION_ORDER.index(self.resolution_limit)):
            return session.request_resolution(RESOLUTION_ORDER[resolution_step + 1])
        fps_step = FPS_PROFILES.index(session.fps)
        if session.live_fps and session.fps < self.fps_limit:
            return session.request_fps(FPS_PROFILES[fps_step + 1])
        return False
