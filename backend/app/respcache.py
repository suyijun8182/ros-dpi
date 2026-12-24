"""重查询的短时缓存：低配机器上同一份统计算一次要几秒，换页、多人同时看、定时刷新时不必反复重算。

- 有效期跟着耗时走（算了多久就留 20 倍时间，有上限），算得快的不缓存，数据保持实时；
- 同一份数据同时只算一次，后来的请求等结果；
- 任何修改类请求（改名、归类、改设置）处理完就整个清空，见 main.py 的 ClearCacheOnWrite。
"""
import json
import threading
import time
from collections import OrderedDict

from fastapi import Response
from fastapi.encoders import jsonable_encoder

MIN_COST = 0.2            # 秒；比这快的不缓存
FACTOR = 20
MAX_BYTES = 6 * 1024 * 1024
_store: OrderedDict = OrderedDict()   # key -> (过期时间, 值, 大小)
_size = 0
_gen = 0
_lock = threading.Lock()
_building = [threading.Lock() for _ in range(32)]


def clear():
    global _gen, _size
    with _lock:
        _gen += 1         # 正在算的旧结果不再写回
        _store.clear()
        _size = 0


def _hit(key):
    with _lock:
        v = _store.get(key)
        if v and v[0] > time.monotonic():
            _store.move_to_end(key)
            return v
    return None


def _put(key, value, ttl, gen):
    global _size
    size = len(value) if isinstance(value, bytes) else 64
    with _lock:
        if gen != _gen or size > MAX_BYTES:
            return
        old = _store.pop(key, None)
        _size += size - (old[2] if old else 0)
        _store[key] = (time.monotonic() + ttl, value, size)
        while _size > MAX_BYTES:
            _size -= _store.popitem(last=False)[1][2]


def get(key: tuple, build, max_ttl: float = 300):
    """build() 里不能再调用 get（会互相等待）"""
    v = _hit(key)
    if v:
        return v[1]
    with _building[hash(key) % len(_building)]:
        v = _hit(key)
        if v:
            return v[1]
        gen, t0 = _gen, time.monotonic()
        value = build()
        cost = time.monotonic() - t0
        if cost >= MIN_COST:
            _put(key, value, min(max_ttl, cost * FACTOR), gen)
        return value


def dumps(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=jsonable_encoder).encode()


def json_response(data) -> Response:
    """数据本来就是普通 dict / list：跳过 FastAPI 逐个字段的转换，大列表能省一半以上时间"""
    return Response(dumps(data), media_type="application/json")


def cached_json(key: tuple, build, max_ttl: float = 300) -> Response:
    return Response(get(key, lambda: dumps(build()), max_ttl), media_type="application/json")


class ClearCacheOnWrite:
    """ASGI 中间件：修改类请求处理完后清空缓存"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        finally:
            if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                clear()
