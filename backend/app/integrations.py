"""外部数据源（可选）：旁路代理的 Clash API 和内网 DNS 查询日志。

为什么需要：
- 终端走旁路代理时，代理回给终端的下载流量常常走二层直达、不经过路由器；路由器只看到代理自己连服务器的加密隧道，
  认不出任何应用。Clash API 的 /connections 直接给出每条连接的来源终端、域名和上下行字节，最准。
- 终端向内网 DNS（同一网段）查询不经过路由器，DNS 嗅探看不到；MosDNS 审计日志给出“哪台终端查了哪个域名、解析出哪些 IP”。
- 双层 NAT（如爱快在路由器下面又挂一层内网）时，下级客户端的 DNS 被爱快代理，路由器侧更看不到；
  它们真正的 DNS 服务器（如爱快下游的 AdGuard Home）的查询日志就是域名的来源。

地址、密钥每个人都不一样：在网页 系统设置 → 外部数据源 里填写（存在数据库 settings 表），环境变量作为默认值。都不填就不启用。
"""
import ipaddress
import re
import threading
import time
from concurrent.futures import Future
from copy import copy
from datetime import datetime, timezone
from functools import lru_cache, wraps
from urllib.parse import urlparse

import httpx

from app.config import get_settings

SOURCES = ("singbox", "mosdns", "oxidns", "smartdns", "localdns", "adguard", "technitium")
SECRETS = {"singbox": "singbox_secret", "adguard": "adguard_password", "oxidns": "oxidns_password",
           "smartdns": "smartdns_password", "technitium": "technitium_token"}
KEYS = ("log_sources", "proxy_ips", *(name + "_url" for name in SOURCES),
        "adguard_username", "oxidns_username", "smartdns_username", *SECRETS.values())


@lru_cache(maxsize=1)
def _poll_ssl_context():
    """复用信任库，避免每 5 秒轮询都重载证书；保留 HTTPX 默认验证和环境配置。"""
    return httpx.create_ssl_context()


def _no_userinfo(url: str) -> str:
    """状态接口里的地址去掉 user:pass@（/api/system 只读用户也能看）"""
    return re.sub(r"://[^/]*@", "://", (url or "").split("?")[0].split("#")[0])


def effective(db_values: dict) -> dict:
    """网页填写的值优先，其次环境变量"""
    s = get_settings()
    cfg = {k: (db_values.get(k) if db_values.get(k) is not None else getattr(s, k, "")) or ""
           for k in KEYS if k != "log_sources"}
    selected = db_values.get("log_sources")
    if selected is None:
        selected = getattr(s, "log_sources", None)
    if selected is None:
        cfg["log_sources"] = [k for k in SOURCES if cfg[k + "_url"].strip()]
    else:
        names = {v.strip() for v in selected.split(",")}
        cfg["log_sources"] = [k for k in SOURCES if k in names]
    return cfg


class _SourceError(Exception):
    """消息直接显示给用户"""


class _ApiNotFound(_SourceError):
    """上游没有这个接口"""


def _err(e: Exception) -> str:
    if isinstance(e, _SourceError):
        return str(e)
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 401:
            return "认证失败（401）：请检查账号、密码或密钥"
        return f"HTTP {code}：{e.request.url.path}"
    if isinstance(e, httpx.ConnectError):
        return "连不上：检查地址和端口，以及对方是否允许本机访问"
    if isinstance(e, httpx.TimeoutException):
        return "连接超时"
    return f"请求失败（{type(e).__name__}）"


_config_lock = threading.RLock()


