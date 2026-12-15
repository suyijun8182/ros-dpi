"""紧凑索引与流式同步对照 0.8.7。"""
import gc
import gzip
import hashlib
import ipaddress
import json
import random
import tracemalloc
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app import __version__, share
from app.asn import CACHE_LIMIT, AsnDb
from app.classify import local as learn, votes
from app.classify.compact import Builder, DomainSet, IPBuilder
from app.classify.lists import _HashTable
from app.models import Base, CustomRule, HostDomainDay


def test_hash_tables_and_priority():
    rng = random.Random(16)
    rules = [(app, [f"h{rng.randrange(3000)}.com" for _ in range(1500)])
             for app in ("b", "a", "b", "c")]
    first, last = {}, {}
    builder = Builder()
    for app, names in rules:
        for name in names:
            first.setdefault(name, app)
            last[name] = builder[name] = app
    table = _HashTable.build(rules)
    assert table == first and builder.finish() == last
    assert list(table.keys) == sorted(int.from_bytes(hashlib.blake2b(k.encode(), digest_size=8).digest(),
                                                    "little") for k in first)
    china = DomainSet(first)
    assert len(china) == len(first) and all(k in china for k in first)
    assert "unknown" not in china and table.get("unknown", 123) == 123
    with pytest.raises(KeyError):
        table["unknown"]
    many = Builder()
    for i in range(65536):
        assert many.app_id(str(i)) == i
    many["x"] = "65535"
    with pytest.raises(OverflowError):
        many["y"] = "65536"
    assert many.finish()["x"] == "65535"


def _engine():
    apps = {k: SimpleNamespace(category="video", custom=k == "custom")
            for k in ("alpha", "beta", "https", "应用", "custom")}
    return SimpleNamespace(classifier=SimpleNamespace(apps=apps, app_info=apps.get))


def _legacy(rows, limit, upload):
    ips, domains = defaultdict(dict), defaultdict(dict)
    for domain, app, amount in rows:
        if app == "https" or upload and (not domain or app == "custom"):
            continue
        try:
            addr = ipaddress.ip_address(domain)
        except ValueError:
            if upload:
                domain = domain.lower().rstrip(".")
                if domain == "hidden.net" or domain.endswith(".hidden.net"):
                    continue
            per = domains[domain]
        else:
            if upload and (addr.is_private or addr.is_reserved or addr.is_multicast
                           or addr.is_loopback or addr.is_link_local):
                continue
            if addr.version == 6:
                domain = str(ipaddress.ip_network(f"{addr}/64", strict=False))
            per = ips[domain]
        per[app] = per.get(app, 0) + amount

    def pack(votes, field):
        out = [{field: k, "app": max(p, key=p.get), "bytes": sum(p.values())} for k, p in votes.items()]
        out.sort(key=lambda x: -x["bytes"])
        out = out[:limit]
        return out if upload else {x[field]: x["app"] for x in out}

    return pack(ips, "ip"), pack(domains, "domain")


