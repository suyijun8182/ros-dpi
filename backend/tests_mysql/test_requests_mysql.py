"""在 MySQL 上复用请求日志 API 的隔离、去重和事务回滚测试。"""
import os
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from app import database

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_v070_api import (  # noqa: E402, F401
    two_sites,
    test_request_log_import_and_site_isolation,
    test_request_log_import_rolls_back_and_can_retry,
    test_request_log_ipv6_hostname_equivalence,
)


@pytest.fixture(scope="module", autouse=True)
def request_database():
    name = "rosdpi_requests_" + uuid.uuid4().hex
    url = URL.create("mysql+pymysql", username="root", password=os.environ.get("MYSQL_ROOT_PASSWORD", ""),
                     host=os.environ["MYSQL_HOST"], port=int(os.environ.get("MYSQL_PORT", 3306)),
                     query={"charset": "utf8mb4"})
    server = create_engine(url)
    try:
        with server.begin() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        database.connect(url.set(database=name).render_as_string(hide_password=False))
        yield
    finally:
        database.reset_engine()
        with server.begin() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
        server.dispose()
