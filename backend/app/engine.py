"""流量处理核心：流记录 → 判断终端与方向 → 查域名 → 识别应用 → 内存累加 → 定时落库。"""
import ipaddress
import os
import struct
import threading
import time
from collections import Counter, OrderedDict, defaultdict

from sqlalchemy import bindparam, delete, func, insert, literal_column, select, text, tuple_, update
from sqlalchemy.exc import DataError, IntegrityError

from app import monitors, timeutil
from app.classify import GENERIC_APPS, RULES_FILE, Classifier, active_v2fly_file
from app.collector.ipfix import FlowDecoder
from app.collector.tls import SniExtractor, ethernet_ip, ip_ttl
from app.collector.tzsp import parse_dns_response, tzsp_payload
from app.config import cache_entry_limit, get_settings
from app import database, hostnames
from app.database import upsert_add
from app.capture import capture
from app.dnsmap import ConnNames, DnsMap
from app.memory import estimate_cache_bytes, measure_job
from app.models import DEFAULT_SITE, RequestLog
from app.models import (AccessLog, AuditEvent, CustomRule, DnsCache, DomainGeo, FlowMonitor, Host, HostDomainDay, HostIPVer,
                        MonitorHour, MonitorPeerDay, OpLog, Setting, TrafficDay, TrafficHour, TrafficIPVer, TrafficMinute,
                        UnmatchedDay)

_ZERO = {"0.0.0.0", "::"}
ZERO_MAC = "00:00:00:00:00:00"
ONLINE_SECONDS = 300  # 最近 5 分钟有流量算在线
SESSION_IDLE = 300    # 实时连接：5 分钟没有新流量就从列表里去掉
MAX_SESSIONS = 50_000
# ECH（加密 ClientHello）的外层公共名：真实域名看不到，这个名字不能当成终端访问的网站记下来
ECH_PUBLIC_NAMES = {"cloudflare-ech.com", "public.cloudflare-ech.com", "encryptedsni.com"}
VISIT_GAP = 300        # 访问日志：同一目标间隔不超过 5 分钟的连接合成一次访问
VISIT_SPLIT = 3600     # 持续超过 1 小时的访问分段写入
# 一条访问记录最长跨度（分段 + 合并间隔留足余量）：查询访问日志时给 ts_start 加下界，走索引不扫全部保留期
VISIT_MAX_SPAN = VISIT_SPLIT + 3600
MAX_VISITS = 100_000
UNMATCHED_DAYS = 30    # 未匹配诊断（unmatched_day）只留 30 天
HIGH_PORT = 65536      # 未匹配诊断里 1024 以上的非常用端口合成一档
_DIAG_PORTS = {1080, 1194, 1701, 1723, 1935, 3389, 3478, 4500, 5060, 8000, 8080, 8388, 8443, 8888, 9000}
IP_DEST_PER_HOST = 30  # 没有域名的访问目标（只有 IP），每台终端每分钟只记流量最大的 30 个，防止 P2P 撑爆表
PENDING_MAX_AGE = 7200  # 落库失败的数据在内存里最多保留 2 小时，超过就放弃（避免数据库长期故障时内存无限涨）
CLEANUP_BATCH = 5000    # 按保留期清理时分批删除，避免大表一次删造成长事务


# 多站点（0.7.0）：所有站点的 Engine 共用一个识别器（识别库、自定义规则只加载一份），访问日志行 ID 也共用一个计数器
# （各站点的访问写进同一张 access_log，ID 不能撞）
_classifier_reload_lock = threading.Lock()
_shared: dict = {"classifier": None}
_vid_lock = threading.Lock()
_vid_last = [0]


def _ip_version(ip):
    return 6 if ":" in ip and not ip.lower().startswith("::ffff:") else 4


def _next_visit_id() -> int:
    """访问日志的行 ID：毫秒时间左移 10 位再递增（到 2039 年都在 JS 安全整数内），重启后也比之前的大，不会撞号"""
    with _vid_lock:
        _vid_last[0] = max(_vid_last[0] + 1, int(time.time() * 1000) << 10)
        return _vid_last[0]


class SiteClassifier:
    """多站点（0.7.0）：只对一个站点生效的自定义规则。先按这些规则匹配，匹配不上交给共用的识别器；
    其它属性（应用表、分类……）都直接取共用识别器的"""

    def __init__(self, base: Classifier, rules: list):
        self._base = base
        self._domains: dict[str, str] = {}
        self._nets: list = []
        self._ports: list = []
        from app.classify import _parse_port
        for r in rules:
            try:
                if r.kind == "domain":
                    self._domains[r.pattern.lower().strip(".")] = r.app_id
                elif r.kind == "cidr":
                    self._nets.append((ipaddress.ip_network(r.pattern, strict=False), r.app_id))
                elif r.kind == "port":
                    p, lo, hi = _parse_port(r.pattern)
                    self._ports.append((p, lo, hi, r.app_id))
            except (ValueError, KeyError):
                continue

    def __getattr__(self, name):
        return getattr(self._base, name)

    def _own_domain(self, name: str | None) -> str | None:
        if not name or not self._domains:
            return None
        parts = name.lower().strip(".").split(".")
        for i in range(len(parts) - 1):
            hit = self._domains.get(".".join(parts[i:]))
            if hit:
                return hit
        return None

    def match_domain(self, name: str | None) -> str | None:
        return self._own_domain(name) or self._base.match_domain(name)

    def classify(self, remote_ip: str, proto: int, port: int, qname: str | None, cname: str | None) -> str:
        app = self._own_domain(qname) or self._own_domain(cname)
        if app is None and self._nets:
            try:
                addr = ipaddress.ip_address(remote_ip)
                app = next((aid for net, aid in self._nets if addr.version == net.version and addr in net), None)
            except ValueError:
                pass
        if app is None and not (qname or cname):
            app = next((aid for p, lo, hi, aid in self._ports if p == proto and lo <= port <= hi), None)
        return app or self._base.classify(remote_ip, proto, port, qname, cname)


def parse_cidrs(text: str, *, invalid: list[str] | None = None) -> list:
    nets = []
    for part in (text or "").replace("\n", ",").split(","):
        part = part.strip()
        if part:
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                if invalid is not None:
                    invalid.append(part)
    return nets


