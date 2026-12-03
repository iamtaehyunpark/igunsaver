"""Human-like pacing, batch cooldowns, and graceful interruption handling."""

from __future__ import annotations

import random
import signal
import threading
import time
from dataclasses import dataclass
from typing import Callable


@dataclass
class PacingConfig:
    min_delay: float = 0.8
    max_delay: float = 1.8
    batch_size: int = 50
    batch_pause: float = 20.0
    fail_pause: float = 120.0
    max_fail_pauses: int = 5
    max_rate_limit_retries: int = 2
    rate_limit_base_backoff: float = 120.0

    def validate(self) -> None:
        if self.min_delay < 0.2:
            raise ValueError("min_delay must be >= 0.2 seconds to avoid instant bot detection.")
        if self.max_delay < self.min_delay:
            raise ValueError("max_delay must be >= min_delay.")
        if self.batch_size < 1:
            raise ValueError("batch_size must be >= 1.")
        if self.batch_pause < 0:
            raise ValueError("batch_pause must be >= 0.")
        if self.fail_pause < 0:
            raise ValueError("fail_pause must be >= 0.")
        if self.max_fail_pauses < 0:
            raise ValueError("max_fail_pauses must be >= 0.")


class StopController:
    """Thread-safe cancellation controller wired to SIGINT/SIGTERM."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason: str = ""

    @property
    def stopped(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason

    def request_stop(self, reason: str = "User requested stop") -> None:
        if not self._event.is_set():
            self._reason = reason
            self._event.set()

    def install_signal_handlers(self) -> None:
        def _handle(signum: int, _frame: object) -> None:
            sig_name = signal.Signals(signum).name
            print(f"\n[igunsaver] Received {sig_name}, finishing current step and saving report...", flush=True)
            self.request_stop(f"Interrupted by {sig_name}")

        signal.signal(signal.SIGINT, _handle)
        signal.signal(signal.SIGTERM, _handle)

    def sleep(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning False early if stop is requested."""
        if seconds <= 0:
            return not self.stopped
        deadline = time.monotonic() + seconds
        while not self.stopped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            self._event.wait(timeout=min(0.25, remaining))
        return False


class Pacer:
    """Computes jittered delays and batch cooldowns."""

    def __init__(
        self,
        config: PacingConfig,
        stop: StopController,
        *,
        rng: random.Random | None = None,
        on_wait: Callable[[float, str], None] | None = None,
    ) -> None:
        config.validate()
        self.config = config
        self.stop = stop
        self._rng = rng or random.Random()
        self._on_wait = on_wait

    def next_action_delay(self) -> float:
        # Triangular distribution biases slightly around the midpoint for natural cadence
        low = self.config.min_delay
        high = self.config.max_delay
        mid = low + (high - low) * 0.45
        return self._rng.triangular(low, high, mid)

    def wait_between_actions(self, completed_count: int) -> bool:
        """Wait after an action; applies a longer cooldown at batch boundaries."""
        if self.stop.stopped:
            return False

        if (
            self.config.batch_pause > 0
            and completed_count > 0
            and completed_count % self.config.batch_size == 0
        ):
            jitter = self._rng.uniform(0.9, 1.2)
            pause = self.config.batch_pause * jitter
            if self._on_wait:
                self._on_wait(pause, f"Batch cooldown after {completed_count} unsaves ({pause:.0f}s)")
            return self.stop.sleep(pause)

        delay = self.next_action_delay()
        if self._on_wait:
            self._on_wait(delay, f"Pacing delay ({delay:.1f}s)")
        return self.stop.sleep(delay)

    def rate_limit_backoff(self, attempt: int) -> float:
        base = self.config.rate_limit_base_backoff * (2 ** max(0, attempt - 1))
        return base * self._rng.uniform(0.95, 1.15)
