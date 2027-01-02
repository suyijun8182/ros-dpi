"""终端 IPv4 / IPv6 统计。复用独立临时库和不启动采集任务的 API 客户端。"""
import time

import pytest
from sqlalchemy import func, inspect, select

from app import compliance, database, stats, timeutil
from app.config import get_settings
from app.models import HostIPVer, TrafficDay, TrafficIPVer
from app.ros_poller import RosPoller
from app.scoping import set_site
from app.sites import registry
from test_v0815_ipver_monitors import L, L6, R, R6, client, eng, flow  # noqa: F401

A, B = "AA:00:00:00:00:01", "AA:00:00:00:00:02"


def test_dual_stack_hosts(eng):
    start = timeutil.day_bucket(time.time())
    now = start + 60
    for mac, local, remote, up, down in (
        (A, L, R, 10, 20), (A, L6, R6, 30, 40),
        (B, "192.168.88.13", R, 50, 60), (B, "2408:8000:1:2::13", R6, 70, 80),
    ):
        flow(eng, now, local, remote, size=up, src_mac=mac)
        flow(eng, now, remote, local, 443, 51234, down)
    eng.flush(now + 1)
    with database.session() as db:
        set_site(db, eng.site)
        t = HostIPVer
        assert set(db.execute(select(t.host, t.ver, t.up, t.down, t.flows))) == {
            (A, 4, 10, 20, 2), (A, 6, 30, 40, 2), (B, 4, 50, 60, 2), (B, 6, 70, 80, 2)}
        by_ver = db.execute(select(t.ver, func.sum(t.up), func.sum(t.down), func.sum(t.flows)).group_by(t.ver)).all()
        v = TrafficIPVer
        assert set(by_ver) == set(db.execute(select(v.ver, v.up, v.down, v.flows))) == {
            (4, 60, 80, 4), (6, 100, 120, 4)}
        assert stats.total(db, start, start + 86400) == {"up": 160, "down": 200, "total": 360, "flows": 8}


def test_proxy_versions(eng):
    now = timeutil.day_bucket(time.time()) + 60
    for local, remote, size in ((L6, "198.18.0.2", 10), (L6, "", 20), (L, "fc00::1", 40), (L, "", 80)):
        eng.add_proxy_conn(local, 50000, "example.org", remote, 443, "tcp", size, size * 2, now)
    eng.flush(now + 1)
    with database.session() as db:
        t = HostIPVer
        assert set(db.execute(select(t.host, t.ver, t.up, t.down, t.flows))) == {
            (f"IP:{L6}", 6, 30, 60, 2), (f"IP:{L}", 4, 120, 240, 2)}


def test_retry(eng, monkeypatch):
    now = timeutil.minute_bucket(time.time()) + 1
    flow(eng, now, src_mac=A)
    flow(eng, now, L6, R6, size=300, src_mac=B)
    with monkeypatch.context() as patch:
        def fail(db, payload):
            raise RuntimeError("模拟流量写入后事务失败")

        patch.setattr(eng, "_w_domains", fail)
        eng.flush(now + 1)
        assert eng._pending
        with database.session() as db:
            for t in (HostIPVer, TrafficIPVer, TrafficDay):
                assert db.scalar(select(t)) is None
    flow(eng, now + 2, R, L, 443, 51234, 200)
    flow(eng, now + 2, "192.168.88.13", R, size=400, src_mac=B)
    eng.flush(now + 3)
    eng.flush(now + 4)
    assert not eng._pending
    with database.session() as db:
        t = HostIPVer
        assert set(db.execute(select(t.host, t.ver, t.up, t.down, t.flows))) == {
            (A, 4, 100, 200, 2), (B, 4, 400, 0, 1), (B, 6, 300, 0, 1)}
        for t in (TrafficIPVer, TrafficDay):
            assert db.execute(select(func.sum(t.up), func.sum(t.down), func.sum(t.flows))).one() == (800, 200, 4)