class Engine:
    def __init__(self, site: str = DEFAULT_SITE):
        s = get_settings()
        self.site = site
        self.started_at = time.time()
        self.decoder = FlowDecoder()
        self.dns = DnsMap(matcher=lambda name: self.classifier.match_domain(name))
        self.names = ConnNames()
        self.sni = SniExtractor()
        if _shared["classifier"] is None:
            _shared["classifier"] = Classifier()
        self.lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._retired = False
        allowed = s.collector_allowed.strip()
        self.collector_invalid: list[str] = []
        self.allowed_sources = parse_cidrs(allowed, invalid=self.collector_invalid)
        self.collector_blocked = bool(allowed and not self.allowed_sources)
        if self.collector_blocked and not self.collector_invalid:
            self.collector_invalid.append(allowed)  # 只有分隔符也不是留空
        if self.collector_invalid and site == DEFAULT_SITE:
            action = "没有有效项，拒绝所有采集来源" if self.collector_blocked else "只接受有效项"
            print(f"[engine] COLLECTOR_ALLOWED 无效项：{self.collector_invalid!r}，{action}。"
                  "请用英文逗号分隔 IP 或 CIDR 网段，例如 192.168.88.1,10.0.0.0/24", flush=True)
        self.ros_managed = False   # 配了 ROS 轮询时 IP→MAC 以路由器的 ARP / 租约为准
        self.wan_ips: frozenset[str] = frozenset()
        self.lan_cidrs_text = s.lan_cidrs
        self.lan_nets = parse_cidrs(s.lan_cidrs)
        self.auto_nets: list = []        # ros_poller 自动发现的 LAN 前缀（主要是 IPv6 公网前缀）
        self.ip2mac: dict[str, str] = {}  # ARP / IPv6 邻居 / DHCP
        self.mac2name: dict[str, str] = {}
        self._lan_cache: OrderedDict[str, bool] = OrderedDict()
        self._lan_lock = threading.Lock()
        self._lan_cache_limit = cache_entry_limit(11)

        self._buf: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
        self._ipver: dict[tuple[str, int], list[int]] = defaultdict(lambda: [0, 0, 0])
        self.monitors = ()
        self.monitor_rate = {}
        self._monitor = {}  # 监控编号 -> [上行, 下行, 流记录数, 最近]
        self._peers = {}    # (监控编号, 源, 源端口, 目的, 目的端口, 协议) -> [上行, 下行, 流记录数, 最近, 终端]
        self._peer_keys = defaultdict(set)  # 每个监控今天已记的通信，跨分钟窗口保留
        self._peer_day = None
        self._dom: dict[tuple[str, str, str], int] = defaultdict(int)
        self._seen: dict[str, tuple[str, str | None, int]] = {}  # host_key -> (ip, mac, ts)
        self._ipdest: dict[tuple[str, str, str], int] = defaultdict(int)  # (host_key, 远端 IP, app) -> bytes
        # 未匹配诊断：(host_key, 协议, 端口档, ASN 类型, app) -> [up, down, flows]
        self._unm: dict[tuple, list] = defaultdict(lambda: [0, 0, 0])
        self._dom_ip: dict[str, str] = {}  # 域名 -> 这一分钟里它连到的 IP（DomainGeo）
        # 实时连接：(host_key, 远端 IP, 远端端口, 协议, 终端端口) ->
        #   [终端 IP, app, 域名, 域名来源, 累计上行, 累计下行, 开始, 最近, 本窗口上行, 本窗口下行, 上行速率, 下行速率]
        self.sessions: OrderedDict[tuple, list] = OrderedDict()
        # 访问日志：(host_key, 目标, app) -> [终端 IP, 远端 IP, 端口, 协议, 开始, 最近, 连接数, 上行, 下行, 来源, 行 ID, 已入库, 有变化]
        # 进行中的访问每分钟也写库（首次插入、之后按行 ID 更新），访问日志和时间线只慢一分钟
        self.visits: OrderedDict[tuple, list] = OrderedDict()
        self._pending: list[dict] | None = None  # 落库失败遗留的数据（按时间桶分开），下次 flush 依次写（数据库抖动不丢数据）
        # 私接路由检测：终端 -> {TTL: 包数}，镜像的 TLS / QUIC 首包里取，每天清零（sharing.py）
        self.ttl: dict[str, Counter] = {}
        self.ttl_day = 0
        # 代理分流（sing-box）：(策略组, 出口节点) -> [上行, 下行, 连接数, {app: bytes}, 最近]，只留今天
        self.proxy_routes: dict[tuple[str, str], list] = {}
        self.proxy_day = 0
        self.audit = None  # app.audit.Auditor，启动时挂上
        self._closed_visits: list = []

        # 最近一个分钟窗口的统计，用于实时速率
        self.last_flush = time.time()
        self.host_rate: dict[str, tuple[float, float]] = {}
        self.host_conns: dict[str, int] = {}  # 最近一个分钟窗口里每台终端的连接（流记录）数
        self.app_rate: dict[str, tuple[float, float]] = {}
        self.total_rate = (0.0, 0.0)
        self.stats = {"flows": 0, "flows_dropped": 0, "dns_packets": 0, "dns_answers": 0,
                      "bytes_seen": 0, "last_flow": 0, "last_dns": 0, "exporters": {},
                      "sni_tls": 0, "sni_quic": 0, "last_sni": 0,
                      # 流量是靠什么认出域名的（字节数）：conn=本连接 SNI，pair=本终端的 DNS/SNI，ip=全网 IP 表
                      "match": {"conn": 0, "pair": 0, "ip": 0, "proxy": 0, "none": 0},
                      "proxied_skipped": 0, "dns_mosdns": 0}
        self.dns_servers: dict[str, list[int]] = {}  # 应答来源 DNS 服务器 -> [应答数, 最近时间]
        # 旁路代理（sing-box）：代理自身的 IP，以及 FakeIP 地址段。接了 Clash API 时这两类路由器流量由 API 数据代替
        self.proxy_ips: set[str] = set()
        self.proxy_active = False
        self.fakeip_nets = parse_cidrs(s.fakeip_cidrs)

    @property
    def classifier(self) -> Classifier:
        own = self.__dict__.get("_own_classifier")
        if own is not None:
            return own
        base = _shared["classifier"]
        rules = self.__dict__.get("_site_rules")
        if not rules:
            return base
        view = self.__dict__.get("_site_view")
        if view is None or view._base is not base:   # 共用识别器热加载过：按新的重建
            view = self.__dict__["_site_view"] = SiteClassifier(base, rules)
        return view

    def set_site_rules(self, rules: list):
        """只对本站点生效的自定义规则"""
        self.__dict__["_site_rules"] = list(rules)
        self.__dict__.pop("_site_view", None)

    @classifier.setter
    def classifier(self, value: Classifier):
        """直接赋值只换这一个实例的（测试用）；热加载走 reload_classifier，所有站点一起换"""
        self.__dict__["_own_classifier"] = value

    # ---------- 配置 ----------
    def set_lan(self, text: str):
        nets = parse_cidrs(text)
        with self._lan_lock:
            self.lan_cidrs_text = text
            self.lan_nets = nets
            self._lan_cache.clear()

    def set_proxy(self, ips: set, active: bool):
        self.proxy_ips, self.proxy_active = set(ips), active

    def is_fakeip(self, ip: str) -> bool:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(a.version == n.version and a in n for n in self.fakeip_nets)

    def set_auto_nets(self, nets: list):
        with self._lan_lock:
            if set(nets) != set(self.auto_nets):
                self.auto_nets = nets
                self._lan_cache.clear()

    def reload_classifier(self):
        """识别库更新后热加载：建好新的识别器再整体替换，替换前后的流量都不会丢"""
        with measure_job("reload_classifier"), _classifier_reload_lock:
            self._reload_classifier()

    def _reload_classifier(self):
        with database.session() as db:
            rules = db.scalars(select(CustomRule).order_by(CustomRule.id)).all()
            for r in rules:
                db.expunge(r)

        from app.sites import registry
        engines = {e.site: e for e in registry.all()}
        engines.setdefault(self.site, self)
        files = []
        active = active_v2fly_file()
        for path in (RULES_FILE, active):
            stat = os.stat(path)
            files.append((path, stat.st_mtime_ns, stat.st_size))
        signature = (
            tuple(files),
            tuple((r.kind, r.pattern, r.app_id, r.app_name, r.category, r.site) for r in rules),
            tuple(sorted((site, id(e)) for site, e in engines.items())),
        )
        if self.__dict__.get("_own_classifier") is None and signature == _shared.get("rule_signature"):
            return
        # 流量持续使用旧规则，直到新表构建成功；先释放可重算的缓存。
        previous = _shared["classifier"]
        previous.clear_cache()
        previous_signature = _shared.get("rule_signature")
        if previous_signature is not None and signature[0] == previous_signature[0]:
            new = previous.with_custom_rules(rules)
        else:
            new = Classifier(extra_file=active, custom_rules=rules)
        with self.lock:
            _shared.update(classifier=new, rule_signature=signature)
            self.__dict__.pop("_own_classifier", None)
        for e in engines.values():
            e.set_site_rules([r for r in rules if r.site == e.site])

    def reload_rules(self):
        """自定义规则变了：在新的识别器上建好再整体替换（以前原地清空重建，期间进来的流量查到半成品表，
        会按错误的应用永久入库）"""
        self.reload_classifier()

    def is_lan(self, ip: str | None) -> bool:
        if not ip or ip in _ZERO:
            return False
        with self._lan_lock:
            if ip in self._lan_cache:
                return True
            try:
                a = ipaddress.ip_address(ip)
            except ValueError:
                return False
            hit = (a.version == 6 and a.is_link_local) or any(
                a.version == n.version and a in n for n in self.lan_nets + self.auto_nets
            )
            if hit:
                self._lan_cache[ip] = True
                if len(self._lan_cache) > self._lan_cache_limit:
                    self._lan_cache.popitem(last=False)
            return hit

    # ---------- 输入 ----------
    def source_allowed(self, addr: str) -> bool:
        """采集端口的来源白名单（COLLECTOR_ALLOWED，逗号分隔的 IP / 网段）：留空表示不限制。
        设了以后，只收路由器发来的 IPFIX / TZSP——内网其它主机伪造模板、流量、DNS 应答的包直接丢弃"""
        if not self.allowed_sources:
            return not self.collector_blocked
        try:
            a = ipaddress.ip_address(addr)
        except ValueError:
            return False
        return any(a.version == n.version and a in n for n in self.allowed_sources)

    def on_ipfix(self, data: bytes, exporter: str):
        if self._retired:
            return
        if not self.source_allowed(exporter):
            self.stats["rejected"] = self.stats.get("rejected", 0) + 1
            return
        recs = self.decoder.decode(data, exporter)
        now = time.time()
        ex = self.stats["exporters"]
        if exporter not in ex and len(ex) >= 64:
            del ex[min(ex, key=ex.get)]
        ex[exporter] = int(now)
        with self.lock:
            for r in recs:
                self.add_flow(r, now)

    def on_tzsp(self, data: bytes, addr: str | None = None):
        """TZSP 镜像包：DNS 应答（udp 源端口 53）或连接首包（TLS / QUIC 握手，取 SNI）。"""
        if self._retired:
            return
        if addr is not None and not self.source_allowed(addr):
            self.stats["rejected"] = self.stats.get("rejected", 0) + 1
            return
        self.stats["dns_packets"] += 1
        if addr is not None:
            ts = self.stats.setdefault("tzsp_sources", {})
            if addr not in ts and len(ts) >= 64:
                del ts[min(ts, key=ts.get)]
            ts[addr] = int(time.time())
        frame = tzsp_payload(data)
        if frame and capture.active and capture._engine is self:
            capture.write(frame)   # 多站点：只录正在采样的那个站点的包   # 抓包采样（0.6.29）：原样存 pcap，给 nDPI 等工具离线对照
        ip = ethernet_ip(frame) if frame else None
        if ip is None:
            return
        src, dst, proto, l4 = ip
        if proto == 17 and len(l4) >= 8 and struct.unpack_from("!H", l4, 0)[0] == 53:
            self._on_dns(src, dst, l4[8:])
            return
        if proto in (6, 17) and self.is_lan(src) and not self.is_lan(dst):
            self._note_ttl(src, ip_ttl(frame))
        hit = self.sni.feed(src, dst, proto, l4)
        if hit:
            client, cport, server, _sport, name, kind = hit
            now = time.time()
            self.stats["sni_" + kind] += 1
            self.stats["last_sni"] = int(now)
            if name in ECH_PUBLIC_NAMES:
                # ECH 的外层公共名（真实域名被加密了）：只记这一条连接，不能覆盖这台终端的 DNS 记录和全网 IP 表
                with self.lock:
                    self.names.add_conn_only(client, cport, server, name, now)
                return
            with self.lock:
                self.names.add_conn(client, cport, server, name, now)
            self.dns.add(name, [(server, 0)], [], now)

    def _note_ttl(self, src: str, ttl: int | None):
        if not ttl or src in self.proxy_ips:
            return
        day = timeutil.day_bucket(time.time())
        with self.lock:
            if day != self.ttl_day:
                self.ttl, self.ttl_day = {}, day
            key, _mac = self.host_key(src, None)
            c = self.ttl.get(key)
            if c is None:
                if len(self.ttl) >= 20_000:
                    return
                c = self.ttl[key] = Counter()
            if sum(c.values()) < 5000:
                c[ttl] += 1

    def ttl_snapshot(self) -> dict[str, Counter]:
        with self.lock:
            return {k: Counter(v) for k, v in self.ttl.items()}

    def _on_dns(self, server: str, client: str, payload: bytes):
        try:
            parsed = parse_dns_response(payload)
        except (ValueError, struct.error, ipaddress.AddressValueError):
            return
        if parsed is None:
            return
        qname, ips, cnames = parsed
        now = int(time.time())
        self.add_dns_answer(client, qname, ips, cnames)
        # 记录应答来自哪台 DNS 服务器，方便在系统设置里确认嗅探到的是哪一段（终端↔DNS 还是 DNS↔上游）
        srv = self.dns_servers.get(server)
        if srv is None:
            if len(self.dns_servers) >= 64:
                del self.dns_servers[min(self.dns_servers, key=lambda k: self.dns_servers[k][1])]
            srv = self.dns_servers[server] = [0, 0]
        srv[0] += 1
        srv[1] = now

    def add_dns_answer(self, client: str, qname: str, ips: list, cnames: list, source: str = "sniff"):
        """一条 DNS 应答（来自 TZSP 嗅探或 MosDNS 审计日志）：全网 IP 表 + 终端自己的 (终端, IP) 对应"""
        if self._retired:
            return
        now = int(time.time())
        if not qname or len(qname) > 253:   # 合法域名最长 253：超长的是伪造包，别让它进内存表和会话
            return
        self.stats["dns_answers" if source == "sniff" else "dns_mosdns"] += 1
        self.stats["last_dns"] = now
        cname = self.dns.add(qname, ips, cnames)
        if self.is_lan(client):
            # 终端直接查询的应答：按 (终端, IP) 记一份，比全网共用的 IP 表更准
            with self.lock:
                for ip, _ttl in ips:
                    self.names.add_pair(client, ip, qname, cname, now)

    def add_proxy_conn(self, src, sport, host, dst, dport, network, up, down, now, route=("", "", "", []), new=False):
        """sing-box Clash API 的一条连接在这次轮询里新增的字节：按来源终端 + 域名记账。
        route：(出口节点, 策略组, 规则, 规则集/策略组名)。域名只认出 HTTPS 这类通用协议时，按规则集或策略组名再认一次"""
        host_ip = src if self.is_lan(src) else next(iter(sorted(self.proxy_ips)), src)
        if not host_ip:
            return
        proto = 17 if network == "udp" else 6
        qname = host if host and not _is_ip(host) else None
        # remote 只存 IP（写 access_log.remote）：目标是域名时没有 IP 可存，留空；0.6.8 前把域名塞进来曾撑爆列宽
        remote = dst if dst and _is_ip(dst) else (host if host and _is_ip(host) else "")
        node, group, rule, names = route
        with self.lock:
            if self._retired:
                return
            app = self.classifier.classify(dst or "0.0.0.0", proto, dport, qname, None)
            if app in GENERIC_APPS:
                app = next((a for a in map(self.classifier.app_by_label, names) if a), app)
            self._proxy_stat(node, group, app, up, down, new, now)
            key, mac = self.host_key(host_ip, None)
            self._traffic(key, app, host_ip, sport, remote, dport, proto, up, down, now)
            if qname:
                self._dom[(key, qname, app)] += up + down
            elif dst:
                self._ipdest[(key, dst, app)] += up + down
            if up:
                self._track_session(key, host_ip, sport, remote, dport, proto, app, qname, "proxy", "up", up, now)
            if down:
                self._track_session(key, host_ip, sport, remote, dport, proto, app, qname, "proxy", "down", down, now)
            s = self.sessions.get((key, remote, dport, proto, sport))
            if s is not None:
                s[12] = (node, group, rule)
            self._seen[key] = (host_ip, mac, int(now))
            self.stats["match"]["proxy"] += up + down
            self.stats["bytes_seen"] += up + down

    def _proxy_stat(self, node, group, app, up, down, new, now):
        """调用方持有 self.lock。代理分流：今天按 策略组 + 出口节点 累计的流量、连接数和应用"""
        day = timeutil.day_bucket(now)
        if self.proxy_day != day:
            self.proxy_day, self.proxy_routes = day, {}
        r = self.proxy_routes.setdefault((group or "-", node or "-"), [0, 0, 0, defaultdict(int), 0])
        r[0] += up
        r[1] += down
        r[2] += 1 if new else 0
        r[3][app] += up + down
        r[4] = int(now)

    def proxy_route_list(self) -> list[dict]:
        with self.lock:
            items = [(k, list(v[:3]), dict(v[3]), v[4]) for k, v in self.proxy_routes.items()]
        out = []
        for (group, node), (up, down, conns), apps, last in items:
            top = sorted(apps.items(), key=lambda x: x[1], reverse=True)
            out.append({"group": group, "node": node, "up": up, "down": down, "total": up + down, "conns": conns,
                        "last": last, "apps": [{"id": a, "bytes": b} for a, b in top[:6]], "apps_count": len(top)})
        return sorted(out, key=lambda r: r["total"], reverse=True)

    def host_key(self, ip: str, mac: str | None) -> tuple[str, str | None]:
        m = self.ip2mac.get(ip)
        if m == ZERO_MAC:
            m = None
        if mac and mac != ZERO_MAC and m != mac and (not m or not self.ros_managed):
            # 没配 ROS 轮询时，靠上行流里的源 MAC 学习 IP→MAC；DHCP 把 IP 换给别的设备后跟着更新
            if not m and len(self.ip2mac) >= 200_000:
                self.ip2mac.pop(next(iter(self.ip2mac)))
            self.ip2mac[ip] = m = mac
        if m:
            return m, m
        return f"IP:{ip}", None

    def add_flow(self, r: dict, now: float):
        """调用方持有 self.lock。返回 (host_key, app, direction) 便于测试。"""
        if self._retired:
            return
        src, dst = r.get("src"), r.get("dst")
        post_src, post_dst = r.get("post_src"), r.get("post_dst")
        proto = r.get("proto", 0)
        nbytes = r.get("bytes", 0)
        if not src or not dst or nbytes <= 0:
            self.stats["flows_dropped"] += 1
            return None
        # 组播 / 广播是设备发现协议（SSDP、mDNS……）的噪音：一台设备一个月能发几百 MB，全落进「其它」，不计
        try:
            if ipaddress.ip_address(dst).is_multicast or ipaddress.ip_address(src).is_multicast \
                    or src == "255.255.255.255" or dst == "255.255.255.255":
                self.stats["multicast_dropped"] = self.stats.get("multicast_dropped", 0) + 1
                return None
        except ValueError:
            pass
        # 双重 NAT 下 WAN 地址也可能落在 LAN 网段内，只排除路由器自己的地址。
        wan = self.wan_ips
        src_lan = src not in wan and self.is_lan(src)
        dst_lan = dst not in wan and self.is_lan(dst)
        mac = None
        if src_lan and not dst_lan:
            direction, host_ip, remote, rport, hport = "up", src, dst, r.get("dport", 0), r.get("sport", 0)
            mac = r.get("src_mac")
        elif dst_lan and not src_lan:
            # 下行包在 WAN 口入方向采集，记录里的 MAC 是路由器自己的，不能用
            direction, host_ip, remote, rport, hport = "down", dst, src, r.get("sport", 0), r.get("dport", 0)
        elif not src_lan and not dst_lan and post_dst not in wan and self.is_lan(post_dst):
            # WAN 入方向、记录的是 DNAT 前地址：用 post-NAT 目的地址找终端（端口也是 NAT 前的，只能按终端查）
            direction, host_ip, remote, rport, hport = "down", post_dst, src, r.get("sport", 0), r.get("post_dport", -1)
        else:
            # 内网互访，或路由器自身的流量。只给指定 IP 的监控记账，不进全网总量。
            if self.monitors:
                self._match_monitors(None, src, r.get("sport", 0), dst, r.get("dport", 0), proto, nbytes, 0, now)
            self.stats["flows_dropped"] += 1
            return None

        # 旁路代理：接了 Clash API 时，代理自己的出口隧道和终端发往 FakeIP 的流量都由 API 数据代替，这里不再重复计
        if self.proxy_ips and (host_ip in self.proxy_ips or self.is_fakeip(remote)):
            if self.proxy_active:
                self.stats["proxied_skipped"] += nbytes
                self.stats["flows"] += 1
                self.stats["last_flow"] = int(now)
                return None
            if host_ip in self.proxy_ips:
                return self._count(host_ip, mac, remote, rport, hport, proto, "proxy_tunnel", None, "none",
                                   direction, nbytes, now)

        # 域名来源由准到粗：这条连接的 SNI → 这台终端对该 IP 的 DNS/SNI → 全网 IP→域名 表
        hit = self.names.lookup(host_ip, hport, remote)
        if hit:
            qname, cname, src_kind = hit
        else:
            names = self.dns.lookup(remote)
            qname, cname = names if names else (None, None)
            src_kind = "ip" if names else "none"
        app = self.classifier.classify(remote, proto, rport, qname, cname)
        return self._count(host_ip, mac, remote, rport, hport, proto, app, qname, src_kind, direction, nbytes, now)

    def _count(self, host_ip, mac, remote, rport, hport, proto, app, qname, src_kind, direction, nbytes, now):
        """调用方持有 self.lock"""
        self.stats["match"][src_kind] += nbytes
        key, mac = self.host_key(host_ip, mac)

        up, down = (nbytes, 0) if direction == "up" else (0, nbytes)
        self._traffic(key, app, host_ip, hport, remote, rport, proto, up, down, now)
        if qname:
            self._dom[(key, qname, app)] += nbytes
            if len(self._dom_ip) < 50_000:
                self._dom_ip[qname] = remote  # 域名实际连到的 IP，落库时查国家
        else:
            self._ipdest[(key, remote, app)] += nbytes
        if src_kind == "none" and app != "proxy_tunnel":
            u = self._unm[(key, proto, self._port_bucket(proto, rport), self._asn_label(remote), app)]
            u[0 if direction == "up" else 1] += nbytes
            u[2] += 1
        self._track_session(key, host_ip, hport, remote, rport, proto, app, qname, src_kind, direction, nbytes, now)
        self._seen[key] = (host_ip, mac, int(now))
        self.stats["flows"] += 1
        self.stats["bytes_seen"] += nbytes
        self.stats["last_flow"] = int(now)
        return key, app, direction

    def _traffic(self, key, app, host_ip, hport, remote, rport, proto, up, down, now):
        # 两端版本相同时不必再解析 FakeIP，结果一定相同。
        ver = _ip_version(remote or host_ip)
        if ver != _ip_version(host_ip) and self.is_fakeip(remote):
            ver = _ip_version(host_ip)
        for b in (self._buf[(key, app)], self._ipver[(key, ver)]):
            b[0] += up
            b[1] += down
            b[2] += 1
        if self.monitors:
            self._match_monitors(key, host_ip, hport, remote, rport, proto, up, down, now)

    def _match_monitors(self, host, ip, port, remote, rport, proto, up, down, now):
        local = monitors.Endpoint(ip, port)
        other = monitors.Endpoint(remote, rport)
        for rule in self.monitors:
            if host is None and not (rule.src or rule.dst):
                continue
            pair = rule.match(local, other, proto)
            if not pair:
                continue
            # 同一个落库窗口共用一天，只在第一条命中时检查是否换日。
            if not self._peers:
                day = timeutil.day_bucket(now)
                if day != self._peer_day:
                    self._peer_day = day
                    self._peer_keys.clear()
            src, dst = pair
            # 普通连接无论谁发起都以终端为准。内网互访按监控方向区分去回。
            u, d = (down, up) if host is None and src is other else (up, down)
            peer = rule.peer(src, dst, proto)
            keys = self._peer_keys[rule.id]
            key = host
            if peer not in keys:
                if len(keys) < monitors.MAX_PEERS:
                    keys.add(peer)
                else:
                    peer, key = ("*", 0, "*", 0, 0), None
            total = self._monitor.setdefault(rule.id, [0, 0, 0, 0])
            detail = self._peers.setdefault((rule.id, *peer), [0, 0, 0, 0, key])
            for row in (total, detail):
                row[0] += u
                row[1] += d
                row[2] += 1
                row[3] = max(row[3], int(now))
            detail[4] = key

    def forget_monitor_locked(self, mid):
        """删除已提交，调用方持有 _flush_lock。防止 SQLite 复用编号后写进旧统计。"""
        with self.lock:
            self.monitors = tuple(r for r in self.monitors if r.id != mid)
            self.monitor_rate.pop(mid, None)
            self._peer_keys.pop(mid, None)
            self._monitor.pop(mid, None)
            self._peers = {k: v for k, v in self._peers.items() if k[0] != mid}
        # 待重试队列由 _flush_lock 保护，大队列的清理不阻塞收包。
        for p in self._pending or ():
            p.get("monitor", {}).pop(mid, None)
            p["peers"] = {k: v for k, v in p.get("peers", {}).items() if k[0] != mid}

    @staticmethod
    def _port_bucket(proto: int, port: int) -> int:
        if proto not in (6, 17):
            return 0
        return port if port < 1024 or port in _DIAG_PORTS else HIGH_PORT

    def _asn_label(self, ip: str) -> str:
        kind, cc = self.classifier.asn_kind(ip)
        if cc is None:
            return "nodb"
        if cc != "CN":
            return "foreign"
        return kind or "other"

    def _track_session(self, key, host_ip, hport, remote, rport, proto, app, qname, src_kind, direction, nbytes, now):
        sk = (key, remote, rport, proto, hport)
        s = self.sessions.get(sk)
        new_conn = s is None
        if s is None:
            if len(self.sessions) >= MAX_SESSIONS:
                self.sessions.popitem(last=False)
            s = self.sessions[sk] = [host_ip, app, qname, src_kind, 0, 0, now, now, 0, 0, 0.0, 0.0, None]
        else:
            self.sessions.move_to_end(sk)
            if qname and not s[2]:
                s[2], s[3], s[1] = qname, src_kind, app  # 后到的 SNI / DNS 让这条连接认得更准
        i = 4 if direction == "up" else 5
        s[i] += nbytes
        s[i + 4] += nbytes
        s[7] = now
        # 访问日志
        vk = (key, s[2] or remote, s[1])
        v = self.visits.get(vk)
        if v is None:
            if len(self.visits) >= MAX_VISITS:
                self._closed_visits.append((self.visits.popitem(last=False)))
            v = self.visits[vk] = [host_ip, remote, rport, proto, now, now, 0, 0, 0, src_kind, self._next_vid(), False, True]
        else:
            self.visits.move_to_end(vk)
        v[1], v[5], v[12] = remote, now, True
        if new_conn:
            v[6] += 1
        v[7 if direction == "up" else 8] += nbytes

    def _next_vid(self) -> int:
        return _next_visit_id()

    def take_visits(self, now: float, final: bool = False) -> tuple[list[dict], list[dict]]:
        """调用方持有 self.lock。返回 (要插入的行, 要更新的行)：有变化的进行中访问也写；
        5 分钟没有新流量的访问结束后移出内存；持续超过 1 小时的封口，后面另起一行。final：全部写完移出"""
        out = [(k, v) for k, v in self._closed_visits]
        finished = [self._visit_row(k, v) for k, v in self._closed_visits]
        self._closed_visits = []
        for k in list(self.visits):
            v = self.visits[k]
            if final or now - v[5] > VISIT_GAP:
                out.append((k, v))
                finished.append(self._visit_row(k, v))
                del self.visits[k]
            elif v[5] - v[4] > VISIT_SPLIT:
                out.append((k, list(v)))
                finished.append(self._visit_row(k, v))
                v[4], v[6], v[7], v[8], v[10], v[11], v[12] = v[5], 0, 0, 0, self._next_vid(), False, False
            elif v[12] and (v[7] or v[8]):
                out.append((k, list(v)))
                v[11], v[12] = True, False
        self.finished_visits = [r for r in finished if r["up"] or r["down"]]
        ins, upd = [], []
        for k, v in out:
            if not v[12] or not (v[7] or v[8]):
                continue  # 上次写库后没变化，或者还没有流量
            (upd if v[11] else ins).append(self._visit_row(k, v))
        return ins, upd

    @staticmethod
    def _visit_row(k, v) -> dict:
        key, dest, app = k
        return {"id": v[10], "host": key, "host_ip": v[0], "dest": str(dest)[:255], "remote": v[1], "port": v[2],
                "proto": v[3], "ts_start": int(v[4]), "ts_end": int(v[5]), "conns": v[6], "up": v[7], "down": v[8],
                "source": v[9], "app": app}

    def session_list(self, now: float | None = None) -> list[dict]:
        now = now or time.time()
        with self.lock:
            items = list(self.sessions.items())
        out = []
        for (key, remote, rport, proto, hport), s in items:
            if now - s[7] > SESSION_IDLE:
                continue
            out.append({"host": key, "host_ip": s[0], "host_port": hport if hport >= 0 else None, "remote": remote,
                        "port": rport, "proto": proto, "app": s[1], "domain": s[2], "source": s[3],
                        "up": s[4], "down": s[5], "start": int(s[6]), "last": int(s[7]),
                        "rate_up": s[10], "rate_down": s[11],
                        "route": {"node": s[12][0], "group": s[12][1], "rule": s[12][2]} if s[12] else None})
        return out

    # ---------- 落库 ----------
    def retire_locked(self):
        """调用方持有 _flush_lock，等落库和审计都结束后才能丢弃缓冲。"""
        with self.lock:
            self._retired = True
            self.monitors = ()
            self._pending = None
            for buf in (self._buf, self._dom, self._dom_ip, self._seen, self._ipdest, self._unm,
                        self._ipver, self._monitor, self._peers, self._peer_keys, self.monitor_rate,
                        self.sessions, self.visits, self._closed_visits):
                buf.clear()
            self.finished_visits = []
            self.dns.take_dirty()

    def flush(self, now: float | None = None, final: bool = False):
        if not database.is_configured():
            return  # 安装向导完成前先留在内存里，配置好后的第一次落库一起写入
        # 落库串行：关闭时的最后一次落库可能和定时落库撞上，_pending / last_flush 会互相覆盖
        if not self._flush_lock.acquire(timeout=30):
            print("[engine] 上一次落库 30 秒还没结束，这次跳过", flush=True)
            return
        try:
            if not self._retired:  # 调度线程可能在删站之前就拿到了引用
                self._flush(now, final)
        finally:
            self._flush_lock.release()

    def _flush(self, now: float | None, final: bool):
        now = now or time.time()
        with self.lock:
            visits, visit_upd = self.take_visits(now, final)
            buf, self._buf = self._buf, defaultdict(lambda: [0, 0, 0])
            ipver, self._ipver = self._ipver, defaultdict(lambda: [0, 0, 0])
            monitor, self._monitor = self._monitor, {}
            peers, self._peers = self._peers, {}
            dom, self._dom = self._dom, defaultdict(int)
            dom_ip, self._dom_ip = self._dom_ip, {}
            seen, self._seen = self._seen, {}
            ipdest, self._ipdest = self._ipdest, defaultdict(int)
            unm, self._unm = self._unm, defaultdict(lambda: [0, 0, 0])
            # 实时连接：本窗口的字节数换算成速率，然后清零；去掉 5 分钟没动静的
            win = max(now - self.last_flush, 1.0)
            for sk in [k for k, v in self.sessions.items() if now - v[7] > SESSION_IDLE]:
                del self.sessions[sk]
            for v in self.sessions.values():
                v[10], v[11], v[8], v[9] = v[8] / win, v[9] / win, 0, 0
        elapsed = max(now - self.last_flush, 1.0)
        self.last_flush = now

        hr, ar = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
        hc: dict[str, int] = defaultdict(int)
        for (host, app), (up, down, f) in buf.items():
            hr[host][0] += up
            hr[host][1] += down
            hc[host] += f
            ar[app][0] += up
            ar[app][1] += down
        self.host_rate = {h: (u / elapsed, d / elapsed) for h, (u, d) in hr.items()}
        self.host_conns = dict(hc)
        self.app_rate = {a: (u / elapsed, d / elapsed) for a, (u, d) in ar.items()}
        self.monitor_rate = {mid: (u / elapsed, d / elapsed) for mid, (u, d, _, _) in monitor.items()}
        self.total_rate = (sum(v[0] for v in hr.values()) / elapsed, sum(v[1] for v in hr.values()) / elapsed)

        # 第 0 秒执行的 flush 装的是上一分钟的数据：按 now - 1 分桶（否则 23:59 的流量会记进第二天）
        ref = now - 1
        payload = {"site": self.site, "ts": (timeutil.minute_bucket(ref), timeutil.hour_bucket(ref), timeutil.day_bucket(ref)),
                   "ipver": dict(ipver), "monitor": monitor, "peers": peers,
                   "buf": dict(buf), "dom": dict(dom), "dom_ip": dict(dom_ip), "seen": dict(seen),
                   "ipdest": dict(ipdest), "unm": dict(unm), "visits": visits, "visit_upd": visit_upd,
                   "dns": self.dns.take_dirty(), "finished": getattr(self, "finished_visits", [])}
        # 上次落库失败遗留的数据按各自的时间桶排队、依次写入（只合并同一时间桶的，跨天不会记错日期）；
        # 数据库故障超过 PENDING_MAX_AGE 秒的部分放弃
        queue: list[dict] = []
        self._pending = (self._pending or []) + [payload]  # 合并中断时也保留本次数据
        for p in self._pending:
            if now - p.get("fail_ts", now) > PENDING_MAX_AGE:
                print(f"[engine] 数据库已 {int(now - p['fail_ts'])} 秒写不进去，"
                      f"放弃遗留的 {len(p['visits'])} 条访问、{len(p['buf'])} 组流量", flush=True)
                continue
            if queue and queue[-1]["ts"] == p["ts"]:
                fail_ts = queue[-1].get("fail_ts")
                queue[-1] = _merge_payload(queue[-1], p)
                if fail_ts:
                    queue[-1]["fail_ts"] = fail_ts
            else:
                queue.append(p)
        committed = 0
        try:
            for p in queue:
                new_hosts = self._write_payload(p)
                if new_hosts is None:
                    break
                committed += 1  # 主数据已经提交，后续出错也不能重复累加
                if p["finished"]:
                    try:
                        from app import compliance
                        compliance.send_visits(p["finished"], site=self.site)
                    except Exception as ex:  # noqa: BLE001
                        print(f"[engine] 站点 {self.site} Syslog 发送失败：{type(ex).__name__}", flush=True)
                if self.audit:
                    try:
                        self.audit.evaluate(p["buf"], p["dom"], new_hosts, now, site=self.site)
                    except Exception as ex:  # noqa: BLE001
                        print(f"[engine] 站点 {self.site} 审计失败：{type(ex).__name__}", flush=True)
        finally:
            self._pending = queue[committed:] or None
            for q in self._pending or ():
                q.setdefault("fail_ts", now)

    def _write_payload(self, p: dict) -> list | None:
        """写一份落库数据，返回新出现的终端；数据库暂时不可用时返回 None（留到下次重试）"""
        committed = False
        try:
            with database.session() as db:
                new_hosts = self._write_flush(db, p)
                db.commit()
                committed = True
            return new_hosts
        except Exception as e:  # noqa: BLE001
            if committed:   # 已经提交，只是关闭连接出错：不能重写，否则字节会重复累加
                print(f"[engine] 落库已提交，关闭连接时出错：{type(e).__name__}", flush=True)
                return []
            if isinstance(e, (DataError, IntegrityError)):
                # 数据本身有问题（重试也不会好）：逐段单独写，写不进去的那段丢弃并记日志，其余照常入库，
                # 不能让一行坏数据拖着所有终端的流量重试 2 小时后一起丢掉
                print(f"[engine] 落库遇到坏数据（{type(e).__name__}: {str(e)[:200]}），改为逐段写入", flush=True)
                return self._write_sections(p)
            print(f"[engine] 落库失败（{type(e).__name__}: {str(e)[:200]}），数据保留在内存，下次一起写入", flush=True)
            return None

    def _write_sections(self, p: dict) -> list:
        new_hosts: list = []
        for name, fn in self._sections():
            try:
                with database.session() as db:
                    res = fn(db, p)
                    db.commit()
                if name == "hosts":
                    new_hosts = res
            except Exception as e:  # noqa: BLE001
                print(f"[engine] 落库丢弃「{name}」这一段：{type(e).__name__}: {str(e)[:200]}", flush=True)
        return new_hosts

    def _sections(self):
        return (("traffic", self._w_traffic), ("monitors", self._w_monitors),
                ("domains", self._w_domains), ("hosts", self._w_hosts),
                ("visits", self._w_visits), ("dns", self._w_dns), ("geo", self._w_geo), ("unmatched", self._w_unmatched))

    def _write_flush(self, db, p: dict) -> list:
        """把一次（或同一时间桶合并后的多次）分钟窗口的数据写进数据库。返回新出现的终端。"""
        new_hosts = []
        for name, fn in self._sections():
            res = fn(db, p)
            if name == "hosts":
                new_hosts = res
        return new_hosts

    @staticmethod
    def _w_traffic(db, p):
        m, h, d = p["ts"]
        site = p.get("site", DEFAULT_SITE)
        rows = [{"site": site, "host": host, "app": app, "up": up, "down": down, "flows": f}
                for (host, app), (up, down, f) in p["buf"].items()]
        for table, ts in ((TrafficMinute.__table__, m), (TrafficHour.__table__, h), (TrafficDay.__table__, d)):
            for chunk in _chunks([{**r, "ts": ts} for r in rows], 500):
                upsert_add(db, table, chunk, ["site", "ts", "host", "app"], ["up", "down", "flows"])

        # 即使遇到坏数据改为逐段写，也要与总流量在同一个事务中提交。
        hour = timeutil.local_hour(m)
        totals = defaultdict(lambda: [0, 0, 0])
        rows = []
        for (host, ver), (up, down, flows) in p.get("ipver", {}).items():
            rows.append({"site": site, "ts": hour, "host": host, "ver": ver, "up": up, "down": down, "flows": flows})
            total = totals[ver]
            total[0] += up
            total[1] += down
            total[2] += flows
        for chunk in _chunks(rows, 500):
            upsert_add(db, HostIPVer.__table__, chunk, ["site", "ts", "host", "ver"], ["up", "down", "flows"])
        rows = [{"site": site, "ts": hour, "ver": ver, "up": u, "down": down, "flows": f}
                for ver, (u, down, f) in totals.items()]
        upsert_add(db, TrafficIPVer.__table__, rows, ["site", "ts", "ver"], ["up", "down", "flows"])

    @staticmethod
    def _w_monitors(db, p):
        totals = p.get("monitor")
        if not totals:
            return
        site = p.get("site", DEFAULT_SITE)
        hour, day = timeutil.local_hour(p["ts"][0]), p["ts"][2]
        ids = set(db.scalars(select(FlowMonitor.id).where(FlowMonitor.site == site, FlowMonitor.id.in_(totals.keys()))))
        rows = [{"site": site, "ts": hour, "monitor": mid, "up": u, "down": d, "flows": f, "last": last}
                for mid, (u, d, f, last) in totals.items() if mid in ids]
        upsert_add(db, MonitorHour.__table__, rows, ["site", "ts", "monitor"], ["up", "down", "flows"], ["last"])
        peers = [{"site": site, "ts": day, "monitor": mid, "src": src, "sport": sport, "dst": dst, "dport": dport,
                  "proto": proto, "host": host, "up": u, "down": d, "flows": f, "last": last}
                 for (mid, src, sport, dst, dport, proto), (u, d, f, last, host) in p.get("peers", {}).items()
                 if mid in ids]
        for chunk in _chunks(peers, 500):
            upsert_add(db, MonitorPeerDay.__table__, chunk, ["site", "ts", "monitor", "src", "sport", "dst", "dport", "proto"],
                       ["up", "down", "flows"], ["last", "host"])

    @staticmethod
    def _w_domains(db, p):
        d = p["ts"][2]
        from app.stats import base_domain
        site = p.get("site", DEFAULT_SITE)
        drows = [{"site": site, "ts": d, "host": host, "domain": name[:255], "app": app, "bytes": n,
                  "base": base_domain(name[:255])} for (host, name, app), n in p["dom"].items()]
        per_host: dict[str, list] = defaultdict(list)
        for (host, ip, app), n in p["ipdest"].items():
            per_host[host].append((n, ip, app))
        for host, lst in per_host.items():
            for n, ip, app in sorted(lst, reverse=True)[:IP_DEST_PER_HOST]:
                drows.append({"site": site, "ts": d, "host": host, "domain": ip, "app": app, "bytes": n, "base": base_domain(ip)})
        for chunk in _chunks(drows, 500):
            upsert_add(db, HostDomainDay.__table__, chunk, ["site", "ts", "host", "domain"], ["bytes"], ["app", "base"])

    @staticmethod
    def _w_unmatched(db, p):
        d = p["ts"][2]
        site = p.get("site", DEFAULT_SITE)
        rows = [{"site": site, "ts": d, "host": host, "proto": proto, "port": port, "kind": kind, "app": app,
                 "up": up, "down": down, "flows": f}
                for (host, proto, port, kind, app), (up, down, f) in p.get("unm", {}).items()]
        for chunk in _chunks(rows, 500):
            upsert_add(db, UnmatchedDay.__table__, chunk, ["site", "ts", "host", "proto", "port", "kind", "app"],
                       ["up", "down", "flows"])

    def _w_hosts(self, db, p):
        return self._save_hosts(db, p["seen"])

    @staticmethod
    def _w_visits(db, p):
        site = p.get("site", DEFAULT_SITE)
        visits = [{**r, "site": site} for r in p["visits"]]
        for chunk in _chunks(database.fit(AccessLog.__table__, visits), 500):
            db.execute(insert(AccessLog.__table__), chunk)
        if p["visit_upd"]:
            t = AccessLog.__table__
            stmt = update(t).where(t.c.id == bindparam("_id")).values(
                remote=bindparam("remote"), ts_end=bindparam("ts_end"), conns=bindparam("conns"),
                up=bindparam("up"), down=bindparam("down"))
            for chunk in _chunks(p["visit_upd"], 500):
                db.execute(stmt, [{"_id": r["id"], "remote": (r["remote"] or "")[:255] or r["remote"],
                                   "ts_end": r["ts_end"], "conns": r["conns"],
                                   "up": r["up"], "down": r["down"]} for r in chunk])

    @staticmethod
    def _w_dns(db, p):
        if p["dns"]:
            drs = [{"ip": ip, "name": v[0][:255], "cname": (v[1] or "")[:255] or None, "expires": v[2]}
                   for ip, v in p["dns"].items()]
            for chunk in _chunks(drs, 500):
                upsert_add(db, DnsCache.__table__, chunk, ["ip"], [], ["name", "cname", "expires"])

    @staticmethod
    def _w_geo(db, p):
        geo = _domain_geo(p["dom_ip"], int(time.time()))
        for chunk in _chunks(geo, 500):
            upsert_add(db, DomainGeo.__table__, chunk, ["domain"], [], ["ip", "cc", "updated"])

    def _save_hosts(self, db, seen: dict) -> list:
        """返回新出现的终端 [(key, ip, mac)]"""
        if not seen:
            return []
        new = []
        rows = []
        for key, (ip, mac, ts) in seen.items():
            name = self.mac2name.get(mac) if mac else None
            rows.append({"site": self.site, "key": key, "mac": mac, "ip": ip, "hostname": name[:128] if name else None,
                         "first_seen": ts, "last_seen": ts, "online_since": ts})
        # 已存在的终端只更新 ip / last_seen，first_seen 与备注名保持不变
        existing = {h.key: h for h in db.scalars(select(Host).where(Host.site == self.site, Host.key.in_(list(seen))))}
        for r in rows:
            h = existing.get(r["key"])
            if h is None:
                db.add(Host(**r))
                new.append((r["key"], r["ip"], r["mac"]))
                continue
            if not h.last_seen or not h.online_since or r["last_seen"] - h.last_seen > ONLINE_SECONDS:
                h.online_since = r["last_seen"]  # 离线后重新上线，开始新的一次
            h.ip, h.last_seen = r["ip"], r["last_seen"]
            h.first_seen = h.first_seen or r["first_seen"]
            h.mac = h.mac or r["mac"]
            if r["hostname"]:
                h.hostname = r["hostname"]
        return new

    def _restore_peer_keys(self, day):
        """当天重启后延续明细上限，停用后再启用的监控也算。"""
        t = MonitorPeerDay
        keys = defaultdict(set)
        with database.session() as db:
            q = select(t.monitor, t.src, t.sport, t.dst, t.dport, t.proto).where(
                t.site == self.site, t.ts == day, t.src != "*")
            for mid, *peer in db.execute(q):
                if len(keys[mid]) < monitors.MAX_PEERS:
                    keys[mid].add(tuple(peer))
        with self.lock:
            if self._peer_day is None:
                self._peer_day, self._peer_keys = day, keys

    def load_state(self, full: bool = True):
        """启动时恢复 DNS 映射、自定义规则和界面设置。full=False（其它站点）：恢复 DNS 映射和本站监控，
        一次性的升级回填、识别器加载由默认站点做一次（识别器共用）"""
        now = int(time.time())
        try:
            with self._flush_lock:
                if self._peer_day is None:
                    self._restore_peer_keys(timeutil.day_bucket(now))
                monitors.reload(self)
        except Exception as e:  # noqa: BLE001
            print(f"[engine] 站点 {self.site} 加载监控失败：{e}", flush=True)
        with database.session() as db:
            with db.execute(select(DnsCache.ip, DnsCache.name, DnsCache.cname, DnsCache.expires)
                            .where(DnsCache.expires > now).order_by(DnsCache.expires, DnsCache.ip)
                            .execution_options(yield_per=1000)) as rows:
                self.dns.load(rows)
            if not full:
                return
            hostnames.migrate_aliases(db)
        try:
            with database.session() as db:
                self._backfill_base(db)
        except Exception as e:  # noqa: BLE001  回填失败不能挡住后面恢复规则和设置
            print(f"[db] 主域名回填失败：{type(e).__name__}: {e}", flush=True)
        try:
            from app.classify import migrate
            with database.session() as db:
                migrate.run(db)   # 0.6.3：大类改成维盟的 17 类
        except Exception as e:  # noqa: BLE001
            print(f"[db] 大类迁移失败：{type(e).__name__}: {e}", flush=True)
        self.reload_rules()      # LAN 网段按站点存在 sites 表，由 registry.load 设置

    @staticmethod
    def _backfill_base(db):
        """升级回填：给旧版本写入的 host_domain_day 行补上主域名（访问目标按主域名合并在 SQL 侧做）。"""
        from app.stats import base_domain
        doms = db.execute(select(HostDomainDay.domain).distinct().where(HostDomainDay.base.is_(None))).scalars().all()
        t = HostDomainDay.__table__
        stmt = update(t).where(t.c.domain == bindparam("d_")).values(base=bindparam("b_"))
        for chunk in _chunks(doms, 500):   # 每个域名一行参数（executemany），按块提交
            db.execute(stmt, [{"d_": d, "b_": base_domain(d)} for d in chunk])
        if doms:
            db.commit()
            print(f"[db] 已回填 {len(doms)} 个域名的主域名列", flush=True)

    _memory_tables = ("sessions", "visits", "_closed_visits", "_buf", "_dom", "_ipdest", "_unm",
                      "_seen", "_ipver", "_monitor", "_peers", "_peer_keys", "monitor_rate")

    def memory_counts(self) -> dict:
        """Counts only: no traffic contents or expensive recursive heap traversal."""
        counts = {**self.dns.memory_counts(), **self.names.memory_counts()}
        with self.lock:
            counts.update({name.lstrip("_"): len(getattr(self, name)) for name in
                           self._memory_tables})
        # Classifier is shared across sites unless explicitly overridden.
        classifier = getattr(self.classifier, "_base", self.classifier)
        counts["classifier_cache"] = len(classifier._cache)
        from app.asn import asndb
        with asndb.lock:
            counts["asn_cache"] = len(asndb._cache)
        with self._lan_lock:
            counts["lan_cache"] = len(self._lan_cache)
        return counts

    def memory_bytes(self) -> dict:
        sizes = {**self.dns.memory_bytes(), **self.names.memory_bytes()}
        with self.lock:
            sizes.update({name.lstrip("_"): estimate_cache_bytes(getattr(self, name))
                          for name in self._memory_tables})
        classifier = getattr(self.classifier, "_base", self.classifier)
        sizes["classifier_cache"] = classifier.cache_bytes()
        from app.asn import asndb
        from app.classify.lists import lists
        from app.classify.local import local
        from app.classify.sources import sources

        sizes.update(asndb.memory_bytes())
        with local.lock:
            for name in ("ips", "domains", "community", "community_domains"):
                index = getattr(local, name)
                sizes["local_" + name] = (estimate_cache_bytes(index) if isinstance(index, dict)
                                          else index.memory_bytes())
            sizes["local_hits"] = estimate_cache_bytes(local._ip_hits) + estimate_cache_bytes(local._domain_hits)
        sizes["china"] = sources.china.memory_bytes()
        sizes["source_ranges"] = sources.ips.memory_bytes()
        sizes["lists"] = lists.cat.memory_bytes()
        sizes["bm7_ranges"] = lists.bm7_ips.memory_bytes()
        sizes["bm7_domains"] = estimate_cache_bytes(lists.bm7_suffix) + estimate_cache_bytes(lists.bm7_full)
        with self._lan_lock:
            sizes["lan_cache"] = estimate_cache_bytes(self._lan_cache)
        return sizes

    def cleanup_memory(self):
        # 内存表的清理不依赖数据库：安装向导完成前也要做，否则长时间不配置会一直涨
        self.dns.purge()
        with self.lock:
            self.names.purge()
            if not database.is_configured():
                # 还没有数据库：访问记录、域名 / IP 统计攒着也写不出去，超量就丢，别把内存撑爆
                if len(self._closed_visits) > 100_000:
                    self._closed_visits = self._closed_visits[-100_000:]
                if (len(self._monitor) > monitors.MAX_MONITORS
                        or len(self._peers) > monitors.MAX_MONITORS * (monitors.MAX_PEERS + 1)):
                    self._peers.clear()
                    self._monitor.clear()
                    self._peer_keys.clear()
                for name in ("_dom", "_ipdest", "_seen", "_unm", "_ipver"):
                    if len(getattr(self, name)) > 200_000:
                        getattr(self, name).clear()

    def cleanup(self, db_too: bool = True):
        """db_too：按保留期清理数据库（全站点共用的表，只由一个 Engine 做）"""
        self.cleanup_memory()
        if not database.is_configured() or not db_too:
            return
        from app import compliance
        r = compliance.retention()  # 网页里设置的留存天数优先于环境变量
        now = int(time.time())
        with database.session() as db:
            # 分批删除（每批单独提交）：存量大的表一次删会造成长事务、大锁；一张表出错不影响其它表
            for model, col, days in ((TrafficMinute, TrafficMinute.ts, r["minute"]),
                                     (TrafficHour, TrafficHour.ts, r["hour"]),
                                     (TrafficDay, TrafficDay.ts, r["day"]),
                                     (TrafficIPVer, TrafficIPVer.ts, r["day"]),
                                     (HostIPVer, HostIPVer.ts, min(62, r["day"]) if r["day"] > 0 else 62),
                                     (MonitorHour, MonitorHour.ts, r["day"]),
                                     (MonitorPeerDay, MonitorPeerDay.ts, 31),
                                     (HostDomainDay, HostDomainDay.ts, r["domain"]),
                                     (UnmatchedDay, UnmatchedDay.ts, UNMATCHED_DAYS),
                                     (DomainGeo, DomainGeo.updated, r["domain"]),
                                     (AccessLog, AccessLog.ts_start, r["log"]),
                                     (RequestLog, RequestLog.ts, r["log"]),
                                     (AuditEvent, AuditEvent.ts, r["event"]),
                                     (OpLog, OpLog.ts, r["event"])):
                try:
                    _purge(db, model, col, days)
                except Exception as e:  # noqa: BLE001
                    db.rollback()
                    print(f"[cleanup] {model.__tablename__} 清理失败：{type(e).__name__}: {str(e)[:120]}", flush=True)
            db.execute(delete(DnsCache).where(DnsCache.expires < now))
            db.commit()

    def is_generic(self, app: str) -> bool:
        return app in GENERIC_APPS


