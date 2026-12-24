"""页面提速：短时缓存、时长分析先在库里合并、日志计数封顶、访问目标整表扫描、静态文件缓存。"""
import random
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import database, insight, respcache, stats, timeutil
from app.main import Assets, app
from app.models import AccessLog, HostDomainDay
from app.routers import audit
from app.scoping import set_site
from tests.test_selfupdate import _admin


@pytest.fixture(autouse=True)
def _clean():
    respcache.clear()
    yield
    respcache.clear()


def test_cache_only_keeps_slow_results(monkeypatch):
    calls, delay = [], [0]

    def build():
        calls.append(1)
        time.sleep(delay[0])
        return b"x"
    respcache.get(("fast",), build)
    respcache.get(("fast",), build)
    assert len(calls) == 2
    monkeypatch.setattr(respcache, "MIN_COST", 0.01)
    monkeypatch.setattr(respcache, "FACTOR", 1e9)
    delay[0] = 0.05
    respcache.get(("slow",), build)
    respcache.get(("slow",), build)
    assert len(calls) == 3
    respcache.clear()
    respcache.get(("slow",), build)
    assert len(calls) == 4


def test_result_started_before_a_change_is_not_kept(monkeypatch):
    monkeypatch.setattr(respcache, "MIN_COST", 0)
    monkeypatch.setattr(respcache, "FACTOR", 1e9)

    def build():
        time.sleep(0.05)
        respcache.clear()   # 计算途中有人改了数据
        return b"old"
    assert respcache.get(("k",), build) == b"old"
    assert respcache.get(("k",), lambda: b"new") == b"new"


def test_cache_size_is_bounded(monkeypatch):
    monkeypatch.setattr(respcache, "MIN_COST", 0)
    monkeypatch.setattr(respcache, "FACTOR", 1e9)
    monkeypatch.setattr(respcache, "MAX_BYTES", 100)
    for i in range(10):
        respcache.get((i,), lambda: time.sleep(0.05) or b"x" * 40)
    assert respcache._size <= 100 and len(respcache._store) == 2


def test_write_request_clears_cache(monkeypatch):
    monkeypatch.setattr(respcache, "MIN_COST", 0)
    monkeypatch.setattr(respcache, "FACTOR", 1e9)
    with TestClient(app) as c:
        h = _admin(c)
        c.get("/api/hosts", headers=h)
        assert respcache._store
        c.put("/api/settings", json={"rules_auto_update": True}, headers=h)
        assert not respcache._store


def _log(db, site, host, app_id, s, e):
    db.add(AccessLog(site=site, host=host, app=app_id, ts_start=s, ts_end=e, dest="a.example.com", conns=1, up=1, down=1))


def test_merged_rows_give_same_durations():
    start = timeutil.day_bucket(time.time()) - 5 * 86400
    end = start + 86400
    rnd = random.Random(3)
    rows = []
    for _ in range(600):
        s = start + rnd.randrange(86000)
        rows.append(("spd-a", rnd.choice(["wechat", "bilibili", "https"]), s, s + rnd.choice([0, 5, 90, 1500]), "x"))
    with TestClient(app), database.session() as db:
        for h, a, s, e, _d in rows:
            _log(db, "spd", h, a, s, e)
        _log(db, "other", "spd-a", "wechat", start, end)
        db.commit()
        set_site(db, "spd")
        got = insight.load_rows(db, ["spd-a"], start, end)
        assert 0 < len(got) < len(rows)
        cfg = insight.get_config(db)
        assert insight.analyze(got, start, end, cfg) == insight.analyze(rows, start, end, cfg)


def test_log_count_includes_carried_over_and_caps(monkeypatch):
    s = timeutil.day_bucket(time.time()) - 9 * 86400
    with TestClient(app), database.session() as db:
        _log(db, "cnt", "h", "wechat", s - 100, s - 50)    # 区间前就结束
        _log(db, "cnt", "h", "wechat", s - 100, s + 50)    # 跨进区间
        for i in range(5):
            _log(db, "cnt", "h", "wechat", s + i, s + i + 1)
        db.commit()
        set_site(db, "cnt")
        none = (None, "", None, None, None, None)
        assert audit._log_count(db, s, s + 1000, *none) == 6
        assert len(db.scalars(audit._log_query(db, s, s + 1000, *none, site="cnt")).all()) == 6
        monkeypatch.setattr(audit, "COUNT_CAP", 3)
        assert audit._log_count(db, s, s + 1000, *none) > 3


def test_destinations_same_result_with_full_scan(monkeypatch):
    day = timeutil.day_bucket(time.time())
    with TestClient(app), database.session() as db:
        for d in range(3):
            for i in range(20):
                for site in ("dst", "dst2"):
                    db.add(HostDomainDay(site=site, ts=day - d * 86400, host=f"h{i % 3}", domain=f"a{i}.b{i % 4}.com",
                                         base=f"b{i % 4}.com", app=["wechat", "https"][i % 2], bytes=100 * i + d))
        db.commit()
        set_site(db, "dst")
        for kw in ({}, {"merge": True}, {"q": "b2"}):
            want = stats.destinations(db, day - 86400, day + 1, **kw)
            monkeypatch.setattr(stats, "FULL_SCAN_SECONDS", 0)
            assert stats.destinations(db, day - 86400, day + 1, **kw) == want and want
            monkeypatch.undo()


def test_host_logs_use_the_visit_index():
    with TestClient(app), database.session() as db:
        if db.get_bind().dialect.name != "sqlite":
            pytest.skip("仅 SQLite")
        for hosts in ("'a'", "'a', 'b'"):
            plan = db.execute(text("EXPLAIN QUERY PLAN SELECT app, ts_end FROM access_log WHERE site='default' "
                                   f"AND host IN ({hosts}) AND ts_start < 9 AND ts_start >= 1")).all()
            assert "ix_alog_visit" in plan[0][3]


def test_obsolete_index_is_replaced_on_upgrade():
    with TestClient(app):
        with database.engine.begin() as conn:
            conn.exec_driver_sql("DROP INDEX ix_alog_visit" + (" ON access_log" if database.engine.dialect.name == "mysql" else ""))
            conn.exec_driver_sql("CREATE INDEX ix_alog_host_ts ON access_log (host, ts_start)")
        database.add_missing_columns()
        from sqlalchemy import inspect
        names = {i["name"] for i in inspect(database.engine).get_indexes("access_log")}
        assert "ix_alog_visit" in names and "ix_alog_host_ts" not in names


def test_assets_are_cached_and_precompressed(tmp_path):
    (tmp_path / "a.js").write_text("plain")
    (tmp_path / "a.js.gz").write_bytes(__import__("gzip").compress(b"plain"))
    (tmp_path / "b.woff2").write_bytes(b"font")
    c = TestClient(Assets(directory=tmp_path))
    r = c.get("/a.js", headers={"Accept-Encoding": "gzip"})
    assert r.text == "plain" and r.headers["content-encoding"] == "gzip" and "javascript" in r.headers["content-type"]
    r = c.get("/a.js", headers={"Accept-Encoding": "identity"})
    assert r.text == "plain" and "content-encoding" not in r.headers
    r = c.get("/b.woff2", headers={"Accept-Encoding": "gzip"})
    assert r.content == b"font" and "immutable" in r.headers["cache-control"]
    with pytest.raises(Exception) as e:
        c.get("/missing.js")
    assert e.value.status_code == 404
