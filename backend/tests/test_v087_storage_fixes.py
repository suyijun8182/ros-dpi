"""按站点清理过期数据、SQLite 0.7.0 多站点迁移中断及旧库恢复。"""
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app import database, engine, migrate_sites
from app.database import Base
from app.models import HostDomainDay, TrafficDay, TrafficHour, TrafficMinute


@pytest.fixture
def storage():
    with tempfile.TemporaryDirectory() as tmp:
        eng = database._make_engine(f"sqlite:///{tmp}/storage.db")
        Base.metadata.create_all(eng)
        migrate_sites.migrate(eng, Base.metadata)  # 先建默认站点，后续返回值只反映表迁移
        yield eng
        eng.dispose()


@pytest.mark.parametrize("model", [TrafficMinute, TrafficHour, TrafficDay, HostDomainDay])
def test_purge_by_site(storage, model, monkeypatch):
    monkeypatch.setattr(engine.time, "time", lambda: 86500)
    monkeypatch.setattr(engine, "CLEANUP_BATCH", 3)
    table = model.__table__
    sites = ["default", "office", "orphan"]
    extra = {"domain": "x.com"} if model is HostDomainDay else {}
    with storage.begin() as conn:
        conn.exec_driver_sql("INSERT INTO sites (slug,name,enabled) VALUES ('office','office',1)")
        conn.execute(table.insert(), [
            dict(site=s, ts=ts, host=str(i), app="web", **extra)
            for s in sites for i, ts in enumerate([98] + [99] * 7 + [100, 101])
        ])

    plans, batches, commits = [], [], []

    @event.listens_for(storage, "commit")
    def committed(conn):
        commits.append(len(batches))

    @event.listens_for(storage, "after_cursor_execute")
    def explain(conn, cur, stmt, params, *args):
        if table.name in stmt and stmt.startswith(("SELECT", "DELETE")):
            if stmt.startswith("DELETE"):
                batches.append(cur.rowcount)
            rows = conn.connection.execute("EXPLAIN QUERY PLAN " + stmt, params)
            plans.append((stmt.split()[0], " ".join(row[3] for row in rows)))

    with Session(storage) as db:
        for days in (0, -1):
            engine._purge(db, model, model.ts, days)
        assert not plans
        engine._purge(db, model, model.ts, 1)
        assert commits == list(range(1, len(batches) + 1))
        count = len(batches)
        engine._purge(db, model, model.ts, 1)
        assert len(batches) == count  # 无过期数据时不抢写锁
        event.remove(storage, "after_cursor_execute", explain)
        assert db.execute(select(model.site, model.ts).order_by(model.site, model.ts)).all() == [
            (s, ts) for s in sites for ts in (100, 101)]
    assert {op for op, _ in plans} == {"SELECT", "DELETE"}
    for op, plan in plans:
        assert "SEARCH" in plan and "SCAN" not in plan, plan
        if op == "DELETE":
            assert "site=? AND ts<?" in plan, plan
    assert sum(batches) == 24 and max(batches) <= 3


def _old_day(eng):
    with eng.begin() as conn:
        sql = conn.exec_driver_sql
        sql("DROP TABLE traffic_day")
        sql("CREATE TABLE traffic_day (ts INTEGER, host TEXT, app TEXT, up INTEGER, down INTEGER, "
            "flows INTEGER, PRIMARY KEY (ts, host, app))")
        sql("CREATE INDEX ix_tday_host_ts ON traffic_day (host, ts)")
        sql("CREATE INDEX ix_tday_app_ts ON traffic_day (app, ts)")
        sql("INSERT INTO traffic_day VALUES (100, 'pc', 'web', 10, 20, 3)")


def _assert_day(eng, migrated):
    insp = inspect(eng)
    assert not insp.has_table("traffic_day__pre070")
    assert {i["name"] for i in insp.get_indexes("traffic_day")} == {"ix_tday_host_ts", "ix_tday_app_ts"}
    row = (100, "pc", "web", 10, 20, 3)
    with eng.connect() as conn:
        assert conn.exec_driver_sql("SELECT * FROM traffic_day").all() == [(("default",) if migrated else ()) + row]


