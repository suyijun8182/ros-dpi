"""站点生命周期、落库、采集和通知回归测试。"""
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock
from weakref import WeakSet

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from packets import client_hello, tls_record
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import compliance, database, dnsmap, integrations, notify, people, security, sitectx, sites
from app.audit import auditor
from app.collector import tls
from app.config import get_settings
from app.engine import Engine, parse_cidrs
from app.main import app
from app.models import AuditEvent, Site, TrafficMinute, User, UserSite
from app.ros_poller import RosPoller
from app.scoping import SITE_MODELS, set_site
from app.sites import registry


@pytest.fixture(autouse=True)
def restore_matcher(monkeypatch):
    # Engine 初始化会替换全局 CNAME 匹配器。
    monkeypatch.setattr(dnsmap, "cname_matcher", dnsmap.cname_matcher)


def auth(name):
    version = security.user_info(name)[1]
    return {"Authorization": "Bearer " + security.make_token(name, version)}


@pytest.fixture
def client(tmp_path, monkeypatch):
    # 独立数据库和注册表，失败退出也不改变其他测试的站点和授权。
    sql = database._make_engine(f"sqlite:///{tmp_path}/sites.db")
    monkeypatch.setattr(database, "engine", sql)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=sql, autoflush=False, expire_on_commit=False))
    monkeypatch.setattr(security, "_secret", "test" * 10)
    monkeypatch.setattr(security, "_roles", {})
    monkeypatch.setattr(people, "_caches", {})
    monkeypatch.setattr(sitectx, "_cache", {})
    monkeypatch.setattr(sites, "default_engine", Engine())
    monkeypatch.setattr(sites, "default_poller", RosPoller(sites.default_engine))
    monkeypatch.setattr(registry, "__dict__", sites.SiteRegistry().__dict__)
    monkeypatch.setattr(Engine, "reload_rules", lambda self: None)
    monkeypatch.setattr(integrations, "apply", lambda cfg: None)
    monkeypatch.setattr(auditor, "reload", lambda: None)
    monkeypatch.setattr(compliance, "send_visits", Mock())
    try:
        database.Base.metadata.create_all(sql)
        with database.session() as db:
            db.add(Site(slug="default", name="默认站点", sources="192.168.88.1"))
            db.add(User(username="admin", role="admin", password_hash="-", created=1))
            db.commit()
        registry.load()
        c = TestClient(app)
        c.headers.update(auth("admin"))
        yield c
        c.close()
    finally:
        sql.dispose()


def office(c):
    r = c.post("/api/sites", json={"slug": "office", "name": "办公室", "sources": ["10.0.0.1"]})
    assert r.status_code == 200, r.text
    return registry.get("office")


def remove_office(c):
    return c.request("DELETE", "/api/sites/office", json={"confirm": "office"})


def flow(e, n=100):
    with e.lock:
        e.add_flow(dict(src="192.168.88.2", dst="203.0.113.1", sport=1000, dport=443, proto=6, bytes=n), time.time())


def empty_office():
    with database.session() as db:
        for model in SITE_MODELS:
            assert db.scalar(select(model).where(model.site == "office")) is None, model.__tablename__


def test_delete_discards_pending_and_stale_flush(client, monkeypatch):
    e = office(client)
    flow(e)
    with monkeypatch.context() as m:
        m.setattr(e, "_write_payload", lambda p: None)
        e.flush()
    flow(e)
    assert e._pending and e.visits and e._buf
    assert remove_office(client).status_code == 200
    empty_office()
    assert not e._pending and not e.visits and not e._buf
    fresh = office(client)
    assert fresh is not e and not fresh._buf and not fresh.visits and not fresh._pending
    stale = Mock()
    monkeypatch.setattr(e, "_write_payload", stale)
    flow(e)
    e.flush()
    e.flush(final=True)
    stale.assert_not_called()
    empty_office()


def test_failed_delete_keeps_collecting(client, monkeypatch):
    e = office(client)
    flow(e)
    with monkeypatch.context() as m:
        m.setattr(database.SessionLocal.class_, "commit", Mock(side_effect=RuntimeError("rollback")))
        with pytest.raises(RuntimeError, match="rollback"):
            remove_office(client)
    assert registry.get("office") is e
    flow(e)
    e.flush(final=True)
    with database.session() as db:
        assert db.get(Site, "office")
        assert db.scalar(select(TrafficMinute.up).where(TrafficMinute.site == "office")) == 200


