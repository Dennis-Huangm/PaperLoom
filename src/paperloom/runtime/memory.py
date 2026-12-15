"""Give freed heap memory back to the system after large, short-lived work.

glibc keeps the memory a finished task freed, so a long-running service would hold
the peak of its busiest moment and swap it out later. Linux with glibc only; elsewhere
this does nothing.
"""
from __future__ import annotations

import ctypes
import sys


def _find_malloc_trim():
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):  # Not glibc.
        return None


_malloc_trim = _find_malloc_trim()


def return_free_memory() -> None:
    """Release the free pages of every malloc arena."""
    if _malloc_trim is not None:
        _malloc_trim(0)