@pytest.mark.parametrize("zone", ["Asia/Shanghai", "Asia/Kolkata"])
def test_trend_and_sites(eng, monkeypatch, zone):
    monkeypatch.setattr(get_settings(), "tz", zone)
    start = timeutil.day_bucket(time.time())
    end = start + 2 * 86400
    other = registry.engines["m2"]
    for e, size in ((eng, 10), (other, 100)):
        flow(e, start + 60, size=size, src_mac=A)
        flow(e, start + 60, "192.168.88.13", R, size=500, src_mac=B)
        e.flush(start + 61)
        now = start + 86400 + 7200
        flow(e, now, L6, R6, size=size * 2, src_mac=A)
        flow(e, now, R6, L6, 443, 51234, size * 3)
        e.flush(now + 1)
    with database.session() as db:
        for site, size in (("m1", 10), ("m2", 100)):
            set_site(db, site)
            split = stats.ipver(db, start, end, host=A)
            assert split["v4"] == {"up": size, "down": 0, "total": size}
            assert split["v6"] == {"up": 2 * size, "down": 3 * size, "total": 5 * size}
            assert stats.ipver_per_host(db, start, end) == {
                A: {"v4": size, "v6": 5 * size}, B: {"v4": 500, "v6": 0}}
            total = stats.total(db, start, end, host=A)
            for gran in ("hour", "day"):
                trend = stats.ipver_trend(db, gran, start, end, host=A)
                points = stats.trend(db, gran, start, end, host=A)
                assert trend["ts"] == [p["ts"] for p in points]
                for direction in ("up", "down"):
                    for ver in ("v4", "v6"):
                        assert sum(trend[ver][direction]) == split[ver][direction]
                    # 非整小时时区的 UTC 小时桶可能早于本地零点，合计按日表核对。
                    assert sum(sum(trend[v][direction]) for v in ("v4", "v6")) == total[direction]
                    if gran == "day" or timeutil.hour_bucket(start) == start:
                        assert sum(p[direction] for p in points) == total[direction]


@pytest.mark.parametrize("days,keep", [(0, 62), (90, 62), (14, 14)])
def test_retention(eng, monkeypatch, days, keep):
    monkeypatch.setattr(compliance, "retention", lambda: dict(day=days, minute=1, hour=1, event=1, log=1, domain=1))
    now = timeutil.local_hour(time.time())
    cut = now - keep * 86400
    with database.session() as db:
        for site in ("m1", "m2"):
            for ts in (cut - 3600, cut + 3600):
                db.add(HostIPVer(site=site, ts=ts, host=A, ver=4, up=10))
        db.commit()
    eng.cleanup()
    with database.session() as db:
        assert set(db.execute(select(HostIPVer.site, HostIPVer.ts))) == {("m1", cut + 3600), ("m2", cut + 3600)}


def test_hosts_api(eng, client, monkeypatch):
    monkeypatch.setattr(registry, "pollers", {eng.site: RosPoller(eng)})
    start = timeutil.day_bucket(time.time())
    flow(eng, start, size=100, src_mac=A)
    flow(eng, start, L6, R6, size=200, src_mac=A)
    flow(eng, start, R6, L6, 443, 51234, 300)
    eng.flush(start + 1)
    with database.session() as db:
        # 升级前只有日表数据，既有部分拆分的终端，也有完全没有拆分的终端。
        for host in (A, B):
            db.add(TrafficDay(site=eng.site, ts=start, host=host, app="old", up=400))
        db.commit()
    rows = {h["key"]: h for h in client.get("/api/hosts?site=m1").json()}
    assert rows[A]["today"]["total"] == 1000
    assert rows[A]["today_ipver"] == {"v4": 100, "v6": 500}
    assert rows[B]["today_ipver"] is None
    assert client.get("/api/hosts?site=m2").json() == []
    for host, scale in ((A, 1), (B, 0)):
        detail = client.get(f"/api/hosts/{host}/detail?site=m1").json()
        assert detail["ipver"]["v4"] == {"up": 100 * scale, "down": 0, "total": 100 * scale}
        assert detail["ipver"]["v6"] == {"up": 200 * scale, "down": 300 * scale, "total": 500 * scale}
        trend = detail["ipver_trend"]
        assert trend["ts"] == [p["ts"] for p in detail["trend"]]
        for ver in ("v4", "v6"):
            for direction in ("up", "down"):
                assert sum(trend[ver][direction]) == detail["ipver"][ver][direction]


