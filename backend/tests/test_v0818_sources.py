"""日志接入多选、凭据与三种内网 DNS 协议。"""
import threading
import time
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from websockets.sync.server import serve

from app import database, integrations as ig, main, oplog
from app.config import Settings
from app.models import Setting, Site
from app.security import current_user
from app.sites import SiteRegistry, registry


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    sql = database._make_engine("sqlite:///" + str(tmp_path / "sources.db"))
    monkeypatch.setattr(database, "engine", sql)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(sql, autoflush=False, expire_on_commit=False))
    monkeypatch.setattr(registry, "__dict__", SiteRegistry().__dict__)
    monkeypatch.setitem(main.app.dependency_overrides, current_user, lambda: "api:test")
    database.Base.metadata.create_all(sql)
    with database.session() as db:
        db.add(Site(slug="default", name="家", sources="10.0.0.1"))
        db.commit()
    registry.load()
    try:
        yield TestClient(main.app)
    finally:
        ig.apply({})
        sql.dispose()


def test_upgrade_env_and_empty(monkeypatch):
    monkeypatch.setenv("OXIDNS_URL", "http://127.0.0.1")
    monkeypatch.setenv("OXIDNS_PASSWORD", "env-password")
    monkeypatch.setenv("TECHNITIUM_TOKEN", "env-token")
    monkeypatch.setenv("SMARTDNS_USERNAME", "env-user")
    monkeypatch.setattr(ig, "get_settings", lambda: Settings(_env_file=None))
    saved = {"localdns_url": "http://local", "log_sources": None}
    cfg = ig.effective(saved)
    assert cfg["log_sources"] == ["oxidns", "localdns"]
    assert cfg["smartdns_username"] == "env-user" and cfg["technitium_token"] == "env-token"
    assert ig.effective({**saved, "log_sources": ""})["log_sources"] == []
    assert ig.effective({"oxidns_url": ""})["log_sources"] == []
    assert ig.effective({"log_sources": "oxidns,oxidns"})["oxidns_password"] == "env-password"


def test_selection_api_and_proxy(api, monkeypatch):
    def put(**data):
        r = api.put("/api/settings", json=data)
        assert r.is_success, r.text
        return r.json()["integrations"]

    for names in (["missing"], ["localdns"]):
        assert api.put("/api/settings", json={"log_sources": names}).status_code == 400
    secrets = {v: "never-expose" for v in ig.SECRETS.values()}
    assert set(oplog.scrub(secrets).values()) == {"***"}
    urls = {k + "_url": "http://192.0.2.1" for k in ig.SOURCES}
    cfg = put(**urls, **secrets, smartdns_username="user", log_sources=[*ig.SOURCES, "oxidns"])
    assert cfg["log_sources"] == list(ig.SOURCES)
    assert "never-expose" not in str(cfg) and cfg["has_technitium_token"]
    engine = ig.singbox.engine
    assert engine.proxy_active and engine.proxy_ips == {"192.0.2.1"}
    assert "never-expose" not in api.get("/api/system").text
    cfg = put(log_sources=[])
    assert not engine.proxy_active and not engine.proxy_ips and cfg["proxy_auto"] is None
    assert all(cfg[k] == v for k, v in urls.items())
    assert all(not p.enabled and not p.error for p in ig.pollers().values())
    with database.session() as db:
        assert db.get(Setting, "log_sources").value == ""
        assert all(db.get(Setting, k).value == v for k, v in secrets.items())
    with monkeypatch.context() as m:
        for p in ig.pollers().values():
            m.setattr(p, "poll", Mock(side_effect=AssertionError))
        assert api.post("/api/integrations/test").is_success
    put(log_sources=list(ig.SOURCES))
    assert all(p.enabled for p in ig.pollers().values())
    assert ig.adguard.password == ig.oxidns.password == ig.smartdns.password == ig.singbox.secret == "never-expose"
    put(log_sources="", proxy_ips="192.0.2.9")
    assert not engine.proxy_active and engine.proxy_ips == {"192.0.2.9"}
    assert put(mosdns_url="http://old")["log_sources"] == ["mosdns"]
    assert put(mosdns_url="")["log_sources"] == []
    for k, key in ig.SECRETS.items():
        assert api.put("/api/settings", json={k + "_url": "https://other"}).status_code == 400
        put(**{k + "_url": "http://192.0.2.1:80/base", key: ""}, log_sources=[])
    assert not api.get("/api/settings").json()["integrations"]["has_secret"]


def response(data, code=200):
    return httpx.Response(code, json=data, request=httpx.Request("GET", "http://local"))


