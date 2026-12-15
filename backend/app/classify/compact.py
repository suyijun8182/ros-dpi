"""只读识别索引。按高位分桶，逐桶去重、排序，避免全量 Python 整数列表。"""
import hashlib
import ipaddress
import socket
import sys
from array import array
from bisect import bisect_left
from struct import Struct


def domain_key(name: str) -> int:
    return int.from_bytes(hashlib.blake2b(name.encode(), digest_size=8).digest(), "little")


def ipv4_key(ip: str) -> int | None:
    # 部分平台的 inet_pton 接受前导零，不能让这种写法命中规范地址。
    if ip.startswith("0") or ".0" in ip:
        try:
            return int(ipaddress.IPv4Address(ip))
        except ValueError:
            return None
    try:
        return int.from_bytes(socket.inet_pton(socket.AF_INET, ip), "big")
    except (OSError, ValueError):
        return None


class Index:
    def __init__(self, code="Q"):
        self.keys = array(code)
        self.vals = array("H")
        self.apps = []
        self.offsets = array("I")
        self.shift = self.keys.itemsize * 8 - 14

    def __len__(self):
        return len(self.keys)

    def find(self, key, default=None):
        keys = self.keys
        offsets = self.offsets
        if offsets:
            bucket = key >> self.shift
            i = bisect_left(keys, key, offsets[bucket], offsets[bucket + 1])
        else:
            i = bisect_left(keys, key)
        return self.apps[self.vals[i]] if i < len(keys) and keys[i] == key else default

    def memory_bytes(self):
        return (sys.getsizeof(self.keys) + sys.getsizeof(self.vals) + sys.getsizeof(self.apps)
                + sys.getsizeof(self.offsets) + sum(map(sys.getsizeof, self.apps)))


class _Mapping:
    def __getitem__(self, key):
        missing = object()
        value = self.get(key, missing)
        if value is missing:
            raise KeyError(key)
        return value

    def __contains__(self, key):
        missing = object()
        return self.get(key, missing) is not missing

    def __eq__(self, other):
        if isinstance(other, dict):
            return len(self) == len(other) and all(self.get(k, self) == v for k, v in other.items())
        return NotImplemented


class Domains(Index, _Mapping):
    def get(self, name, default=None):
        return self.find(domain_key(name), default)


class DomainSet:
    """纯集合不需要应用下标。"""
    def __init__(self, names=()):
        self.keys = array("Q")
        buckets = [array("Q") for _ in range(256)]
        for name in names:
            k = domain_key(name)
            buckets[k >> 56].append(k)
        for bucket in buckets:
            self.keys.extend(sorted(set(bucket)))
            del bucket[:]

    def __len__(self):
        return len(self.keys)

    def __contains__(self, name):
        k = domain_key(name)
        i = bisect_left(self.keys, k)
        return i < len(self.keys) and self.keys[i] == k

    def memory_bytes(self):
        return sys.getsizeof(self.keys)


class Builder:
    def __init__(self, code="Q", *, first=False):
        self.code = code
        self.first = first
        self.record = Struct("=" + code + "H")
        self.shift = 8 * (array(code).itemsize - 1)
        self.buckets = [bytearray() for _ in range(256)]
        self.apps = {}

    def app_id(self, app):
        i = self.apps.setdefault(app, len(self.apps))
        if i > 65535:
            raise OverflowError("应用索引超过 65536 项")
        return i

    def add(self, key, i):
        self.buckets[key >> self.shift].extend(self.record.pack(key, i))

    def __setitem__(self, name, app):
        self.add(domain_key(name), self.app_id(app))

    def _flush(self, table, bucket, shift):
        # 连续地址可能集中在同一桶，继续按下一字节拆分。
        if shift and len(bucket) > self.record.size * 8192:
            shift -= 8
            parts = {}
            for k, v in self.record.iter_unpack(bucket):
                n = (k >> shift) & 255
                if n not in parts:
                    parts[n] = bytearray()
                parts[n].extend(self.record.pack(k, v))
            bucket.clear()
            for n in sorted(parts):
                self._flush(table, parts.pop(n), shift)
            return
        pairs = self.record.iter_unpack(bucket)
        if self.first:
            unique = {}
            for k, v in pairs:
                unique.setdefault(k, v)
        else:
            unique = dict(pairs)
        keys = sorted(unique)
        table.keys.extend(keys)
        table.vals.extend(map(unique.__getitem__, keys))

    def finish(self, cls=Domains):
        table = cls(self.code)
        table.apps = list(self.apps)
        for bucket in self.buckets:
            if bucket:
                self._flush(table, bucket, self.shift)
                bucket.clear()
        # 大表用高 14 位缩小二分区间。
        if len(table) >= 32768:
            table.offsets = array("I", (bisect_left(table.keys, i << table.shift) for i in range((1 << 14) + 1)))
        return table


def _prefix(ip, addr=None):
    if ip.endswith("/64"):
        try:
            if addr is None:
                addr = ipaddress.IPv6Address(ip[:-3])
        except ValueError:
            return None
        if not (int(addr) & 0xffffffffffffffff) and not addr.scope_id and str(addr) == ip[:-3]:
            return int(addr) >> 64
    return None


class IPs(_Mapping):
    def __init__(self, v4=None, v6=None, extra=None):
        self.v4 = v4 if v4 is not None else Index("I")
        self.v6 = v6 if v6 is not None else Index()
        self.extra = extra if extra is not None else {}

    def __len__(self):
        return len(self.v4) + len(self.v6) + len(self.extra)

    def get(self, ip, default=None):
        if not isinstance(ip, str):
            return self.extra.get(ip, default)
        if ":" in ip:
            key = _prefix(ip)
            if key is not None:
                return self.v6.find(key, default)
        else:
            key = ipv4_key(ip)
            if key is not None:
                return self.v4.find(key, default)
        return self.extra.get(ip, default)

    def memory_bytes(self):
        from app.memory import estimate_cache_bytes
        return self.v4.memory_bytes() + self.v6.memory_bytes() + estimate_cache_bytes(self.extra)


class IPBuilder:
    def __init__(self):
        self.v4, self.v6 = Builder("I"), Builder()
        # 非规范前缀、未带 /64 的社区 IPv6 条目只按原字符串匹配。
        self.extra = {}

    def add(self, ip, app, addr=None):
        if ":" in ip:
            key = _prefix(ip, addr)
            if key is not None:
                self.v6.add(key, self.v6.app_id(app))
                return
        else:
            key = int(addr) if addr is not None and not ip.endswith("/64") else ipv4_key(ip)
            if key is not None:
                self.v4.add(key, self.v4.app_id(app))
                return
        self.extra[ip] = app

    def finish(self):
        return IPs(self.v4.finish(Index), self.v6.finish(Index), self.extra)
