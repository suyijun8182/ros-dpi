"""IP 版本统计和自定义监控。每个用库的测试都用独立临时库，不启动采集任务。"""
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app import compliance, database, monitors, people, respcache, security, sitectx, stats, timeutil
from app.config import get_settings
from app.engine import Engine
from app.main import app
from app.models import FlowMonitor, MonitorHour, MonitorPeerDay, OpLog, TrafficDay, TrafficIPVer, User, UserSite
from app.scoping import set_site
from app.sites import registry

L, R = "192.168.88.12", "203.0.113.4"
L6, R6 = "2408:8000:1:2::12", "2001:db8::4"


@pytest.fixture
def eng(tmp_path, monkeypatch):
    path = tmp_path / "monitors.db"
    bind = database._make_engine(f"sqlite:///{path}")
    database.Base.metadata.create_all(bind)
    monkeypatch.setattr(database, "engine", bind)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind, autoflush=False, expire_on_commit=False))
    engines = {k: Engine(k) for k in ("m1", "m2")}
    monkeypatch.setattr(registry, "engines", engines)
    monkeypatch.setattr(registry, "info", {k: {"name": k} for k in engines})
    monkeypatch.setattr(registry, "awaiting_db", False)
    try:
        yield engines["m1"]
    finally:
        bind.dispose()
        path.unlink()
        people.forget()
        respcache.clear()


def add(eng, **values):
    with database.session() as db:
        m = FlowMonitor(site=eng.site, created=1, **monitors.normalize({"name": "测试", **values}))
        db.add(m)
        db.commit()
    monitors.reload(eng)
    return m.id


def flow(e, now, src=L, dst=R, sport=51234, dport=443, size=100, proto=6, **extra):
    return e.add_flow(dict(src=src, dst=dst, sport=sport, dport=dport, bytes=size, proto=proto, **extra), now)


@pytest.mark.parametrize("zone", ["Asia/Shanghai", "Asia/Kolkata"])
def test_ipver_proxy_and_trend(eng, monkeypatch, zone):
    monkeypatch.setattr(get_settings(), "tz", zone)
    start = timeutil.day_bucket(time.time())
    now = start + 60
    assert timeutil.local_hour(now) == start
    assert timeutil.local_hour(start + 7199) == start + 3600
    if zone == "Asia/Shanghai":
        assert timeutil.hour_bucket(now) == start
    mid = add(eng, dport="443")
    flow(eng, now)
    flow(eng, now, R, L, 443, 51234, 400)
    flow(eng, now, L6, R6, size=200)
    flow(eng, now, R6, L6, 443, 51234, 800)
    eng.flush(now + 1)
    now += 3600
    eng.set_proxy({"192.168.88.9"}, True)
    assert flow(eng, now, L6, "198.18.0.2") is None
    assert eng.stats["proxied_skipped"] == 100
    for local, remote in [(L6, "198.18.0.2"), (L6, ""), (L, R6), (L6, "::ffff:203.0.113.4"), (L, "fc00::1")]:
        eng.add_proxy_conn(local, 50000, "example.org", remote, 443, "tcp", 10, 20, now)
    assert eng._ipver == {(f"IP:{L6}", 6): [20, 40, 2], (f"IP:{L6}", 4): [10, 20, 1],
                          (f"IP:{L}", 6): [10, 20, 1], (f"IP:{L}", 4): [10, 20, 1]}
    eng.flush(now + 1)
    with database.session() as db:
        set_site(db, "m1")
        end = start + 86400
        split = stats.ipver(db, start, end)
        assert split == {"since": start, "v4": {"up": 120, "down": 440, "total": 560},
                         "v6": {"up": 230, "down": 860, "total": 1090}}
        total = stats.total(db, start, end)
        assert total == {"up": 350, "down": 1300, "flows": 9, "total": 1650}
        assert db.scalar(select(func.sum(TrafficIPVer.flows))) == total["flows"]
        assert db.scalar(select(func.sum(MonitorHour.flows)).where(MonitorHour.monitor == mid)) == 9
        for gran in ("hour", "day"):
            trend = stats.ipver_trend(db, gran, start, end)
            assert trend["ts"] == [p["ts"] for p in stats.trend(db, gran, start, end)]
            for direction in ("up", "down"):
                assert sum(sum(trend[v][direction]) for v in ("v4", "v6")) == total[direction]
        assert stats.ipver(db, end, end + 60)["since"] == start
        set_site(db, "m2")
        assert stats.ipver(db, start, end)["since"] is None


