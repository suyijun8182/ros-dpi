"""论坛反馈：只用模拟响应，按真实轮询路径验证跨轮状态。"""
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app import integrations, monitors
from app.config import get_settings
from app.engine import Engine
from app.ros_poller import RosPoller, poller
from test_v0630_ros_web_config import api  # noqa: F401

ROOT = "http://router:9091"
AUDIT = "/api/v2/audit/logs"
STATS = "/plugins/stats_collector/api/v1/logs"
ZERO = "00:00:00:00:00:00"


def _mosdns(monkeypatch, *responses, suffix=""):
    calls = []
    replies = iter(responses)

    def get(url, params, **kwargs):
        calls.append((httpx.URL(url).path, params))
        body = next(replies)
        return httpx.Response(body if isinstance(body, int) else 200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    md = integrations.MosdnsPoller(Mock())
    md.configure(ROOT + suffix)
    return md, calls


@pytest.mark.parametrize("suffix,path", [
    ("/plugins/stats_collector", STATS), ("/plugins/stats_collector/logs", STATS),
    ("/plugins/home/api/v1/logs", "/plugins/home/api/v1/logs"),
    ("/plugins/home/logs/", "/plugins/home/api/v1/logs"), (AUDIT, AUDIT),
])
def test_mosdns_explicit_url(monkeypatch, suffix, path):
    md, calls = _mosdns(monkeypatch, {"items": [], "logs": []}, suffix=suffix)
    md.poll()
    assert md.ok and md.status()["url"] == ROOT + suffix
    assert calls == [(path, {"limit": 500, "page": 1} if path == AUDIT else {"limit": 500, "offset": 0})]


def test_mosdns_detect_remember_and_redetect(monkeypatch):
    stats, audit = {"items": []}, {"logs": []}
    md, calls = _mosdns(monkeypatch, 404, stats, stats, 404, audit, audit, 404, stats, audit)
    for _ in range(5):
        md.poll()
        assert md.ok, md.error
    md.configure("http://another")
    md.poll()
    assert [p for p, _ in calls] == [AUDIT, STATS, STATS, STATS, AUDIT, AUDIT, AUDIT, STATS, AUDIT]


def test_mosdns_only_fallback_on_404(monkeypatch):
    md, calls = _mosdns(monkeypatch, 403, 404, 404)
    md.poll()
    assert not md.ok and "403" in md.error and len(calls) == 1
    md.poll()
    assert not md.ok and all(s in md.error for s in (AUDIT, STATS, "9091", "统计收集"))


def _item(key, **changes):
    return {"id": key, "client_ip": "192.168.88.3", "domain": "Example.COM.",
            "answers": [{"type": "A", "data": "1.2.3.4", "ttl": 60}], **changes}


def test_mosdns_numeric_cursor_restart_and_rollback(monkeypatch):
    pages = [["100-9"], ["100-10", "100-10", "100-9"], ["100-10"], ["101-0"], ["90-2", "90-1"], ["90-3", "90-2"]]
    md, _ = _mosdns(monkeypatch, *({"items": [_item(k) for k in ids]} for ids in pages), suffix=STATS)
    for count in (1, 2, 2, 3, 3, 4):
        md.poll()
        assert md.ok and md.engine.add_dns_answer.call_count == count


def test_mosdns_blocked_null_and_bad_rows(monkeypatch):
    answers = [{"type": "AAAA" if ":" in ip else "A", "data": ip}
               for ip in ("0.0.0.0", "::", "127.0.0.1", "::1", "2001:db8::1")]
    answers.append({"type": "CNAME", "data": "CDN.Test."})
    items = [_item("10-7", is_blocked=True), None, _item("bad"), _item("10-6", answers=None),
             _item("10-5", answers=[None]), _item("10-4", answers=[{"type": "A", "data": "1.1.1.1", "ttl": "x"}]),
             _item("10-3", answers=answers)]
    md, _ = _mosdns(monkeypatch, 404, {"items": items})
    md.poll()
    assert md.ok and md.answers == 1
    md.engine.add_dns_answer.assert_called_once_with("192.168.88.3", "example.com", [("2001:db8::1", 0)],
                                                  ["cdn.test"], source="mosdns")


def test_missing_router_user(api, monkeypatch):
    monkeypatch.setattr(poller, "_client", lambda *a, **kw: pytest.fail("不应请求 RouterOS"))
    for user in ("", "   ", None):
        body = {"url": "http://router", "user": user, "password": "p"}
        result = api.post("/api/ros/test", json=body).json()
        assert not result["ok"] and "用户名" in result["error"]
        saved = api.put("/api/settings", json={"ros_" + k: v for k, v in body.items()})
        assert saved.status_code == 400 and saved.json()["detail"] == result["error"]
    poller.configure("http://router", "  ", "p", False)
    poller.poll()
    assert not poller.ok and poller.error == result["error"]
    assert api.post("/api/ros/test").json()["error"] == result["error"]


def test_router_user_env_partial_changes_and_disable(api, monkeypatch):
    monkeypatch.setattr(poller, "poll", lambda: None)
    monkeypatch.setattr(get_settings(), "ros_url", "http://router")
    monkeypatch.setattr(get_settings(), "ros_user", "env-user")
    assert api.put("/api/settings", json={"ros_verify_tls": True}).is_success
    assert poller.user == "env-user" and poller.verify_tls
    assert api.put("/api/settings", json={"ros_user": "  alice  "}).json()["ros"]["user"] == "alice"
    assert api.put("/api/settings", json={"ros_user": " "}).status_code == 400
    assert api.put("/api/settings", json={"ros_url": ""}).is_success and not poller.enabled


@pytest.fixture
def router(monkeypatch):
    p = RosPoller(Engine())
    p.configure("http://router", "u", "p", False)
    responses = {"/system/identity": {}, "/system/resource": {}}

    def handle(request):
        data = responses.get(request.url.path.removeprefix("/rest"), [])
        if isinstance(data, bytes):
            return httpx.Response(200, content=data)
        return httpx.Response(200, json=data)

    monkeypatch.setattr(p, "_client", lambda *a, **kw: httpx.Client(
        base_url="http://u:secret@router/rest", transport=httpx.MockTransport(handle)))
    return p, responses


def test_router_control_char_and_html(router):
    p, responses = router
    responses["/ip/dhcp-server/lease"] = b'[{"mac-address":"AA","comment":"a\x01b"}]'
    p.poll()
    assert p.ok and p.engine.mac2name["AA"] == "a\x01b"
    responses["/system/resource"] = b"<html>sensitive</html>"
    result = p.probe(*p._connection())
    msg = result["error"]
    assert all(s in msg for s in ("REST", "WebFig", "7.1", "/rest/system/resource", "端口"))
    assert "secret" not in msg and "sensitive" not in msg


def test_zero_mac(router):
    p, responses = router
    e = p.engine
    assert e.host_key("192.168.88.1", ZERO) == ("IP:192.168.88.1", None)
    row = {"mac-address": ZERO, "address": "192.168.88.2"}
    responses["/ip/arp"] = [row]
    responses["/ipv6/neighbor"] = [{**row, "address": "fe80::1"}]
    responses["/ip/dhcp-server/lease"] = [{**row, "address": "192.168.88.3", "comment": "test"},
                                          {**row, "active-mac-address": "AA"}]
    p.poll()
    assert p.ok and e.ip2mac == {"192.168.88.2": "AA"}
    assert ZERO not in p.leases and ZERO not in e.mac2name


def test_private_wan_dnat_and_router_monitor(router):
    p, responses = router
    e = p.engine
    e.set_lan("192.168.0.0/16")
    wan, host, remote = "192.168.1.2", "192.168.88.5", "203.0.113.1"
    responses["/ip/route"] = [{"gateway": "192.168.1.1%ether1"}]
    responses["/ip/address"] = [{"interface": "ether1", "address": wan + "/24"}]
    p.poll()
    assert p.ok and e.is_lan(wan)
    now = time.time()
    flow = dict(src=remote, dst=wan, proto=6, sport=443, dport=12345, bytes=100)
    with e.lock:
        key, _, direction = e.add_flow(dict(flow, post_dst=host), now)
        assert (key, direction) == ("IP:" + host, "down")
        assert e.add_flow(dict(flow, dst="192.168.1.3"), now)[0] == "IP:192.168.1.3"
        e.monitors = [monitors.Rule(SimpleNamespace(id=1, src=wan, dst="", sport="", dport="", proto=6))]
        assert e.add_flow(dict(flow, post_dst=wan), now) is None
        assert e.add_flow(dict(flow, src=wan, dst=remote, src_mac=ZERO), now) is None
        assert e._monitor[1][:3] == [100, 100, 2] and "IP:" + wan not in e._seen


def test_wan_snapshot_multiwan_and_refresh(router):
    p, responses = router
    responses["/interface"] = [{"name": "ether1"}, {"name": "dial", "type": "pppoe-out"}]
    responses["/ip/route"] = [{"gateway": "ether1"}, {"gateway": "dial", "routing-table": "isp2"}]
    responses["/ip/address"] = [{"interface": "ether1", "address": "192.168.1.2/24"},
                                {"interface": "dial", "address": "10.0.0.2/32"},
                                {"interface": "dial", "address": "10.0.0.3/32", "disabled": "true"}]
    responses["/ipv6/route"] = [{"immediate-gw": "fe80::1%wan6"}]
    responses["/ipv6/address"] = [{"interface": "dial", "address": "2001:db8::1/64"},
                                  {"interface": "wan6", "address": "2001:db8:1::2/64"}]
    p.poll()
    first = p.engine.wan_ips
    assert isinstance(first, frozenset) and first == {"192.168.1.2", "10.0.0.2", "2001:db8::1", "2001:db8:1::2"}
    responses["/ip/address"] = b"error"
    p.poll()
    assert not p.ok and p.engine.wan_ips == first
    responses["/ip/address"] = [{"interface": "ether1", "address": "192.168.1.5/24"}]
    responses["/ipv6/address"] = []
    p.poll()
    assert p.engine.wan_ips == {"192.168.1.5"}
    p.configure("", "", "", False)
    assert not p.engine.wan_ips


def test_sni_no_data_needs_active_rules_and_stale_handshakes(router):
    p, responses = router
    now = int(time.time())
    p.engine.started_at = now - 700
    rule = {"action": "sniff-tzsp", "protocol": "tcp", "dst-port": "443",
            "sniff-target-port": str(get_settings().tzsp_port), "packets": "198"}
    responses["/ip/firewall/mangle"] = [rule]

    def check(packets):
        rule["packets"] = str(packets)
        p.poll()
        assert p.ok
        return "sni_no_data" in p.check()["issues"]

    assert not check(198) and not check(199)
    assert check(200) and "sni_no_data" in p.check()["issues"]
    assert not check(200)
    p.engine.started_at = now - 60
    assert not check(201)
    p.engine.started_at = now - 700
    p.engine.stats.update(sni_quic=1, last_sni=now)
    assert not check(202)
    p.engine.stats["last_sni"] = now - 650
    assert check(203)
    rule["sniff-target-port"] = str(get_settings().tzsp_port + 1)
    assert not check(204)
    rule["sniff-target-port"] = str(get_settings().tzsp_port)
    rule["disabled"] = "true"
    assert not check(205)
    rule["disabled"] = "false"
    assert not check(206)
    responses["/ip/settings"] = {"ipv4-fasttrack-active": "true"}
    assert not check(207)
    responses["/ip/settings"] = {}
    responses["/ipv6/firewall/filter"] = [{"action": "fasttrack-connection"}]
    assert not check(208)
    responses["/ipv6/firewall/filter"] = []
    responses["/ip/firewall/mangle"] = []
    assert not check(209)


def test_sni_combines_families_without_alerting_on_first_poll(router):
    p, responses = router
    p.engine.started_at = time.time() - 700
    rule = {"action": "sniff-tzsp", "dst-port": "443", "sniff-target-port": str(get_settings().tzsp_port)}
    responses["/ip/firewall/mangle"] = [dict(rule, packets="150", protocol="tcp")]
    responses["/ipv6/firewall/mangle"] = [dict(rule, packets="50", protocol="udp")]
    p.poll()
    assert "sni_no_data" not in p.check()["issues"]
    responses["/ipv6/firewall/mangle"][0]["packets"] = "51"
    p.poll()
    assert "sni_no_data" in p.check()["issues"]