def _merge_payload(a: dict, b: dict) -> dict:
    """把两次分钟窗口的落库数据合并成一份（a 较早）：数值累加、seen/DNS 取较新的，访问行拼接。"""
    out = dict(b)
    for name in ("buf", "unm", "ipver", "monitor", "peers"):
        rows = {k: list(v) for k, v in b.get(name, {}).items()}
        for k, v in a.get(name, {}).items():
            if k not in rows:
                rows[k] = list(v)
                continue
            cur = rows[k]
            for i in range(3):
                cur[i] += v[i]
            if name in ("monitor", "peers") and v[3] > cur[3]:
                cur[3:] = v[3:]
        out[name] = rows
    dom = dict(b["dom"])
    for k, v in a["dom"].items():
        dom[k] = dom.get(k, 0) + v
    out["dom"] = dom
    ipdest = dict(b["ipdest"])
    for k, v in a["ipdest"].items():
        ipdest[k] = ipdest.get(k, 0) + v
    out["ipdest"] = ipdest
    out["dom_ip"] = {**a["dom_ip"], **b["dom_ip"]}
    seen = dict(a["seen"])
    for k, v in b["seen"].items():
        if k not in seen or v[2] >= seen[k][2]:
            seen[k] = v
    out["seen"] = seen
    out["visits"] = a["visits"] + b["visits"]
    upd = {r["id"]: r for r in a["visit_upd"]}
    upd.update({r["id"]: r for r in b["visit_upd"]})  # 同一行的更新取较新的
    out["visit_upd"] = list(upd.values())
    out["dns"] = {**a["dns"], **b["dns"]}
    out["finished"] = a["finished"] + b["finished"]
    return out


