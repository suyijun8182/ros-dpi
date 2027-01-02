"""真实 MySQL 上的安装向导测试。需要环境变量 MYSQL_HOST / MYSQL_PORT / MYSQL_ROOT_PASSWORD（CI 中由 mysql 服务提供）。"""
import os
import sys
import tempfile

import pytest

_tmp = tempfile.mkdtemp(prefix="rosdpi-mysql-")
os.environ["DATA_DIR"] = _tmp
os.environ["DATABASE_URL"] = ""          # 走安装向导
os.environ["LAN_CIDRS"] = "192.168.88.0/24,2408:8000:1:2::/64"  # 与 tests/conftest.py 一致
os.environ["IPFIX_PORT"] = "0"
os.environ["TZSP_PORT"] = "0"
os.environ["ROS_URL"] = ""
os.environ["ADMIN_PASSWORD"] = ""
os.environ["ROSDPI_NO_JOBS"] = "1"  # API / 迁移测试不运行后台调度
for _k in ("BM7_DB", "HAGEZI_DB", "UT1_DB", "ASN_DB", "OUI_DB", "CHINA_DB", "IPLIST_DB", "SHARE_ENABLED"):
    # lifespan 还会启动下载任务；全部关闭，避免数据库测试受外网超时影响。
    os.environ[_k] = "false"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if not os.environ.get("MYSQL_HOST"):
    pytest.skip("未设置 MYSQL_HOST，跳过 MySQL 测试", allow_module_level=True)
