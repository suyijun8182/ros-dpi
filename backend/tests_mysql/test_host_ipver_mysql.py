"""在 MySQL 上复用每台终端 IPv4 / IPv6 统计的落库、重试、分块、趋势和清理测试。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_monitors_mysql import eng  # noqa: E402, F401
from test_v0817_host_ipver import (  # noqa: E402, F401
    client,
    test_batch_and_upsert,
    test_dual_stack_hosts,
    test_hosts_api,
    test_retention,
    test_retry,
    test_trend_and_sites,
)
