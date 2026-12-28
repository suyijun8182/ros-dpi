"""自定义协议监控：保存前校验，加载时编译，采集和活动连接共用同一套匹配逻辑。"""
import ipaddress
import re
from dataclasses import dataclass
from functools import cached_property

from sqlalchemy import select

from app import database
from app.models import FlowMonitor

PORT_PROTOCOLS = {6, 17, 33, 132, 136}
MAX_MONITORS = 50
MAX_PEERS = 1000


def _parts(value, label, limit):
    if not isinstance(value, str):
        raise ValueError(f"{label}应为文本")
    if len(value.strip()) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符")
    return [s for s in re.split(r"[,，\s]+", value) if s]


def _ips(value, label):
    items = []
    for s in _parts(value, label, 1024):
        try:
            if "%" in s or ("/" in s and not s.partition("/")[2].isdigit()):
                raise ValueError
            items.append(str(ipaddress.ip_network(s, strict=False) if "/" in s else ipaddress.ip_address(s)))
        except ValueError:
            raise ValueError(f"{label}「{s}」不是有效的 IPv4、IPv6 地址或 CIDR 网段") from None
    return ",".join(dict.fromkeys(items))


def _ports(value, label):
    items = []
    for s in _parts(value, label, 255):
        if not re.fullmatch(r"[0-9]+(-[0-9]+)?", s):
            raise ValueError(f"{label}「{s}」格式错误，请填写单个端口或范围，如 80,8000-8100")
        a, _, b = s.partition("-")
        lo, hi = int(a), int(b or a)
        if not 1 <= lo <= hi <= 65535:
            raise ValueError(f"{label}「{s}」应在 1 到 65535 之间，起始端口不能大于结束端口")
        items.append(str(lo) if lo == hi else f"{lo}-{hi}")
    return ",".join(dict.fromkeys(items))


def normalize(data: dict) -> dict:
    name = data.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
        raise ValueError("监控名称应为 1 到 64 个字符")
    enabled = data.get("enabled", True)
    if type(enabled) not in (bool, int) or enabled not in (0, 1):
        raise ValueError("启用状态应为开启或关闭")
    proto = data.get("proto")
    if proto is not None and (type(proto) is not int or not 0 <= proto <= 255):
        raise ValueError("协议编号应为 0 到 255 的整数")
    src = _ips(data.get("src", ""), "源 IP")
    dst = _ips(data.get("dst", ""), "目的 IP")
    sport = _ports(data.get("sport", ""), "源端口")
    dport = _ports(data.get("dport", ""), "目的端口")
    if proto is None and not (src or dst or sport or dport):
        raise ValueError("请至少填写一个匹配条件")
    if (sport or dport) and proto is not None and proto not in PORT_PROTOCOLS:
        raise ValueError("填写端口时，协议只能选任意、TCP、UDP 或编号 33、132、136")
    return dict(name=name.strip(), enabled=int(enabled), proto=proto, src=src, sport=sport, dst=dst, dport=dport)


@dataclass
class Endpoint:
    ip: str
    port: int

    @cached_property
    def address(self):
        # 端口、协议先筛一遍，确实需要比对网段时才解析，同一端的地址供全部监控复用。
        try:
            return ipaddress.ip_address(self.ip)
        except ValueError:
            return None


def _ranges(text):
    for s in text.split(",") if text else ():
        a, _, b = s.partition("-")
        yield int(a), int(b or a)


def _in_nets(end, nets):
    return not nets or (end.address is not None and any(end.address in net for net in nets))


class Rule:
    def __init__(self, row):
        self.id = row.id
        self.proto = row.proto
        self.src = tuple(map(ipaddress.ip_network, row.src.split(","))) if row.src else ()
        self.dst = tuple(map(ipaddress.ip_network, row.dst.split(","))) if row.dst else ()
        self.sport = tuple(_ranges(row.sport))
        self.dport = tuple(_ranges(row.dport))

    def _matches(self, src, dst):
        if self.sport and not any(a <= src.port <= b for a, b in self.sport):
            return False
        if self.dport:
            if not any(a <= dst.port <= b for a, b in self.dport):
                return False
            # 避免把低端口服务端的回包误当作访问客户端临时端口。
            if not self.sport and dst.port >= 32768 and 0 <= src.port < 1024:
                return False
        return _in_nets(src, self.src) and _in_nets(dst, self.dst)

    def match(self, local, remote, proto):
        """优先终端发起，其次外网发起。返回按监控方向排列的两端，最多命中一次。"""
        if self.proto is not None and self.proto != proto:
            return None
        if (self.sport or self.dport) and proto not in PORT_PROTOCOLS:
            return None
        if self._matches(local, remote):
            return local, remote
        if self._matches(remote, local):
            return remote, local
        return None

    def peer(self, src, dst, proto):
        sport = dport = 0
        if proto in PORT_PROTOCOLS:
            a, b = max(0, src.port), max(0, dst.port)
            if self.sport or self.dport:
                sport, dport = a if self.sport else 0, b if self.dport else 0
            elif a and (not b or a <= b):
                sport = a
            else:
                dport = b
        return src.ip, sport, dst.ip, dport, proto


def reload(engine, db=None):
    if db is None:
        with database.session() as session:
            return reload(engine, session)
    q = select(FlowMonitor).where(FlowMonitor.site == engine.site, FlowMonitor.enabled == 1)
    engine.monitors = tuple(Rule(row) for row in db.scalars(q))
