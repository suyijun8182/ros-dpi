"""IP → 域名 映射表（从嗅探到的 DNS 响应建立）。

DNS TTL 往往只有几十秒，但连接会持续很久，所以保留时间取 max(TTL, MIN_KEEP)。
同一个 CDN IP 可能对应多个域名，这里保留最近一次的结果。
"""
import socket
import sys
import threading
import time
from collections import OrderedDict
from itertools import islice

from app.config import cache_entry_limit
from app.memory import estimate_cache_bytes

MIN_KEEP = 6 * 3600
MAX_KEEP = 48 * 3600
MAX_ENTRIES = 300_000


def _compact(d: OrderedDict) -> OrderedDict:
    """pop/del leave the hash table allocated; rebuild only when clearly sparse.

    A compact OrderedDict on 64-bit CPython uses roughly 75-120 bytes/key.
    The generous threshold avoids copying normally occupied tables on every purge.
    Call while holding the owner's lock; rebuilding preserves update/eviction order.
    """
    if not d:
        d.clear()
    elif d.__sizeof__() > max(4096, len(d) * 256):
        return OrderedDict(d.items())
    return d



# 只认这个链里能说明应用身份的 CNAME：x.unknown.com → api.vendor.com → e1.akamaiedge.net 时，
# 最后一跳是 CDN，中间的 api.vendor.com 才认得出是谁。


def pick_cname(cnames: list[str], matcher=None) -> str | None:
    """CNAME 链里第一个能被识别规则认出的名字；都认不出时用最后一跳（CDN 名字也能归到 CDN 类）"""
    if not cnames:
        return None
    if matcher is not None:
        for c in cnames:
            try:
                if matcher(c):
                    return c
            except Exception:  # noqa: BLE001
                break
    return cnames[-1]

class DnsMap:
    def __init__(self, max_entries: int = MAX_ENTRIES, matcher=None):
        self.matcher = matcher
        self._d: OrderedDict[str, tuple[str, str | None, int]] = OrderedDict()
        # 写入方有事件循环线程（嗅探）和调度线程（MosDNS / AdGuard），遍历方有 API 线程池和清理任务：
        # 不加锁时遍历中途被插入会抛 “OrderedDict mutated during iteration”
        self._lock = threading.Lock()
        self.max_entries = max_entries
        self.answers = 0
        self.dirty: dict[str, tuple[str, str | None, int]] = {}

    def add(self, qname: str, ips: list[tuple[str, int]], cnames: list[str], now: float | None = None):
        now = int(now or time.time())
        if not qname or len(qname) > 253:
            return
        cname = pick_cname(cnames, self.matcher)
        with self._lock:
            self.answers += 1
            for ip, ttl in ips:
                exp = now + min(max(ttl, MIN_KEEP), MAX_KEEP)
                val = (qname, cname, exp)
                self._d[ip] = val
                self._d.move_to_end(ip)
                self.dirty[ip] = val
            while len(self._d) > self.max_entries:
                self._d.popitem(last=False)
        return cname

    def lookup(self, ip: str) -> tuple[str, str | None] | None:
        # 过期条目也照常返回（比没有强），由 purge 定期清理
        v = self._d.get(ip)
        return (v[0], v[1]) if v else None

    def name_index(self) -> dict[str, str]:
        """域名 -> 最近解析到的一个 IP（访问目标排行给域名查国家用）"""
        with self._lock:
            items = list(self._d.items())
        return {v[0]: ip for ip, v in items}

    def load(self, rows):
        rows = iter(rows)
        # Fetch streaming database pages outside the collector's lock.
        while chunk := list(islice(rows, 1000)):
            with self._lock:
                for ip, name, cname, exp in chunk:
                    self._d[ip] = (name, cname, exp)
                    self._d.move_to_end(ip)
                    while len(self._d) > self.max_entries:
                        self._d.popitem(last=False)

    def purge(self, now: float | None = None) -> int:
        now = now or time.time()
        with self._lock:
            dead = [ip for ip, v in self._d.items() if v[2] < now]
            for ip in dead:
                del self._d[ip]
            self._d = _compact(self._d)
        return len(dead)

    def take_dirty(self) -> dict:
        with self._lock:
            d, self.dirty = self.dirty, {}
        return d

    def __len__(self):
        return len(self._d)

    def memory_counts(self) -> dict:
        with self._lock:
            return {"dns": len(self._d), "dns_dirty": len(self.dirty)}

    def memory_bytes(self) -> dict:
        with self._lock:
            return {"dns": estimate_cache_bytes(self._d), "dns_dirty": estimate_cache_bytes(self.dirty)}