def test_delete_waits_for_audit_before_deleting(client):
    e = office(client)
    flow(e)
    started, release = Event(), Event()

    def record(*args, site):
        started.set()
        assert release.wait(5)
        with database.session() as db:
            db.add(AuditEvent(site=site, ts=1))
            db.commit()

    e.audit = Mock(evaluate=record)
    with ThreadPoolExecutor(2) as pool:
        flush = pool.submit(e.flush)
        assert started.wait(5)
        deletion = pool.submit(remove_office, client)
        try:
            # 等待审计时不能已经提交删除，也不能占着 SQLite 写锁。
            with pytest.raises(TimeoutError):
                deletion.result(timeout=0.2)
            with database.session() as db:
                assert db.get(Site, "office")
        finally:
            release.set()
        flush.result(timeout=5)
        assert deletion.result(timeout=5).status_code == 200
    empty_office()


def test_last_site_is_not_granted_on_delete(client):
    office(client)
    with database.session() as db:
        for name, grants in (("limited", ["office"]), ("both", ["office", "default"])):
            u = User(username=name, role="user", password_hash="-", created=1)
            db.add(u)
            db.flush()
            db.add_all(UserSite(user_id=u.id, site=s) for s in grants)
        db.commit()
    limited, both = auth("limited"), auth("both")
    assert client.get("/api/overview?site=office", headers=limited).status_code == 200
    assert remove_office(client).status_code == 200
    r = client.get("/api/overview", headers=limited)
    assert r.status_code == 403 and "授权" in r.json()["detail"]
    assert client.get("/api/overview?site=office", headers=limited).status_code == 403
    assert client.get("/api/overview", headers=both).status_code == 200
    assert client.get("/api/sites/mine", headers=limited).json()["sites"] == []
    office(client)
    assert client.get("/api/overview?site=office", headers=limited).status_code == 403


def test_inflight_context_does_not_fall_back_to_default(client):
    office(client)
    ctx = sitectx.SiteCtx("office", "办公室")
    with database.session() as db:
        set_site(db, ctx.slug)
        assert remove_office(client).status_code == 200
        for read in (lambda: ctx.engine, lambda: ctx.poller, lambda: sitectx.site_engine(db), lambda: sitectx.site_poller(db)):
            with pytest.raises(HTTPException) as error:
                read()
            assert error.value.status_code == 404


def test_single_site_grants_only_on_creation_or_demotion(client, monkeypatch):
    monkeypatch.setattr(security.pwd, "hash", lambda pw: "-")
    r = client.post("/api/auth/users", json={"username": "regular", "password": "secret1"})
    assert r.json()["sites"] == ["default"]
    assert client.get("/api/overview", headers=auth("regular")).status_code == 200
    with database.session() as db:
        db.add_all(User(username=name, role=role, password_hash="-", created=1)
                   for name, role in (("demote", "admin"), ("unassigned", "user")))
        db.commit()
    ids = {u["username"]: u["id"] for u in client.get("/api/auth/users").json()}
    for name, grants in (("unassigned", []), ("demote", ["default"])):
        r = client.put(f"/api/auth/users/{ids[name]}", json={"role": "user"})
        assert r.json()["sites"] == grants
        assert client.get("/api/overview", headers=auth(name)).status_code == (200 if grants else 403)


def queued_batches(c, monkeypatch):
    e = office(c)
    now = int(time.time()) - 180
    with monkeypatch.context() as m:
        m.setattr(e, "_write_payload", lambda p: None)
        for i in range(3):
            flow(e, i + 1)
            e.flush(now + 60 * i, final=True)
    assert len(e._pending) == 3
    e.audit = Mock()
    return e, now + 120


def minutes():
    with database.session() as db:
        return db.scalars(select(TrafficMinute.up).where(TrafficMinute.site == "office")
                          .order_by(TrafficMinute.ts)).all()