def test_hosts_ipver_api(eng, client):
    start = timeutil.day_bucket(time.time())
    flow(eng, start, size=10, src_mac=A)
    flow(eng, start, R, L, 443, 51234, 20)
    flow(eng, start, L6, R6, size=30, src_mac=A)
    flow(eng, start, R6, L6, 443, 51234, 40)
    flow(eng, start, "192.168.88.13", R, size=50, src_mac=B)
    eng.flush(start + 1)
    with database.session() as db:
        db.add(HostIPVer(site=eng.site, ts=start, host=B, ver=6, up=0, down=0))
        db.add(HostIPVer(site=eng.site, ts=start, host="zero", ver=4, up=0, down=0))
        db.add(HostIPVer(site=eng.site, ts=start, host="IP:::1", ver=6, down=200))
        db.add(TrafficDay(site=eng.site, ts=start, host="IP:::1", app="web", down=200))
        db.add(TrafficDay(site=eng.site, ts=start, host="legacy", app="old", up=70))
        db.commit()
    response = client.get("/api/hosts-ipver?site=m1")
    assert response.status_code == 200
    data = response.json()
    assert data["hosts"] == {"total": 3, "dual": 1, "v4_only": 1, "v6_only": 1}
    assert data["unsplit"] == 70
    rows = data["rows"]
    assert [r["key"] for r in rows] == ["IP:::1", A, B]
    assert rows[0]["name"] == rows[0]["ip"] == "::1"
    assert rows[1]["mac"] == A
    assert rows[1]["v4"] == {"up": 10, "down": 20, "total": 30}
    assert rows[1]["v6"] == {"up": 30, "down": 40, "total": 70}
    assert rows[0]["v4"] == rows[2]["v6"] == {"up": 0, "down": 0, "total": 0}
    for ver in ("v4", "v6"):
        assert data[ver] == {k: sum(r[ver][k] for r in rows) for k in ("up", "down", "total")}


def test_hosts_ipver_range_and_site(eng, client):
    yesterday, today = timeutil.range_bounds("yesterday")
    with database.session() as db:
        for site, ts, ver, size in (("m1", yesterday, 4, 10), ("m1", today, 6, 20), ("m2", yesterday, 6, 30)):
            db.add(HostIPVer(site=site, ts=ts, host=A, ver=ver, up=size))
            db.add(TrafficDay(site=site, ts=ts, host=A, app="web", up=size * 2))
        db.commit()
    url = "/api/hosts-ipver"
    for site, rng, v4, v6 in (("m1", "today", 0, 20), ("m1", "yesterday", 10, 0), ("m2", "yesterday", 0, 30)):
        data = client.get(url, params={"site": site, "range": rng}).json()
        assert (data["v4"]["total"], data["v6"]["total"], data["unsplit"]) == (v4, v6, v4 + v6)
    assert client.get(url + "?site=m2&range=today").json()["rows"] == []
    assert client.get(url + "?site=m1&range=invalid").status_code == 422


def test_hosts_ipver_route_and_auth(client):
    url = "/api/hosts-ipver?site=m1"
    response = client.get(url)
    assert response.status_code == 200
    assert set(response.json()) == {"hosts", "rows", "v4", "v6", "unsplit"}
    del client.headers["Authorization"]
    assert client.get(url).status_code == 401


def test_batch_and_upsert(eng):
    start = timeutil.day_bucket(time.time())
    for minute in (1, 2):
        now = start + minute * 60
        for i in range(501):
            eng._traffic(str(i), "web", L, 51234, R, 443, 6, i, 1, now)
        eng.flush(now + 1)
    with database.session() as db:
        totals = stats.ipver_per_host(db, start, start + 3600)
        assert totals == {str(i): {"v4": 2 * (i + 1), "v6": 0} for i in range(501)}
        assert stats.ipver(db, start, start + 3600)["v4"]["total"] == sum(v["v4"] for v in totals.values())


def test_memory_without_db(eng, monkeypatch):
    monkeypatch.setattr(database, "is_configured", lambda: False)
    eng._ipver = dict.fromkeys(range(200_001))
    eng.cleanup_memory()
    assert not eng._ipver


def test_upgrade(eng):
    bind = database.engine
    with database.session() as db:
        db.add(TrafficDay(site=eng.site, ts=0, host=A, app="old", up=123))
        db.commit()
    HostIPVer.__table__.drop(bind)
    assert not inspect(bind).has_table("host_ipver_hour")
    database.init_db(retries=1)
    schema = inspect(bind)
    assert schema.get_pk_constraint("host_ipver_hour")["constrained_columns"] == ["site", "ts", "host", "ver"]
    assert ["host", "ts"] in [i["column_names"] for i in schema.get_indexes("host_ipver_hour")]
    with database.session() as db:
        assert db.scalar(select(TrafficDay.up)) == 123
        assert db.scalar(select(HostIPVer)) is None