def test_retry(eng, monkeypatch):
    mid = add(eng, proto=6)
    now = timeutil.minute_bucket(time.time()) + 1
    flow(eng, now)
    with monkeypatch.context() as patch:
        def fail(db, payload):
            raise RuntimeError("模拟落库失败")
        patch.setattr(eng, "_w_domains", fail)
        eng.flush(now + 1)
        assert eng._pending
    flow(eng, now + 2, R, L, 443, 51234, 200)
    eng.flush(now + 3)
    eng.flush(now + 4)
    assert not eng._pending
    with database.session() as db:
        for t in (TrafficDay, TrafficIPVer, MonitorHour, MonitorPeerDay):
            assert db.execute(select(t.up, t.down, t.flows)).one() == (100, 200, 2)
        p = db.scalar(select(MonitorPeerDay))
        assert (p.monitor, p.sport, p.dport, p.last) == (mid, 0, 443, now + 2)


def test_normalize():
    r = monitors.normalize(dict(name="  文件服务  ", src="10.1.1.5/8，2001:0db8::1  10.2.3.4",
                                sport="0080,443，8000-8100 443", proto=6))
    assert (r["name"], r["src"], r["sport"]) == ("文件服务", "10.0.0.0/8,2001:db8::1,10.2.3.4", "80,443,8000-8100")
    assert monitors.normalize({"name": "零", "proto": 0})["proto"] == 0


@pytest.mark.parametrize("values,part", [
    ({"name": " "}, "名称"), ({"name": "长" * 65}, "名称"), ({}, "条件"),
    ({"proto": -1}, "协议"), ({"proto": 256}, "协议"), ({"proto": 6.5}, "协议"),
    ({"dst": "10.1.1.1,::/129"}, "::/129"), ({"src": "300.0.0.1"}, "300.0.0.1"),
    ({"sport": "0"}, "源端口"), ({"dport": "65536"}, "65536"), ({"dport": "90-80"}, "90-80"),
    ({"sport": "80,1-2-3"}, "1-2-3"), ({"proto": 1, "dport": "53"}, "协议"),
])
def test_invalid(values, part):
    with pytest.raises(ValueError, match=part):
        monitors.normalize({"name": "监控", **values})


def test_directions(eng):
    now = time.time()
    a = add(eng, src="192.168.88.0/24", dst="203.0.113.0/24", dport="80,440-449")
    b = add(eng, dst=L, dport="3389")
    v6 = add(eng, src="2408:8000:1:2::/64", dst="2001:db8::/32", sport="51234")
    high = add(eng, dport="51234")
    any_tcp = add(eng, proto=6)
    flow(eng, now)
    flow(eng, now, R, L, 443, 51234, 900)
    assert high not in eng._monitor
    flow(eng, now, R, L, 51000, 3389, 700)
    flow(eng, now, L, R, 3389, 51000, 300)
    flow(eng, now, L6, R6)
    flow(eng, now, R6, L6, 443, 51234, 400)
    assert eng._monitor[a][:3] == [100, 900, 2]
    assert eng._monitor[b][:3] == [300, 700, 2]
    assert eng._monitor[v6][:3] == [100, 400, 2]
    assert eng._monitor[any_tcp][:3] == [500, 2000, 6]
    assert eng._peers[(b, R, 0, L, 3389, 6)][:3] == [300, 700, 2]
    assert (v6, L6, 51234, R6, 0, 6) in eng._peers
    flow(eng, now, proto=1)
    assert eng._monitor[a][2] == 2
    for proto in monitors.PORT_PROTOCOLS:
        flow(eng, now, proto=proto)
    assert eng._monitor[a][2] == 7


