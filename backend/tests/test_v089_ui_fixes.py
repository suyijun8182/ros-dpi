import time

from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.models import AccessLog, AuditRule, CustomRule, Host, HostName
from test_audit import _h

T = int(time.time()) - 3000
MACS = ["AA:89:00:00:00:01", "AA:89:00:00:00:02", "AA:89:00:00:00:03"]


def test_access_log_search_matches_host_and_app_names():
    with database.session() as db:
        for i, (mac, hostname) in enumerate(zip(MACS, ["LivingRoom-TV", "office-pc", None])):
            db.add(Host(key=mac, mac=mac, ip=f"192.168.88.{201 + i}", hostname=hostname, first_seen=T, last_seen=T))
            db.add(AccessLog(ts_start=T + i, ts_end=T + i, host=mac, host_ip=f"192.168.88.{201 + i}", dest=f"d{i}.example",
                             remote="203.0.113.9", port=443, proto=6, app=["wechat", "bilibili", "https"][i],
                             conns=1, up=1, down=1, source="conn"))
        db.add(HostName(kind="mac", value=MACS[2], name="小明的平板", updated=T))
        db.commit()
    try:
        with TestClient(app) as c:
            h = _h(c)

            def hits(q):
                p = {"start": T - 10, "end": T + 100, "q": q}
                rows = c.get("/api/audit/logs", params=p, headers=h).json()["rows"]
                text = c.get("/api/audit/logs.csv", params=p, headers=h).text
                dests = sorted(r["dest"] for r in rows)
                assert [d for d in ("d0.example", "d1.example", "d2.example") if d in text] == dests
                return dests
            assert hits("livingroom") == ["d0.example"]      # 主机名，不分大小写
            assert hits("小明") == ["d2.example"]             # 自己起的名字
            assert hits("微信") == ["d0.example"]             # 应用名
            assert hits("bilibili") == ["d1.example"]
            assert hits("d1.exa") == ["d1.example"]           # 原有的域名搜索不变
            assert hits("没有这个名字") == []
    finally:
        with database.session() as db:
            db.query(AccessLog).filter(AccessLog.host.in_(MACS)).delete()
            db.query(Host).filter(Host.key.in_(MACS)).delete()
            db.query(HostName).filter(HostName.value == MACS[2]).delete()
            db.commit()


def test_unknown_domains_can_be_handled_100_at_a_time():
    pats = [f"bulk{i}.example" for i in range(101)]
    with TestClient(app) as c:
        h = _h(c)
        try:
            assert c.post("/api/rules/classify", json={"patterns": pats[:100], "app_id": "wechat"}, headers=h).status_code == 200
            assert c.post("/api/rules/ignore", json={"patterns": pats[:100]}, headers=h).status_code == 200
            assert c.post("/api/rules/ignore", json={"patterns": pats}, headers=h).status_code == 422
        finally:
            c.post("/api/rules/unignore", json={"patterns": pats[:1]}, headers=h)
            with database.session() as db:
                db.query(CustomRule).filter(CustomRule.pattern.in_(pats)).delete()
                from app import ruleassist
                for p in pats[1:]:
                    ruleassist.unignore(db, p)
                db.commit()
            from app.engine import engine
            engine.reload_rules()


def test_audit_rule_keeps_its_site_when_edited():
    body = {"name": "site rule", "kind": "group", "value": "game", "all_sites": False}
    with TestClient(app) as c:
        h = _h(c)
        r = c.post("/api/audit/rules", json=body, headers=h).json()
        try:
            assert r["site"]
            assert c.put(f"/api/audit/rules/{r['id']}", json={**body, "name": "renamed"}, headers=h).status_code == 200
            with database.session() as db:
                assert db.get(AuditRule, r["id"]).site == r["site"]
        finally:
            c.delete(f"/api/audit/rules/{r['id']}", headers=h)
