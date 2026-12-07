"""A landing step whose waits cost no real time.

The landing polls CI in 15 to 20 second sleeps. A test that only needs the deadline to pass
runs its step with this clock: `sleep` advances the clock the landing reads instead of
blocking, so the observations, saves and the deadline check run exactly as they do in real
time. Other modules and the test itself keep the real clock.
"""

import time

from taskwatch import job_land


class WarpedTime:
    def __init__(self) -> None:
        self.offset = 0.0

    def time(self) -> float:
        return time.time() + self.offset

    def monotonic(self) -> float:
        return time.monotonic() + self.offset

    def sleep(self, seconds: float) -> None:
        self.offset += seconds

    def __getattr__(self, name: str):
        return getattr(time, name)


def install() -> None:
    job_land.time = WarpedTime()