@pytest.mark.parametrize("step", ["ALTER TABLE", "CREATE TABLE", "INSERT INTO", "exit"])
def test_sqlite_rebuild_atomic(storage, step):
    _old_day(storage)
    if step == "exit":
        # 不走异常清理路径，模拟进程在复制后被杀。
        proc = subprocess.run([sys.executable, "-c", """
import os, sys
from sqlalchemy import event
from app import database, migrate_sites
eng = database._make_engine(sys.argv[1])
@event.listens_for(eng, "after_cursor_execute")
def kill(conn, cur, stmt, *args):
    if stmt.lstrip().upper().startswith("INSERT INTO") and "traffic_day" in stmt:
        os._exit(71)
migrate_sites.migrate(eng, database.Base.metadata)
""", str(storage.url)], cwd=Path(__file__).resolve().parents[1], timeout=30)
        assert proc.returncode == 71
    else:
        def interrupt(conn, cur, stmt, *args):
            if stmt.lstrip().upper().startswith(step) and "traffic_day" in stmt:
                raise RuntimeError("interrupted")

        event.listen(storage, "after_cursor_execute", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            migrate_sites.migrate(storage, Base.metadata)
        event.remove(storage, "after_cursor_execute", interrupt)
    storage.dispose()
    _assert_day(storage, False)
    Base.metadata.create_all(storage)
    assert migrate_sites.migrate(storage, Base.metadata)
    _assert_day(storage, True)


@pytest.mark.parametrize("state", ["missing", "empty", "connect"])
def test_sqlite_recover_renamed(storage, state, monkeypatch, capsys):
    _old_day(storage)
    with storage.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_tday_host_ts")
        conn.exec_driver_sql("DROP INDEX ix_tday_app_ts")
        conn.exec_driver_sql("ALTER TABLE traffic_day RENAME TO traffic_day__pre070")
        if state == "empty":
            Base.metadata.tables["traffic_day"].create(conn)
            conn.exec_driver_sql("DROP INDEX ix_tday_host_ts")
    capsys.readouterr()
    if state == "connect":
        monkeypatch.setattr(database, "engine", None)
        monkeypatch.setattr(database, "SessionLocal", None)
        monkeypatch.setattr(database, "_ready_hooks", [])
        try:
            database.connect(str(storage.url))
            _assert_day(database.engine, True)
        finally:
            database.reset_engine()
    else:
        assert migrate_sites.migrate(storage, Base.metadata)
    assert any("traffic_day" in line and "1 行" in line for line in capsys.readouterr().out.splitlines())
    assert not migrate_sites.migrate(storage, Base.metadata)
    _assert_day(storage, True)


def test_sqlite_init_retry(storage, monkeypatch):
    _old_day(storage)
    monkeypatch.setattr(database, "engine", storage)
    attempts = []

    @event.listens_for(storage, "before_cursor_execute")
    def fail_once(conn, cur, stmt, *args):
        if stmt.startswith("INSERT INTO") and "traffic_day" in stmt:
            attempts.append(stmt)
            if len(attempts) == 1:
                raise RuntimeError("interrupted")

    database.init_db(retries=2, delay=0)
    assert len(attempts) == 2
    _assert_day(storage, True)


def test_sqlite_resume_merge_atomic(storage):
    _old_day(storage)
    with storage.begin() as conn:
        sql = conn.exec_driver_sql
        sql("DROP INDEX ix_tday_host_ts")
        sql("DROP INDEX ix_tday_app_ts")
        sql("ALTER TABLE traffic_day RENAME TO traffic_day__pre070")
        Base.metadata.tables["traffic_day"].create(conn)
        sql("INSERT INTO traffic_day VALUES ('default',100,'pc','web',1,2,4), ('b',100,'pc','web',5,6,7)")
        sql("INSERT INTO traffic_day__pre070 VALUES (200,'pc','web',8,9,1)")

    def interrupt(conn, cur, stmt, *args):
        if stmt.lstrip().upper().startswith("DROP TABLE") and "traffic_day__pre070" in stmt:
            raise RuntimeError("interrupted")

    event.listen(storage, "after_cursor_execute", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        migrate_sites.migrate(storage, Base.metadata)
    event.remove(storage, "after_cursor_execute", interrupt)
    with storage.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM traffic_day__pre070").scalar() == 2
        assert conn.exec_driver_sql("SELECT up FROM traffic_day WHERE site='default'").all() == [(1,)]
    assert migrate_sites.migrate(storage, Base.metadata)
    assert not migrate_sites.migrate(storage, Base.metadata)
    assert not inspect(storage).has_table("traffic_day__pre070")
    with storage.connect() as conn:
        assert conn.exec_driver_sql("SELECT site,ts,up,down,flows FROM traffic_day ORDER BY site,ts").all() == [
            ("b", 100, 5, 6, 7), ("default", 100, 11, 22, 7), ("default", 200, 8, 9, 1)]


def test_sqlite_recover_conflicts(storage):
    with storage.begin() as conn:
        sql = conn.exec_driver_sql
        sql("CREATE TABLE traffic_hour__pre070 AS SELECT 1 ts,'h' host,'x' app,5 up,9 obsolete")
        sql("CREATE TABLE unmatched_day__pre070 AS SELECT 1 ts,'h' host,6 proto,80 port,'idc' kind,"
            "'x' app,1 up,2 down,3 flows")
        sql("INSERT INTO unmatched_day VALUES ('default',1,'h',6,80,'idc','x',4,5,6)")
        sql("CREATE TABLE host_domain_day__pre070 (ts,host,domain,app,base,bytes)")
        sql("INSERT INTO host_domain_day__pre070 VALUES (1,'h','a','old','a',2),(1,'h','b','old','b',3)")
        sql("INSERT INTO host_domain_day VALUES ('default',1,'h','a','new',NULL,7),('default',1,'h','b','','c',8)")
        sql("CREATE TABLE hosts__pre070 (key,ip,first_seen,last_seen,alias,dtype)")
        sql("INSERT INTO hosts__pre070 VALUES ('a','old',1,2,'old','pc'),('b','old',3,7,'old','pc'),"
            "('c','old',NULL,NULL,'old','pc')")
        sql("INSERT INTO hosts (key,ip,first_seen,last_seen,alias,dtype) VALUES "
            "('a','new',3,4,'',NULL),('b','new',2,5,'new','tv'),('c','new',2,NULL,'new','tv')")
        sql("CREATE TABLE host_names__pre070 AS SELECT 'ip' kind,'a' value,'old' name")
        sql("INSERT INTO host_names (kind,value,name) VALUES ('ip','a','new')")
        sql("CREATE TABLE person_devices__pre070 AS SELECT 'a' host,1 person_id")
        sql("INSERT INTO person_devices (host,person_id) VALUES ('a',2)")
    assert migrate_sites.migrate(storage, Base.metadata)
    assert not migrate_sites.migrate(storage, Base.metadata)
    assert not any(t.endswith("__pre070") for t in inspect(storage).get_table_names())
    with storage.connect() as conn:
        sql = conn.exec_driver_sql
        assert sql("SELECT site,up,down,flows FROM traffic_hour").one() == ("default", 5, 0, 0)
        assert sql("SELECT up,down,flows FROM unmatched_day").one() == (5, 7, 9)
        assert sql("SELECT app,base,bytes FROM host_domain_day ORDER BY domain").all() == [
            ("new", "a", 9), ("old", "c", 11)]
        assert sql("SELECT ip,first_seen,last_seen,alias,dtype FROM hosts ORDER BY key").all() == [
            ("new", 1, 4, "old", "pc"), ("old", 2, 7, "new", "tv"), ("new", 2, None, "new", "tv")]
        assert sql("SELECT name FROM host_names").scalar() == "new"
        assert sql("SELECT person_id FROM person_devices").scalar() == 2


@pytest.mark.parametrize("ambiguous", [False, True])
def test_sqlite_recover_departments(storage, ambiguous, capsys):
    with storage.begin() as conn:
        sql = conn.exec_driver_sql
        sql("CREATE TABLE departments__pre070 (id INTEGER PRIMARY KEY, name TEXT UNIQUE)")
        sql("CREATE INDEX ix_old_dept ON departments__pre070(name)")
        sql("INSERT INTO departments__pre070 VALUES (1,'team')")
        sql("INSERT INTO departments (id,name) VALUES (2,'team')")
        sql("INSERT INTO people (name,dept_id) VALUES ('person',1)")
        sql("INSERT INTO people (site,name,dept_id) VALUES ('office','another',1)")
        sql("INSERT INTO audit_rules (name,enabled,kind,hosts,notify,site) VALUES "
            "('r',1,'app','dept:1,dept:10',1,'default')")
        if ambiguous:
            sql("INSERT INTO departments (id,name) VALUES (1,'other')")
    if ambiguous:
        assert not migrate_sites.migrate(storage, Base.metadata)
        assert "departments__pre070" in capsys.readouterr().out
        assert inspect(storage).has_index("departments__pre070", "ix_old_dept")
        with storage.connect() as conn:
            assert conn.exec_driver_sql("SELECT * FROM departments__pre070").all() == [(1, "team")]
            assert conn.exec_driver_sql("SELECT dept_id FROM people").scalar() == 1
            assert conn.exec_driver_sql("SELECT name FROM departments WHERE id=1").scalar() == "other"
    else:
        assert migrate_sites.migrate(storage, Base.metadata)
        assert not inspect(storage).has_table("departments__pre070")
        with storage.connect() as conn:
            assert conn.exec_driver_sql("SELECT id,name FROM departments").all() == [(2, "team")]
            assert conn.exec_driver_sql("SELECT dept_id FROM people ORDER BY site").all() == [(2,), (1,)]
            assert conn.exec_driver_sql("SELECT hosts FROM audit_rules").scalar() == "dept:2,dept:10"
