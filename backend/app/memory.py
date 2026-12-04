"""Lightweight process and cache measurements for memory diagnostics."""
import gc
import os
import sys
import threading
import time
import tracemalloc
from contextlib import contextmanager
from itertools import islice
from pathlib import Path


# Maintenance builds can allocate large replacement indexes. Lookups use the live indexes.
heavy_job_lock = threading.Lock()


if sys.platform == "win32":
    import ctypes

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in (
                "peak_rss", "rss", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
                "pagefile", "peak_pagefile",
            )
        ]

    _current_process = ctypes.windll.kernel32.GetCurrentProcess
    _current_process.restype = ctypes.c_void_p
    _get_memory_info = ctypes.windll.psapi.GetProcessMemoryInfo
    _get_memory_info.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(_ProcessMemoryCounters), ctypes.c_ulong,
    )


def rss_bytes() -> int | None:
    """Current resident bytes on Linux, or working set bytes on Windows."""
    if sys.platform == "linux":
        try:
            resident_pages = int(Path("/proc/self/statm").read_text().split()[1])
            return resident_pages * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            return None
    if sys.platform == "win32":
        counters = _ProcessMemoryCounters()
        counters.size = ctypes.sizeof(counters)
        if _get_memory_info(_current_process(), ctypes.byref(counters), counters.size):
            return counters.rss
    return None


def process_stats() -> dict:
    return {"rss_bytes": rss_bytes(), "gc_count": gc.get_count(),
            "allocated_blocks": sys.getallocatedblocks()}


def _entry_size(obj) -> int:
    size = sys.getsizeof(obj)
    if isinstance(obj, (tuple, list)):
        size += sum(sys.getsizeof(item) for item in obj)
    return size


def estimate_cache_bytes(cache) -> int:
    """Approximate retained size from up to 32 entries, with shared values counted per entry."""
    is_mapping = hasattr(cache, "items")
    sample = islice(cache.items() if is_mapping else cache, 32)
    total = count = 0
    try:
        for item in sample:
            if is_mapping:
                total += _entry_size(item[0]) + _entry_size(item[1])
            else:
                total += _entry_size(item)
            count += 1
    except RuntimeError:  # A caller without a shared lock may be sampling during a mutation.
        pass
    return sys.getsizeof(cache) + (total * len(cache) // count if count else 0)


@contextmanager
def measure_job(name: str, *, interval_seconds: float = 0):
    before = rss_bytes()
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed = time.perf_counter() - start
        after = rss_bytes()
        rss_changed = before is not None and after is not None and abs(after - before) >= 8 * 1024**2
        if elapsed >= 1 or rss_changed or interval_seconds >= 5 * 60:
            print(f"[job] {name} rss_before_bytes={before} rss_after_bytes={after} "
                  f"elapsed_seconds={elapsed:.4f}", flush=True)


class MemoryProfile:
    def __init__(self):
        self.previous = None

    def report(self):
        snapshot = tracemalloc.take_snapshot()
        for stat in snapshot.statistics("lineno")[:30]:
            print(f"[memprofile] top {stat}", flush=True)
        if self.previous is not None:
            for stat in snapshot.compare_to(self.previous, "lineno")[:30]:
                print(f"[memprofile] diff {stat}", flush=True)
        self.previous = snapshot

@contextmanager
def reclaim_after():
    try:
        yield
    finally:
        reclaim_memory()


def reclaim_memory():
    gc.collect()
    if _malloc_trim is not None:
        _malloc_trim(0)


def _find_malloc_trim():
    if sys.platform != "linux":
        return None
    import ctypes

    try:
        libc = ctypes.CDLL("libc.so.6")
        # musl and other Linux allocators need no glibc-specific trim.
        if not hasattr(libc, "gnu_get_libc_version"):
            return None
        trim = libc.malloc_trim
        trim.argtypes = (ctypes.c_size_t,)
        trim.restype = ctypes.c_int
        return trim
    except (OSError, AttributeError):
        return None


_malloc_trim = _find_malloc_trim()
