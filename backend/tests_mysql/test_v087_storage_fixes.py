"""MySQL 按站点分批清理，单个时间桶超过一批。"""
import os
import uuid

from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app import engine
from app.models import TrafficMinute


def test_purge_by_site_mysql(monkeypatch):
    name = "rosdpi_purge_" + uuid.uuid4().hex
    url = URL.create("mysql+pymysql", username="root", password=os.environ.get("MYSQL_ROOT_PASSWORD", ""),
                     host=os.environ["MYSQL_HOST"], port=int(os.environ.get("MYSQL_PORT", 3306)))
    server = create_engine(url)
    eng = create_engine(url.set(database=name))
    with server.begin() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE `{name}`")
    try:
        monkeypatch.setattr(engine, "CLEANUP_BATCH", 3)
        monkeypatch.setattr(engine.time, "time", lambda: 86500)
        table = TrafficMinute.__table__
        table.create(eng)
        sizes = []

        @event.listens_for(eng, "after_cursor_execute")
        def count(conn, cur, stmt, *args):
            if stmt.startswith("DELETE"):
                sizes.append(cur.rowcount)

        with Session(eng) as db:
            db.execute(table.insert(), [dict(site=s, host=str(i), ts=99 if i < 7 else 100, app="web")
                                        for s in ("default", "orphan") for i in range(8)])
            db.commit()
            engine._purge(db, TrafficMinute, TrafficMinute.ts, 1)
            assert db.execute(select(table.c.site, table.c.ts).order_by(table.c.site)).all() == [
                ("default", 100), ("orphan", 100)]
            assert sizes == [3, 3, 1, 3, 3, 1]
    finally:
        eng.dispose()
        with server.begin() as conn:
            conn.exec_driver_sql(f"DROP DATABASE `{name}`")
        server.dispose()