@pytest.mark.parametrize("failing", ["audit", "syslog"])
def test_pending_side_effects_are_independent(client, monkeypatch, failing, capsys):
    e, now = queued_batches(client, monkeypatch)
    target = e.audit.evaluate if failing == "audit" else compliance.send_visits
    target.side_effect = [RuntimeError("private-token"), None, None]
    e.flush(now)
    assert minutes() == [1, 2, 3] and not e._pending
    assert e.audit.evaluate.call_count == compliance.send_visits.call_count == 3
    log = capsys.readouterr().out
    assert "RuntimeError" in log and "private-token" not in log


@pytest.mark.parametrize("unexpected", [False, True])
def test_pending_retains_only_uncommitted_batches(client, monkeypatch, unexpected):
    e, now = queued_batches(client, monkeypatch)
    with monkeypatch.context() as m:
        method = "_write_payload" if unexpected else "_write_flush"
        original = getattr(e, method)

        def fail_second(*args):
            if len(minutes()) == 1:
                raise RuntimeError("write failed")
            return original(*args)

        m.setattr(e, method, fail_second)
        if unexpected:
            with pytest.raises(RuntimeError, match="write failed"):
                e.flush(now)
        else:
            e.flush(now)
    assert minutes() == [1] and len(e._pending) == 2
    e.flush(now)
    assert minutes() == [1, 2, 3] and not e._pending


def test_pending_merge_failure_keeps_current_minute(client, monkeypatch):
    e, now = queued_batches(client, monkeypatch)
    flow(e, 10)
    with monkeypatch.context() as m:
        m.setattr("app.engine._merge_payload", Mock(side_effect=RuntimeError("merge")))
        with pytest.raises(RuntimeError, match="merge"):
            e.flush(now)
    e.flush(now)
    assert minutes() == [1, 2, 13]


@pytest.mark.parametrize("value,allowed,invalid", [
    ("", (True, True, True), []),
    ("  \n ", (True, True, True), []),
    ("10.0.0.1, 2001:db8::/32", (True, True, False), []),
    ("oops,10.0.0.1,wrong", (True, False, False), ["oops", "wrong"]),
    ("10.0.0.1;10.0.0.2", (False, False, False), ["10.0.0.1;10.0.0.2"]),
    (",,", (False, False, False), [",,"]),
])
def test_collector_allowlist(client, monkeypatch, capsys, value, allowed, invalid):
    monkeypatch.setattr(get_settings(), "collector_allowed", value)
    e = Engine()
    assert tuple(e.source_allowed(ip) for ip in ("10.0.0.1", "2001:db8::1", "10.0.0.3")) == allowed
    assert e.allowed_sources == parse_cidrs(value)
    monkeypatch.setitem(registry.engines, "default", e)
    log = capsys.readouterr().out
    if invalid:
        assert "COLLECTOR_ALLOWED" in log and "CIDR" in log and all(x in log for x in invalid)
        if not any(allowed):
            assert "拒绝" in log
    else:
        assert "COLLECTOR_ALLOWED" not in log
    cfg = client.get("/api/settings").json()
    assert cfg["collector_invalid"] == invalid
    assert cfg["collector_blocked"] == (not any(allowed))


URLS = ["https://alpha.example/path", "https://bravo.example/path"]
SECRET = "long-signing-secret"
HEADERS = [{"key": "X-Key", "value": "short"}, {"key": "Authorization", "value": "Bearer long-private-token"}]


def masked(old):
    return notify.mask({"channel": old})["channel"]


@pytest.mark.parametrize("key", sorted(notify.SECRET - {"urls"}))
def test_stale_scalar_mask_requires_reentry(key):
    stale = {key: "OLDTOKEN_123…"}
    for old in ({}, {key: ""}, {key: "new-secret-value"}):
        with pytest.raises(ValueError, match="重新填写"):
            notify.unmask(stale, old)
    # 已存的真实值可能恰好长得像遮罩。
    assert notify.unmask(stale, stale) == stale


def test_stale_scalar_mask_cannot_save_or_send(client, monkeypatch):
    send = Mock(return_value=[{"ok": True}])
    monkeypatch.setattr(notify, "send", send)
    path = "/api/audit/notify"
    channel = {"enabled": True, "token": "OLDTOKEN_123456"}
    draft = client.put(path, json={"config": {"pushplus": channel}}).json()["config"]["pushplus"]
    channel["token"] = "NEWTOKEN_123456"
    assert client.put(path, json={"config": {"pushplus": channel}}).status_code == 200
    before = notify.load_config()
    assert before["pushplus"]["token"] == channel["token"]
    for r in (client.post(path + "/test", json={"channel": "pushplus", "config": draft}),
              client.put(path, json={"config": {"pushplus": draft}})):
        assert r.status_code == 400 and "重新填写" in r.json()["detail"]
    send.assert_not_called()
    assert notify.load_config() == before


