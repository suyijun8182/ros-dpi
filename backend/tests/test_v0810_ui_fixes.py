from fastapi.testclient import TestClient

from app import compliance, database
from app.main import app
from app.models import Setting
from test_audit import _h


def test_retention_pages_show_effective_days_and_limits():
    """网页改过的保留天数：设置页、审计页都显示实际生效的值，允许范围随接口给出"""
    with TestClient(app) as c:
        h = _h(c)
        try:
            r = c.put("/api/compliance", json={"retention": {"log": 90, "minute": 5}}, headers=h).json()
            assert r["retention"]["log"] == 90
            shown = c.get("/api/settings", headers=h).json()["retention"]
            assert shown == r["retention"] and shown["minute"] == 5
            assert c.get("/api/audit/summary", headers=h).json()["retention_log_days"] == 90
            for key, (lo, hi) in r["retention_limits"].items():
                for days, code in ((lo - 1, 422), (hi + 1, 422), (lo, 200), (hi, 200)):
                    assert c.put("/api/compliance", json={"retention": {key: days}}, headers=h).status_code == code, (key, days)
        finally:
            with database.session() as db:
                db.query(Setting).filter(Setting.key == "retention").delete()
                db.commit()
            compliance.forget()
