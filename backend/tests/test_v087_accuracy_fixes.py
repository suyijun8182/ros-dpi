"""多站点、流量计量、导出及共享缓存回归。"""
import asyncio
import csv
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker

from app import database, engine as engine_module, integrations, main, people, reclass, ros_poller, ruleassist, rulejobs, share, sites, timeutil
from app.classify.local import local
from app.engine import Engine
from app.models import AccessLog, HostDomainDay, OpLog, Person, PersonDevice, Setting, Site, TrafficDay
from app.ros_poller import RosPoller
from app.routers import admin
from app.security import current_user
from app.sites import registry
from app.scoping import set_site


@pytest.fixture(autouse=True)
def isolate_counters(monkeypatch):
    monkeypatch.setattr(engine_module, "_vid_last", [0])


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    sql = database._make_engine(f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setattr(database, "engine", sql)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(sql, autoflush=False, expire_on_commit=False))
    monkeypatch.setattr(people, "_caches", {})
    monkeypatch.setattr(database, "_str_lens", {})
    monkeypatch.setattr(sites, "default_engine", Engine())
    monkeypatch.setattr(sites, "default_poller", RosPoller(sites.default_engine))
    monkeypatch.setattr(registry, "__dict__", sites.SiteRegistry().__dict__)
    monkeypatch.setattr(Engine, "reload_rules", Mock())
    monkeypatch.setitem(main.app.dependency_overrides, current_user, lambda: "api:test")
    try:
        database.Base.metadata.create_all(sql)
        with database.session() as db:
            db.add_all([Site(slug="default", name="家", sources="10.0.0.1"),
                        Site(slug="office", name="公司", sources="10.0.0.2", lan_cidrs="10.2.0.0/16",
                             ros_url="http://router", ros_user="sensitive", ros_password="private")])
            db.commit()
        yield str(sql.url)
    finally:
        sql.dispose()


def test_snapshot_routes_until_db_reconciles(isolated, tmp_path, monkeypatch):
    sites.default_engine.audit = Mock()
    sites.SiteRegistry().load()
    Engine.reload_rules.reset_mock()
    snapshot, = tmp_path.glob("*.json")
    data = snapshot.read_text(encoding="utf8")
    assert all(k not in data for k in ("private", "sensitive", "router", "ros_"))
    registry.restore_snapshot(isolated)
    Engine.reload_rules.assert_not_called()
    e = registry.resolve("10.0.0.2")
    assert e.site == "office" and e.is_lan("10.2.1.1")
    assert e.audit is sites.default_engine.audit and not registry.poller("office").enabled
    assert registry.resolve("10.0.0.3") is None
    assert TestClient(main.app).get("/api/sites/mine").status_code == 503
    e._pending = [{"stale": True}]
    monkeypatch.setattr(e, "flush", Mock())
    registry.flush()
    e.flush.assert_not_called()
    with database.session() as db:
        db.delete(db.get(Site, "office"))
        db.add(Site(slug="new", name="新", sources="10.0.0.3"))
        db.commit()
    registry.load()
    Engine.reload_rules.assert_called_once()
    assert registry.resolve("10.0.0.3").site == "new"
    assert e._retired and e._pending is None and registry.get("office") is None
    assert TestClient(main.app).get("/api/sites/mine").is_success
    for url in (isolated + ".other", isolated):
        if url == isolated:
            snapshot.write_text("{", encoding="utf8")
        reg = sites.SiteRegistry()
        reg.restore_snapshot(url)
        assert reg.resolve("10.0.0.3").site == "default"


def test_connected_retry_after_site_load_error(isolated, monkeypatch):
    real = registry.load
    failed = True

    def load(db=None):
        if failed:
            raise RuntimeError("offline")
        return real(db)

    monkeypatch.setattr(registry, "load", load)
    monkeypatch.setattr(registry, "load_state", Mock())
    monkeypatch.setattr(main, "ensure_admin", Mock())
    monkeypatch.setattr(main, "Thread", Mock())
    monkeypatch.setattr(integrations, "apply", Mock())
    main._on_db_ready()
    assert registry.get("office") is None
    failed = False
    main._reconnect()
    assert registry.resolve("10.0.0.2").site == "office"
    registry.load_state.assert_called_once()
    integrations.apply.assert_called_once()


