"""Replay synthetic IPFIX, TZSP/DNS and TLS locally on an accelerated clock."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch


def replay(args, directory):
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "backend"), str(root / "backend" / "tests")]
    os.environ["DATA_DIR"] = directory
    os.environ["COLLECTOR_ALLOWED"] = ""
    os.environ["LAN_CIDRS"] = "10.42.0.0/16"
    os.environ["TZ"] = "UTC"

    from app import database, dnsmap, engine as engine_module
    from app.memory import rss_bytes
    from app.sites import registry
    from packets import client_hello, ipfix, tcp_segment, tls_record, tzsp_dns

    engine = engine_module.engine
    database.connect(f"sqlite:///{Path(directory).as_posix()}/soak.db")
    try:
        baseline = rss_bytes()
        if baseline is None:
            raise RuntimeError("Current RSS sampling requires Linux or Windows")
        start, minute = int(time.time()) // 60 * 60, 0
        clock = SimpleNamespace(time=lambda: start + minute * 60)
        engine.last_flush = start
        exporter = "10.42.0.1"
        apps = ("www.bilibili.com", "www.netflix.com", "www.youtube.com")
        handshakes = {name: tls_record(client_hello(name)) for name in apps}
        lan_base = int(ipaddress.IPv4Address("10.42.0.0"))
        wan_base = int(ipaddress.IPv4Address("100.64.0.0"))
        rss_samples = [(0, baseline)]
        elapsed_start = time.perf_counter()
        with patch.object(engine_module, "time", clock), patch.object(dnsmap, "time", clock):
            for tick in range(args.minutes):
                minute = tick
                records = []
                for index in range(tick * args.flows_per_minute, (tick + 1) * args.flows_per_minute):
                    src = str(ipaddress.IPv4Address(lan_base + 2 + index % 512))
                    dst = str(ipaddress.IPv4Address(wan_base + index % (1 << 22)))
                    sport = 1024 + index % 60_000
                    name = apps[index % len(apps)]
                    engine.on_tzsp(tzsp_dns(src, name, [dst], server=exporter))
                    if index % 2 == 0:
                        engine.on_tzsp(tcp_segment(src, dst, sport, 443, 1, handshakes[name]))
                    records.append(dict(src=src, dst=dst, sport=sport, dport=443, proto=6, nbytes=1024))
                for offset in range(0, len(records), 200):
                    packet = ipfix(records[offset:offset + 200], with_template=(tick % 5 == 0 and offset == 0))
                    engine.on_ipfix(packet, exporter)
                minute = tick + 1
                engine.flush(final=minute == args.minutes)
                if minute % 5 == 0 or minute == args.minutes:
                    registry.cleanup_memory()
                    rss = rss_bytes()
                    if rss is None:
                        raise RuntimeError("Could not sample RSS")
                    rss_samples.append((minute, rss))

        expected = args.minutes * args.flows_per_minute
        if engine.stats["flows"] != expected or engine.stats["dns_packets"] < expected:
            raise RuntimeError("Synthetic replay did not pass all flows through the collectors")
        data = [(m / 60, rss / 2**20) for m, rss in rss_samples if m >= args.warmup_minutes]
        slope = statistics.linear_regression(*zip(*data)).slope
        return {
            "simulated_hours": args.minutes / 60,
            "wall_seconds": round(time.perf_counter() - elapsed_start, 2),
            "flows": expected,
            "match_bytes": engine.stats["match"],
            "rss_baseline_mib": round(baseline / 2**20, 3),
            "rss_peak_sample_mib": round(max(rss for _, rss in rss_samples) / 2**20, 3),
            "rss_final_mib": round(rss_samples[-1][1] / 2**20, 3),
            "rss_mib_per_simulated_hour": round(slope, 3),
            "rss_samples": len(rss_samples),
            "counts": engine.memory_counts(),
        }, slope
    finally:
        database.reset_engine()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=int, default=24 * 60)
    parser.add_argument("--warmup-minutes", type=int, default=6 * 60)
    parser.add_argument("--flows-per-minute", type=int, default=250)
    parser.add_argument("--max-slope-mib-per-hour", type=float, default=2)
    args = parser.parse_args()
    if (args.flows_per_minute < 1 or args.warmup_minutes < 0
            or args.minutes <= (args.warmup_minutes + 4) // 5 * 5):
        parser.error("provide a positive workload and at least two RSS samples from the warmup cutoff")
    with tempfile.TemporaryDirectory(prefix="rosdpi-soak-") as directory:
        result, slope = replay(args, directory)
    print(json.dumps(result, sort_keys=True))
    if slope > args.max_slope_mib_per_hour:
        raise SystemExit(f"RSS slope {slope:.3f} MiB/hour exceeds {args.max_slope_mib_per_hour:g}")


if __name__ == "__main__":
    main()
