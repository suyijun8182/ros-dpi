import gzip
import ssl
import time

import httpx
from fastapi.testclient import TestClient

from app import integrations
from app.asn import asndb
from app.classify import Classifier
from app.engine import Engine
from app.main import app


def _engine():
    e = Engine()
    e.set_lan("192.168.8.0/24")
    return e


def _fake_get(responses):
    """把 httpx.get 换成按 URL 路径返回固定 JSON 的假实现（每次调用取列表里的下一个）"""
    def get(url, params=None, headers=None, timeout=None, verify=True):
        path = httpx.URL(url).path
        body = responses[path].pop(0) if isinstance(responses[path], list) else responses[path]
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))
    return get


def conn(cid, src, host, up, down, dst=""):
    return {"id": cid, "upload": up, "download": down, "chains": ["HK"],
            "metadata": {"sourceIP": src, "sourcePort": "50000", "host": host, "destinationIP": dst,
                         "destinationPort": "443", "network": "tcp"}}


def test_singbox_attributes_proxied_traffic_to_clients(monkeypatch):
    e = _engine()
    sb = integrations.SingboxPoller(e)
    sb.configure("http://192.168.8.249:9090", "s3cret")
    e.set_proxy({"192.168.8.249"}, True)
    monkeypatch.setattr(integrations.httpx, "get", _fake_get({
        "/version": {"version": "sing-box 1.13"},
        "/connections": [{"connections": []}, {"connections": [conn("a", "192.168.8.20", "www.youtube.com", 100, 1000)]},
                         {"connections": [conn("a", "192.168.8.20", "www.youtube.com", 150, 5000)]}],
    }))
    sb.poll()  # 空基线
    sb.poll()
    sb.poll()
    assert sb.ok and sb.conns == 1 and sb.bytes == 5150
    key = "IP:192.168.8.20"
    assert e._buf[(key, "youtube")][:2] == [150, 5000]
    # 路由器看到的代理出口隧道、终端发往 FakeIP 的流量不再重复计
    with e.lock:
        assert e.add_flow(dict(src="192.168.8.249", dst="104.1.2.3", sport=1, dport=443, proto=6, bytes=9000), time.time()) is None
        assert e.add_flow(dict(src="192.168.8.20", dst="198.18.0.7", sport=1, dport=443, proto=6, bytes=50), time.time()) is None
    assert e.stats["proxied_skipped"] == 9050 and e.stats["match"]["proxy"] == 5150


def test_without_clash_api_proxy_traffic_is_labeled_tunnel():
    e = _engine()
    e.set_proxy({"192.168.8.249"}, False)
    with e.lock:
        r = e.add_flow(dict(src="192.168.8.249", dst="104.1.2.3", sport=1, dport=443, proto=6, bytes=9000), time.time())
    assert r[1] == "proxy_tunnel"


def test_mosdns_logs_give_per_client_domains(monkeypatch):
    e = _engine()
    md = integrations.MosdnsPoller(e)
    md.configure("http://192.168.8.248:9099/")
    log = lambda t, tid, name, ip: {"client_ip": "192.168.8.30", "query_name": name, "query_time": t, "trace_id": tid,
                                    "answers": [{"type": "A", "ttl": 60, "data": ip}]}
    monkeypatch.setattr(integrations.httpx, "get", _fake_get({"/api/v2/audit/logs": [
        {"logs": [log("2026-10-23T00:00:02+08:00", "2", "www.bilibili.com", "203.0.113.5")]},
        {"logs": [log("2026-10-23T00:00:03+08:00", "3", "music.163.com", "203.0.113.6"),
                  log("2026-10-23T00:00:02+08:00", "2", "www.bilibili.com", "203.0.113.5")]},
    ]}))
    md.poll()
    md.poll()
    assert md.answers == 2  # 第二次只处理新的一条
    with e.lock:
        r = e.add_flow(dict(src="192.168.8.30", dst="203.0.113.6", sport=1, dport=443, proto=6, bytes=10), time.time())
    assert r[1] == "netease_music" and e.stats["dns_mosdns"] == 2


