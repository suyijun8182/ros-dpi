"""IP → ASN（自治系统，即 IP 段属于哪家公司 / 运营商）与国家。

数据来自 iptoasn.com 的 ip2asn-combined.tsv.gz（公有领域 PDDL v1.0，每小时更新）。
不打包进镜像：容器运行时下载到数据目录，每天更新一次；下载失败时继续用已有的文件，没有文件就不启用。

用途：没有域名可查的流量（加密 DNS、直连 IP、隧道），至少能按 IP 归属认出是哪家公司（腾讯、阿里、苹果、Netflix……），
以及在实时连接 / 访问目标里显示远端 IP 的归属和国家。
"""
import gzip
import hashlib
import ipaddress
import os
import socket
import threading
import time
from array import array
from bisect import bisect_right

import httpx

URL = "https://iptoasn.com/data/ip2asn-combined.tsv.gz"
MAX_AGE = 86400


def _packed_ip(value: str) -> bytes:
    if ":" in value:
        # Some inet_pton implementations accept noncanonical embedded IPv4.
        # ipaddress also accepts scoped IPv6 addresses in legacy files.
        if "." in value or "%" in value:
            return ipaddress.IPv6Address(value).packed
        family = socket.AF_INET6
    else:
        family = socket.AF_INET
    try:
        return socket.inet_pton(family, value)
    except (OSError, ValueError):
        return ipaddress.ip_address(value).packed


class AsnDb:
    def __init__(self):
        self.lock = threading.Lock()
        self._file_lock = threading.RLock()
        self._loaded_file = None
        self._v4 = (array("I"), array("I"), array("I"), [])  # starts, ends, ASN, 国家
        self._v6 = (bytearray(), bytearray(), array("I"), [])  # 每个 IPv6 地址占 16 字节
        self.names: dict[int, str] = {}
        self.rows = 0
        self.updated = 0
        self.error = ""
        self._cache: dict[str, tuple | None] = {}

    @staticmethod
    def path() -> str:
        return os.path.join(os.environ.get("DATA_DIR", "data"), "ip2asn-combined.tsv.gz")

    @staticmethod
    def _signature(path: str):
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            return None
        return os.path.abspath(path), stat.st_ino, stat.st_size, stat.st_mtime_ns

    def load(self, path: str | None = None) -> bool:
        path = path or self.path()
        with self._file_lock:
            signature = self._signature(path)
            if signature is None:
                return False
            if signature != self._loaded_file:
                self._load(path, signature)
            return True

    def _load(self, path: str, signature) -> None:
        v4 = (array("I"), array("I"), array("I"), [])
        v6 = (bytearray(), bytearray(), array("I"), [])
        names: dict[int, str] = {}
        labels: dict[str, str] = {}
        countries: dict[str, str] = {}
        n = 0
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                p = line.rstrip("\n").split("\t", 5)
                if len(p) < 5:
                    continue
                asn = int(p[2]) if p[2].isdigit() else 0
                if asn == 0:  # 未分配 / 未通告的地址段
                    continue
                try:
                    start, end = _packed_ip(p[0]), _packed_ip(p[1])
                except ValueError:
                    continue
                if len(start) == 4:
                    t = v4
                    t[0].append(int.from_bytes(start, "big"))
                    # A wider end in a legacy mixed-family row covers up to the IPv4 limit.
                    t[1].append(min(int.from_bytes(end, "big"), 0xFFFFFFFF))
                else:
                    t = v6
                    t[0].extend(start)
                    t[1].extend(end.rjust(16, b"\0"))
                t[2].append(asn)
                t[3].append(countries.setdefault(p[3], p[3]))
                if asn not in names:
                    names[asn] = labels.setdefault(p[4], p[4])
                n += 1
        with self.lock:
            self._v4, self._v6, self.names, self.rows = v4, v6, names, n
            self._loaded_file = signature
            self.updated = signature[-1] // 1_000_000_000
            self._cache = {}
            self.version = getattr(self, "version", 0) + 1   # 分类结果缓存按它失效（加载前缓存的都是没有 ASN 的结论）

    def lookup(self, ip: str) -> tuple[int, str, str] | None:
        """返回 (ASN, 国家代码, 名称)；查不到返回 None"""
        # Keep the index, names and memoized results from the same load.
        with self.lock:
            if not self.rows:
                return None
            v4, v6, names, cache = self._v4, self._v6, self.names, self._cache
        hit = cache.get(ip, False)
        if hit is not False:
            return hit
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return None
        if a.version == 4:
            starts, ends, numbers, countries = v4
            x = int(a)
            i = bisect_right(starts, x) - 1
            matched = i >= 0 and x <= ends[i]
        else:
            starts, ends, numbers, countries = v6
            packed = a.packed
            i = bisect_right(range(len(numbers)), packed, key=lambda j: starts[j * 16:(j + 1) * 16]) - 1
            matched = i >= 0 and packed <= ends[i * 16:(i + 1) * 16]
        res = None
        if matched:
            asn = numbers[i]
            res = (asn, countries[i], names.get(asn, ""))
        if len(cache) > 200_000:
            cache.clear()
        cache[ip] = res
        return res

    @staticmethod
    def _digest(path: str) -> bytes:
        with gzip.open(path, "rb") as f:
            digest = hashlib.sha256()
            for chunk in iter(lambda: f.read(1 << 18), b""):
                digest.update(chunk)
            return digest.digest()

    def update(self, force: bool = False) -> bool:
        """文件超过一天就重新下载（先写临时文件，成功后替换）。返回是否有新数据。"""
        with self._file_lock:
            return self._update(force)

    def _update(self, force: bool) -> bool:
        path = self.path()
        signature = self._signature(path)
        if not force and signature and time.time() - signature[-1] / 1_000_000_000 < MAX_AGE:
            self.load(path)
            return False
        tmp = path + ".part"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with httpx.stream("GET", URL, timeout=120, follow_redirects=True) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 16):
                        f.write(chunk)
            downloaded = self._digest(tmp)  # 校验完整 gzip，忽略压缩包头部的时间等字段
            try:
                previous = self._digest(path)
            except (OSError, EOFError):
                previous = None
            if downloaded == previous:
                os.remove(tmp)
                os.utime(path, None)
                if signature == self._loaded_file:
                    self._loaded_file = self._signature(path)
                    self.updated = self._loaded_file[-1] // 1_000_000_000
                else:
                    self.load(path)
                self.error = ""
                return False
            os.replace(tmp, path)
            self.error = ""
        except Exception as e:  # noqa: BLE001  没有外网时保留旧数据
            self.error = f"{type(e).__name__}: {str(e)[:160]}"
            if os.path.exists(tmp):
                os.remove(tmp)
            if self._loaded_file is None:
                self.load(path)
            return False
        return self.load(path)

    def status(self) -> dict:
        return {"rows": self.rows, "updated": self.updated, "error": self.error, "asns": len(self.names)}


asndb = AsnDb()
