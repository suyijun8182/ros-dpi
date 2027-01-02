"""通过 RouterOS REST API（只读，仅 GET）获取终端名称、IP↔MAC、LAN 前缀、接口速率、WAN 线路、DHCP 地址池和系统状态。"""
import ipaddress
import json
import ssl
import threading
import time
from collections import deque

import httpx

from app.config import get_settings
from app.engine import ZERO_MAC

settings_lock = threading.Lock()  # 串行化网页保存与数据库就绪时的配置加载
ROS_KEYS = ("ros_url", "ros_user", "ros_password", "ros_verify_tls")
MISSING_USER = "请填写 RouterOS 用户名"


def effective(db_values: dict, env: bool = True) -> dict:
    """网页保存的值优先，其次环境变量 ROS_*。env=False（默认站点以外的站点）：不用环境变量"""
    settings = get_settings()
    blank = {"ros_url": "", "ros_user": "", "ros_password": "", "ros_verify_tls": False}
    cfg = {k: db_values[k] if db_values.get(k) is not None else (getattr(settings, k) if env else blank[k])
           for k in ROS_KEYS}
    cfg["ros_user"] = cfg["ros_user"].strip()
    if db_values.get("ros_verify_tls") is not None:
        cfg["ros_verify_tls"] = db_values["ros_verify_tls"] == "1"
    cfg["source"] = "web" if db_values.get("ros_url") is not None else ("env" if cfg["ros_url"] else "none")
    return cfg


def apply(db_values: dict, target=None, env: bool = True) -> bool:
    cfg = effective(db_values, env=env)
    return (target or poller).configure(*(cfg[k] for k in ROS_KEYS), source=cfg["source"])


def _global_v6(addr: str | None) -> bool:
    """RouterOS /ipv6/address 的 address（带前缀长度）是不是公网地址"""
    import ipaddress
    try:
        a = ipaddress.ip_interface(addr or "").ip
    except ValueError:
        return False
    return a.version == 6 and a.is_global


def _mac(row):
    for key in ("mac-address", "active-mac-address"):
        mac = row.get(key)
        if mac and mac != ZERO_MAC:
            return mac.upper()
    return ""


def _rule_kind(r):
    if r.get("src-port") == "53":
        return "dns"
    return "sni" if "443" in (r.get("dst-port") or "") else "other"


