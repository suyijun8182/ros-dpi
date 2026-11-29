"""Offline synthetic memory benchmarks; compare in separate fresh processes.

MODE is caches, learning or reclass. --source loads the corresponding trusted
baseline dnsmap.py, classify/local.py or reclass.py. No production data/network.
"""
import argparse
import gc
import hashlib
import json
from pathlib import Path
import sys
import time
import tracemalloc
from types import SimpleNamespace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("caches", "learning", "reclass"))
    parser.add_argument("--count", type=int, default=50_000)
    parser.add_argument("--source")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    if args.mode == "caches":
        from app import dnsmap as module
    elif args.mode == "learning":
        from app.classify import local as module
    else:
        from app import reclass as module
        from app.sites import registry
        registry.get = lambda site: None
    if args.source:
        path = Path(args.source)
        exec(compile(path.read_text(encoding="utf-8-sig"), str(path), "exec"), module.__dict__)

    if args.mode != "caches":
        from sqlalchemy import create_engine, func, select
        from sqlalchemy.orm import Session
        from app.database import Base
        from app.models import HostDomainDay, TrafficDay
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        db = Session(engine)
        for start in range(0, args.count, 1000):
            db.execute(HostDomainDay.__table__.insert(), [
                dict(site="default", ts=1, host="h", domain=f"host-{i:08d}.example", app="old", bytes=10)
                for i in range(start, min(start + 1000, args.count))
            ])
        db.add(TrafficDay(ts=1, host="h", app="old", up=args.count, down=9*args.count, flows=args.count))
        db.commit()

    gc.collect()
    tracemalloc.start()
    wall = time.perf_counter()
    if args.mode == "caches":
        cache = module.ConnNames()
        for i in range(args.count):
            cache.add_conn("client", i, f"2001:db8::{i:x}", f"host-{i}.example", now=1)
        cache.purge(now=100_000)
        gc.collect()
        current, peak = tracemalloc.get_traced_memory()
        result = {"remaining_entries": len(cache.conn) + len(cache.pair),
                  "container_bytes": sys.getsizeof(cache.conn) + sys.getsizeof(cache.pair)}
    elif args.mode == "learning":
        cache = module.LocalDB()
        cache.load(db)
        current, peak = tracemalloc.get_traced_memory()
        result = {"domains": len(cache.domains), "sha256": hashlib.sha256(
            json.dumps(sorted(cache.domains.items())).encode()).hexdigest()}
    else:
        instance = SimpleNamespace(classifier=SimpleNamespace(classify=lambda *args: "new"))
        result = module.reclassify(instance, db, before=2, force=True)
        db.commit()
        current, peak = tracemalloc.get_traced_memory()
        result.pop("seconds")
        result["marked"] = db.scalar(select(func.count()).select_from(HostDomainDay).where(HostDomainDay.app == "new"))
    tracemalloc.stop()
    result.update(mode=args.mode, count=args.count, python_current_mib=round(current / 2**20, 3),
                  python_peak_mib=round(peak / 2**20, 3), seconds=round(time.perf_counter()-wall, 3))
    print(json.dumps(result))
    if args.mode != "caches":
        db.close()
        engine.dispose()


if __name__ == "__main__":
    main()
