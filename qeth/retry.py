"""Retry delays shared by synchronous and asynchronous callers."""

from collections.abc import Iterator
import random


def exponential_backoff(initial: float, maximum: float) -> Iterator[float]:
    """Yield full-jitter delays in seconds, with a capped exponential window."""
    window = min(initial, maximum)
    while True:
        yield random.uniform(0, window)
        window = min(window * 2, maximum)
