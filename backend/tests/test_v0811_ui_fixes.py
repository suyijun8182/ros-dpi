import json
import re
from pathlib import Path

from app.routers.requests import _record


def test_import_example_on_page_is_accepted():
    """请求日志导入页给出的示例和字段清单，必须就是后端接受的格式"""
    vue = (Path(__file__).parents[2] / "frontend/src/components/RequestLogs.vue").read_text(encoding="utf-8")
    fields = re.findall(r"'(\w+)'", re.search(r"const FIELDS = \[(.*?)\]", vue).group(1))
    body = re.search(r"JSON\.stringify\(\{(.*?)\}\)", vue, re.S).group(1).replace("Math.floor(Date.now() / 1000)", "1795881832")
    example = json.loads("{" + re.sub(r"(\w+): (?=['\d])", r'"\1": ', body).replace("'", '"') + "}")
    assert set(fields) == set(example)
    row = _record(example, "default", "nginx-office")
    assert row["url"] == "https://www.example.com/news/1.html" and row["client"] == "192.168.88.20"
    for key in fields:
        try:
            _record({k: v for k, v in example.items() if k != key}, "default", "nginx-office")
        except ValueError as exc:
            assert key in str(exc)
        else:
            raise AssertionError(key)
