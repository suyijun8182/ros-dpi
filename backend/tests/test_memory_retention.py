"""Memory regressions use synthetic records, never production traffic."""
import sys
import tracemalloc
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.database import Base
from app.dnsmap import ConnNames, DnsMap
from app.models import HostDomainDay, TrafficDay


@pytest.mark.parametrize("kind", ["dns", "conn", "pair"])
def test_expired_cache_releases_capacity_and_preserves_live_entries(kind):
    cache = DnsMap() if kind == "dns" else ConnNames()
    for i in range(20_000):
        if kind == "dns":
            cache.add("old.example", [(str(i), 1)], [], now=1)
        else:
            cache.add_conn("client", i, str(i), "old.example", now=1)
    if kind == "dns":
        cache.take_dirty()
        cache.add("live.example", [("live", 1)], [], now=100_000)
        cache.take_dirty()
    else:
        cache.add_conn("client", 1, "live", "live.example", now=100_000)
    cache.purge(now=100_001)
    table = cache._d if kind == "dns" else getattr(cache, kind)
    assert len(table) == 1
    assert sys.getsizeof(table) < 4096, "expired keys must not leave a large hash table"
    if kind == "dns":
        assert cache.lookup("live") == ("live.example", None)
    else:
        assert cache.lookup("client", 1, "live") == ("live.example", None, "conn")
    cache.purge(now=200_000)
    table = cache._d if kind == "dns" else getattr(cache, kind)
    assert not table and sys.getsizeof(table) == sys.getsizeof(OrderedDict())


def test_dns_restore_honors_capacity():
    cache = DnsMap(max_entries=3)
    cache.load((str(i), f"{i}.example", None, 100_000) for i in range(10))
    assert len(cache) == 3
    assert cache.lookup("0") is None
    assert cache.lookup("9") == ("9.example", None)
    assert not cache.dirty


def test_local_learning_memory_and_results():
    from app.classify.local import LocalDB
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    count = 20_000
    with Session(engine) as db:
        for start in range(0, count, 1000):
            db.execute(HostDomainDay.__table__.insert(), [
                dict(site="default", ts=1, host="h", domain=f"host-{i:08d}.example", app="app", bytes=i + 1)
                for i in range(start, start + 1000)
            ])
        db.commit()
        library = LocalDB()
        tracemalloc.start()
        try:
            library.load(db)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert len(library.domains) == count
        assert library.domain_app("host-00000042.example") == "app"
        assert peak < count * 400 + 1024 * 1024, f"learning peak: {peak:,} bytes"
    engine.dispose()


def test_reclass_pages_preserve_totals_filters_and_idempotence(monkeypatch):
    from app import reclass
    from app.sites import registry
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(reclass, "SCAN_BATCH", 3, raising=False)
    monkeypatch.setattr(registry, "get", lambda site: None)
    classifier = SimpleNamespace(classify=lambda *args: "new", match_domain=lambda name: "new")
    instance = SimpleNamespace(classifier=classifier)
    with Session(engine) as db:
        for site in ("one", "two"):
            db.add(TrafficDay(site=site, ts=1, host="h", app="old", up=7, down=63, flows=7))
            for i in range(7):
                db.add(HostDomainDay(site=site, ts=1, host="h", domain=f"{i}.example", app="old", bytes=10))
        db.commit()
        result = reclass.reclassify(instance, db, before=2, where=(HostDomainDay.app == "old",),
                                   pred=lambda dom: dom != "3.example", force=True)
        db.commit()
        assert result["scanned"] == 12
        assert result["bytes_moved"] == 120 and result["rows_moved"] == 2
        for site in ("one", "two"):
            old = db.get(TrafficDay, dict(site=site, ts=1, host="h", app="old"))
            new = db.get(TrafficDay, dict(site=site, ts=1, host="h", app="new"))
            assert (old.up, old.down, old.flows) == (1, 9, 1)
            assert (new.up, new.down, new.flows) == (6, 54, 6)
        again = reclass.reclassify(instance, db, before=2, pred=lambda dom: dom != "3.example", force=True)
        assert again["bytes_moved"] == 0
        assert len(db.scalars(select(HostDomainDay).where(HostDomainDay.app == "old")).all()) == 2
    engine.dispose()


def test_local_learning_keeps_ipv6_votes_and_top_limits(monkeypatch):
    from app.classify import local as module
    monkeypatch.setattr(module, "MAX_DOMAINS", 1)
    monkeypatch.setattr(module, "MAX_IPS", 1)
    monkeypatch.setattr(module, "READ_BATCH", 2)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for i, (domain, app, amount) in enumerate([
            ("a.example", "x", 5), ("a.example", "y", 20),
            ("b.example", "x", 24), ("ignored.example", "https", 1000),
            ("2001:db8::1", "x", 20), ("2001:db8::2", "x", 20),
            ("2001:db8::3", "y", 35), ("1.1.1.1", "z", 60),
        ]):
            db.add(HostDomainDay(ts=1, host=str(i), domain=domain, app=app, bytes=amount))
        db.commit()
        library = module.LocalDB()
        classifier = SimpleNamespace(app_info=lambda app: SimpleNamespace(category="video"))
        library.load(db, classifier)
        assert library.domains == {"a.example": "y"}
        assert library.ips == {"2001:db8::/64": "x"}
    engine.dispose()