def test_unknown_and_internal(eng):
    now = time.time()
    lan = add(eng, src=L, dst="192.168.88.99", dport="443")
    port = add(eng, dport="443")
    ip = add(eng, dst=R, sport="51234")
    assert flow(eng, now, L, "192.168.88.99") is None
    assert flow(eng, now, "192.168.88.99", L, 443, 51234, 300) is None
    assert eng.stats["flows_dropped"] == 2 and not eng._buf and not eng._ipver
    assert list(eng._monitor) == [lan] and eng._monitor[lan][:3] == [100, 300, 2]
    flow(eng, now, R, "100.64.0.2", 443, 51234, post_dst=L)
    eng.add_proxy_conn(L, 51234, "example.org", "", 443, "tcp", 100, 50, now)
    assert ip not in eng._monitor and eng._monitor[port][:3] == [100, 150, 2]
    eng.flush(now + 1)
    with database.session() as db:
        assert db.scalar(select(func.sum(TrafficDay.up + TrafficDay.down))) == 250


def test_peer_limit(eng):
    now = timeutil.day_bucket(time.time()) + 7200
    add(eng, proto=6)
    for i in range(1010):
        flow(eng, now, dst=f"203.0.{i // 256}.{i % 256}")
        if i == 999:
            eng.flush(now + 1)
            eng = Engine(eng.site)
            eng.load_state(full=False)
    flow(eng, now, dst="203.0.0.0")
    eng.flush(now + 2)
    with database.session() as db:
        t = MonitorPeerDay
        assert db.scalar(select(func.count()).select_from(t)) == 1001
        assert db.scalar(select(t.flows).where(t.src == "*", t.dst == "*")) == 10
        assert db.scalar(select(func.sum(t.up))) == db.scalar(select(MonitorHour.up)) == 101100


@pytest.fixture
def client(eng, monkeypatch):
    monkeypatch.setattr(security, "_secret", "test-monitor-" * 4)
    with database.session() as db:
        db.add(User(id=1, username="admin815", role="admin", password_hash="-", token_version=1))
        db.add(User(id=2, username="user", role="user", password_hash="-", token_version=1))
        db.add(UserSite(user_id=2, site="m1"))
        db.commit()
    security.forget_roles()
    sitectx.forget()
    c = TestClient(app, headers={"Authorization": "Bearer " + security.make_token("admin815", 1)})
    try:
        yield c
    finally:
        c.close()
        security.forget_roles()
        sitectx.forget()


def test_api(eng, client, monkeypatch):
    c, url = client, "/api/monitors"
    body = {"name": "网页", "dport": "443，80"}
    assert c.post(url, json={**body, "dport": "80,bad"}).status_code == 400
    mid = c.post(url, json=body).json()["id"]
    path = f"{url}/{mid}"
    assert c.get(url + "?site=m2").json() == []
    for method in ("GET", "DELETE", "PUT"):
        assert c.request(method, path + "?site=m2", json=body).status_code == 404
    h = {"Authorization": "Bearer " + security.make_token("user", 1)}
    assert c.get(url, headers=h).status_code == 200
    for method in ("POST", "DELETE", "PUT"):
        assert c.request(method, url if method == "POST" else path, json=body, headers=h).status_code == 403
    now = int(time.time())
    eng.last_flush = now - 59
    flow(eng, now, size=600)
    eng.flush(now + 1)
    row, = c.get(url).json()
    assert (row["total"], row["flows"], row["rate_up"], row["last"], row["dport"]) == (600, 1, 10, now, "443,80")
    for rng, gran in (("today", "hour"), ("week", "day")):
        detail = c.get(path + "?range=" + rng).json()
        assert detail["gran"] == gran and detail["peers_total"] == 1
        assert sum(p["up"] for p in detail["trend"]) == detail["total"]["total"] == 600
        assert detail["peers"][0]["host_name"] == detail["live"][0]["host_name"] == L
    assert c.put(path, json={**body, "enabled": False, "dport": "80"}).status_code == 200
    assert not eng.monitors and c.get(path).json()["total"]["up"] == 600
    assert c.put(path, json=body).status_code == 200
    eng.monitors = ()
    eng.load_state(full=False)
    assert eng.monitors[0].id == mid and not registry.get("m2").monitors
    with monkeypatch.context() as patch:
        patch.setattr(eng, "_write_payload", lambda p: None)
        flow(eng, now)
        eng.flush(now + 2)
        flow(eng, now)
    assert eng._pending[0]["monitor"] and eng._monitor
    assert c.delete(path).json()["ok"]
    assert not eng._monitor and not eng._peers and not eng._pending[0]["peers"] and not eng.monitor_rate
    assert c.post(url, json=body).json()["id"] == mid
    eng.flush(now + 3)
    assert c.get(path).json()["total"]["total"] == 0
    assert c.get(path).json()["peers"] == []
    with database.session() as db:
        assert set(db.scalars(select(OpLog.action))) == {"monitor_add", "monitor_edit", "monitor_delete"}