def test_rules_use_request_site(isolated, monkeypatch):
    registry.load()
    dom = "site-only.example"
    registry.get("office").set_site_rules([SimpleNamespace(kind="domain", pattern=dom, app_id="youtube")])
    with database.session() as db:
        db.add(HostDomainDay(site="office", ts=timeutil.day_bucket(time.time()), host="pc",
                             domain=dom, app="https", bytes=100))
        db.commit()
    c = TestClient(main.app)
    assert c.get("/api/rules/unknown-domains?site=office").json() == []
    assert c.get(f"/api/rules/test?site=office&domain={dom}").json()["app"]["id"] == "youtube"
    assert c.get(f"/api/rules/test?site=default&domain={dom}").json()["app"] is None
    suggest = Mock(return_value=[])
    monkeypatch.setattr(ruleassist, "suggest", suggest)
    assert c.get(f"/api/rules/suggest?site=office&domain={dom}").is_success
    assert suggest.call_args.args[0] is registry.get("office").classifier


def test_site_jobs_and_global_reclassification(isolated, monkeypatch):
    registry.load()
    c = TestClient(main.app)
    dom = "scope.example"
    queue = Mock()
    monkeypatch.setattr(rulejobs, "queue", queue)
    body = dict(kind="domain", pattern=dom, app_id="youtube", site="office")
    result = c.post("/api/rules", json=body).json()
    assert queue.call_args.args[0] == [("domain", dom, None, "office")]
    url = f"/api/rules/{result['id']}"
    assert c.put(url, json={"app_id": "douyin"}).is_success
    assert queue.call_args.args[0] == [("domain", dom, "youtube", "office")]
    assert c.post("/api/rules/classify", json=dict(patterns=[dom], app_id="youtube", site="office")).is_success
    assert queue.call_args.args[0] == [("domain", dom, "douyin", "office")]
    assert c.delete(url).is_success
    jobs = queue.call_args.args[0]
    assert jobs == [("domain", dom, "youtube", "office")]
    with database.session() as db:
        for slug, app in [("default", "douyin"), ("office", "bilibili")]:
            registry.get(slug).set_site_rules([SimpleNamespace(kind="domain", pattern=dom, app_id=app)])
            db.add(HostDomainDay(site=slug, ts=1, host="pc", domain=dom, base=dom, app="youtube", bytes=100))
            db.add(TrafficDay(site=slug, ts=1, host="pc", app="youtube", up=100, down=0, flows=1))
        db.commit()
        assert reclass.reclassify_rules(sites.default_engine, db, jobs)["scanned"] == 1
        assert dict(db.execute(select(HostDomainDay.site, HostDomainDay.app)).all()) == {
            "default": "youtube", "office": "bilibili"}
        db.rollback()
        assert reclass.reclassify_rules(sites.default_engine, db, [("domain", dom, "youtube", "")])["scanned"] == 2
        assert dict(db.execute(select(HostDomainDay.site, HostDomainDay.app)).all()) == {
            "default": "douyin", "office": "bilibili"}


def test_cname_per_engine_after_hot_reload():
    a, b = Engine("a"), Engine("b")
    chain = ["one.example", "two.example", "cdn.example"]
    client, ip = "192.168.88.10", "203.0.113.1"
    for e, name in [(a, chain[0]), (b, chain[1]), (a, chain[1])]:
        e.set_site_rules([SimpleNamespace(kind="domain", pattern=name, app_id="youtube")])
        e.add_dns_answer(client, "q.example", [(ip, 60)], chain)
        assert e.dns.lookup(ip) == ("q.example", name)
        assert e.names.lookup(client, 443, ip)[1] == name


def test_singbox_baseline_and_recovery(monkeypatch):
    e = Engine()
    p = integrations.SingboxPoller(e)
    p.configure("http://old", "")
    pages = iter([{"a": 900}, None, {"a": 910, "b": 40, "c": 0}, {"a": 920, "b": 40, "c": 7}, {"a": 2000}])

    def get(path):
        if path == "/version":
            return {"version": "test"}
        page = next(pages)
        if page is None:
            raise httpx.ReadTimeout("offline")
        return {"connections": [{"id": k, "upload": v, "metadata": {"sourceIP": "192.168.88.10"}} for k, v in page.items()]}

    monkeypatch.setattr(p, "_get", get)
    p.poll()
    assert p.ok and p.conns == 1 and not p.bytes and not e.proxy_route_list()
    p.poll()
    assert not p.ok
    p.poll()
    assert p.bytes == 50
    p.poll()
    assert p.bytes == 67 and e.proxy_route_list()[0]["conns"] == 3
    p.configure("http://new", "")
    p.poll()
    assert e.stats["bytes_seen"] == 67