def test_reclass_failed_later_page_rolls_back_earlier_pages(monkeypatch):
    from app import reclass
    from app.sites import registry
    monkeypatch.setattr(reclass, "SCAN_BATCH", 2)
    monkeypatch.setattr(registry, "get", lambda site: None)
    instance = SimpleNamespace(classifier=SimpleNamespace(classify=lambda *args: "new"))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([HostDomainDay(ts=1, host="h", domain=f"{i}.example", app="old", bytes=10)
                    for i in range(5)])
        db.commit()
        update = db.bulk_update_mappings
        calls = 0

        def fail_second(model, values):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OperationalError("update", {}, Exception("database is locked"))
            update(model, values)

        monkeypatch.setattr(db, "bulk_update_mappings", fail_second)
        with pytest.raises(OperationalError):
            reclass.reclassify(instance, db, before=2, force=True, attempts=1)
        assert calls == 2
        assert db.scalars(select(HostDomainDay.app)).all() == ["old"] * 5
    engine.dispose()


def test_reclass_memory_budget(monkeypatch):
    from app import reclass
    from app.sites import registry
    monkeypatch.setattr(registry, "get", lambda site: None)
    instance = SimpleNamespace(classifier=SimpleNamespace(classify=lambda *args: "new"))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    count = 20_000
    with Session(engine) as db:
        for start in range(0, count, 1000):
            db.execute(HostDomainDay.__table__.insert(), [
                dict(ts=1, host="h", domain=f"{i:08d}.example", app="old", bytes=10)
                for i in range(start, start + 1000)
            ])
        db.add(TrafficDay(ts=1, host="h", app="old", up=count, down=9*count, flows=count))
        db.commit()
        tracemalloc.start()
        try:
            result = reclass.reclassify(instance, db, before=2, force=True)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert result["scanned"] == count and result["bytes_moved"] == count * 10
        assert peak < 5 * 1024 * 1024, f"reclass peak: {peak:,} bytes"
    engine.dispose()


def test_memory_counts_are_numeric_and_content_free():
    from app.engine import Engine
    instance = Engine()
    instance.names.add_conn("private-client", 42, "private-server", "private-domain")
    instance.dns.add("private-domain", [("private-server", 60)], [])
    counts = instance.memory_counts()
    assert counts["conn_names"] == counts["pair_names"] == counts["dns"] == 1
    assert all(isinstance(value, int) for value in counts.values())
    assert "private" not in str(counts)

def test_connection_name_budget_and_lookup_counters(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(memory_budget_mb=1))
    cache = ConnNames()
    for i in range(cache.max_pair * 3):
        cache.add_conn("192.168.88.2", i, f"2001:db8::{i:x}", "shared.example", now=1)
        assert len(cache.conn) <= cache.max_conn
        assert len(cache.pair) <= cache.max_pair

    last = cache.max_pair * 3 - 1
    remote = f"2001:db8::{last:x}"
    assert cache.lookup("192.168.88.2", last, remote) == ("shared.example", None, "conn")
    assert cache.lookup("192.168.88.2", last + 1, remote) == ("shared.example", None, "pair")
    assert cache.lookup("192.168.88.2", 0, "2001:db8::") is None
    sizes = cache.memory_bytes()
    assert sizes["conn_names"] <= cache.max_conn * 512
    assert sizes["pair_names"] <= cache.max_pair * 640
    assert cache.memory_counts()["conn_names_hits"] == 2
    assert cache.memory_counts()["conn_names_misses"] == 1
    assert len({id(value[0]) for value in cache.pair.values()}) == 1


def test_classifier_budget_evicts_least_recently_used(monkeypatch):
    from app import config
    from app.classify import Classifier

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(memory_budget_mb=1))
    classifier = Classifier()

    def classify(i):
        return classifier.classify(f"100.64.0.{i}", 6, 443, "www.bilibili.com", None)

    assert classifier.max_cache == 42
    for i in range(classifier.max_cache):
        assert classify(i) == "bilibili"
    assert classify(0) == "bilibili"
    for i in range(classifier.max_cache, classifier.max_cache * 3):
        assert classify(0) == classify(i) == "bilibili"
        assert len(classifier._cache) == classifier.max_cache
    assert ("100.64.0.0", 6, 443, "www.bilibili.com", None) in classifier._cache
    assert ("100.64.0.1", 6, 443, "www.bilibili.com", None) not in classifier._cache
    assert classifier.cache_bytes() <= classifier.max_cache * 1024


def test_lan_budget_caches_only_positive_results(monkeypatch):
    from app import config
    from app.engine import Engine

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(memory_budget_mb=1))
    instance = Engine()
    instance.set_lan("192.168.88.0/24")
    for i in range(1, 4 * instance._lan_cache_limit):
        assert not instance.is_lan(f"100.64.0.{i}")
        assert instance.is_lan(f"192.168.88.{i}")
        assert len(instance._lan_cache) <= instance._lan_cache_limit
    assert all(ip.startswith("192.168.88.") for ip in instance._lan_cache)
    assert instance.memory_bytes()["lan_cache"] <= instance._lan_cache_limit * 256
    assert instance.is_lan("fe80::1")
    instance.set_lan("192.168.89.0/24")
    assert not instance.is_lan("192.168.88.1")
    assert instance.is_lan("192.168.89.1")


def test_automatic_cache_budget_uses_physical_memory(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(memory_budget_mb=None))
    monkeypatch.setattr(config, "physical_memory_mb", lambda: 947)
    assert config.cache_entry_limit(64) == 473 * 64
    monkeypatch.setattr(config, "physical_memory_mb", lambda: 65_536)
    assert config.cache_entry_limit(64) == 1024 * 64