def _locked(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        with _config_lock:
            return fn(*args, **kwargs)
    return call


class _Poller:
    _inflight = None
    _generation = 0

    def poll(self, *, executor=None):
        # 定时任务遇忙跳过；测试按钮共用本轮结果，等待不占用轮询线程。
        with _config_lock:
            if not self.enabled:
                return
            if self._inflight is not None:
                return self._inflight if executor else None
            self._inflight = Future()
            request = copy(self)  # 固定地址和凭据，网络请求不修改游标
            if isinstance(self, AdguardPoller):
                self._client = None  # 会话由本轮独占
            if executor:
                executor.submit(self._run, request)
                return self._inflight
        self._run(request)

    def _run(self, request):
        try:
            try:
                data = request._fetch()
            except Exception as ex:  # noqa: BLE001
                if isinstance(request, AdguardPoller):
                    request._close_client()
                with _config_lock:
                    if self._generation == request._generation:
                        self.ok, self.error, self.last = False, _err(ex), int(time.time())
                return
            with _config_lock:
                if self._generation != request._generation:
                    if isinstance(request, AdguardPoller):
                        request._close_client()
                    return
                if isinstance(request, AdguardPoller):
                    self._client = request._client
                self._consume(data)
        finally:
            with _config_lock:
                self._inflight = None
                request._inflight.set_result(request._generation == self._generation)


class SingboxPoller(_Poller):
    """每隔几秒读一次 /connections，按连接 id 计算新增字节，交给引擎按“终端 + 域名”记账"""

    def __init__(self, engine):
        self.engine = engine
        self.url = ""
        self.secret = ""
        self.ok = False
        self.error = ""
        self.last = 0
        self.conns = 0
        self.bytes = 0
        self.version = ""
        self._prev: dict[str, tuple[int, int]] | None = None
        self._counted = set()

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @staticmethod
    def route_info(c: dict) -> tuple[str, str, str, list[str]]:
        """(出口节点, 策略组, 规则, 可用来认应用的名字)。chains 是 [节点, …, 策略组]；
        rule 形如 "rule_set=Telegram0 => route(✈️ Telegram)"、"rule_set=[A0 B0] => route(X)"、final"""
        chains = [x for x in (c.get("chains") or []) if x]
        node, group = (chains[0], chains[-1]) if chains else ("", "")
        rule = (c.get("rule") or "").strip()
        names = []
        m = re.match(r"^\s*rule_set=\[?([^\]=]*?)\]?\s*=>", rule)
        if m:
            names += m.group(1).split()
        names += chains[1:]
        return node, group, rule[:120], names

    @_locked
    def configure(self, url: str, secret: str):
        url = (url or "").strip().rstrip("/")
        secret = secret or ""
        if url != self.url or secret != self.secret:
            self._generation += 1
            self._prev = None
            self._counted.clear()
            self.conns = self.bytes = self.last = 0
            self.ok, self.error, self.version = False, "", ""
        self.url, self.secret = url, secret

    def host_ip(self) -> str | None:
        try:
            h = urlparse(self.url).hostname
            ipaddress.ip_address(h)
            return h
        except (ValueError, TypeError):
            return None

    def _get(self, path: str):
        headers = {"Authorization": f"Bearer {self.secret}"} if self.secret else {}
        r = httpx.get(self.url + path, headers=headers, timeout=8.0, verify=_poll_ssl_context())
        r.raise_for_status()
        return r.json()

    def _fetch(self):
        data = self._get("/connections")
        connections = data["connections"] or []
        version = self.version
        if not version:
            try:
                version = (self._get("/version") or {}).get("version", "")
            except Exception:  # noqa: BLE001
                pass
        return connections, version

    def _consume(self, data):
        connections, self.version = data
        # 两端时钟未必一致，首轮只记基线，宁可少算启动期间的流量。
        baseline = self._prev is None
        prev = {} if baseline else self._prev
        now = time.time()
        seen = {}
        for c in connections:
            cid = c.get("id")
            up, down = int(c.get("upload") or 0), int(c.get("download") or 0)
            seen[cid] = (up, down)
            if baseline:
                continue
            pu, pd = prev.get(cid, (0, 0))
            du, dd = max(up - pu, 0), max(down - pd, 0)
            if du or dd:
                m = c.get("metadata") or {}
                self.engine.add_proxy_conn(
                    src=m.get("sourceIP") or "", sport=int(m.get("sourcePort") or 0),
                    host=(m.get("host") or m.get("sniffHost") or "").strip().lower().rstrip("."),
                    dst=m.get("destinationIP") or "", dport=int(m.get("destinationPort") or 0),
                    network=m.get("network") or "tcp", up=du, down=dd, route=self.route_info(c), new=cid not in self._counted,
                    now=now)
                self._counted.add(cid)  # 首次有增量时计一次连接
                self.bytes += du + dd
                prev[cid] = (up, down)
        self._counted.intersection_update(seen)
        self._prev = seen
        self.conns = len(seen)
        self.ok, self.error, self.last = True, "", int(now)

    def status(self) -> dict:
        return {"enabled": self.enabled, "url": _no_userinfo(self.url), "has_secret": bool(self.secret), "ok": self.ok,
                "error": self.error, "last": self.last, "conns": self.conns, "bytes": self.bytes,
                "version": self.version, "proxy_ip": self.host_ip()}


class MosdnsPoller(_Poller):
    """读 MosDNS 审计日志或 sbwml stats_api（最新的在前），把新出现的应答交给引擎。"""

    PAGE = 500
    AUDIT = "/api/v2/audit/logs"
    STATS = "/plugins/stats_collector/api/v1/logs"

    def __init__(self, engine):
        self.engine = engine
        self.url = ""
        self.ok = False
        self.error = ""
        self.last = 0
        self.answers = 0
        self._mark: tuple[str, str] | None = None  # 上次处理到的 (query_time, trace_id)
        self._stats_mark: tuple[int, int] | None = None
        self._api = None

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @_locked
    def configure(self, url: str):
        url = (url or "").strip()
        if url != self.url:
            self._generation += 1
            self._mark = self._stats_mark = self._api = None
            self.ok, self.error, self.last, self.answers = False, "", 0, 0
        self.url = url

    def _fetch(self):
        parsed = urlparse(self.url)
        base = parsed._replace(query="", fragment="").geturl().rstrip("/")
        plugin = re.search(r"/plugins/[^/]+", parsed.path)
        if plugin:
            path = parsed.path[:plugin.end()] + "/api/v1/logs"
            paths = [(self.STATS, parsed._replace(path=path, query="", fragment="").geturl())]
        elif base.endswith(self.AUDIT):
            paths = [(self.AUDIT, base)]
        else:
            paths = [(self.AUDIT, base + self.AUDIT), (self.STATS, base + self.STATS)]
            if self._api == self.STATS:
                paths.reverse()
        for api, url in paths:
            stats = api == self.STATS
            params = {"limit": self.PAGE, "offset": 0} if stats else {"limit": self.PAGE, "page": 1}
            r = httpx.get(url, params=params, timeout=8.0, verify=_poll_ssl_context())
            if r.status_code == 404 and len(paths) == 2:
                continue
            r.raise_for_status()
            return api, (r.json() or {}).get("items" if stats else "logs") or []
        raise _ApiNotFound(f"{self.AUDIT} 和 {self.STATS} 均返回 404，sbwml 版请开启「API／统计收集」，端口一般为 9091")

    def _consume(self, data):
        self._api, logs = data
        if self._api == self.STATS:
            self._consume_stats(logs)
        else:
            self._consume_audit(logs)
        self.ok, self.error, self.last = True, "", int(time.time())

    def _consume_stats(self, logs):
        # 秒数优先，重启后序号可从零开始。时钟回拨时本批不重计，游标仍跟到最新一条。
        entries = {}
        for x in logs:
            try:
                sec, seq = x["id"].split("-")
                entries[int(sec), int(seq)] = x
            except (KeyError, AttributeError, TypeError, ValueError):
                continue
        for mark, x in reversed(entries.items()):
            if (self._stats_mark and mark <= self._stats_mark) or x.get("is_blocked"):
                continue
            self._add_answer(x, stats=True)
        if entries:
            self._stats_mark = max(entries)

    def _consume_audit(self, logs):
        new = []
        for x in logs:  # 最新的在前，遇到上次处理过的就停
            mark = (x.get("query_time") or "", str(x.get("trace_id") or ""))
            if self._mark and mark <= self._mark:
                break
            new.append(x)
        if logs:
            self._mark = max((x.get("query_time") or "", str(x.get("trace_id") or "")) for x in logs)
        for x in reversed(new):
            self._add_answer(x, stats=False)

    def _add_answer(self, x, *, stats):
        try:
            client = (x.get("client_ip") or "").strip()
            name = (x.get("domain" if stats else "query_name") or "").strip().lower().rstrip(".")
            ips, cnames = [], []
            for a in x.get("answers") or []:
                t, d = a.get("type"), (a.get("data") or "").strip()
                if t in ("A", "AAAA") and d:
                    if stats:
                        d = str(ipaddress.ip_address(d))
                        if d in ("0.0.0.0", "::", "127.0.0.1", "::1"):
                            continue
                    ips.append((d, int(a.get("ttl") or 0)))
                elif t == "CNAME" and d:
                    cnames.append(d.lower().rstrip("."))
        except (AttributeError, TypeError, ValueError, OverflowError):
            return
        if ips and name:
            self.engine.add_dns_answer(client, name, ips, cnames, source="mosdns")
            self.answers += 1

    def status(self) -> dict:
        return {"enabled": self.enabled, "url": _no_userinfo(self.url), "ok": self.ok, "error": self.error,
                "last": self.last, "answers": self.answers}


class LocalDnsPoller(MosdnsPoller):
    """读 LocalDNS 的查询日志（GET /api/v1/querylog/entries，最新的在前）：终端 + IP → 域名。

    和 MosDNS 审计日志格式相近，区别：query_time 是毫秒整数；answers 只有 data（IP 或 CNAME，没有类型和 TTL）；
    trace_id 常为空，同一毫秒会有好几条（A / AAAA 各一条）。所以按“最近处理到的毫秒 + 这一毫秒里处理过的条目”去重，
    不能像 MosDNS 那样只比较 (时间, trace_id)，否则同一毫秒后到的条目会被跳过。
    """

    PAGE = 500

    def __init__(self, engine):
        super().__init__(engine)
        self._last_ms = 0
        self._seen_at_last: set = set()

    @_locked
    def configure(self, url: str):
        url = (url or "").strip().rstrip("/")
        if url != self.url:
            self._last_ms, self._seen_at_last = 0, set()
        super().configure(url)

    @staticmethod
    def _key(x: dict) -> tuple:
        return (str(x.get("client_ip") or ""), str(x.get("query_name") or ""), str(x.get("query_type") or ""),
                str(x.get("trace_id") or ""), tuple(str(a.get("data") or "") for a in (x.get("answers") or [])
                                                    if isinstance(a, dict)))

    def _fetch(self):
        r = httpx.get(f"{self.url}/api/v1/querylog/entries", params={"page": 1, "limit": self.PAGE},
                      timeout=8.0, verify=_poll_ssl_context())
        r.raise_for_status()
        return (r.json() or {}).get("logs") or []

    def _consume(self, logs):
        new = []
        for x in logs:
            try:
                t = int(x.get("query_time") or 0)
            except (TypeError, ValueError):
                continue
            if t < self._last_ms or (t == self._last_ms and self._key(x) in self._seen_at_last):
                continue
            new.append((t, x))
        if new:
            top = max(t for t, _ in new)
            if top > self._last_ms:
                self._last_ms, self._seen_at_last = top, set()
            self._seen_at_last |= {self._key(x) for t, x in new if t == self._last_ms}
        for _t, x in sorted(new, key=lambda v: v[0]):
            ips, cnames = [], []
            for a in x.get("answers") or []:
                d = str((a or {}).get("data") or "").strip().rstrip(".") if isinstance(a, dict) else ""
                if not d:
                    continue
                try:
                    ipaddress.ip_address(d)
                    ips.append((d, 0))
                except ValueError:
                    cnames.append(d.lower())
            name = str(x.get("query_name") or "").lower().rstrip(".")
            client = str(x.get("client_ip") or "").strip()
            if ips and name and client:
                self.engine.add_dns_answer(client, name, ips, cnames, source="localdns")
                self.answers += 1
        self.ok, self.error, self.last = True, "", int(time.time())


class AdguardPoller(_Poller):
    """读 AdGuard Home 的查询日志（最新的在前），把新出现的应答交给引擎：终端 + IP → 域名。

    用于双层 NAT（如爱快下游）：路由器看不到下级客户端的 DNS 查询，但它们的查询都记录在
    下游自己的 DNS 服务器上。应答会进引擎的全网 IP→域名表（add_dns_answer），与客户端在哪层 NAT 无关。
    """

    PAGE = 500
    # 查询日志 answer 字段的资源记录行：「域名. TTL IN A|AAAA|CNAME 值」
    _RR = re.compile(r"(\S+)\s+(\d+)\s+IN\s+(A|AAAA|CNAME)\s+(\S+)", re.IGNORECASE)

    def __init__(self, engine):
        self.engine = engine
        self.url = ""
        self.username = ""
        self.password = ""
        self.ok = False
        self.error = ""
        self.last = 0
        self.answers = 0
        self._mark: tuple[str, str, str] | None = None  # 上次处理到的 (time, domain, client)
        self._client: httpx.Client | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @_locked
    def configure(self, url: str, username: str, password: str):
        url = (url or "").strip().rstrip("/")
        username, password = (username or "").strip(), password or ""
        if (url, username, password) != (self.url, self.username, self.password):
            self._generation += 1
            self._mark = None
            self._close_client()
            self.ok, self.error, self.last, self.answers = False, "", 0, 0
        self.url, self.username, self.password = url, username, password

    def _close_client(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
        self._client = None

    def _connect(self):
        """登录拿会话；没配账号密码时跳过登录（AdGuard 只在内网监听时可以免认证）"""
        self._close_client()
        self._client = c = httpx.Client(base_url=self.url, timeout=10.0)
        if self.username or self.password:
            r = c.post("/control/login", json={"name": self.username, "password": self.password})
            r.raise_for_status()

    def _fetch(self) -> list:
        if self._client is None:
            self._connect()
        r = self._client.get("/control/querylog", params={"limit": self.PAGE, "response_status": "all"})
        if r.status_code in (401, 403):  # 会话过期：重登一次再取
            self._connect()
            r = self._client.get("/control/querylog", params={"limit": self.PAGE, "response_status": "all"})
        r.raise_for_status()
        return self._entries(r.json())

    @staticmethod
    def _entries(data) -> list:
        # 新版本返回 {"data": [...]}，旧版本 {"entries": [...]} 或直接数组
        if isinstance(data, dict):
            return data.get("data") or data.get("entries") or []
        return data or []

    def _consume(self, entries):
        new = []
        for x in entries:  # 最新的在前，遇到上次处理过的就停
            mark = (str(x.get("time") or ""), str(x.get("domain") or ""), str(x.get("client") or ""))
            if self._mark and mark <= self._mark:
                break
            new.append(x)
        if entries:
            self._mark = max((str(x.get("time") or ""), str(x.get("domain") or ""), str(x.get("client") or ""))
                             for x in entries)
        for x in reversed(new):
            parsed = self._parse_entry(x)
            if parsed:
                name, ips, cnames, client = parsed
                self.engine.add_dns_answer(client, name, ips, cnames, source="adguard")
                self.answers += 1
        self.ok, self.error, self.last = True, "", int(time.time())

    @classmethod
    def _parse_entry(cls, x: dict):
        """返回 (域名, [(IP, TTL)...], [CNAME...], 客户端IP)；没有 A/AAAA 应答（被拦截、NXDOMAIN）时返回 None"""
        name = (x.get("domain") or (x.get("question") or {}).get("name") or "").strip().lower().rstrip(".")
        client = (x.get("client_ip") or x.get("client") or "").strip()
        answer = x.get("answer")
        ips, cnames = [], []
        if isinstance(answer, (list, tuple)):
            for v in answer:
                if isinstance(v, dict):
                    typ = str(v.get("type") or "").upper()
                    val = str(v.get("value") or "").strip().rstrip(".")
                    ttl = int(v.get("ttl") or 0)
                    if typ == "CNAME" and val:
                        cnames.append(val.lower())
                    elif typ in ("A", "AAAA") and val:
                        try:
                            ipaddress.ip_address(val)
                        except ValueError:
                            continue
                        ips.append((val, ttl))
                else:
                    cls._parse_rr(str(v), ips, cnames)
        else:
            if isinstance(answer, dict):
                answer = "\n".join(str(v) for v in answer.values())
            cls._parse_rr(str(answer or ""), ips, cnames)
        if not ips or not name or not client:
            return None
        return name, ips, cnames, client

    @classmethod
    def _parse_rr(cls, text: str, ips: list, cnames: list):
        for line in text.splitlines():
            m = cls._RR.search(line)
            if not m:
                continue
            typ, val = m.group(3).upper(), m.group(4).rstrip(".")
            ttl = int(m.group(2) or 0)
            if typ == "CNAME":
                cnames.append(val.lower())
            elif typ in ("A", "AAAA"):
                try:
                    ipaddress.ip_address(val)
                except ValueError:
                    continue
                ips.append((val, ttl))

    def status(self) -> dict:
        return {"enabled": self.enabled, "url": _no_userinfo(self.url), "ok": self.ok, "error": self.error,
                "last": self.last, "answers": self.answers}


class _DnsPoller(_Poller):
    PAGE = 500
    BAD_RECORD = (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError)

    def __init__(self, engine):
        self.engine = engine
        self.url = self.username = self.password = self.error = ""
        self.ok = False
        self.last = self.answers = 0
        self._reset()

    @property
    def enabled(self):
        return bool(self.url)

    def status(self):
        return {"enabled": self.enabled, "url": _no_userinfo(self.url), "ok": self.ok, "error": self.error,
                "last": self.last, "answers": self.answers}

    def _reset(self):
        self._mark = None

    @_locked
    def configure(self, url, username="", password=""):
        cfg = (url.strip().rstrip("/"), username.strip(), password)
        if cfg != (self.url, self.username, self.password):
            self._reset()
            self._generation += 1
            self.url, self.username, self.password = cfg
            self.ok, self.error, self.last, self.answers = False, "", 0, 0

    def _answer(self, client, name, records):
        # 三种日志都可能混有拦截应答、非地址记录和坏行。
        client = str(ipaddress.ip_address(client.strip()))
        name = name.strip().lower().rstrip(".")
        if not name or len(name) > 253:
            return
        ips, cnames = [], []
        for typ, raw, ttl in records:
            if not isinstance(raw, str) or not raw.strip():
                continue
            value = raw.strip().rstrip(".")
            if typ == "CNAME":
                cnames.append(value.lower())
            elif typ in ("A", "AAAA", "IP"):
                try:
                    ip = ipaddress.ip_address(value)
                    if not ip.is_unspecified and not ip.is_loopback:
                        ips.append((str(ip), int(ttl or 0)))
                except (ValueError, TypeError, OverflowError):
                    continue
        if ips:
            self.engine.add_dns_answer(client, name, ips, cnames, source=self.source)
            self.answers += 1


class OxiDnsPoller(_DnsPoller):
    source = "oxidns"
    OVERLAP = 10_000   # created_at_ms 是查询开始时间，慢查询会晚于后来的快查询落库：每轮往回多取 10 秒再去重

    def _reset(self):
        self._mark = None
        self._seen = set()

    def _fetch(self):
        base = self.url.split("?")[0].rstrip("/")
        if not re.search(r"/api/plugins/[^/]+(?:/records)?$", base):
            base += "/api/plugins/query_recorder/records"
        elif not base.endswith("/records") or base.endswith("/plugins/records"):
            base += "/records"
        auth = (self.username, self.password) if self.username or self.password else None
        params = {"limit": self.PAGE, "since_ms": max(0, self._mark[0] - self.OVERLAP) if self._mark else 0}
        entries = {}
        for _ in range(4):
            r = httpx.get(base, params=params.copy(), auth=auth, timeout=8, verify=_poll_ssl_context())
            if r.status_code == 404:
                raise _ApiNotFound("404：请在 OxiDNS 启用 query_recorder 插件，标签不同请填写完整的 /api/plugins/<tag>/records 地址")
            r.raise_for_status()
            data = r.json()
            if data.get("ok") is False or not isinstance(data.get("records"), list):
                raise _SourceError("OxiDNS 查询失败，请检查插件地址")
            if not data["records"] and not entries and params["since_ms"]:
                # 重启或时钟回拨后时间过滤可能一直为空，重新探测最新记录。
                params["since_ms"] = 0
                continue
            for x in data["records"]:
                try:
                    mark = (int(x["created_at_ms"]), int(x["id"]))
                    if 0 <= mark[0] < 2**63 and mark[1] >= 0:
                        entries[mark] = x
                except self.BAD_RECORD:
                    continue
            cursor = data.get("next_cursor")
            if not cursor or cursor == params.get("cursor"):
                break
            params["cursor"] = cursor
        return entries

    def _consume(self, entries):
        for mark, x in sorted(entries.items()):
            if mark in self._seen:
                continue
            if not x.get("has_response") or x.get("error") or x.get("rcode") != "NoError":
                continue
            try:
                self._answer(x["client_ip"], x["questions_json"][0]["name"], (
                    (a["rr_type"], a.get("payload_text") or (a.get("payload") or {}).get("ip"), a.get("ttl"))
                    for a in x["answers_json"] if isinstance(a, dict)))
            except self.BAD_RECORD:
                continue
        self._mark, self._seen = max(entries, default=None), set(entries)
        self.ok, self.error, self.last = True, "", int(time.time())


class TechnitiumPoller(_DnsPoller):
    source = "technitium"
    OVERLAP = 30

    def _reset(self):
        self._logger = None
        self._path = "/api/logs/query"
        self._form = False
        self._mark = 0
        self._seen = set()

    def configure(self, url, token):
        super().configure(url, "", token.strip())

    def _api_request(self, path, params):
        if not self.password:
            raise _SourceError("请填写 Technitium DNS 的 API token")
        url = self.url + path
        # 旧版支持表单参数，禁止将令牌拼进 URL 或回显服务端错误内容。
        if not self._form:
            r = httpx.get(url, headers={"Authorization": "Bearer " + self.password}, params=params,
                          timeout=8, verify=_poll_ssl_context())
            if r.status_code == 200 and r.json().get("status") == "invalid-token" and path == "/api/apps/list":
                self._form = True
        if self._form:
            r = httpx.post(url, data={**params, "token": self.password}, timeout=8, verify=_poll_ssl_context())
        if r.status_code == 404:
            raise _ApiNotFound("404：请检查 Technitium DNS 地址及 Query Logs (Sqlite) 应用")
        r.raise_for_status()
        data = r.json()
        if data.get("status") == "invalid-token":
            raise _SourceError("Technitium DNS 认证失败，请检查 API token 是否有效")
        if data.get("status") != "ok":
            raise _SourceError("Technitium DNS 查询失败，请检查应用及日志查看权限")
        return data["response"]

    def _discover(self):
        for app in self._api_request("/api/apps/list", {}).get("apps", []):
            for item in app.get("dnsApps", []):
                if item.get("isQueryLogger") and app.get("name") and item.get("classPath"):
                    return {"name": app["name"], "classPath": item["classPath"]}
        raise _SourceError("请在 Technitium DNS 安装 Query Logs (Sqlite) 应用")

    def _query(self, params):
        try:
            return self._api_request(self._path, params)
        except _ApiNotFound:
            if self._path != "/api/logs/query":
                raise
        self._path = "/api/queryLogs"
        return self._api_request(self._path, params)

    def _fetch(self):
        cached = self._logger is not None
        logger = self._logger or self._discover()
        params = {**logger, "descendingOrder": "true", "pageNumber": 1, "entriesPerPage": self.PAGE}
        if self._mark:
            params["start"] = datetime.fromtimestamp(self._mark - self.OVERLAP, timezone.utc).isoformat()
        try:
            page = self._query(params)
        except _SourceError:
            if not cached:
                raise
            logger = self._discover()
            self._path = "/api/logs/query"
            params.update(logger)
            page = self._query(params)
        entries = list(page["entries"])
        # 首次只取最新一页，后续在重叠窗口内翻页；空窗口时探测日志库重建或时钟回拨。
        if self._mark and not entries:
            params.pop("start")
            entries = self._query(params)["entries"]
        elif self._mark:
            for number in range(2, min(8, int(page.get("totalPages", 1))) + 1):
                entries.extend(self._query({**params, "pageNumber": number})["entries"])
        return logger, self._path, self._form, entries

    def _consume(self, data):
        self._logger, self._path, self._form, entries = data
        latest = 0
        for x in reversed(entries):
            try:
                stamp = datetime.fromisoformat(x["timestamp"].replace("Z", "+00:00"))
                if not stamp.tzinfo:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                ts = stamp.timestamp()
                latest = max(ts, latest)
                if x.get("rcode") != "NoError" or not x.get("answer"):
                    continue
                # rowNumber 是当前查询结果的行号，翻页或新增记录时会变化。
                key = (ts, x["clientIpAddress"], x["qname"], x.get("qtype"), x["answer"])
                if key in self._seen or ts < self._mark - self.OVERLAP:
                    continue
                records = []
                for part in x["answer"].split(","):
                    typ, _, value = part.strip().partition(" ")
                    records.append((typ, value, 0) if value else ("IP", typ, 0))
                self._answer(x["clientIpAddress"], x["qname"], records)
                self._seen.add(key)
            except self.BAD_RECORD:
                continue
        if latest > self._mark or latest < self._mark - self.OVERLAP:
            self._mark = latest
        self._seen = {k for k in self._seen if self._mark - self.OVERLAP <= k[0] <= self._mark}
        self.ok, self.error, self.last = True, "", int(time.time())


class SmartDnsPoller(_DnsPoller):
    source = "smartdns"
    RETRY = 2
    LOGIN_RETRY = 65
    _line = re.compile(r"^(?:\[[^\]]+\]\s*)?(\S+) query ([^,]+), type \d+, time \d+ms, speed: [\d.-]+ms, group .*?, result (.*)$")
    _missing = "404：请安装 smartdns-ui 插件并检查地址"

    def __init__(self, engine):
        self._thread = None
        super().__init__(engine)
        # 工作线程不取全局配置锁，切换站点持锁等待退出时不会死锁。
        self._stream_lock = threading.Lock()

    def _reset(self):
        self.stop()

    @_locked
    def stop(self):
        if self._thread is not None:
            with self._stream_lock:
                self._stop.set()
            self._thread.join()
            self._thread = None

    @_locked
    def poll(self, *, executor=None):
        if not self.enabled:
            return
        if not self._thread or not self._thread.is_alive():
            self._stop = threading.Event()
            self._ready = Future()
            self._thread = threading.Thread(target=self._run_stream, args=(self._generation,),
                                            name="smartdns-audit", daemon=True)
            self._thread.start()
        if executor:
            return self._ready

    def _login(self):
        if not self.username or not self.password:
            raise _SourceError("请填写 SmartDNS 账号和密码")
        r = httpx.post(self.url + "/api/auth/login", json={"username": self.username, "password": self.password},
                       timeout=4, verify=_poll_ssl_context())
        if r.status_code == 404:
            raise _ApiNotFound(self._missing)
        if r.status_code in (401, 403, 429):
            raise _SourceError("SmartDNS 登录失败，请检查账号和密码，稍后自动重试")
        r.raise_for_status()
        token = r.json()["token"]
        if not token:
            raise _SourceError("SmartDNS 登录失败，未返回令牌")
        return token

    def _state(self, error=""):
        self.ok, self.error, self.last = not error, error, int(time.time())
        if not self._ready.done():
            self._ready.set_result(True)

    def _run_stream(self, generation):
        from websockets.exceptions import ConnectionClosed, InvalidStatus
        from websockets.sync.client import connect

        delay = self.RETRY
        while not self._stop.is_set():
            logged_in = False
            try:
                token = self._login()
                logged_in = True
                if self._stop.is_set():
                    break
                uri = "ws" + self.url[4:] + "/api/log/audit/stream"
                # 固定目标主机和端口，拒绝携带令牌跨站重定向。
                parts = urlparse(uri)
                with connect(uri, address=(parts.hostname, parts.port or (443 if parts.scheme == "wss" else 80)),
                             additional_headers={"Authorization": "Bearer " + token}, proxy=None,
                             compression=None, max_size=65536, max_queue=4, open_timeout=4, close_timeout=1) as ws:
                    # 未启用审计时服务端握手后立即发 4003，等首帧或短暂空闲再报告成功。
                    try:
                        first = ws.recv(timeout=0.3)
                    except TimeoutError:
                        first = None
                    self._state()
                    if first is not None:
                        self._consume_message(first, generation)
                    while not self._stop.is_set():
                        try:
                            message = ws.recv(timeout=1)
                        except TimeoutError:
                            delay = self.RETRY
                            continue
                        self._consume_message(message, generation)
                        delay = self.RETRY
            except ConnectionClosed as ex:
                if ex.rcvd and ex.rcvd.code == 4003:
                    self._state("请在 smartdns.conf 设置 audit-enable yes")
                    delay = self.LOGIN_RETRY
                else:
                    self._state("SmartDNS 审计连接断开，稍后自动重连")
            except InvalidStatus as ex:
                code = ex.response.status_code
                self._state(self._missing if code == 404 else f"SmartDNS 审计连接失败（HTTP {code}）")
            except Exception as ex:  # noqa: BLE001
                self._state(_err(ex))
                if not logged_in:
                    delay = max(delay, self.LOGIN_RETRY)
            self._stop.wait(delay)
            delay = min(delay * 2, 300)
        if not self._ready.done():
            self._ready.set_result(False)

    def _consume_message(self, message, generation):
        if not isinstance(message, bytes) or message[:1] != b"\0":
            return
        for line in message[1:].decode("utf-8", "replace").splitlines():
            match = self._line.match(line)
            if not match:
                continue
            client, name, result = match.groups()
            with self._stream_lock:
                if generation != self._generation or self._stop.is_set():
                    return
                try:
                    self._answer(client, name, (("IP", ip, 0) for ip in result.split(",")))
                    self.last = int(time.time())
                except self.BAD_RECORD:
                    continue


def _make():
    from app.engine import engine
    return (SingboxPoller(engine), MosdnsPoller(engine), AdguardPoller(engine), LocalDnsPoller(engine),
            OxiDnsPoller(engine), SmartDnsPoller(engine), TechnitiumPoller(engine))


singbox, mosdns, adguard, localdns, oxidns, smartdns, technitium = _make()


def pollers():
    return {"singbox": singbox, "mosdns": mosdns, "oxidns": oxidns, "smartdns": smartdns,
            "localdns": localdns, "adguard": adguard, "technitium": technitium}


SITE_KEY = "integrations_site"   # 多站点（0.7.0）：外部数据源都接到哪个站点（默认站点）


@_locked
def bind(slug: str | None):
    """外部数据源喂给哪个站点的 Engine。换站点时把旧站点的旁路代理设置清掉"""
    from app.sites import registry
    from app.models import DEFAULT_SITE
    e = registry.get(slug or DEFAULT_SITE) or registry.get(DEFAULT_SITE)
    old = singbox.engine
    if old is not e:
        old.set_proxy(set(), False)
    for p in pollers().values():
        if p.engine is e:
            continue
        if p is smartdns:
            p.stop()
        p.engine = e
        p._generation += 1
        p.ok, p.error, p.last = False, "", 0
        if p is singbox:
            p._prev = None
            p._counted.clear()
            p.bytes = p.conns = 0
            p.version = ""
        else:
            p.answers = 0
            if p is mosdns:
                p._api = None
    return e


@_locked
def apply(db_values: dict):
    """按网页 / 环境变量的配置更新轮询器和引擎里的旁路代理地址"""
    bind(db_values.get(SITE_KEY))
    cfg = effective(db_values)

    def url(key):
        return cfg[key + "_url"] if key in cfg["log_sources"] else ""

    singbox.configure(url("singbox"), cfg["singbox_secret"])
    mosdns.configure(url("mosdns"))
    localdns.configure(url("localdns"))
    for key, p in (("adguard", adguard), ("oxidns", oxidns), ("smartdns", smartdns)):
        p.configure(url(key), cfg[key + "_username"], cfg[key + "_password"])
    technitium.configure(url("technitium"), cfg["technitium_token"])
    ips = {x.strip() for x in cfg["proxy_ips"].replace("\n", ",").split(",") if x.strip()}
    if not ips and singbox.host_ip():
        ips.add(singbox.host_ip())
    singbox.engine.set_proxy(ips, singbox.enabled)
    return cfg
