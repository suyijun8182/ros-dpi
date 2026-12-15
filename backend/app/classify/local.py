"""本地自学习库（debug15 / debug17）：把本网络实测的「IP → 应用」与「域名 → 应用」长期记忆接入分类管线。

host_domain_day（31 天）里的行，当初是靠 DNS / SNI / ASN / 端口认出来的——这些证据过后会消失
（DNS 缓存过期、终端改用 DoH、SNI 只在连接开头出现），但结论是实测来的，比任何公开库都准，
因为它只属于你自己的网络。本模块把结论沉淀成两类映射，每小时从数据库重建一次、热加载：

- IP → 应用（debug15）：IPv4 精确、IPv6 按 /64 前缀聚合（中国环境以 IPv6 公网为主，精确地址不稳定）；
- 域名 → 应用（debug17）：精确域名匹配，配合社区共享（其它部署实例的实测结论，本地没有结论时兜底）。

它随每一次历史重算自动纠正，与识别库升级、社区共享形成闭环。
"""
import ipaddress
import threading
import time
from contextlib import closing
from heapq import heapify, heapreplace
from itertools import groupby
from operator import itemgetter

from sqlalchemy import func, select

from app.classify.compact import Builder, Domains, IPBuilder, IPs, domain_key, ipv4_key
from app.classify.votes import Votes
from app.models import HostDomainDay

MAX_IPS = 200_000
MAX_DOMAINS = 200_000
READ_BATCH = 1000
# IPv6 精确地址在不同网络里几乎不重复（中国环境以 IPv6 公网为主）：按 /64 前缀聚合记忆与共享


def _is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def _v6key(ip: str) -> str | None:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if a.version != 6:
        return None
    return str(ipaddress.ip_network(f"{a}/64", strict=False).network_address) + "/64"


class _Top:
    """每个候选只留一个整数。按总字节、再按首次出现顺序取前 limit 项。"""
    def __init__(self, limit):
        self.limit = limit
        self.heap = []
        self.apps = {}

    def add(self, key, app, total, order, v6=False):
        i = self.apps.setdefault(app, len(self.apps))
        if i > 65535:
            raise OverflowError("应用索引超过 65536 项")
        # 低 81 位依次为地址族、键、应用下标；同票时先出现的排前面。
        item = (((total << 64) - order) << 81) | (v6 << 80) | (key << 16) | i
        if len(self.heap) < self.limit:
            self.heap.append(item)
            if len(self.heap) == self.limit:
                heapify(self.heap)
        elif self.heap and item > self.heap[0]:
            heapreplace(self.heap, item)

    def fill(self, builder, v6=None):
        apps = list(self.apps)
        while self.heap:
            item = self.heap.pop()
            target = v6 if item & (1 << 80) else builder
            target.add((item >> 16) & 0xffffffffffffffff, target.app_id(apps[item & 65535]))