def test_singbox_rule_names_identify_app_and_route_stats(monkeypatch):
    """debug9：域名认不出具体应用时，用 sing-box 的规则集 / 策略组名认；实时连接带出口节点和策略组；按策略组统计"""
    e = _engine()
    sb = integrations.SingboxPoller(e)
    sb.configure("http://192.168.8.249:9090", "")
    e.set_proxy({"192.168.8.249"}, True)
    tg = {**conn("t", "192.168.8.21", "149.154.167.51", 300, 900, dst="149.154.167.51"),
          "chains": ["HKG-DMIT(Reality)", "✈️ Telegram"], "rule": "rule_set=Telegram0 => route(✈️ Telegram)"}
    other = {**conn("o", "192.168.8.21", "api.example-unknown.net", 10, 20),
             "chains": ["US(Hy2)", "♻️ 节点优选", "🌍 漏网之鱼"], "rule": "final"}
    monkeypatch.setattr(integrations.httpx, "get", _fake_get({"/version": {}, "/connections": [{"connections": []}, {"connections": [tg, other]}]}))
    sb.poll()  # 空基线
    sb.poll()
    key = "IP:192.168.8.21"
    assert e._buf[(key, "telegram")][:2] == [300, 900]
    assert e._buf[(key, "https")][:2] == [10, 20]  # 规则名里没有应用名：保持原样，不乱认
    by_app = {s["app"]: s for s in e.session_list()}
    assert by_app["telegram"]["route"] == {"node": "HKG-DMIT(Reality)", "group": "✈️ Telegram",
                                          "rule": "rule_set=Telegram0 => route(✈️ Telegram)"}
    routes = {(r["group"], r["node"]): r for r in e.proxy_route_list()}
    assert routes[("✈️ Telegram", "HKG-DMIT(Reality)")]["total"] == 1200
    assert routes[("✈️ Telegram", "HKG-DMIT(Reality)")]["conns"] == 1
    assert routes[("🌍 漏网之鱼", "US(Hy2)")]["apps"] == [{"id": "https", "bytes": 30}]


def test_asn_identifies_domainless_traffic(tmp_path):
    p = tmp_path / "ip2asn.tsv.gz"
    with gzip.open(p, "wt") as f:
        f.write("45.57.0.0\t45.57.127.255\t2906\tUS\tAS-SSI\n")
        f.write("142.250.0.0\t142.251.255.255\t15169\tUS\tGOOGLE\n")
        f.write("2a00:1450::\t2a00:1450:ffff:ffff:ffff:ffff:ffff:ffff\t15169\tUS\tGOOGLE\n")
    saved = (asndb._v4, asndb._v6, asndb.names, asndb.rows)
    try:
        assert asndb.load(str(p)) and asndb.rows == 3
        assert asndb.lookup("45.57.10.1") == (2906, "US", "AS-SSI")
        c = Classifier()
        assert c.classify("45.57.10.1", 6, 443, None, None) == "netflix"
        assert c.classify("142.250.1.1", 17, 443, None, None) == "google"      # ASN 比通用的 QUIC 端口优先
        assert c.classify("2a00:1450::1", 6, 443, None, None) == "google"
        assert c.classify("142.250.1.1", 17, 53, None, None) == "dns"          # 专用端口仍优先
        assert c.classify("9.9.9.9", 6, 443, None, None) == "https"
    finally:
        asndb._v4, asndb._v6, asndb.names, asndb.rows = saved
        asndb._cache = {}


