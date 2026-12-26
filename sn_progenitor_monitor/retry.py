"""Retry helper shared by the list download and the archive lookups."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Sequence
from typing import TypeVar

T = TypeVar("T")


def with_retries(fn: Callable[[], T], what: str, waits: Sequence[float]) -> T:
    """Call ``fn``, waiting ``waits[i]`` seconds after failure ``i``. The last error is re-raised."""
    for i, wait in enumerate(waits):
        try:
            return fn()
        except Exception as e:
            print(f"  {what} failed ({type(e).__name__}); attempt {i + 2} in {wait}s", file=sys.stderr)
            time.sleep(wait)
    return fn()