def test_oxidns(monkeypatch):
    p = ig.OxiDnsPoller(Mock())
    p.configure("http://local/api/plugins/custom", "admin", "pw")

    def row(ts, seq):
        return dict(id=seq, created_at_ms=ts, client_ip="192.0.2.1", has_response=True, rcode="NoError",
                    questions_json=[{"name": "Web.test."}], answers_json=[
                        {"rr_type": "CNAME", "payload_text": "cdn.test."},
                        {"rr_type": "A", "payload": {"ip": "1.1.1.1"}, "ttl": 50},
                        {"rr_type": "AAAA", "payload_text": "::1"}])

    def page(*records, cursor=None):
        return response(dict(records=records, next_cursor=cursor))

    get = Mock(side_effect=[page(None, row(10, 2), cursor="10:2"),
                            page(row(10, 1), dict(row(9, 1), rcode="Refused"), dict(row(8, 1), error="x"),
                                 dict(row(7, 1), has_response=False), dict(row(6, 1), questions_json=[])),
                            page(row(10, 2)), page(row(11, 1)), page(), page(row(2, 1)), page(row(3, 2))])
    monkeypatch.setattr(ig.httpx, "get", get)
    p.poll()
    assert p.ok and p.answers == 2
    p.engine.add_dns_answer.assert_called_with("192.0.2.1", "web.test", [("1.1.1.1", 50)], ["cdn.test"], source="oxidns")
    assert get.call_args.args[0] == "http://local/api/plugins/custom/records"
    assert get.call_args.kwargs["params"]["cursor"] == "10:2" and get.call_args.kwargs["auth"] == ("admin", "pw")
    for count in (2, 3, 3, 4):
        p.poll()
        assert p.answers == count
    p.configure("http://local")
    get.side_effect = [response({}, 404), response({}, 401)]
    p.poll()
    assert "query_recorder" in p.error and get.call_args.args[0].endswith("/query_recorder/records")
    p.poll()
    assert "认证失败" in p.error


def test_technitium(monkeypatch):
    p = ig.TechnitiumPoller(Mock())
    p.configure("http://local", "private-key")
    apps = {"apps": [{"name": "Sqlite", "dnsApps": [{"isQueryLogger": True, "classPath": "Logger"}]}]}
    row = dict(timestamp="2026-04-02T10:00:30Z", clientIpAddress="192.0.2.1", qname="Example.com.",
               rcode="NoError", answer="CNAME cdn.test., A 0.0.0.0, A 127.0.0.1, AAAA ::, AAAA ::1, AAAA 2001:db8::1")
    late = dict(row, timestamp="2026-04-02T10:00:20Z", answer="1.1.1.1")

    def ok(data):
        return response({"status": "ok", "response": data})

    get = Mock(side_effect=[ok(apps), ok({"entries": [None, row, dict(row, timestamp="bad")]}),
                            ok({"entries": [dict(row, rowNumber=4), dict(row, qname="new")], "totalPages": 2}),
                            ok({"entries": [late, row]}), ok({"entries": [late]}),
                            response({"status": "error", "errorMessage": "private-key"}), ok(apps), ok({"entries": [row]})])
    monkeypatch.setattr(ig.httpx, "get", get)
    p.poll()
    p.engine.add_dns_answer.assert_called_once_with("192.0.2.1", "example.com", [("2001:db8::1", 0)],
                                                     ["cdn.test"], source="technitium")
    p.poll()
    assert p.answers == 3 and get.call_args.kwargs["params"]["pageNumber"] == 2
    assert get.call_args.kwargs["params"]["start"].startswith("2026-04-02T10:00:00")
    p.poll()
    p.poll()
    assert p.answers == 3 and p.ok
    for args, kw in get.call_args_list:
        assert "private-key" not in str((args, kw["params"]))
        assert kw["headers"] == {"Authorization": "Bearer private-key"}
    p.configure("", "")
    p.configure("http://local", "private-key")
    get.side_effect = [ok({"apps": []}), response({}, 404), response({"status": "invalid-token"}),
                       response({"status": "error", "errorMessage": "private-key"})]
    post = Mock(return_value=response({"status": "invalid-token", "errorMessage": "private-key"}))
    monkeypatch.setattr(ig.httpx, "post", post)
    for message in ("Query Logs", "404", "认证失败", "查询失败"):
        p.poll()
        assert message in p.error and "private-key" not in str(p.status())
    assert "private-key" not in post.call_args.args[0]
    assert post.call_args.kwargs["data"]["token"] == "private-key"


def test_technitium_legacy_form_and_restart(monkeypatch):
    p = ig.TechnitiumPoller(Mock())
    p.configure("http://local", "private-key")
    logger = dict(name="Logs", dnsApps=[dict(isQueryLogger=True, classPath="Logger")])
    row = dict(timestamp="2026-04-02T10:00:30Z", clientIpAddress="192.0.2.1", qname="test.example",
               rcode="NoError", answer="A 1.1.1.1")
    ok = response({"status": "ok", "response": {"entries": [row]}})
    post = Mock(side_effect=[response({"status": "ok", "response": {"apps": [logger]}}),
                             response({}, 404), ok, ok])
    monkeypatch.setattr(ig.httpx, "get", Mock(return_value=response({"status": "invalid-token"})))
    monkeypatch.setattr(ig.httpx, "post", post)
    p.poll()
    p.poll()
    assert p.ok and p.answers == 1
    assert post.call_args.args[0] == "http://local/api/queryLogs"
    for args, kwargs in post.call_args_list:
        assert "private-key" not in args[0] and kwargs["data"]["token"] == "private-key"
    p.configure("", "")
    p.configure("http://local", "new")
    assert p._logger is None and not p._form and not p._mark