@pytest.mark.parametrize("limit", [0, 7, 500])
def test_local_and_upload_differential(monkeypatch, limit):
    for module, key in ((learn, "MAX_IPS"), (learn, "MAX_DOMAINS"), (share, "MAX_UPLOAD")):
        monkeypatch.setattr(module, key, limit)
    monkeypatch.setattr(learn, "READ_BATCH", 2)
    monkeypatch.setattr(share, "READ_BATCH", 2)
    monkeypatch.setattr(votes, "_CHUNK", 16)  # 强制跨暂存块合并
    rng = random.Random(13)
    rows = [("2001:4860::1", "beta", 200), ("2001:4860::2", "alpha", 300),
            ("2001:4860::3", "beta", 100), ("Z.Com.", "beta", 301), ("z.com", "alpha", 301),
            ("x.hidden.NET.", "alpha", 900), ("8.8.8.8", "beta", 410), ("8.8.8.8", "alpha", 410),
            ("引号\"\\\n.example", "应用", 600), ("10.1.1.1", "alpha", 500),
            ("008.8.8.8", "beta", 505), ("", "alpha", 600)]
    names = [f"h{i}.net" for i in range(50)] + [f"9.9.9.{i}" for i in range(50)]
    names += [f"2606:4700:0:{i % 4:x}::{i:x}" for i in range(20)]
    for _ in range(900):
        rows.append((rng.choice(names), rng.choice(list(_engine().classifier.apps)), rng.randrange(6)))
    sql = create_engine("sqlite://")
    Base.metadata.create_all(sql)
    engine = _engine()
    with Session(sql) as db:
        db.add(CustomRule(kind="domain", pattern="hidden.net", app_id="alpha", share=0))
        db.add_all(HostDomainDay(host=str(i), ts=1, domain=d, app=a, bytes=b)
                   for i, (d, a, b) in enumerate(rows))
        db.commit()
        h = HostDomainDay
        stmt = select(h.domain, h.app, func.sum(h.bytes)).group_by(h.domain, h.app)
        db_local = learn.LocalDB()
        db_local.load(db, engine.classifier)
        expected = _legacy(db.execute(stmt.order_by(h.domain, h.app)), limit, False)
        assert (db_local.ips, db_local.domains) == expected
        ips, domains = _legacy(db.execute(stmt), limit, True)
        assert share.export_entries(engine, db) == (ips, domains)
        for with_votes in (False, True):
            body = {"version": __version__}
            if with_votes:
                body.update(entries=ips, domains=domains)
            payload = share._payload(engine, db, with_votes)
            assert gzip.decompress(payload) == json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    sql.dispose()


def test_exact_and_prefix_queries():
    ips = {"8.8.8.8": "local", "2001:abcd::/64": "local6"}
    other = {"8.8.8.8": "other", "2001:abcd::/64": "other6", "2001:abcd:1::/64": "prefix",
             "2001:ABCD:2::/64": "case", "2001:abcd:3::1/64": "host", "2001:abcd:4::1": "raw",
             "8.8.8.8/64": "suffix"}
    db = learn.LocalDB()
    builder = IPBuilder()
    for key, app in ips.items():
        builder.add(key, app)
    db.ips = builder.finish()
    domains = Builder()
    domains["a.net"] = "local"
    db.domains = domains.finish()
    db.load_community(other, {"a.net": "other", "b.net": "other"})
    assert db.domain_app("A.NET..") == "local" and db.domain_app("B.NET.") == "other"
    assert db.domain_app("x.b.net") is None and db.domain_app(None) is None
    assert db.community == other
    for query in [*ips, *other, "8.8.8.08", "08.8.8.8", "8.8.8", "8.8.8.8 ", "8.8.8.8\0", "",
                  "2001:ABCD::F", "2001:abcd:1:0:0:0:0:1", "2001:abcd:1::2%eth0",
                  "2001:abcd:2::5", "2001:abcd:3::1", "::ffff:008.8.8.8", "2001:abcd::/48"]:
        prefix = learn._v6key(query)
        expected = ips.get(query) or (ips.get(prefix) or other.get(prefix) if prefix else other.get(query))
        assert db.ip_app(query) == expected, query
        assert db.community.get(query) == other.get(query)
    db.load_community({}, {})
    assert db.domain_app("b.net") is None and db.ip_app("2001:abcd:1::2") is None


def test_stream_rollback_and_cache_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    local = learn.LocalDB()
    monkeypatch.setattr(learn, "local", local)
    monkeypatch.setattr(share, "_client", {"generation": 1, "hub": "hub"})
    monkeypatch.setattr(share, "_sync", share.sync_state())
    doc = '{"entries":[{"ip":"8.8.8.8","app":"a"},{"ip":"8.8.8.8","app":"b"}],' \
          '"domains":[{"domain":"A.COM.","app":"应用"}]}'
    path = tmp_path / "share_community.json"
    assert share._download_library(iter(doc), "v1", "hub", 1) == (1, 1)
    saved = path.read_bytes()
    old = json.loads(saved)
    assert old["hub"] == hashlib.sha256(b"hub").hexdigest() and old["etag"] == "v1"
    assert {e["ip"]: e["app"] for e in old["entries"]} == {"8.8.8.8": "b"}
    assert old["domains"] == [{"domain": "a.com", "app": "应用"}]
    local.reset()
    share.load_cached_library("hub")
    assert share._client_etag() == "v1"
    version = local.version

    def broken():
        yield doc[:-1]
        raise OSError("interrupted")

    for chunks, error in ((broken(), OSError), ([doc[:-1]], ValueError), ([doc + "{}"], ValueError)):
        with pytest.raises(error):
            share._download_library(chunks, "v2", "hub", 1)
        assert local.version == version and path.read_bytes() == saved
        assert share._client_etag() == "v1" and local.community["8.8.8.8"] == "b"

    def disable():
        yield doc[:20]
        share._client_config("hub", False)
        yield doc[20:]

    assert share._download_library(disable(), "v2", "hub", 1) is None
    assert not local.community and not share._client_etag()
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == saved