def test_detail_limits(eng, client):
    mid = add(eng, dport="443")
    now = int(time.time())
    eng.last_flush = now - 59
    for i in range(205):
        flow(eng, now, dst=f"203.0.113.{i}", size=60 * (i + 1))
    eng.flush(now + 1)
    detail = client.get(f"/api/monitors/{mid}").json()
    assert detail["peers_total"] == 205
    assert [p["up"] for p in detail["peers"]] == [60 * i for i in range(205, 5, -1)]
    assert [s["rate_up"] for s in detail["live"]] == list(range(205, 105, -1))


def test_limit(eng, client):
    with database.session() as db:
        db.add_all([FlowMonitor(site=eng.site, name=str(i), proto=17, created=1) for i in range(49)])
        db.commit()
    body = {"name": "测试", "proto": 1}
    assert client.post("/api/monitors", json=body).status_code == 200
    assert client.post("/api/monitors", json=body).status_code == 400
    assert client.post("/api/monitors?site=m2", json=body).status_code == 200


def test_deleted_before_flush(eng):
    now = time.time()
    mid = add(eng, proto=6)
    flow(eng, now)
    with database.session() as db:
        db.delete(db.get(FlowMonitor, mid))
        db.commit()
    eng.flush(now + 1)
    with database.session() as db:
        assert db.scalar(select(MonitorHour)) is None
        assert db.scalar(select(MonitorPeerDay)) is None
        assert db.scalar(select(TrafficIPVer.up)) == 100


def test_load_failure_and_memory_limit(eng, monkeypatch):
    def fail(engine):
        raise RuntimeError("监控暂时无法加载")
    monkeypatch.setattr(monitors, "reload", fail)
    eng.load_state(full=False)
    assert eng.monitors == ()
    monkeypatch.setattr(database, "is_configured", lambda: False)
    monkeypatch.setattr(monitors, "MAX_MONITORS", 1)
    monkeypatch.setattr(monitors, "MAX_PEERS", 1)
    eng._peers = {i: [] for i in range(3)}
    eng._monitor[1] = [1, 2, 3, 4]
    eng.cleanup_memory()
    assert not eng._peers and not eng._monitor


def test_cleanup(eng, monkeypatch):
    now = time.time()
    monkeypatch.setattr(compliance, "retention", lambda: dict(day=40, minute=1, hour=1, event=1, log=1, domain=1))
    add(eng, proto=6)
    for days in (45, 35, 1):
        ts = now - days * 86400
        flow(eng, ts)
        eng.flush(ts + 1)
    eng.cleanup()
    with database.session() as db:
        for table, n in ((MonitorHour, 2), (TrafficIPVer, 2), (MonitorPeerDay, 1)):
            assert db.scalar(select(func.count()).select_from(table)) == n
    flow(eng, now)
    assert eng._monitor and eng._peers and eng._ipver
    with eng._flush_lock:
        eng.retire_locked()
    assert not eng._monitor and not eng._peers and not eng._ipver and not eng.monitors