@pytest.fixture
def sources(isolated, monkeypatch):
    integrations._poll_ssl_context()   # 首次载入系统证书在 Windows 上要几秒，先建好，别算进轮询的等待时间
    registry.load()
    pollers = dict(zip(("singbox", "mosdns", "adguard", "localdns"), integrations._make()))
    for key, poller in pollers.items():
        monkeypatch.setattr(integrations, key, poller)
        poller.engine = registry.get("default")
    with ThreadPoolExecutor(4) as pool:
        monkeypatch.setattr(admin, "_test_pool", pool)
        yield pollers


@pytest.mark.parametrize("name", ["singbox", "mosdns", "localdns", "adguard"])
def test_slow_poll_cannot_cross_binding_or_overlap(sources, name, monkeypatch):
    old, new = registry.get("default"), registry.get("office")
    p = sources[name]
    entered, release = Event(), Event()
    calls = []

    def slow(*args, **kw):
        calls.append(1)
        entered.set()
        release.wait(5)
        if name == "adguard":
            return [{"client": "192.168.88.2", "domain": "d.example", "time": "1",
                     "answer": "d.example. 60 IN A 1.1.1.1"}]
        if name == "singbox":
            return {"connections": [{"id": "a", "upload": 100, "metadata": {"sourceIP": "192.168.88.2"}}]}
        return Mock(json=lambda: {"logs": [{"query_time": "1", "query_name": "d.example", "client_ip": "192.168.88.2",
                                            "answers": [{"type": "A", "data": "1.1.1.1"}]}]})

    if name == "singbox":
        p.configure("http://old", "")
        p.version = "test"
        monkeypatch.setattr(p, "_get", slow)
    elif name == "adguard":
        p.configure("http://old", "", "")
        monkeypatch.setattr(p, "_fetch", slow)
    else:
        p.configure("http://old")
        monkeypatch.setattr(integrations.httpx, "get", slow)
    with ThreadPoolExecutor(2) as pool:
        f = pool.submit(p.poll)
        try:
            assert entered.wait(2)
            pool.submit(p.poll).result(timeout=1)  # 定时任务遇忙直接返回
            pool.submit(integrations.bind, "office").result(timeout=1)
        finally:
            release.set()
        f.result()
    assert len(calls) == 1 and not p.ok
    assert not new.stats["bytes_seen"] and not new.dns.answers and not old.dns.answers
    if name == "singbox":
        p.poll()
        assert p.ok and not new.stats["bytes_seen"]


def test_wan_totals_on_poll_sample_and_line_changes(monkeypatch):
    p = RosPoller(Engine())
    p.configure("http://router", "u", "", False)
    p.env_wan = ""
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(ros_poller, "time", SimpleNamespace(time=lambda: clock.now))
    rows = []
    extra = {"pppoe": [{"name": "ppp", "interface": "eth"}], "pools": [], "servers": [], "dhcpc": [],
             "iflist": [{"list": "WAN", "interface": n} for n in ("eth", "ppp", "wan2", "wan3")]}
    routes = [{"gateway": "ppp", "active": "true"}]

    def counters(t, a, b=None, c=None):
        clock.now = t
        rows[:] = [{"name": name, "tx-byte": v, "rx-byte": 2 * v}
                   for name, v in zip(("eth", "ppp", "wan2", "wan3"), (a, a, b, c)) if v is not None]

    def poll():
        p._apply(rows, [], [], [], routes, [], [])
        p._apply_status(rows, [], [], routes, extra)

    monkeypatch.setattr(p, "_client", lambda *args: httpx.Client(base_url="http://router",
                        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=rows))))
    counters(100, 10, 30)
    poll()
    counters(110, 110, 230)
    poll()
    assert p.wan_rate == (30, 60)
    p.sample()
    counters(111, 130, 260)
    p.sample()
    counters(112, 140, 270)
    poll()
    assert p.wan_rate == (50, 100)
    counters(142, 440, 870)
    poll()
    assert p.wan_rate == (30, 60)
    counters(152, 2, 1070, 99999)
    poll()
    assert p.wan_rate == (20, 40)
    counters(162, 102, None, 100099)
    poll()
    assert p.wan_rate == (20, 40)
    counters(172, 202, 99999)
    poll()
    assert p.wan_rate == (10, 20)