@pytest.mark.parametrize("credentials", [{"headers": HEADERS}, {"secret": SECRET}])
def test_webhook_save_and_test_reject_new_targets(client, monkeypatch, credentials):
    send = Mock(return_value=[{"ok": True}])
    monkeypatch.setattr(notify, "send", send)
    path = "/api/audit/notify"
    old = {"enabled": True, "urls": URLS, **credentials}
    saved = client.put(path, json={"config": {"webhook": old}}).json()["config"]
    c = saved["webhook"]
    for urls in (c["urls"] + ["https://new.example"], ["https://new.example", c["urls"][1]]):
        draft = {**c, "urls": urls}
        for r in (client.put(path, json={"config": {**saved, "webhook": draft}}),
                  client.post(path + "/test", json={"channel": "webhook", "config": draft})):
            assert r.status_code == 400 and "改了发送地址，请重新填写密钥 / 令牌" in r.json()["detail"]
    send.assert_not_called()
    c["template"] = "updated"
    assert client.put(path, json={"config": saved}).status_code == 200
    c["urls"].pop(0)
    c["headers"].insert(0, {"key": "X-New", "value": "new"})
    assert client.post(path + "/test", json={"channel": "webhook", "config": c}).status_code == 200
    actual = send.call_args.kwargs["config"]["webhook"]
    assert actual["urls"] == URLS[1:] and actual["headers"][1:] == credentials.get("headers", [])


def test_webhook_masks_follow_url_and_header_key():
    old = {"urls": URLS, "headers": HEADERS, "secret": SECRET}
    c = masked(old)
    assert notify.unmask(c, old) == old
    c["urls"].reverse()
    c["headers"].reverse()
    restored = notify.unmask(c, old)
    assert restored["urls"] == URLS[::-1] and restored["headers"] == HEADERS[::-1]
    c["headers"][0]["key"] = "X-Other"
    with pytest.raises(ValueError, match="重新填写"):
        notify.unmask(c, old)
    c.update(urls=["https://new.example"], secret="fresh", headers=[{"key": "X-Other", "value": "new"}])
    assert notify.unmask(c, old) == c


def test_ambiguous_and_unknown_url_masks_require_reentry():
    old = {"urls": [URLS[0], URLS[0] + "2", URLS[1]]}
    c = masked(old)
    assert notify.unmask(c, old) == old
    for urls in (c["urls"][1:], c["urls"][::-1], ["https://xxxx…"]):
        with pytest.raises(ValueError, match="重新填写"):
            notify.unmask({"urls": urls}, old)


@pytest.mark.parametrize("field,key", [("api_base", "bot_token"), ("server", "token"), ("host", "password"),
                                       ("proxy", "bot_token"), ("url", "secret"), ("proxy_base", "secret")])
def test_channel_address_must_match_exactly(field, key):
    old = {field: "http://10.0.0.100", key: SECRET}
    c = masked(old)
    assert notify.unmask(c, old) == old
    for value in ("http://10.0.0.10", "", None):
        with pytest.raises(ValueError, match="重新填写"):
            notify.unmask({field: value, key: c[key]}, old)
    normalized = {**c, field: " http://10.0.0.100/ "}
    assert notify.unmask(normalized, old)[key] == SECRET


def test_literal_ellipsis_and_independent_wecom_modes():
    from app.routers.audit import _clean
    old = {"url": URLS[0], "secret": SECRET}
    for literal in ("short…", "123456789012", "a longer literal ending…"):
        assert notify.unmask({"url": URLS[1], "secret": literal}, old)["secret"] == literal
    assert notify.unmask({"url": URLS[1]}, {"url": URLS[0]})["url"] == URLS[1]
    old.update(mode="app", proxy_base="https://proxy.example")
    c = masked(old)
    assert _clean("wecom", {**c, "mode": "webhook", "url": URLS[1]}, old)["url"] == URLS[1]
    assert _clean("wecom", {**c, "proxy_base": "https://new.example", "secret": "fresh"}, old)["url"] == URLS[0]
    with pytest.raises(ValueError):
        notify.unmask({"bot_token": masked({"bot_token": SECRET})["bot_token"]},
                      {"bot_token": SECRET, "api_base": URLS[0]})


