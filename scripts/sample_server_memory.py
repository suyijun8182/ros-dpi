"""Linux-only bounded-duration sampler. Records counts, never traffic contents.

Run on the ROS-DPI host; output is JSONL. CPU percent uses one core = 100%.
Hourly application cache counts are read from existing [memory] journal lines.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import time


CGROUP = Path("/sys/fs/cgroup/system.slice/ros-dpi.service")


def numbers(path):
    try:
        return {k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())}
    except FileNotFoundError:
        return {}


def cache_counts(interval):
    try:
        result = subprocess.run(
            ["journalctl", "-u", "ros-dpi", "--since", f"-{int(interval) + 5} seconds",
             "--grep=^\\[memory\\] ", "-n", "100", "-o", "json", "--no-pager"],
            capture_output=True, text=True, timeout=5, check=True)
        found = []
        for line in result.stdout.splitlines():
            row = json.loads(line)
            message = row.get("MESSAGE", "")
            if isinstance(message, str) and message.startswith("[memory] "):
                value = json.loads(message[len("[memory] "):])
                found.append({"journal_us": row.get("__REALTIME_TIMESTAMP"), "site": value.get("site"),
                              "counts": {k: v for k, v in value.get("counts", {}).items()
                                         if isinstance(v, int)}})
        return found
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--hours", type=float, default=48)
    parser.add_argument("--interval", type=float, default=60)
    args = parser.parse_args()
    if args.hours <= 0 or args.interval <= 0:
        parser.error("hours and interval must be positive")
    hz, page = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    previous = {}
    last = time.monotonic()
    deadline = last + args.hours * 3600
    args.output.parent.mkdir(parents=True, exist_ok=True)
    while time.monotonic() < deadline:
        now = time.monotonic()
        current, processes = {}, []
        try:
            pids = (CGROUP / "cgroup.procs").read_text().split()
        except FileNotFoundError:
            pids = []
        for pid in pids:
            try:
                process = Path("/proc") / pid
                if (process / "comm").read_text().strip() != "ros-dpi":
                    continue
                stat = (process / "stat").read_text().split()
                ticks = int(stat[13]) + int(stat[14])
                key = (int(pid), stat[21])  # start time prevents PID reuse spikes
                current[key] = ticks
                cpu = round((ticks - previous[key]) / hz / max(now-last, .001) * 100, 2) if key in previous else None
                processes.append({"pid": int(pid), "cpu_percent": cpu, "rss_kib": int(stat[23])*page//1024})
            except (OSError, ValueError, IndexError):
                continue
        memory = {line.split(":")[0]: int(line.split()[1])
                  for line in Path("/proc/meminfo").read_text().splitlines()
                  if line.startswith(("MemAvailable:", "SwapTotal:", "SwapFree:"))}
        row = {"utc": datetime.datetime.now(datetime.timezone.utc).isoformat(), "processes": processes,
               "memory_kib": memory, "oom_kill": numbers(Path("/proc/vmstat")).get("oom_kill", 0),
               "load": os.getloadavg(), "cgroup_memory": numbers(CGROUP / "memory.stat"),
               "cgroup_events": numbers(CGROUP / "memory.events"), "cache_counts": cache_counts(args.interval)}
        with args.output.open("a", encoding="utf-8") as output:
            output.write(json.dumps(row) + "\n")
        previous, last = current, now
        delay = min(args.interval - (time.monotonic()-now), deadline-time.monotonic())
        if delay > 0:
            time.sleep(delay)


if __name__ == "__main__":
    main()
