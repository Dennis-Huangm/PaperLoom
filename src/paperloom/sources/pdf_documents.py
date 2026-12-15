"""Every PyMuPDF document is opened here, so the process bounds the memory MuPDF keeps.

Reading a paper can take more than 100 MiB. MuPDF caches decoded fonts and images
across documents and glibc keeps freed memory, so a long-running service would grow
with every paper it reads. When the last open document closes, the cache is emptied
and freed memory goes back to the system. In low-memory mode one document is open at a
time, so tasks never read PDFs at once; their model requests still run in parallel.
"""
from __future__ import annotations

import ctypes
import sys
import threading
from contextlib import contextmanager
from typing import Iterator

import pymupdf

from ..config import low_memory_mode

_turn = threading.RLock()  # Taken only in low-memory mode.
_count_lock = threading.Lock()
_depth = threading.local()
_open = 0


def _find_malloc_trim():
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):  # Not glibc.
        return None


_malloc_trim = _find_malloc_trim()


def release_memory() -> None:
    """Empty MuPDF's resource cache and return freed heap memory to the system."""
    pymupdf.TOOLS.store_shrink(100)
    if _malloc_trim is not None:
        _malloc_trim(0)


@contextmanager
def open_document(*args, **kwargs) -> Iterator[pymupdf.Document]:
    """``pymupdf.open(*args, **kwargs)``, closed on exit.

    Keep only document work inside the block: in low-memory mode other threads
    wait for it, so never wait for another thread that opens a document.
    """
    global _open
    exclusive = low_memory_mode()
    if exclusive:
        _turn.acquire()
    depth = getattr(_depth, "value", 0)
    _depth.value = depth + 1
    if not depth:
        with _count_lock:
            _open += 1
    try:
        with pymupdf.open(*args, **kwargs) as document:
            yield document
    finally:
        _depth.value = depth
        if not depth:
            with _count_lock:
                _open -= 1
                idle = not _open
            if idle:
                release_memory()
        if exclusive:
            _turn.release()