class LocalDB:
    def __init__(self):
        self.lock = threading.Lock()
        self.version = 0
        self.updated = 0                 # 上次重建的时间（识别库面板显示用）
        self.ips, self.domains = IPs(), Domains()
        self.community, self.community_domains = IPs(), Domains()
        self._ip_hits = {}
        self._domain_hits = {}

    def load(self, db, classifier=None):
        """从 host_domain_day 聚合：IP（IPv6 聚到 /64）与域名分别取历史字节数最多的应用；调用方提交事务。
        聚合在数据库里做（GROUP BY），不把几百万行逐行读进 Python——那会抢住 GIL，UDP 收包跟着丢。
        笼统结论（HTTPS / QUIC / 国内网络 / 未识别……）不进记忆：它们会挡住后面更准的识别，还会自我强化"""
        from app.reclass import _vague
        ips, domains = _Top(MAX_IPS), _Top(MAX_DOMAINS)
        rows = db.execute(
            select(HostDomainDay.domain, HostDomainDay.app, func.sum(HostDomainDay.bytes))
            .group_by(HostDomainDay.domain, HostDomainDay.app)
            .order_by(HostDomainDay.domain, HostDomainDay.app)
            .execution_options(yield_per=READ_BATCH)
        )
        allowed = {}
        with closing(Votes()) as prefixes:
            try:
                for order, (dom, group) in enumerate(groupby(rows, key=itemgetter(0))):
                    per = {}
                    for _, app, b in group:
                        if app not in allowed:
                            allowed[app] = classifier is None or not _vague(classifier, app)
                        if allowed[app]:
                            per[app] = int(b or 0)
                    if not per:
                        continue
                    if ":" in dom:
                        try:
                            key = int(ipaddress.IPv6Address(dom)) >> 64
                        except ValueError:
                            pass
                        else:
                            for app, amount in per.items():
                                prefixes.add(key, app, amount, order)
                            continue
                    key = ipv4_key(dom) if dom and dom[-1].isdigit() else None
                    top = domains if key is None else ips
                    top.add(domain_key(dom) if key is None else key, max(per, key=per.get),
                            sum(per.values()), order)
            finally:
                rows.close()
            for key, app, amount, order in prefixes.winners():
                ips.add(key, app, amount, order, v6=True)
        dbuilder, ibuilder = Builder(), IPBuilder()
        domains.fill(dbuilder)
        domains = dbuilder.finish()
        ips.fill(ibuilder.v4, ibuilder.v6)
        ips = ibuilder.finish()
        with self.lock:
            self.ips = ips
            self.domains = domains
            self.updated = int(time.time())
            self.version += 1
            self._clear_hits()

    def _clear_hits(self):
        self._ip_hits.clear()
        self._domain_hits.clear()

    def ip_app(self, ip: str) -> str | None:
        with self.lock:
            ips, community = self.ips, self.community
            if isinstance(ips, IPs) and isinstance(community, IPs) and isinstance(ip, str):
                if ip in self._ip_hits:
                    return self._ip_hits[ip]
                if ":" not in ip:
                    key = ipv4_key(ip)
                    if key is not None:
                        hit = ips.v4.find(key) or community.v4.find(key)
                    else:
                        hit = ips.extra.get(ip) or community.extra.get(ip)
                else:
                    hit = ips.get(ip)
                    if not hit:
                        try:
                            key = int(ipaddress.IPv6Address(ip)) >> 64
                        except ValueError:
                            hit = community.get(ip)
                        else:
                            hit = ips.v6.find(key) or community.v6.find(key)
                if len(self._ip_hits) >= 1024:
                    self._ip_hits.clear()
                self._ip_hits[ip] = hit
                return hit
            hit = ips.get(ip)
            if hit:
                return hit
            p = _v6key(ip)
            return (ips.get(p) or community.get(p)) if p else community.get(ip)

    def domain_app(self, qname: str | None) -> str | None:
        if not qname:
            return None
        with self.lock:
            if isinstance(self.domains, Domains) and isinstance(self.community_domains, Domains):
                if qname in self._domain_hits:
                    return self._domain_hits[qname]
                key = domain_key(qname.lower().rstrip("."))
                hit = self.domains.find(key) or self.community_domains.find(key)
                if len(self._domain_hits) >= 1024:
                    self._domain_hits.clear()
                self._domain_hits[qname] = hit
                return hit
            name = qname.lower().rstrip(".")
            return self.domains.get(name) or self.community_domains.get(name)

    def load_community(self, community, community_domains=None, *, take_ownership=False):
        """接管已构建的只读索引，字典输入先复制为索引。"""
        if not take_ownership and not isinstance(community, IPs):
            builder = IPBuilder()
            for ip, app in community.items():
                builder.add(ip, app)
            community = builder.finish()
        if community_domains is None:
            community_domains = Domains()
        if not take_ownership and not isinstance(community_domains, Domains):
            builder = Builder()
            for name, app in community_domains.items():
                builder[name] = app
            community_domains = builder.finish()
        with self.lock:
            self.community = community
            self.community_domains = community_domains
            self.version += 1
            self._clear_hits()

    def reset(self):
        """测试用：清空内存记忆"""
        with self.lock:
            self.ips, self.domains = IPs(), Domains()
            self.community, self.community_domains = IPs(), Domains()
            self.version += 1
            self._clear_hits()


local = LocalDB()