def test_disabled_sources_do_no_work(monkeypatch):
    monkeypatch.setattr(ig, "_poll_ssl_context", Mock(side_effect=AssertionError))
    for poller in ig._make():
        assert poller.poll(executor=Mock()) is None and not poller.enabled
    assert ig.smartdns._thread is None


def wait_for(fn):
    until = time.monotonic() + 5
    while not fn() and time.monotonic() < until:
        time.sleep(0.02)
    assert fn()


def test_smartdns_stream(monkeypatch):
    p = ig.SmartDnsPoller(Mock())
    p.RETRY = 0.05
    login = Mock(side_effect=lambda *a, **kw: response({"token": "session"}))
    monkeypatch.setattr(ig.httpx, "post", login)
    seen = []
    line = b"192.0.2.1 query Example.com., type 1, time 4ms, speed: 0.1ms, group default, result 1.1.1.1, ::1"

    def handler(ws):
        seen.append((ws.request.path, ws.request.headers.get("Authorization")))
        if len(seen) == 1:
            ws.close(4001)
        elif len(seen) == 2:
            ws.send(b"\1" + line)
            ws.send(b"\0[2026-02-01 12:00:00,123] " + line + b"\nbad\n" + line.replace(b"192.0.2.1", b"API")
                    + b"\n" + line.replace(b"1.1.1.1, ::1", b"dualstack soa") + b"\n" + line)
            ws.wait_closed(5)
        else:
            ws.close(4003)

    with serve(handler, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        url = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
        try:
            p.configure(url, "user", "pw")
            p.poll()
            worker = p._thread
            wait_for(lambda: p.answers == 2)
            assert seen == [("/api/log/audit/stream", "Bearer session")] * 2
            assert login.call_count == 2
            p.engine.add_dns_answer.assert_called_with("192.0.2.1", "example.com", [("1.1.1.1", 0)], [], source="smartdns")
            generation = p._generation
            p.configure(url, "user", "new")
            assert not worker.is_alive()
            assert p.poll(executor=True).result(timeout=5)
            assert "audit-enable yes" in p.error
            p._consume_message(b"\0" + line, generation)
            assert not p.answers
            worker = p._thread
            p.configure("", "", "")
            assert not worker.is_alive() and not p.enabled
        finally:
            p.stop()
            server.shutdown()
            thread.join()


def test_smartdns_login_backoff(monkeypatch):
    p = ig.SmartDnsPoller(Mock())
    login = Mock(side_effect=[response({}, 401), response({}, 404)])
    monkeypatch.setattr(ig.httpx, "post", login)
    try:
        p.configure("http://127.0.0.1", "user", "wrong")
        p.poll()
        wait_for(lambda: "登录失败" in p.error)
        for _ in range(20):
            p.poll()
        assert login.call_count == 1
        p.configure("http://127.0.0.1", "user", "new")
        p.poll()
        wait_for(lambda: "smartdns-ui" in p.error)
    finally:
        p.stop()


def test_oxidns_slow_query_written_late(monkeypatch):
    """created_at_ms 是查询开始时间：慢查询比后来的快查询晚落库，不能漏；库清空重建后也能继续"""
    p = ig.OxiDnsPoller(Mock())
    p.configure("http://local")

    def row(ts, seq, name):
        return dict(id=seq, created_at_ms=ts, client_ip="192.0.2.1", has_response=True, rcode="NoError",
                    questions_json=[{"name": name}], answers_json=[{"rr_type": "A", "payload_text": "1.1.1.1", "ttl": 5}])

    def page(*records):
        return response({"records": records, "next_cursor": None})

    fast, slow = row(100_000, 1, "fast.test"), row(98_000, 2, "slow.test")
    get = Mock(side_effect=[page(fast), page(fast, slow), page(fast, slow), page(), page(row(50_000, 1, "rebuilt.test"))])
    monkeypatch.setattr(ig.httpx, "get", get)
    for count in (1, 2, 2, 3):
        p.poll()
        assert p.ok and p.answers == count
    assert get.call_args_list[1].kwargs["params"]["since_ms"] == 90_000
    assert get.call_args_list[4].kwargs["params"]["since_ms"] == 0


def test_saved_userinfo_survives_page_save(api):
    """以前把账号写进地址的用户，页面上看到的是去掉账号的地址，原样保存不能把账号洗掉"""
    with database.session() as db:
        db.add(Setting(key="mosdns_url", value="http://u:p@192.0.2.3:9091"))
        db.commit()
    shown = api.get("/api/settings").json()["integrations"]["mosdns_url"]
    assert shown == "http://192.0.2.3:9091"
    assert api.put("/api/settings", json={"log_sources": ["mosdns"], "mosdns_url": shown}).is_success
    with database.session() as db:
        assert db.get(Setting, "mosdns_url").value == "http://u:p@192.0.2.3:9091"