def _domain_geo(dom_ip: dict[str, str], now: int) -> list[dict]:
    """域名 -> (IP, 国家)；只记公网 IP，查不到国家的不记"""
    from app.asn import asndb
    out = []
    for name, ip in dom_ip.items():
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if not a.is_global:
            continue
        hit = asndb.lookup(ip)
        if hit and hit[1]:
            out.append({"domain": name[:255], "ip": ip, "cc": hit[1][:2], "updated": now})
    return out


def _is_ip(x: str) -> bool:
    try:
        ipaddress.ip_address(x)
        return True
    except ValueError:
        return False


def _purge_by_site(db, table, cut):
    # 沿主键跳到下一站，已删除站点的残留数据也要清。
    site, ts = table.c.site, table.c.ts
    first = select(func.min(site))
    slug = db.scalar(first)
    while slug is not None:
        if db.get_bind().dialect.name == "mysql":
            # SQLAlchemy 2.0.36 的 Delete 不支持 mysql_limit。
            stmt = text(f"DELETE FROM `{table.name}` WHERE site=:site AND ts<:cut LIMIT :n").bindparams(
                site=slug, cut=cut, n=CLEANUP_BATCH)
        else:
            # SQLite 用覆盖索引取 rowid，避免复合主键 IN 只用到 site。同一时间桶也严格限量。
            rowid = literal_column("rowid")
            batch = select(rowid).select_from(table).where(site == slug, ts < cut).limit(CLEANUP_BATCH)
            stmt = table.delete().where(rowid.in_(batch))
        # 无过期数据时只读，避免 SQLite 空删也要等写锁。
        probe = select(ts).where(site == slug, ts < cut).limit(1)
        while db.scalar(probe) is not None:
            n = db.execute(stmt).rowcount
            db.commit()
            if n < CLEANUP_BATCH:
                break
        slug = db.scalar(first.where(site > slug))


def _purge(db, model, col, days: int):
    """按保留期分批删除，每批单独提交。"""
    if days <= 0:
        return
    cut = int(time.time()) - days * 86400
    if model in (TrafficMinute, TrafficHour, TrafficDay, HostDomainDay, TrafficIPVer, HostIPVer,
                 MonitorHour, MonitorPeerDay):
        return _purge_by_site(db, model.__table__, cut)
    pks = list(model.__table__.primary_key.columns)
    while True:
        rows = db.execute(select(*pks).where(col < cut).limit(CLEANUP_BATCH)).all()
        if not rows:
            return
        if len(pks) == 1:
            db.execute(delete(model).where(pks[0].in_([r[0] for r in rows])))
        else:
            db.execute(delete(model).where(tuple_(*pks).in_(rows)))
        db.commit()
        if len(rows) < CLEANUP_BATCH:
            return


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i: i + n]


engine = Engine()
