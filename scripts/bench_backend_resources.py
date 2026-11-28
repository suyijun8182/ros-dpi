"""Offline resource benchmarks; run each comparison in a fresh Python process.

rules --data DIR: DIR contains lists/{bm7,hagezi,ut1}; no downloads or database access.
polling: retain real HTTPX/TLS initialization, replace network I/O with empty responses.
--source FILE optionally loads a trusted previous version of the selected module.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch


def peak_rss_mib():
    if sys.platform == "win32":
        import ctypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.c_void_p(-1), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError()
        return counters.PeakWorkingSetSize / (1024 * 1024)
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024 if sys.platform == "darwin" else 1024)


def load_previous(module, source):
    if source:
        path = Path(source)
        exec(compile(path.read_text(encoding="utf-8-sig"), str(path), "exec"), module.__dict__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    rules = sub.add_parser("rules")
    rules.add_argument("--data", required=True, help="Directory containing public rule lists")
    rules.add_argument("--source", help="Trusted baseline lists.py")
    polling = sub.add_parser("polling")
    polling.add_argument("--source", help="Trusted baseline integrations.py")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

    if args.mode == "rules":
        os.environ["DATA_DIR"] = str(Path(args.data).resolve())
        from app.classify import lists as module
        load_previous(module, args.source)
        module._enabled = lambda sid: True
        source = module.Lists()
        cpu, wall = time.process_time(), time.perf_counter()
        source.load()
        source.load()  # include replacement while the previous table is still alive
        result = {
            "unique_domains": len(source.cat),
            "table_sha256": hashlib.sha256(source.cat.keys.tobytes() + source.cat.vals.tobytes()
                                           + json.dumps(source.cat.apps).encode()).hexdigest(),
            "counts": {sid: st["count"] for sid, st in source.state.items()},
        }
    else:
        import httpx
        from app import integrations as module
        load_previous(module, args.source)
        singbox, mosdns = module.SingboxPoller(None), module.MosdnsPoller(None)
        singbox.configure("http://127.0.0.1:9090", "")
        mosdns.configure("http://127.0.0.1:9099")

        def respond(transport, request):
            return httpx.Response(200, json={"version": "test", "connections": [], "logs": []})

        cpu, wall = time.process_time(), time.perf_counter()
        with patch.object(httpx.HTTPTransport, "handle_request", respond):
            for _ in range(10):
                singbox.poll()
                mosdns.poll()
                if not (singbox.ok and mosdns.ok):
                    raise RuntimeError("Offline polling failed")
        result = {"polls": 20, "network": "stubbed"}
    result.update(cpu_seconds=round(time.process_time() - cpu, 3),
                  wall_seconds=round(time.perf_counter() - wall, 3),
                  peak_rss_mib=round(peak_rss_mib(), 2))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