@pytest.mark.parametrize("stage", ["mkdir", "open", "write", "flush", "close", "replace"])
def test_cache_failure_keeps_old_file_and_installs_download(stage, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    local = learn.LocalDB()
    monkeypatch.setattr(learn, "local", local)
    monkeypatch.setattr(share, "_client", {"generation": 1, "hub": "hub"})
    monkeypatch.setattr(share, "_sync", share.sync_state())
    path = tmp_path / "share_community.json"
    tmp = tmp_path / "share_community.json.tmp"
    old = '{"entries":[{"ip":"8.8.8.8","app":"old"}]}'
    new = '{"entries":[{"ip":"8.8.8.8","app":"new"}],"domains":[{"domain":"a.com","app":"new"}]}'
    assert share._download_library([old], "v1", "hub", 1) == (1, 0)
    saved = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError(stage)

    def open_cache(*args, **kwargs):
        f = open(*args, **kwargs)
        wrapped = Mock(wraps=f)
        if stage == "write":
            def write(text):
                if "8.8.8.8" in text:
                    fail()
                return f.write(text)
            wrapped.write.side_effect = write
        elif stage == "close":
            def close():
                f.close()
                fail()
            wrapped.close.side_effect = close
        else:
            wrapped.flush.side_effect = fail
        return wrapped

    with monkeypatch.context() as patch:
        if stage in ("mkdir", "replace"):
            patch.setattr(share.os, "makedirs" if stage == "mkdir" else "replace", fail)
        else:
            patch.setattr(share, "open", fail if stage == "open" else open_cache, raising=False)
        assert share._download_library(iter(new), "v2", "hub", 1) == (1, 1)
    assert "[share] 社区库缓存写入失败" in capsys.readouterr().out
    assert local.community["8.8.8.8"] == local.community_domains["a.com"] == "new"
    assert share._client_etag() == "v2" and not tmp.exists()
    assert path.read_bytes() == saved

    # 重启仍按旧缓存的版本同步，下一次成功后正常替换。
    local.reset()
    share.load_cached_library("hub")
    assert share._client_etag() == "v1" and local.community["8.8.8.8"] == "old"
    assert not local.community_domains
    assert share._download_library([new], "v2", "hub", 1) == (1, 1)
    assert json.loads(path.read_bytes())["etag"] == share._client_etag() == "v2"


def test_concurrent_downloads_reuse_one_temp_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    local = learn.LocalDB()
    monkeypatch.setattr(learn, "local", local)
    monkeypatch.setattr(share, "_client", {"generation": 1, "hub": "hub"})
    monkeypatch.setattr(share, "_sync", share.sync_state())
    tmp = tmp_path / "share_community.json.tmp"
    tmp.write_bytes(b"aborted" * 1024)
    ready, resume = Event(), Event()

    def first():
        yield '{"entries":['
        assert tmp.exists() and tmp.stat().st_size < 1024
        ready.set()
        assert resume.wait(5)
        yield '{"ip":"8.8.8.8","app":"one"}]}'

    def second():
        assert ready.wait(5)
        resume.set()
        return share._download_library(['{"entries":[{"ip":"9.9.9.9","app":"two"}]}'], "v2", "hub", 1)

    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(share._download_library, first(), "v1", "hub", 1)
        two = pool.submit(second)
        assert one.result() == two.result() == (1, 0)
    assert not tmp.exists() and share._client_etag() == "v2"
    assert local.community == {"9.9.9.9": "two"}
    local.reset()
    share.load_cached_library("hub")
    assert local.community == {"9.9.9.9": "two"} and share._client_etag() == "v2"


@pytest.mark.parametrize("available", [True, False])
def test_vote_spill_directory(tmp_path, monkeypatch, available):
    directory = tmp_path if available else tmp_path / "missing"
    monkeypatch.setenv("DATA_DIR", str(directory))
    monkeypatch.setattr(votes, "_CHUNK", 1)
    create = Mock(wraps=votes.tempfile.TemporaryFile)
    monkeypatch.setattr(votes.tempfile, "TemporaryFile", create)
    with closing(votes.Votes()) as bucket:
        bucket.add("a.com", "app", 5, 0)
        assert list(bucket.winners()) == [("a.com", "app", 5, 0)]
    assert create.call_args_list == [call(dir=str(directory))] + ([] if available else [call()])
    assert bucket.file.closed and not list(tmp_path.iterdir())


def test_asn_lru_and_reload(tmp_path):
    path = tmp_path / "ranges.gz"
    with gzip.open(path, "wt", encoding="utf8") as f:
        f.write("8.8.0.0\t8.8.255.255\t1\tUS\t共享\n9.9.9.9\t9.9.9.9\t2\tGB\t共享\n")
    db = AsnDb()
    db.load(path)
    assert db.names[1] is db.names[2]
    keys = [f"8.8.{i // 256}.{i % 256}" for i in range(CACHE_LIMIT + 1)]
    for key in keys[:-1]:
        assert db.lookup(key) == (1, "US", "共享")
    db.lookup(keys[0])
    db.lookup(keys[-1])
    assert len(db._cache) == CACHE_LIMIT and keys[1] not in db._cache and keys[0] in db._cache
    with ThreadPoolExecutor(4) as pool:
        assert all(x == (1, "US", "共享") for x in pool.map(db.lookup, keys))
    with gzip.open(path, "wt") as f:
        f.write("8.8.0.0\t8.8.255.255\t3\tCN\tnew name\n")
    db.load(path)
    assert not db._cache and db.lookup(keys[0]) == (3, "CN", "new name")


def test_memory_log_includes_indexes():
    from app.engine import engine
    assert "asn_cache" in engine.memory_counts()
    sizes = engine.memory_bytes()
    for name in ("asn_cache", "asn_index", "local_ips", "local_domains", "local_community",
                 "local_community_domains", "local_hits", "china", "lists", "source_ranges"):
        assert isinstance(sizes[name], int) and sizes[name] > 0


def _peak(fn):
    gc.collect()
    tracemalloc.start()
    try:
        result = fn()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_streaming_peaks(monkeypatch):
    class Rows:
        closed = False

        def __iter__(self):
            for i in range(40000):
                yield f"h{i:05}.example.net", "alpha", i

        def close(self):
            self.closed = True

    rows = Rows()
    db = SimpleNamespace(execute=lambda stmt: rows, scalars=lambda stmt: [])
    local = learn.LocalDB()
    engine = _engine()
    mib = 1 << 20
    _, peak = _peak(lambda: local.load(db, engine.classifier))
    assert len(local.domains) == 40000 and rows.closed and peak < 5 * mib
    rows.closed = False
    monkeypatch.setattr(share, "MAX_UPLOAD", 4000)
    payload, peak = _peak(lambda: share._payload(engine, db, True))
    assert rows.closed and peak < 6 * mib
    assert len(json.loads(gzip.decompress(payload))["domains"]) == 4000
    table, peak = _peak(lambda: _HashTable.build([("a", (f"h{i}.example" for i in range(100000)))]))
    assert len(table) == 100000 and peak < 3 * mib

    def chunks():
        yield '{"entries":['
        for i in range(30000):
            yield ("," if i else "") + '{"ip":"8.8.%d.%d","app":"alpha"}' % divmod(i, 256)
        yield "]}"

    (ips, _, _), peak = _peak(lambda: share._read_library(chunks()))
    assert len(ips) == 30000 and peak < 3 * mib