def test_csv_bounded_queries_tie_breaker_and_scope(isolated):
    registry.load()
    with database.session() as db:
        db.add_all([Person(id=7, site="office", name="甲"), PersonDevice(site="office", person_id=7, host="pc")])
        db.execute(AccessLog.__table__.insert(), [
            dict(id=i, ts_start=200 if i == 1 else 100, ts_end=201, site=slug,
                 host=host, dest=f"={i}", app="https")
            for i, slug, host in [(i, "office", "pc") for i in range(1, 1202)] +
            [(1202, "default", "pc"), (1203, "office", "other")]])
        db.commit()
    limits = []

    @event.listens_for(database.engine, "before_cursor_execute")
    def capture(conn, cursor, stmt, params, ctx, many):
        sql = stmt.lower()
        if "from access_log" in sql and "order by" in sql:
            limits.append(params[-2])

    c = TestClient(main.app)
    url = "/api/audit/logs.csv?site=office&start=50&end=300&person=7"
    assert c.get(url + "&range=x").status_code == 422
    assert c.get(url.replace("office", "missing")).status_code == 404
    r = c.get(url)
    assert r.is_success and r.content.startswith(b"\xef\xbb\xbf")
    assert "rosdpi-access-" in r.headers["content-disposition"]
    assert len(limits) >= 2 and max(limits) <= 1000
    header, *rows = csv.reader(io.StringIO(r.content.decode("utf-8-sig")))
    assert len(header) == 13 and header[4] == "访问目标"
    assert [r[4] for r in rows] == ["'=1"] + [f"'={i}" for i in range(1201, 1, -1)]
    with database.session() as db:
        assert json.loads(db.scalar(select(OpLog.detail).where(OpLog.action == "export_logs")))["rows"] == 1201