def test_settings_api_configures_integrations():
    with TestClient(app) as c:
        if not c.get("/api/auth/status").json()["initialized"]:
            c.post("/api/auth/setup", json={"username": "admin", "password": "secret1"})
        h = {"Authorization": "Bearer " + c.post("/api/auth/login", json={"username": "admin", "password": "secret1"}).json()["token"]}
        assert c.put("/api/settings", json={"singbox_url": "192.168.8.249:9090"}, headers=h).status_code == 400
        s = c.put("/api/settings", json={"singbox_url": "http://192.168.8.249:9090", "singbox_secret": "x",
                                         "mosdns_url": "http://192.168.8.248:9099"}, headers=h).json()
        assert s["integrations"]["has_secret"] and s["integrations"]["proxy_auto"] == "192.168.8.249"
        assert integrations.singbox.enabled and integrations.mosdns.enabled
        sysinfo = c.get("/api/system", headers=h).json()
        assert sysinfo["singbox"]["url"] == "http://192.168.8.249:9090" and "secret" not in str(sysinfo["singbox"]).lower().replace("has_secret", "")
        # 清空后停用
        c.put("/api/settings", json={"singbox_url": "", "singbox_secret": "", "mosdns_url": ""}, headers=h)
        assert not integrations.singbox.enabled and not integrations.mosdns.enabled


def test_localdns_querylog_same_millisecond_not_skipped(monkeypatch):
    """LocalDNS：query_time 是毫秒，trace_id 常为空，同一毫秒的条目分两次轮询到达时后到的也要处理；CNAME 与 IP 混在 data 里"""
    e = _engine()
    ld = integrations.LocalDnsPoller(e)
    ld.configure("http://192.168.8.248:9099/")
    log = lambda t, qt, name, *data: {"query_time": t, "client_ip": "192.168.8.31", "query_name": name,
                                      "query_type": qt, "trace_id": "", "answers": [{"data": d} for d in data]}
    a = log(1795287620260, "A", "music.163.com", "music.163.com.163jiasu.com", "203.0.113.16")
    b = log(1795287620260, "AAAA", "music.163.com")             # 没有应答（缓存命中 / FakeIP）：跳过
    c = log(1795287620260, "A", "www.bilibili.com", "203.0.113.17")   # 同一毫秒、下一轮才出现
    d = log(1795287620300, "A", "www.douyin.com", "203.0.113.18")
    monkeypatch.setattr(integrations.httpx, "get", _fake_get({"/api/v1/querylog/entries": [
        {"logs": [b, a]}, {"logs": [d, c, b, a]}, {"logs": [d, c, b, a]}]}))
    ld.poll()
    assert ld.ok and ld.answers == 1
    ld.poll()
    assert ld.answers == 3
    ld.poll()
    assert ld.answers == 3      # 没有新条目
    with e.lock:
        r = e.add_flow(dict(src="192.168.8.31", dst="203.0.113.16", sport=1, dport=443, proto=6, bytes=10), time.time())
    assert r[1] == "netease_music"
    assert ld.status()["enabled"] and e.stats["dns_mosdns"] == 3


def test_repeated_polls_do_not_reload_certificate_store(monkeypatch):
    """Keep real HTTPX client construction, replacing only network I/O."""
    integrations._poll_ssl_context.cache_clear()
    contexts = []
    create_context = ssl.create_default_context

    def counted_context(*args, **kwargs):
        ctx = create_context(*args, **kwargs)
        contexts.append(ctx)
        return ctx

    def respond(transport, request):
        return httpx.Response(200, json={"version": "test", "connections": [], "logs": []})

    monkeypatch.setattr(ssl, "create_default_context", counted_context)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    pollers = [integrations.SingboxPoller(None), integrations.MosdnsPoller(None),
               integrations.LocalDnsPoller(None)]
    pollers[0].configure("http://127.0.0.1:9090", "")
    for poller in pollers[1:]:
        poller.configure("http://127.0.0.1:9099")
    for poller in pollers:
        poller.poll()
        assert poller.ok, poller.error
    warmed = len(contexts)
    for _ in range(3):
        for poller in pollers:
            poller.poll()
            assert poller.ok, poller.error
    assert len(contexts) == warmed
    assert warmed == 1
    assert all(ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED for ctx in contexts)