class RosPoller:
    def __init__(self, engine):
        self.engine = engine
        self._lock = threading.Lock()
        self._generation = 0
        self.url = self.user = self.password = ""
        self.verify_tls = False
        self.source = "none"
        self.wan_override = ""
        self.env_wan = get_settings().wan_interface   # 环境变量 WAN_INTERFACE 只对默认站点生效
        self._reset()

    def _reset(self):
        self.ok = False
        self.error = ""
        self.last_poll = 0
        self.last_success = 0
        self.identity = ""
        self.resource: dict = {}
        self.interfaces: list[dict] = []
        self.wan_name = ""
        self.wan_rate = (0.0, 0.0)  # (上行 tx, 下行 rx) 字节/秒
        self._sample_at = None
        self.leases: dict[str, dict] = {}  # mac -> lease
        self.lease_list: list[dict] = []
        self.if_rate: dict[str, tuple[float, float]] = {}  # 接口 -> (tx, rx) 字节/秒
        self._if_prev: dict[str, tuple[float, int, int]] = {}
        self.wans: list[dict] = []
        self.pools: list[dict] = []
        # 实时流量：WAN 口计数器采样（ts, 上行 B/s, 下行 B/s），保留最近 1 小时
        self.samples: deque = deque(maxlen=1440)
        self.mangle: list[dict] = []        # 接入自检用：RouterOS 的 mangle 规则（只读）
        self._sni_hits = (None, None)
        self.ip_settings: dict = {}
        self.filter_rules: list[dict] | None = None   # /ip/firewall/filter（看 FastTrack 规则有没有限定 connection-bytes）
        self.filter6_rules: list[dict] = []            # /ipv6/firewall/filter（ROS 7.18 起 IPv6 也能 FastTrack）
        self.has_ipv6 = False                          # 路由器上有没有 IPv6 公网地址
        self._sample_prev: dict[str, tuple[float, int, int]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def _connection(self):
        return self.url, self.user, self.password, self.verify_tls

    def configure(self, url, user, password, verify_tls, *, source=None) -> bool:
        with self._lock:
            self.source = source or ("web" if url else "none")
            connection = (url, user.strip(), password, verify_tls)
            if connection == self._connection():
                return False
            if url != self.url:
                self.engine.wan_ips = frozenset()
            self.url, self.user, self.password, self.verify_tls = connection
            self._generation += 1
            self._reset()
            self.engine.ros_managed = bool(url)
            return True

    @staticmethod
    def _client(url, user, password, verify_tls, *, timeout=10.0) -> httpx.Client:
        # RouterOS 在内网 / VPN 内直连，不能把凭据和请求交给进程的下载代理。
        # 单独构造 TLS 上下文，继续支持 SSL_CERT_FILE / SSL_CERT_DIR 指定的私有 CA。
        tls = httpx.create_ssl_context(verify=verify_tls)
        return httpx.Client(base_url=url.rstrip("/") + "/rest", auth=(user, password),
                            verify=tls, timeout=timeout, follow_redirects=False, trust_env=False)

    def probe(self, url, user, password, verify_tls) -> dict:
        user = user.strip()
        if not user:
            return {"ok": False, "error": MISSING_USER}
        try:
            with self._client(url, user, password, verify_tls, timeout=8.0) as c:
                ident = self._get(c, "/system/identity")
                resource = self._get(c, "/system/resource")
            return {"ok": True, "identity": ident.get("name", ""), "version": resource.get("version", ""),
                    "board": resource.get("board-name", "")}
        except Exception as e:
            return {"ok": False, "error": _explain(e)}

    @classmethod
    def _opt(cls, c: httpx.Client, path: str):
        """可选数据：对应功能包没装（404）或权限不够时返回空列表，不影响其他数据"""
        try:
            return cls._get(c, path)
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (400, 403, 404, 500):
                return []
            raise

    @staticmethod
    def _get(c: httpx.Client, path: str):
        # 注意：httpx 的 raise_for_status() 成功时返回响应对象本身，不能写成 `raise_for_status() or r.json()`
        r = c.get(path)
        r.raise_for_status()
        try:
            return _ros_json(r)
        except json.JSONDecodeError:
            raise httpx.DecodingError("Invalid RouterOS JSON", request=r.request) from None

    def poll(self):
        with self._lock:
            if not self.enabled:
                return
            if not self.user:
                self.ok, self.error, self.last_poll = False, MISSING_USER, int(time.time())
                return
            connection, generation = self._connection(), self._generation
        try:
            with self._client(*connection) as c:
                ident = self._get(c, "/system/identity")
                resource = self._get(c, "/system/resource")
                ifaces = self._get(c, "/interface")
                arp = self._get(c, "/ip/arp")
                leases = self._get(c, "/ip/dhcp-server/lease")
                addrs = self._get(c, "/ip/address")
                # 只看主路由表：策略路由表（例如把流量导给旁路由的 sing-box 表）里的默认路由出口常是 LAN 网桥，
                # 算进 WAN 会把网桥的收发和 WAN 叠加，上下行就变得几乎一样
                all_routes = self._get(c, "/ip/route?dst-address=0.0.0.0/0")
                routes = [r for r in all_routes if (r.get("routing-table") or "main") == "main"]
                try:
                    nb6 = self._get(c, "/ipv6/neighbor")
                    addrs6 = self._get(c, "/ipv6/address")
                    routes6 = self._opt(c, "/ipv6/route?dst-address=::/0") if addrs6 else []
                except httpx.HTTPError:
                    nb6, addrs6, routes6 = [], [], []  # IPv6 包未启用或读不到，不影响其他数据
                extra = {k: self._opt(c, path) for k, path in (
                    ("pools", "/ip/pool"), ("servers", "/ip/dhcp-server"), ("dhcpc", "/ip/dhcp-client"),
                    ("pppoe", "/interface/pppoe-client"), ("mangle", "/ip/firewall/mangle"),
                    ("mangle6", "/ipv6/firewall/mangle"), ("ipset", "/ip/settings"),
                    ("filter", "/ip/firewall/filter"), ("filter6", "/ipv6/firewall/filter"),
                    ("iflist", "/interface/list/member"))}
                extra["routes_all"] = all_routes
            with self._lock:
                if generation != self._generation:
                    return
                self._apply(ifaces, arp, leases, addrs, routes, nb6, addrs6)
                self._apply_status(ifaces, addrs, leases, routes, extra)
                self.mangle = [{**r, "_family": "ipv4"} for r in extra["mangle"] or []] + \
                    [{**r, "_family": "ipv6"} for r in extra["mangle6"] or []]
                self.ip_settings = extra["ipset"] if isinstance(extra["ipset"], dict) else {}
                self.filter_rules = extra["filter"] if isinstance(extra["filter"], list) else None
                self.filter6_rules = extra["filter6"] if isinstance(extra["filter6"], list) else []
                self.has_ipv6 = any(_global_v6(a.get("address")) and a.get("disabled") != "true"
                                    for a in addrs6 or [])
                # 按轮询比较，避免健康指数和设置页反复调用 check() 消耗同一次增量。
                hits = [int(r.get("packets") or 0) for r in self.mangle if r.get("action") == "sniff-tzsp"
                        and _rule_kind(r) == "sni" and r.get("disabled") != "true"]
                # 全部成功后再更新展示用的状态，失败时保留上一次的结果
                self.engine.wan_ips = self._wan_ips(ifaces, addrs, addrs6, extra["pppoe"] or [], routes6)
                self._sni_hits = self._sni_hits[1], sum(hits) if hits else None
                self.identity = ident.get("name", "") if isinstance(ident, dict) else ""
                self.resource = resource if isinstance(resource, dict) else {}
                self.ok, self.error = True, ""
                self.last_poll = int(time.time())
                self.last_success = self.last_poll
        except Exception as e:  # noqa: BLE001
            with self._lock:
                if generation != self._generation:
                    return
                self.ok, self.error = False, _explain(e)
                print(f"[ros] 轮询失败：{self.error}", flush=True)
                self.last_poll = int(time.time())

    def _wan_ips(self, ifaces, addrs, addrs6, pppoe, routes6):
        names = {w["name"] for w in self.wans}
        # 纯 IPv6 出口和没有 IPv4 默认路由的拨号口不一定在速率统计里。
        names.update(_default_route_iface([r]) for r in routes6 if (r.get("routing-table") or "main") == "main")
        names.update(p.get("name") for p in pppoe if p.get("name"))
        names.difference_update(i.get("name") for i in ifaces + pppoe if i.get("disabled") in ("true", True))
        ips = set()
        for a in addrs + addrs6:
            if a.get("interface") not in names or a.get("disabled") in ("true", True):
                continue
            try:
                ips.add(str(ipaddress.ip_interface(a.get("address", "")).ip))
            except ValueError:
                continue
        return frozenset(ips)

    def _apply(self, ifaces, arp, leases, addrs, routes, nb6, addrs6):
        self.interfaces = [
            {"name": i.get("name"), "type": i.get("type"), "running": i.get("running") == "true",
             "rx": int(i.get("rx-byte", 0) or 0), "tx": int(i.get("tx-byte", 0) or 0)}
            for i in ifaces
        ]
        self.wan_name = self.wan_override or self.env_wan or _default_route_iface(routes)
        ip2mac: dict[str, str] = {}
        for entries in (arp, nb6):
            for a in entries:
                mac = _mac(a)
                if mac and a.get("address"):
                    ip2mac[a["address"]] = mac
        names: dict[str, str] = {}
        self.leases = {}
        for le in leases:
            mac = _mac(le)
            if not mac:
                continue
            ip = le.get("active-address") or le.get("address")
            if ip and "/" not in ip:
                ip2mac.setdefault(ip, mac)
            name = le.get("comment") or le.get("host-name") or le.get("active-host-name")
            if name:
                names[mac] = name[:128]   # hosts.hostname 是 128：超长会让 MySQL 拒绝整批落库
            self.leases[mac] = le
        self.engine.ip2mac.update(ip2mac)
        self.engine.mac2name.update(names)

        # 非 WAN 接口上的地址段视为 LAN（自动补充 IPv6 公网前缀等）
        # 认不出 WAN 口时不自动发现，免得把 WAN 地址段当成 LAN
        nets = []
        for a in (list(addrs) + list(addrs6)) if self.wan_name else []:
            if a.get("interface") == self.wan_name or a.get("disabled") == "true":
                continue
            try:
                net = ipaddress.ip_interface(a.get("address", "")).network
            except ValueError:
                continue
            if net.is_link_local or net.is_loopback or net.prefixlen == net.max_prefixlen:
                continue
            nets.append(net)
        self.engine.set_auto_nets(nets)

    def _apply_status(self, ifaces, addrs, leases, routes, extra):
        """接口速率、WAN 线路、DHCP 地址池（概览页的全网状态、DHCP 分配、健康指数用）"""
        now = time.time()
        previous, self._if_prev = self._if_prev, {}
        self.if_rate = {}
        for i in ifaces:
            name = i.get("name")
            rx, tx = int(i.get("rx-byte", 0) or 0), int(i.get("tx-byte", 0) or 0)
            prev = previous.get(name)
            if prev and prev[0] < now:
                dt = now - prev[0]
                self.if_rate[name] = (max(tx - prev[2], 0) / dt, max(rx - prev[1], 0) / dt)
            self._if_prev[name] = (now, rx, tx)

        # WAN 线路：主表所有默认路由的出接口（多 WAN 时有多条），没有时用识别到的 WAN 口；
        # 再补上 interface-list WAN 的成员，和策略路由分表（每条线路的默认路由放在自定义 routing-table）里的 WAN 出口
        names = []
        lan = {sv.get("interface") for sv in extra["servers"] or [] if sv.get("disabled") != "true"}
        by_name = {i.get("name"): i for i in ifaces}
        pppoe = {p.get("name"): p for p in extra["pppoe"] or []}
        dhcpc = {d.get("interface"): d for d in extra["dhcpc"] or []}
        members = [m for m in extra.get("iflist") or [] if isinstance(m, dict) and m.get("disabled") != "true"]
        wan_list = {m.get("interface") for m in members if m.get("list") == "WAN"}
        lan_list = {m.get("interface") for m in members if m.get("list") == "LAN"}

        def add(n):
            if n and n in by_name and n not in names and n not in lan and n not in lan_list:
                names.append(n)   # 开着 DHCP 服务 / 在 LAN 列表里的是 LAN 口，不当 WAN 线路

        for r in routes or []:
            n = _default_route_iface([r])
            if n and n not in names and n not in lan:
                names.append(n)
        routed = set(names)
        for n in sorted(wan_list):
            add(n)
        # 自定义表里的默认路由出口也可能是 LAN 网桥（例如导给旁路由 sing-box），只收看起来像 WAN 的接口
        for r in extra.get("routes_all") or []:
            if (r.get("routing-table") or "main") == "main":
                continue
            n = _default_route_iface([r])
            if n in pppoe or n in dhcpc or n in wan_list or by_name.get(n, {}).get("type") == "pppoe-out":
                add(n)
                routed.add(n)
        if self.wan_name and self.wan_name not in names:
            names.insert(0, self.wan_name)
        # WAN 列表可能同时含 PPPoE 和承载网口；纯承载口不能再次累计同一份流量。
        carriers = {p.get("interface") for n, p in pppoe.items()
                    if n in names and n in by_name and p.get("disabled") != "true"}
        names = [n for n in names if n not in carriers or n in routed or n == self.wan_name]
        old = {w["name"] for w in self.wans}
        current = set(names) & by_name.keys()
        if old != current:
            self._sample_at = None
            self._sample_prev = {n: v for n, v in self._sample_prev.items() if n in current}
        wans = []
        for n in names:
            i = by_name.get(n, {})
            kind = "pppoe" if n in pppoe or i.get("type") == "pppoe-out" else "dhcp" if n in dhcpc else "static"
            ip = next((a.get("address", "").split("/")[0] for a in addrs if a.get("interface") == n
                       and a.get("disabled") != "true"), "")
            rate = self.if_rate.get(n, (0.0, 0.0)) if n in old else (0.0, 0.0)
            wans.append({"name": n, "type": kind, "running": i.get("running") == "true", "ip": ip,
                         "since": i.get("last-link-up-time") or "", "comment": i.get("comment") or "",
                         "rate_up": rate[0], "rate_down": rate[1],
                         "dhcp_status": (dhcpc.get(n) or {}).get("status")})
        self.wans = wans
        # 多 WAN 优先用近期快采样，尚未采到或采样中断时按本轮去重后的线路合计。
        if (len(current) <= 1 or self._sample_at is None
                or now - self._sample_at > 2 * max(2, get_settings().ros_rate_seconds)):
            self.wan_rate = (sum(w["rate_up"] for w in wans), sum(w["rate_down"] for w in wans))

        # DHCP 地址池：容量来自 /ip/pool 的地址范围，已用 = 该 DHCP 服务器的租约数
        pool_size = {p.get("name"): _pool_size(p.get("ranges", "")) for p in extra["pools"] or []}
        used: dict[str, int] = {}
        for le in leases:
            if le.get("disabled") == "true":
                continue
            used[le.get("server") or ""] = used.get(le.get("server") or "", 0) + 1
        servers = [sv for sv in extra["servers"] or [] if sv.get("disabled") != "true"]
        if len(servers) == 1 and "" in used:  # 租约没带 server 字段时，只有一个 DHCP 服务器就算它的
            used[servers[0].get("name")] = used.get(servers[0].get("name"), 0) + used.pop("")
        self.pools = [{"server": sv.get("name"), "interface": sv.get("interface"), "pool": sv.get("address-pool"),
                       "size": pool_size.get(sv.get("address-pool"), 0), "used": used.get(sv.get("name"), 0)}
                      for sv in servers]
        self.lease_list = [{
            "address": le.get("active-address") or le.get("address"), "mac": _mac(le),
            "host_name": le.get("host-name") or le.get("active-host-name") or "", "comment": le.get("comment") or "",
            "server": le.get("server") or "", "status": le.get("status") or "",
            "dynamic": le.get("dynamic") == "true", "expires_after": le.get("expires-after") or "",
            "last_seen": le.get("last-seen") or "",
        } for le in leases]

    def sample(self):
        """只读一次接口计数，算出所有 WAN 线路的合计速率（比 poll 轻得多，可以几秒一次）"""
        with self._lock:
            if not self.enabled or not self.user:
                return
            connection, generation = self._connection(), self._generation
            names = [w["name"] for w in self.wans] or ([self.wan_name] if self.wan_name else [])
            if not names:
                return
        try:
            with self._client(*connection) as c:
                ifaces = self._get(c, "/interface?.proplist=name,rx-byte,tx-byte")
        except Exception:  # noqa: BLE001  采样失败不影响主轮询，下次再试
            return
        with self._lock:
            current = [w["name"] for w in self.wans] or ([self.wan_name] if self.wan_name else [])
            if generation != self._generation or names != current:
                return
            now = time.time()
            previous, self._sample_prev = self._sample_prev, {}
            up = down = 0.0
            got = False
            for i in ifaces:
                n = i.get("name")
                if n not in names:
                    continue
                rx, tx = int(i.get("rx-byte", 0) or 0), int(i.get("tx-byte", 0) or 0)
                prev = previous.get(n)
                self._sample_prev[n] = (now, rx, tx)
                if prev and now > prev[0]:
                    dt = now - prev[0]
                    up += max(tx - prev[2], 0) / dt
                    down += max(rx - prev[1], 0) / dt
                    got = True
            if got:
                self._sample_at = now
                self.samples.append((int(now), up, down))
                self.wan_rate = (up, down)

    def check(self) -> dict:
        """接入自检：检查 RouterOS 上镜像到 ROS-DPI 的 sniff-tzsp 规则（目标端口、是否停用、有没有命中）。

        返回 {checked, rules: [...], issues: [code...]}。没配 ROS API 时 checked=False。
        """
        if not self.enabled or not self.ok:
            return {"checked": False, "rules": [], "issues": []}
        sniff = [r for r in self.mangle if r.get("action") == "sniff-tzsp"]
        # 参照：ROS-DPI 已经收到 DNS 应答时，DNS 规则的目标地址和端口就是对的（端口映射可能不是 37008:37008）；
        # 否则退回和本机监听端口比较
        dns_ok = self.engine.stats.get("dns_answers", 0) > 0
        ref = next(((r.get("sniff-target"), int(r.get("sniff-target-port") or 37008)) for r in sniff
                    if _rule_kind(r) == "dns" and r.get("disabled") != "true"), None) if dns_ok else None
        port = ref[1] if ref else get_settings().tzsp_port
        rules, issues = [], []
        for r in sniff:
            kind = _rule_kind(r)
            probs = []
            if r.get("disabled") == "true":
                probs.append("disabled")
            tport = int(r.get("sniff-target-port") or 37008)
            if tport != port:
                probs.append("port")
            if ref and r.get("sniff-target") and r.get("sniff-target") != ref[0] and r["_family"] == "ipv4":
                probs.append("target")
            rules.append({"id": r.get(".id"), "family": r["_family"], "chain": r.get("chain"), "kind": kind,
                          "protocol": r.get("protocol") or "", "comment": r.get("comment") or "",
                          "target": r.get("sniff-target") or "", "target_port": tport,
                          "packets": int(r.get("packets") or 0), "disabled": r.get("disabled") == "true", "problems": probs})
        # 规则存在但有问题（端口 / 地址 / 停用）时，按规则逐条给修改命令；只有完全没有某类规则时才建议新增
        if any(x["problems"] for x in rules):
            issues.append("rule_problem")
        if not any(x["kind"] == "dns" for x in rules):
            issues.append("no_dns")
        if not any(x["kind"] == "sni" for x in rules):
            issues.append("no_sni")
        elif not any(x["kind"] == "sni" and x["protocol"] == "udp" for x in rules):
            issues.append("no_quic")
        # 有 IPv6 公网地址却只有 IPv4 的嗅探规则：走 IPv6 的 DNS 应答和握手全都看不到（国内运营商默认下发 IPv6）
        if self.has_ipv6 and any(x["family"] == "ipv4" for x in rules) and                 not any(x["family"] == "ipv6" and not x["disabled"] for x in rules):
            issues.append("no_ipv6")
        fasttrack = self.ip_settings.get("ipv4-fasttrack-active") == "true"
        # FastTrack 规则已经加了 connection-bytes（连接开头几 KB 不走 FastTrack）时握手照样镜像得到，不算问题；
        # 读不到 filter 表（权限不够时是空列表）时按旧办法提示
        ft_rules = [r for r in (self.filter_rules or []) if r.get("action") == "fasttrack-connection"
                    and r.get("disabled") != "true"]
        ft_limited = bool(ft_rules) and all(r.get("connection-bytes") for r in ft_rules)
        if fasttrack and not ft_limited:
            issues.append("fasttrack")
        # IPv6 的 FastTrack 没有 ipv4-fasttrack-active 这样的状态位，直接看规则：启用了且没限定 connection-bytes 就提示
        if any(r.get("action") == "fasttrack-connection" and r.get("disabled") != "true" and not r.get("connection-bytes")
               for r in self.filter6_rules):
            issues.append("fasttrack6")
        previous, packets = self._sni_hits
        if (previous is not None and packets is not None and packets >= 200 and packets > previous
                and not {"no_sni", "rule_problem", "fasttrack", "fasttrack6"}.intersection(issues)):
            now, stats = time.time(), self.engine.stats
            if now - self.engine.started_at > 600 and (
                    stats["sni_tls"] + stats["sni_quic"] == 0 or now - stats["last_sni"] > 600):
                issues.append("sni_no_data")
        return {"checked": True, "port": port, "target": ref[0] if ref else None, "rules": rules, "issues": issues,
                "fasttrack": fasttrack, "fasttrack_limited": fasttrack and ft_limited}

    def status(self) -> dict:
        r = self.resource if isinstance(self.resource, dict) else {}
        return {
            "enabled": self.enabled, "source": self.source, "ok": self.ok, "error": self.error, "last_poll": self.last_poll,
            "last_success": self.last_success, "identity": self.identity, "version": r.get("version"), "board": r.get("board-name"),
            "uptime": r.get("uptime"), "cpu_load": _int(r.get("cpu-load")),
            "mem_total": _int(r.get("total-memory")), "mem_free": _int(r.get("free-memory")),
            "wan_interface": self.wan_name,
        }


def _cert_verification_failed(error: BaseException | None) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(error):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def _explain(e: Exception) -> str:
    """常见错误翻译成可操作的提示。"""
    if isinstance(e, httpx.DecodingError):
        return ("该地址返回的不是 RouterOS REST 数据，可能指向其他设备、WebFig 或代理登录页。"
                f"请检查地址和端口，确认 RouterOS 为 7.1+；请求：GET {e.request.url.path}")
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        # 只显示路径，不回显 URL 中的账号、查询参数或 Authorization。
        where = f"；请求：{e.request.method} {e.request.url.path}"
        if code == 401:
            return "RouterOS 拒绝登录（401）：检查用户名 / 密码、用户组的 rest-api 权限，以及用户的 address 是否允许平台实际来源 IP" + where
        if code == 403:
            return ("RouterOS 拒绝 REST 访问（403）：检查用户组的 read、api、rest-api 权限；"
                    "若版本支持 /ip service webserver，检查对应的 rest-plain / rest-secure 是否启用" + where)
        detail = _ros_detail(e.response)
        if code == 400:
            return ("RouterOS 返回 HTTP 400" + (f"（{detail}）" if detail else "") +
                    "：请结合返回原因和请求路径排查。确认协议与端口匹配（HTTP 对应 www，默认 80；HTTPS 对应 www-ssl，默认 443），"
                    "地址只填 http(s)://路由器IP[:端口]；REST 需要 RouterOS 7.1+，HTTP 需要 7.9+。"
                    "能登录 WebFig 不代表 REST 可用，用户组需有 read、api、rest-api 权限" + where)
        hint = "；检查用户组的 read、api、rest-api 权限" if code == 500 and ("not allowed" in detail or "permissions" in detail) else ""
        return f"RouterOS 返回 HTTP {code}" + (f"（{detail}）" if detail else "") + hint + where
    if isinstance(e, httpx.ConnectError):
        if _cert_verification_failed(e):
            return "RouterOS 的 HTTPS 证书校验失败：路由器用自签证书时，请取消勾选「校验 HTTPS 证书」"
        return ("连不上 RouterOS：检查 RouterOS 地址，并确认 /ip service 中 www-ssl（或 www）已启用；"
                "HTTPS 的 www-ssl 必须绑定证书（Certificate 不能为 none），取消证书校验不能代替配置服务端证书")
    if isinstance(e, httpx.TimeoutException):
        return "连接 RouterOS 超时：检查 RouterOS 地址 与防火墙"
    return f"RouterOS 响应异常（{type(e).__name__}）"


def _ros_json(resp: httpx.Response):
    # RouterOS 可能原样返回 host-name 中的非 UTF-8 字节和备注中的控制字符。
    return json.loads(resp.content.decode("utf-8", "replace"), strict=False)


def _ros_detail(resp: httpx.Response) -> str:
    """RouterOS REST 出错时的响应体形如 {"error":400,"message":"Bad Request","detail":"no such command"}"""
    try:
        body = _ros_json(resp)
    except Exception:  # noqa: BLE001  不是 JSON（例如别的 Web 服务的错误页）
        return ""
    if not isinstance(body, dict):
        return ""
    return str(body.get("detail") or body.get("message") or "")[:200]


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _pool_size(ranges: str) -> int:
    """"192.168.88.10-192.168.88.254,10.0.0.0/24" → 地址数"""
    n = 0
    for part in (ranges or "").split(","):
        part = part.strip()
        try:
            if "-" in part:
                a, b = (ipaddress.ip_address(x.strip()) for x in part.split("-", 1))
                n += int(b) - int(a) + 1
            elif "/" in part:
                n += ipaddress.ip_network(part, strict=False).num_addresses
            elif part:
                ipaddress.ip_address(part)
                n += 1
        except ValueError:
            continue
    return n


def _default_route_iface(routes) -> str:
    """默认路由的出接口：immediate-gw 形如 "10.0.0.1%ether1"，PPPoE 时 gateway 直接是接口名。"""
    for r in routes or []:
        if r.get("active") not in ("true", True) and len(routes) > 1:
            continue
        gw = r.get("immediate-gw") or r.get("gateway") or ""
        if "%" in gw:
            return gw.split("%", 1)[1]
        if gw and not gw[0].isdigit():
            return gw
    return ""


def _make():
    from app.engine import engine
    return RosPoller(engine)


poller = _make()