def tcp(x, port, offset, data, now=10):
    hdr = struct.pack("!HHIIBBHHH", port, 443, 1000 + offset, 0, 5 << 4, 0x18, 0, 0, 0)
    return x.feed("192.168.88.2", "203.0.113.1", 6, hdr + data, now)


def quic(x, port, frames, monkeypatch, now=10):
    monkeypatch.setattr(tls, "quic_initial_crypto", lambda _: (b"cid", frames))
    return x.feed("192.168.88.2", "203.0.113.1", 17, struct.pack("!HHI", port, 443, 0) + b"\xc0", now)


def buffered(x):
    total = 0
    for cache in (x._tcp, x._quic):
        for state in cache.values():
            parts = state[-2]
            size = sum(map(len, parts.values()))
            assert size <= tls.MAX_HELLO
            assert all(off + len(data) <= tls.MAX_HELLO and isinstance(data, bytes) for off, data in parts.items())
            total += size
    assert x._pending_bytes == total
    return total


def test_reassembly_bounds_large_sparse_segments(monkeypatch):
    x = tls.SniExtractor()
    record = tls_record(client_hello("api.example.org"))
    data = b"x" * 60000
    for port in range(20):
        tcp(x, port, 0, record[:10])
        for off in range(100, 115):
            tcp(x, port, off, data)
            quic(x, port, [(off, memoryview(data))], monkeypatch)
    assert buffered(x) <= 40 * tls.MAX_HELLO


def test_reassembly_shared_budget_and_expiry(monkeypatch):
    monkeypatch.setattr(tls.SniExtractor, "_active", WeakSet())
    x, y = tls.SniExtractor(), tls.SniExtractor()
    assert x.MAX_PENDING_BYTES <= 32 * 1024 * 1024
    monkeypatch.setattr(tls.SniExtractor, "MAX_PENDING_BYTES", 100)
    record = tls_record(client_hello("api.example.org", pad_before_sni=200))
    tcp(x, 1, 0, record[:40])
    quic(y, 2, [(1, b"x" * 40)], monkeypatch, now=11)
    tcp(x, 3, 0, record[:40], now=12)
    assert buffered(x) + buffered(y) == 80
    assert next(iter(x._tcp))[1] == 3
    quic(y, 2, [(1, b"x" * 40)], monkeypatch, now=13)
    quic(y, 2, [(1, b"x" * 55)], monkeypatch, now=14)
    assert buffered(y) == 55
    tcp(x, 3, 0, record[:50], now=15)
    assert not y._quic and buffered(y) == 0 and buffered(x) == 50
    assert tcp(x, 4, 0, record, now=30)[4] == "api.example.org"
    assert buffered(x) == 0


def test_reassembly_large_first_segment_out_of_order_and_retransmission(monkeypatch):
    x = tls.SniExtractor()
    hello = client_hello("api.example.org", pad_before_sni=1400)
    record = tls_record(hello)
    assert tcp(x, 1, 0, record + b"x" * 60000)[4] == "api.example.org"
    # 首段重传时镜像已合并整条记录，不能把重叠部分算两次而丢掉握手。
    tcp(x, 1, 0, record[:500])
    tcp(x, 1, 1000, record[1000:])
    assert tcp(x, 1, 0, record + b"x" * 60000)[4] == "api.example.org"
    tcp(x, 2, 0, record[:500])
    tcp(x, 2, 1000, record[1000:])
    tcp(x, 2, 1000, record[1000:])
    assert tcp(x, 2, 500, record[500:1000])[4] == "api.example.org"
    assert buffered(x) == 0
    for _ in range(tls.MAX_PARTS + 2):
        quic(x, 3, [(500, hello[500:])], monkeypatch)
    assert buffered(x) == len(hello) - 500
    assert quic(x, 3, [(0, hello[:500])], monkeypatch)[4] == "api.example.org"
    assert buffered(x) == 0