def _address_key(ip: str) -> bytes | str:
    """Packed IP, with the original text kept for scoped or nonstandard addresses."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        return socket.inet_pton(family, ip)
    except OSError:
        return ip


class ConnNames:
    """更精确的 域名 对应关系（只在内存里，重启后由新的握手 / DNS 查询重新建立）：

    - conn：(终端 IP, 终端端口, 远端 IP) → SNI，就是这条连接本身访问的域名，最准；
    - pair：(终端 IP, 远端 IP) → 这台终端最近一次对该 IP 解析 / 握手用的域名。

    同一个 CDN IP 往往同时服务很多网站，全网共用的 IP→域名 表只能记住最后一个；
    按连接 / 按终端记录可以避免张冠李戴。
    """

    CONN_KEEP = 6 * 3600
    PAIR_KEEP = 12 * 3600

    def __init__(self, max_conn: int | None = None, max_pair: int | None = None):
        self._lock = threading.RLock()
        self.conn: OrderedDict[tuple, tuple[str, str | None, int]] = OrderedDict()
        self.pair: OrderedDict[tuple, tuple[str, str | None, int]] = OrderedDict()
        self.max_conn = cache_entry_limit(64) if max_conn is None else max_conn
        self.max_pair = cache_entry_limit(106) if max_pair is None else max_pair
        self.hits = self.misses = 0

    def _put(self, d: OrderedDict, key, val, cap: int):
        with self._lock:
            d[key] = val
            d.move_to_end(key)
            while len(d) > cap:
                d.popitem(last=False)

    def add_conn(self, client: str, cport: int, server: str, name: str, now: float | None = None):
        now = int(now or time.time())
        client_key, server_key = _address_key(client), _address_key(server)
        value = (sys.intern(name), None, now)
        with self._lock:
            self._put(self.conn, (client_key, cport, server_key), value, self.max_conn)
            self._put(self.pair, (client_key, server_key), value, self.max_pair)

    def add_conn_only(self, client: str, cport: int, server: str, name: str, now: float | None = None):
        now = int(now or time.time())
        with self._lock:
            self._put(self.conn, (_address_key(client), cport, _address_key(server)),
                      (sys.intern(name), None, now), self.max_conn)

    def add_pair(self, client: str, server: str, name: str, cname: str | None, now: float | None = None):
        now = int(now or time.time())
        with self._lock:
            self._put(self.pair, (_address_key(client), _address_key(server)),
                      (sys.intern(name), sys.intern(cname) if cname is not None else None, now), self.max_pair)

    def lookup(self, client: str, cport: int, server: str) -> tuple[str, str | None, str] | None:
        """返回 (域名, CNAME, 来源 conn|pair)"""
        client_key, server_key = _address_key(client), _address_key(server)
        with self._lock:
            v = self.conn.get((client_key, cport, server_key))
            if v:
                self.hits += 1
                return v[0], v[1], "conn"
            v = self.pair.get((client_key, server_key))
            if v:
                self.hits += 1
                return v[0], v[1], "pair"
            self.misses += 1
            return None

    def purge(self, now: float | None = None):
        now = now or time.time()
        with self._lock:
            for attr, keep in (("conn", self.CONN_KEEP), ("pair", self.PAIR_KEEP)):
                d = getattr(self, attr)
                # 按插入/更新顺序排列，从最旧的开始删
                while d and now - next(iter(d.values()))[2] > keep:
                    d.popitem(last=False)
                setattr(self, attr, _compact(d))

    def memory_counts(self) -> dict:
        with self._lock:
            return {"conn_names": len(self.conn), "pair_names": len(self.pair),
                    "conn_names_hits": self.hits, "conn_names_misses": self.misses}

    def memory_bytes(self) -> dict:
        with self._lock:
            return {"conn_names": estimate_cache_bytes(self.conn), "pair_names": estimate_cache_bytes(self.pair)}