@pytest.fixture
def community(isolated, monkeypatch):
    monkeypatch.setattr(local, "__dict__", type(local)().__dict__)
    monkeypatch.setattr(share, "_client", dict(share._client))
    monkeypatch.setattr(share, "_sync", share.sync_state())
    monkeypatch.setattr(share, "is_hub", lambda: False)
    monkeypatch.setattr(share, "export_entries", lambda *_: ([], []))
    headers = []

    def handle(req):
        if req.url.path.endswith("/register"):
            return httpx.Response(200, json={"instance": "client", "token": "test"})
        if req.url.path.endswith("/library"):
            headers.append(req.headers.get("if-none-match"))
            if headers[-1]:
                return httpx.Response(304)
            return httpx.Response(200, headers={"etag": "v1"},
                                  json={"entries": [{"ip": "8.8.8.8", "app": "youtube"}]})
        return httpx.Response(200, json={})

    monkeypatch.setattr(share, "_http", lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    with database.session() as db:
        db.add_all([Setting(key="share_enabled", value="1"), Setting(key="share_hub_url", value="https://first")])
        db.commit()
        share.cycle(sites.default_engine, db)
        yield db, headers


def test_share_disable_reenable_and_memory_loss(community):
    db, headers = community
    share.cycle(sites.default_engine, db)
    assert headers == [None, "v1"]
    db.get(Setting, "share_enabled").value = "0"
    db.commit()
    share.cycle(sites.default_engine, db)
    assert not local.community and not share._client["etag"]
    db.get(Setting, "share_enabled").value = "1"
    db.commit()
    share.cycle(sites.default_engine, db)
    assert headers[-1] is None and local.community["8.8.8.8"] == "youtube"
    local.load_community({}, {})
    share.cycle(sites.default_engine, db)
    assert headers[-1] is None and local.community["8.8.8.8"] == "youtube"


def test_share_startup_disabled_and_changed_hub(community):
    db, _ = community
    local.reset()
    db.get(Setting, "share_enabled").value = "0"
    db.commit()
    main._share_startup()
    assert not local.community
    db.get(Setting, "share_enabled").value = "1"
    db.commit()
    main._share_startup()
    assert local.community["8.8.8.8"] == "youtube"
    db.get(Setting, "share_hub_url").value = "https://second"
    db.commit()
    main._share_startup()
    assert not local.community and not share._client["etag"]


def test_share_same_hub_failure_keeps_library(community, monkeypatch, tmp_path):
    db, _ = community
    (tmp_path / "share_community.json").write_text("{", encoding="utf8")
    main._share_startup()
    monkeypatch.setattr(share, "_http", Mock(side_effect=httpx.ConnectError("offline")))
    with pytest.raises(httpx.ConnectError):
        share.cycle(sites.default_engine, db)
    assert local.community["8.8.8.8"] == "youtube" and share._client["etag"] == "v1"
    db.get(Setting, "share_hub_url").value = "https://second"
    db.commit()
    with pytest.raises(httpx.ConnectError):
        share.cycle(sites.default_engine, db)
    assert not local.community and not share._client["etag"]


def test_missing_snapshot_single_site_buffers_until_ready(isolated, monkeypatch):
    with database.session() as db:
        db.delete(db.get(Site, "office"))
        db.get(Site, "default").sources = ""
        db.commit()
    with monkeypatch.context() as offline:
        offline.setattr(database, "SessionLocal", None)
        registry.restore_snapshot(isolated)
        e = registry.resolve("10.0.0.23")
        e._buf["pc", "https"] = [123, 456, 1]
        registry.flush()
    monkeypatch.setattr(sites, "NamedTemporaryFile", Mock(side_effect=PermissionError))
    registry.load()
    registry.flush()
    with database.session() as db:
        assert db.execute(select(TrafficDay.site, TrafficDay.up, TrafficDay.down)).one() == ("default", 123, 456)


def test_lifespan_restores_before_udp(isolated, monkeypatch):
    from app.capture import capture
    monkeypatch.setattr(capture, "stop", Mock())
    sites.SiteRegistry().load()
    monkeypatch.setattr(database, "SessionLocal", None)
    monkeypatch.setattr(database, "configured_url", lambda: isolated)
    monkeypatch.setattr(database, "_ready_hooks", [])
    monkeypatch.setattr(database, "connect_from_saved", lambda **kwargs: False)
    monkeypatch.setattr(main.ros_poller, "apply", Mock())
    monkeypatch.setattr(registry, "_pool", Mock(), raising=False)

    async def listen(reg, *_):
        assert reg.resolve("10.0.0.2").site == "office"
        assert reg.awaiting_db
        return []

    async def startup():
        async with main.lifespan(main.app):
            main.ros_poller.apply.assert_not_called()

    monkeypatch.setattr(main, "start_listeners", listen)
    asyncio.run(startup())
    registry._pool.submit.assert_not_called()


def test_singbox_discards_response_after_source_change(monkeypatch):
    p = integrations.SingboxPoller(Engine())
    p.configure("http://one", "a")
    entered, release = Event(), Event()

    def get(path):
        if path == "/version":
            return {"version": "old"}
        entered.set()
        release.wait(5)
        return {"connections": [{"id": "old", "download": 123}]}

    monkeypatch.setattr(p, "_get", get)
    with ThreadPoolExecutor(2) as pool:
        poll = pool.submit(p.poll)
        try:
            assert entered.wait(2)
            pool.submit(p.configure, "http://two", "b").result(timeout=1)
        finally:
            release.set()
        poll.result()
    assert not p.ok and not p.version and p.conns == p.bytes == 0
    p.poll()
    assert p.conns == 1 and not p.bytes


def test_csv_disconnect_has_no_open_transaction(isolated):
    from app.routers.audit import logs_csv
    with database.session() as db:
        set_site(db, "office")
        db.add_all(AccessLog(host="pc", dest="test", app="https", ts_start=10, ts_end=11) for _ in range(500))
        db.commit()
        response = logs_csv(None, range="today", start=0, end=20, user="tester", db=db)

    async def disconnect():
        body = response.body_iterator
        assert (await anext(body)).startswith("\ufeff")
        assert 1 < (await anext(body)).count("\n") < 500
        assert database.engine.pool.checkedout() == 0
        await body.aclose()

    asyncio.run(disconnect())
    assert database.engine.pool.checkedout() == 0


def test_share_legacy_cache_cannot_follow_registration(community, tmp_path, monkeypatch):
    db, _ = community
    path = tmp_path / "share_community.json"
    legacy = json.loads(path.read_text(encoding="utf8"))
    legacy.pop("hub")
    path.write_text(json.dumps(legacy), encoding="utf8")
    local.reset()
    main._share_startup()
    assert local.community["8.8.8.8"] == "youtube"

    def register_only(req):
        if req.url.path.endswith("/register"):
            return httpx.Response(200, json={"instance": "client", "token": "test"})
        raise httpx.ConnectError("offline")

    db.get(Setting, "share_hub_url").value = "https://second"
    db.commit()
    monkeypatch.setattr(share, "_http", lambda: httpx.Client(transport=httpx.MockTransport(register_only)))
    with pytest.raises(httpx.ConnectError):
        share.cycle(sites.default_engine, db)
    main._share_startup()
    assert not local.community and not share._client["etag"]


def test_button_waits_for_slow_parallel_polls(sources, monkeypatch):
    entered, release = Event(), Event()
    p, other = sources["mosdns"], sources["localdns"]
    for source in (p, other):
        source.configure("http://dns")

    def slow():
        entered.set()
        release.wait(5)
        return p.AUDIT, []

    monkeypatch.setattr(p, "_fetch", slow)
    fast = Event()
    monkeypatch.setattr(other, "_fetch", lambda: fast.set() or [])
    with ThreadPoolExecutor(1) as pool:
        test = pool.submit(admin.integrations_test)
        try:
            assert entered.wait(1) and fast.wait(1)
            with pytest.raises(TimeoutError):
                test.result(timeout=2.2)
        finally:
            release.set()
        result = test.result(timeout=1)
    assert result["mosdns"]["ok"] and result["localdns"]["ok"]


@pytest.mark.parametrize("change", [False, True])
def test_button_joins_poll_or_retries_changed_source(sources, monkeypatch, change):
    p = sources["singbox"]
    p.configure("http://old", "")
    entered, release = Event(), Event()
    calls = []

    def fetch(self):
        calls.append(self.url)
        entered.set()
        release.wait(5)
        return [{"id": "a", "download": 123}], self.url

    monkeypatch.setattr(integrations.SingboxPoller, "_fetch", fetch)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(p.poll)
        try:
            assert entered.wait(1)
            if change:
                p.configure("http://new", "")
            test = pool.submit(admin.integrations_test)
            with pytest.raises(TimeoutError):
                test.result(timeout=0.15)
            assert calls == ["http://old"]
        finally:
            release.set()
        first.result(timeout=1)
        status = test.result(timeout=1)["singbox"]
    assert calls == (["http://old", "http://new"] if change else ["http://old"])
    assert status["ok"] and status["version"] == calls[-1] and status["bytes"] == 0


def test_poll_timeout_pending_then_real_failure(sources, monkeypatch):
    p = sources["adguard"]
    p.configure("http://adguard", "", "")
    entered, release = Event(), Event()

    def fail():
        entered.set()
        release.wait(5)
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(p, "_fetch", fail)
    monkeypatch.setattr(admin, "_TEST_TIMEOUT", 0.25, raising=False)
    with ThreadPoolExecutor(1) as pool:
        test = pool.submit(admin.integrations_test)
        try:
            assert entered.wait(1)
            status = test.result(timeout=1)["adguard"]
            assert not status["ok"] and not status["error"] and status["last"] == 0
        finally:
            release.set()
    admin._test_pool.shutdown(wait=True)
    status = p.status()
    assert not status["ok"] and status["error"] == "连接超时" and status["last"] > 0


@pytest.mark.parametrize("key", ["singbox", "mosdns", "localdns", "adguard"])
def test_poll_status_reset_on_configuration_and_binding(sources, key):
    p = sources[key]
    args = {"singbox": ("secret",), "adguard": ("user", "password")}.get(key, ())
    p.configure("http://old", *args)
    for change in (lambda: p.configure("http://new", *args), lambda: integrations.bind("office")):
        p.last, p.error = 123, "offline"
        if key == "singbox":
            p.version = "old"
        else:
            p.answers = 123
        change()
        st = p.status()
        assert st["enabled"] and not st["ok"] and not st["error"] and st["last"] == 0
        assert not st.get("version") and not st.get("answers")
