"""Real MySQL: streaming cursors, paged updates, and transaction rollback."""
import os
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from app import database

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import test_memory_retention as cases  # noqa: E402


@pytest.fixture
def mysql_engine(monkeypatch):
    name = "rosdpi_memory_" + uuid.uuid4().hex
    url = URL.create("mysql+pymysql", username="root", password=os.environ.get("MYSQL_ROOT_PASSWORD", ""),
                     host=os.environ["MYSQL_HOST"], port=int(os.environ.get("MYSQL_PORT", 3306)),
                     query={"charset": "utf8mb4"})
    server = create_engine(url)
    engine = None
    try:
        with server.begin() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        engine = create_engine(url.set(database=name))
        monkeypatch.setattr(database, "engine", engine)
        monkeypatch.setattr(cases, "create_engine", lambda _: engine)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        with server.begin() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
        server.dispose()


def test_learning_stream_on_mysql(mysql_engine, monkeypatch):
    cases.test_local_learning_keeps_ipv6_votes_and_top_limits(monkeypatch)


def test_reclass_pages_on_mysql(mysql_engine, monkeypatch):
    cases.test_reclass_pages_preserve_totals_filters_and_idempotence(monkeypatch)


def test_reclass_rollback_on_mysql(mysql_engine, monkeypatch):
    cases.test_reclass_failed_later_page_rolls_back_earlier_pages(monkeypatch)
