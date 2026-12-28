"""在 MySQL 上复用 IP 版本统计和自定义监控的落库、重试、上限、详情和清理测试。"""
import os
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from app import database, people, respcache
from app.engine import Engine
from app.sites import registry

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_v0815_ipver_monitors import (  # noqa: E402, F401
    client,
    test_cleanup,
    test_deleted_before_flush,
    test_detail_limits,
    test_peer_limit,
    test_retry,
)


@pytest.fixture
def eng(monkeypatch):
    name = "rosdpi_monitors_" + uuid.uuid4().hex
    url = URL.create("mysql+pymysql", username="root", password=os.environ.get("MYSQL_ROOT_PASSWORD", ""),
                     host=os.environ["MYSQL_HOST"], port=int(os.environ.get("MYSQL_PORT", 3306)),
                     query={"charset": "utf8mb4"})
    server = create_engine(url)
    with server.begin() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    bind = database._make_engine(url.set(database=name).render_as_string(hide_password=False))
    try:
        database.Base.metadata.create_all(bind)
        monkeypatch.setattr(database, "engine", bind)
        monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind, autoflush=False, expire_on_commit=False))
        engines = {k: Engine(k) for k in ("m1", "m2")}
        monkeypatch.setattr(registry, "engines", engines)
        monkeypatch.setattr(registry, "info", {k: {"name": k} for k in engines})
        monkeypatch.setattr(registry, "awaiting_db", False)
        yield engines["m1"]
    finally:
        bind.dispose()
        with server.begin() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
        server.dispose()
        people.forget()
        respcache.clear()
