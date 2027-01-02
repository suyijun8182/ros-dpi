import ipaddress
import re
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import __version__, compliance, integrations, oplog, ros_poller, ruleassist, stats, timeutil
from app.asn import asndb
from app.classify import GENERIC_APPS
from app.config import get_settings
from app import database, rulejobs
from app.database import get_db
from app.engine import engine, parse_cidrs
from app import sites
from app.memory import heavy_job_lock, reclaim_after
from app.models import DEFAULT_SITE, CustomRule, Setting, Site
from app.scoping import set_site, site_of
from app.sites import registry
from app.security import current_user
from app.sitectx import site_ctx, site_engine, site_poller, visible_sites

# 多站点（0.7.0）：RouterOS / LAN / WAN、采集状态按 ?site= 的站点；识别规则、外部数据源、共享等全局
router = APIRouter(prefix="/api", tags=["admin"], dependencies=[Depends(current_user), Depends(site_ctx)])

_PORT_RE = re.compile(r"^(tcp|udp)/\d{1,5}(-\d{1,5})?$", re.I)
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", re.I)
_APPID_RE = re.compile(r"^[a-z0-9_]{1,48}$")


@router.get("/meta")
def meta():
    from app.respcache import json_response
    c = engine.classifier
    return json_response({
        "groups": [{"id": k, **v} for k, v in c.groups.items()],
        "categories": [{"id": k, **v} for k, v in c.categories.items()],
        "apps": sorted(({"id": a.id, "name": a.name, "name_en": a.name_en, "category": a.category,
                         "custom": a.custom} for a in c.apps.values()), key=lambda a: a["id"]),
    })


# ---------- 自定义识别规则 ----------
class RuleApp(BaseModel):
    """规则归到哪个应用：已有应用只填 app_id；新应用另填名称和分类"""
    app_id: str = Field(min_length=1, max_length=48)
    app_name: str | None = Field(None, max_length=64)
    category: str | None = Field(None, max_length=32)
    share: bool = False   # 命中的域名贡献给社区共享库（debug26，默认不贡献）


class RuleIn(RuleApp):
    kind: str = Field(pattern="^(domain|cidr|port)$")
    pattern: str = Field(min_length=1, max_length=255)
    site: str | None = Field(None, max_length=32)   # 多站点：只对这个站点生效；空 = 全部站点


class ClassifyIn(RuleApp):
    """未识别域名 Top 的「归类」（debug26）：一次可以把多个域名归到同一个应用"""
    patterns: list[str] = Field(min_length=1, max_length=100)
    site: str | None = Field(None, max_length=32)


def _rule_dict(r: CustomRule):
    return {"id": r.id, "kind": r.kind, "pattern": r.pattern, "app_id": r.app_id, "app_name": r.app_name,
            "category": r.category, "created": r.created, "share": bool(r.share), "site": r.site or None}


def _rule_site(db, site: str | None) -> str | None:
    site = (site or "").strip() or None
    if site and db.get(Site, site) is None:
        raise HTTPException(400, "站点不存在")
    return site


def _norm_pattern(kind: str, pattern: str) -> str:
    p = pattern.strip().lower()
    if kind == "domain":
        p = p.strip(".")
        if not _DOMAIN_RE.match(p):
            raise HTTPException(400, f"域名格式不正确：{pattern[:64]}")
    elif kind == "cidr":
        try:
            p = str(ipaddress.ip_network(p, strict=False))
        except ValueError:
            raise HTTPException(400, "IP 段格式不正确，例如 1.2.3.0/24")
    elif not _PORT_RE.match(p):
        raise HTTPException(400, "端口格式不正确，例如 tcp/8080 或 udp/3000-3010")
    return p


def _check_app(req: RuleApp) -> int:
    """校验目标应用，返回 share 列的值：只有内置应用、且不是「自建服务」才允许贡献给社区（自定义应用主站不认得，
    自建服务是自家 NAS / VPS 的域名）"""
    info = engine.classifier.apps.get(req.app_id)
    if info is None or info.custom:
        if not _APPID_RE.match(req.app_id):
            raise HTTPException(400, "新应用 ID 只能包含小写字母、数字和下划线")
        if info is None and not req.app_name:
            raise HTTPException(400, "新应用需要填写名称")
        if info is None and req.category not in engine.classifier.categories:
            raise HTTPException(400, "请选择分类")
        if info is not None:   # 已有的自定义应用：名称和分类沿用，第一条规则删掉后它也还认得
            req.app_name, req.category = info.name, info.category
        return 0
    return 1 if req.share and info.category != "selfhost" else 0


def _queue_rules(items, user):
    items = [item for item in items if item[0] != "port"]
    if not items:
        return "none"
    rulejobs.queue(items, user)
    return "queued"


@router.get("/rules/reclass-status")
def rule_reclass_status():
    return rulejobs.status()


@router.get("/rules")
def list_rules(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    scopes = ["", *visible_sites(request, user)]  # 旧数据中的空字符串也表示全局规则
    rules = db.query(CustomRule).filter(CustomRule.site.is_(None) | CustomRule.site.in_(scopes))
    return [_rule_dict(r) for r in rules.order_by(CustomRule.id.desc())]


@router.post("/rules")
def add_rule(req: RuleIn, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    p = _norm_pattern(req.kind, req.pattern)
    share = _check_app(req)
    r = CustomRule(kind=req.kind, pattern=p, app_id=req.app_id, app_name=req.app_name,
                   category=req.category, created=int(time.time()), share=share, site=_rule_site(db, req.site))
    db.add(r)
    oplog.log(db, request, user, "rule_add", req.model_dump())
    engine.reload_rules()
    return {**_rule_dict(r), "reclass": _queue_rules([(r.kind, r.pattern, None, r.site)], user)}


@router.post("/rules/classify")
def classify_domains(req: ClassifyIn, request: Request, user: str = Depends(current_user),
                     db: Session = Depends(get_db)):
    """把一批未识别域名归到同一个应用（debug26）：同一域名已有规则的改成新应用，保存后只重算这些规则涉及的历史"""
    pats = list(dict.fromkeys(_norm_pattern("domain", p) for p in req.patterns))
    share = _check_app(req)
    site = _rule_site(db, req.site)
    scope = CustomRule.site == site if site else (CustomRule.site.is_(None) | (CustomRule.site == ""))
    now = int(time.time())
    changed: list[tuple[str, str | None]] = []   # (pattern, 改之前的应用；新规则为 None)
    for p in pats:
        r = db.query(CustomRule).filter(CustomRule.kind == "domain", CustomRule.pattern == p, scope).first()
        if r is None:
            db.add(CustomRule(kind="domain", pattern=p, app_id=req.app_id, app_name=req.app_name,
                              category=req.category, created=now, share=share, site=site))
            changed.append((p, None))
        else:
            if r.app_id != req.app_id:
                changed.append((p, r.app_id))
            r.app_id, r.app_name, r.category, r.share = req.app_id, req.app_name, req.category, share
    oplog.log(db, request, user, "rule_classify", {**req.model_dump(exclude={"patterns"}), "patterns": pats})
    engine.reload_rules()
    return {"patterns": pats, "app": stats.app_meta(req.app_id),
            "reclass": _queue_rules([("domain", p, old, site) for p, old in changed], user)}


@router.put("/rules/{rule_id}")
def edit_rule(rule_id: int, req: RuleApp, request: Request, user: str = Depends(current_user),
              db: Session = Depends(get_db)):
    """修改规则归到的应用（debug26）：匹配内容不变；改完把原来按这条规则归过去的历史改算到新应用"""
    r = db.get(CustomRule, rule_id)
    if r is None:
        raise HTTPException(404, "规则不存在")
    share = _check_app(req)
    old = r.app_id
    r.app_id, r.app_name, r.category, r.share = req.app_id, req.app_name, req.category, share
    oplog.log(db, request, user, "rule_edit", {"id": rule_id, "pattern": r.pattern, "from": old, **req.model_dump()})
    engine.reload_rules()
    return {**_rule_dict(r), "reclass": _queue_rules([(r.kind, r.pattern, old, r.site)] if old != req.app_id else [], user)}


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    r = db.get(CustomRule, rule_id)
    if r is None:
        raise HTTPException(404, "规则不存在")
    kind, pattern, old, site = r.kind, r.pattern, r.app_id, r.site
    detail = {"id": rule_id, "kind": kind, "pattern": pattern, "app_id": old}
    db.delete(r)
    oplog.log(db, request, user, "rule_delete", detail)
    engine.reload_rules()
    # 原来按这条规则归过去的历史退回识别库现在的结果（debug26）
    return {"ok": True, "reclass": _queue_rules([(kind, pattern, old, site)], user)}


@router.get("/rules/unknown-domains")
def unknown_domains(range: str = Query("week", pattern="^(today|week|month|last7|last30)$"),
                    db: Session = Depends(get_db)):
    """按流量排序的未识别域名，方便一键归类。已忽略的、现在已经认得出的（今天早些时候的行还记着旧分类）不列"""
    from app.reclass import _vague
    pats = [x["pattern"] for x in ruleassist.ignored(db)]
    cl = site_engine(db).classifier

    def skip(d):
        return any(ruleassist.matches(p, d) for p in pats) or not _vague(cl, cl.match_domain(d))
    return stats.unknown_domains(db, *timeutil.range_bounds(range), skip=skip)


@router.get("/rules/suggest")
def suggest_rule(domain: str = Query(min_length=1, max_length=255), db: Session = Depends(get_db)):
    """归类弹窗：匹配范围（主域名 / 完整域名，共用 CDN 默认完整域名）和推荐的应用（debug26）"""
    d = domain.strip().lower().strip(".")
    return {**ruleassist.scope(d),
            "candidates": [{"app": stats.app_meta(x["app"]), "source": x["source"]}
                           for x in ruleassist.suggest(site_engine(db).classifier, db, d)]}


class IgnoreIn(BaseModel):
    patterns: list[str] = Field(min_length=1, max_length=100)


@router.get("/rules/ignored")
def list_ignored(db: Session = Depends(get_db)):
    return ruleassist.ignored(db)


@router.post("/rules/ignore")
def add_ignore(req: IgnoreIn, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """忽略未识别域名（debug26）：不再列在 Top 里，流量照旧算未识别"""
    pats = list(dict.fromkeys(_norm_pattern("domain", p) for p in req.patterns))
    ruleassist.ignore(db, pats)
    oplog.log(db, request, user, "rule_ignore", {"patterns": pats})
    return {"ok": True}


@router.post("/rules/unignore")
def del_ignore(req: IgnoreIn, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """撤销忽略（DELETE /rules/{id} 占了 /rules/ 下的 DELETE，这里用 POST）"""
    pattern = req.patterns[0]
    if not ruleassist.unignore(db, pattern.strip().lower()):
        raise HTTPException(404, "没有忽略这个域名")
    oplog.log(db, request, user, "rule_unignore", {"pattern": pattern})
    return {"ok": True}


@router.get("/rules/unmatched")
def unmatched(range: str = Query("week", pattern="^(today|yesterday|week|month|last7|last30)$"),
              db: Session = Depends(get_db)):
    """没有域名的流量拆解（未匹配诊断，debug25）：占比偏高时看是哪类远端、哪个端口、哪台终端"""
    return stats.unmatched(db, *timeutil.range_bounds(range))


@router.post("/rules/reclassify")
def rules_reclassify(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """按当前规则重算历史分类：规则或识别库升级后，把历史流量搬到新归属（host_domain_day 覆盖的天数）。"""
    from app.reclass import reclassify
    set_site(db, None)        # 重算历史是全站点的
    with reclaim_after():
        res = reclassify(engine, db)
    db.commit()
    oplog.log(db, request, user, "reclassify", res)
    return res


@router.get("/rules/test")
def test_rule(domain: str, db: Session = Depends(get_db)):
    """查看一个域名当前会被识别成什么。"""
    app = site_engine(db).classifier.match_domain(domain.strip().lower())
    return {"domain": domain, "app": stats.app_meta(app) if app else None}


# ---------- 设置 ----------
class SettingsIn(BaseModel):
    dashboard_title: str | None = Field(None, max_length=64)
    ros_url: str | None = Field(None, max_length=255)
    ros_user: str | None = Field(None, max_length=64)
    ros_password: str | None = Field(None, max_length=255)
    ros_verify_tls: bool | None = None
    lan_cidrs: str | None = Field(None, max_length=2000)
    wan_interface: str | None = Field(None, max_length=64)
    # 外部数据源（可选），每个人的地址不同，由用户填写；空字符串表示清除
    singbox_url: str | None = Field(None, max_length=255)
    singbox_secret: str | None = Field(None, max_length=255)
    proxy_ips: str | None = Field(None, max_length=500)
    mosdns_url: str | None = Field(None, max_length=255)
    localdns_url: str | None = Field(None, max_length=255)
    adguard_url: str | None = Field(None, max_length=255)
    adguard_username: str | None = Field(None, max_length=255)
    adguard_password: str | None = Field(None, max_length=255)
    log_sources: list[str] | str | None = None
    oxidns_url: str | None = Field(None, max_length=255)
    oxidns_username: str | None = Field(None, max_length=255)
    oxidns_password: str | None = Field(None, max_length=255)
    smartdns_url: str | None = Field(None, max_length=255)
    smartdns_username: str | None = Field(None, max_length=255)
    smartdns_password: str | None = Field(None, max_length=255)
    technitium_url: str | None = Field(None, max_length=255)
    technitium_token: str | None = Field(None, max_length=512)
    rules_auto_update: bool | None = None
    app_auto_update: bool | None = None   # Linux 二进制部署的程序自动更新
    share_enabled: bool | None = None
    share_hub_url: str | None = Field(None, max_length=255)   # 社区主站地址；空字符串表示恢复内置默认
    integrations_site: str | None = Field(None, max_length=32)  # 外部数据源接到哪个站点（多站点）


def _get(db, key, default=""):
    row = db.get(Setting, key)
    return row.value if row and row.value is not None else default


def _put(db, key, value):
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def _site_row(db, slug: str | None = None) -> Site:
    row = db.get(Site, slug or site_of(db))
    if row is None:
        raise HTTPException(404, "站点不存在")
    return row


def _ros_values(db, slug: str | None = None):
    return sites.ros_values(db.get(Site, slug or site_of(db)))


def _ros_cfg(db) -> dict:
    """当前站点生效的 RouterOS 配置；环境变量 ROS_* 只作默认站点的后备"""
    return ros_poller.effective(_ros_values(db), env=site_of(db) == DEFAULT_SITE)


def _http_url(value: str, source: str) -> str:
    url = value.strip()
    try:
        parts = urlsplit(url)
        if parts.username is not None or parts.password is not None:
            raise HTTPException(400, "账号密码请填在下面的用户名 / 密码栏，不要写进地址")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError
        # 读取 port 会校验端口格式及范围。
        _ = parts.port
        if "?" in url or "#" in url or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError
    except ValueError:
        raise HTTPException(400, f"请输入有效的 http:// 或 https:// {source} 地址，不要带查询参数或片段")
    return url


def _ros_url(value: str) -> str:
    return _http_url(value, "RouterOS").rstrip("/").removesuffix("/rest").rstrip("/")


def _same_origin(a: str, b: str) -> bool:
    def origin(url):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError
        default_port = 443 if parts.scheme == "https" else 80
        return parts.scheme, parts.hostname, parts.port if parts.port is not None else default_port

    try:
        return origin(a) == origin(b)
    except ValueError:
        return False


@router.get("/settings")
def get_settings_api(db: Session = Depends(get_db)):
    s = get_settings()
    ros = _ros_cfg(db)
    slug = site_of(db)
    row = db.get(Site, slug)
    eng, poller = site_engine(db), site_poller(db)
    return {
        "site": slug,
        "dashboard_title": _get(db, "dashboard_title", ""),
        # 多站点：接入向导的采集目标，以及平台实际收到的源 IP（可能经过 NAT）。
        "site_platform_addr": (row.platform_addr if row is not None else "") or "",
        "site_sources": sites.split_sources(row.sources if row is not None else ""),
        "lan_cidrs": eng.lan_cidrs_text,
        "lan_auto": [str(n) for n in eng.auto_nets],
        "wan_interface": (row.wan_interface if row is not None and row.wan_interface else "")
        or (s.wan_interface if slug == DEFAULT_SITE else ""),
        "wan_detected": poller.wan_name,
        "interfaces": [i["name"] for i in poller.interfaces],
        "retention": compliance.retention(),   # 实际生效的天数（网页设置优先于环境变量）
        "ros": {"url": integrations._no_userinfo(ros["ros_url"]), "user": ros["ros_user"],
                "has_password": bool(ros["ros_password"]), "verify_tls": ros["ros_verify_tls"], "source": ros["source"]},
        "collector_invalid": eng.collector_invalid, "collector_blocked": eng.collector_blocked,
        "ports": {"http": s.http_port, "ipfix": s.ipfix_port, "tzsp": s.tzsp_port},
        "share_enabled": _get(db, "share_enabled", "1" if s.share_enabled else "0") == "1",
        "share_hub_url": _get(db, "share_hub_url", ""),
        "tz": s.tz,
        "database": _db_info(),
        "integrations": _integrations(db),
    }


def _integrations(db):
    saved = {k: _get(db, k, None) for k in integrations.KEYS}
    cfg = integrations.effective(saved)
    public = {k: integrations._no_userinfo(v) if k.endswith("_url") else v
              for k, v in cfg.items() if k not in integrations.SECRETS.values()}
    for key in integrations.SECRETS.values():
        public["has_secret" if key == "singbox_secret" else "has_" + key] = bool(cfg[key])
    return {**public,
            "site": _get(db, integrations.SITE_KEY, DEFAULT_SITE) or DEFAULT_SITE,
            "proxy_auto": integrations.singbox.host_ip()}


def local_status():
    """本地自学习库（debug15）：本网络实测的 IP→应用 记忆规模"""
    from app.classify.local import local
    return {"ips": len(local.ips), "domains": len(local.domains), "updated": local.version}






def _db_info():
    eng = database.engine
    if eng is None:
        return None
    u = eng.url
    return {"source": "env" if get_settings().database_url else "wizard", "dialect": u.get_backend_name(),
            "host": u.host, "port": u.port, "database": u.database, "user": u.username}


@router.put("/settings")
def put_settings(req: SettingsIn, request: Request, background: BackgroundTasks,
                 user: str = Depends(current_user), db: Session = Depends(get_db)):
    changes = req.model_dump(include=set(ros_poller.ROS_KEYS), exclude_none=True)
    if not changes:
        return _save_settings(req, request, user, db)
    if req.ros_user is not None:
        changes["ros_user"] = req.ros_user.strip()
    if req.ros_url is not None:
        if req.ros_url == "":
            changes.update(ros_user="", ros_password="")
        else:
            changes["ros_url"] = _ros_url(req.ros_url)
    if req.ros_verify_tls is not None:
        changes["ros_verify_tls"] = "1" if req.ros_verify_tls else "0"
    with ros_poller.settings_lock:
        current = _ros_cfg(db)
        if changes.get("ros_url", current["ros_url"]) and not changes.get("ros_user", current["ros_user"]):
            raise HTTPException(400, ros_poller.MISSING_USER)
        if changes.get("ros_url") and not req.ros_password:
            if not _same_origin(changes["ros_url"], current["ros_url"]):
                raise HTTPException(400, "地址改了，请重新输入密码")
        row = _site_row(db)
        if "ros_url" not in changes and row.ros_url is None and row.slug == DEFAULT_SITE:
            # 首次只修改环境变量账号或 TLS 时，记录此次网页选择的地址和来源。
            changes["ros_url"] = get_settings().ros_url
        for key, value in changes.items():
            setattr(row, key, (1 if value == "1" else 0) if key == "ros_verify_tls" else value)
        db.flush()
        saved = _ros_values(db)
        p = site_poller(db)
        changed = ros_poller.apply(saved, target=p, env=row.slug == DEFAULT_SITE) if row.enabled else False
        result = _save_settings(req, request, user, db)
        if changed and p.enabled:
            background.add_task(p.poll)  # 响应发出后再请求路由器，慢设备不会拖住保存
    return result


def _source_changes(req, db):
    changes = req.model_dump(include=set(integrations.KEYS), exclude_none=True)
    if not changes:
        return {}
    saved = {k: _get(db, k, None) for k in integrations.KEYS}
    current = integrations.effective(saved)
    selected = req.log_sources
    if selected is not None:
        if isinstance(selected, str):
            selected = selected.split(",") if selected else []
        selected = list(dict.fromkeys(k.strip() for k in selected))
        if any(k not in integrations.SOURCES for k in selected):
            raise HTTPException(400, "未知的日志数据源")
        changes["log_sources"] = ",".join(selected)
    enabled = current["log_sources"].copy()
    for name in integrations.SOURCES:
        key = name + "_url"
        if key not in changes:
            continue
        if current[key] and changes[key].strip() == integrations._no_userinfo(current[key]):
            url = changes[key] = current[key]   # 页面看到的是去掉账号的地址，原样交回时不能把已存的账号洗掉
        else:
            url = changes[key] = _http_url(changes[key], name) if changes[key].strip() else ""
        if url:
            secret = integrations.SECRETS.get(name)
            if secret and current[secret] and secret not in changes and not _same_origin(url, current[key]):
                raise HTTPException(400, f"{name} 地址改了，请重新输入或清除密码或密钥")
        # 旧客户端只传地址，显式选择过时同步增删，未选择过则继续按地址推断。
        if selected is None and (saved["log_sources"] is not None or getattr(get_settings(), "log_sources", None) is not None):
            if url and name not in enabled:
                enabled.append(name)
            elif not url and name in enabled:
                enabled.remove(name)
    if enabled != current["log_sources"]:
        changes["log_sources"] = ",".join(enabled)
    cfg = integrations.effective({**saved, **changes})
    for name in selected or []:
        if not cfg[name + "_url"].strip():
            raise HTTPException(400, f"请填写 {name} 的地址")
        if name == "smartdns" and not (cfg["smartdns_username"].strip() and cfg["smartdns_password"]):
            raise HTTPException(400, "请填写 SmartDNS 账号和密码")
        if name == "technitium" and not cfg["technitium_token"].strip():
            raise HTTPException(400, "请填写 Technitium DNS 的 API token")
    return changes


def _save_settings(req, request, user, db):
    changes = _source_changes(req, db)
    if req.dashboard_title is not None:
        _put(db, "dashboard_title", req.dashboard_title.strip())
    if req.lan_cidrs is not None:
        text = ",".join(x.strip() for x in req.lan_cidrs.replace("\n", ",").split(",") if x.strip())
        bad = [x for x in text.split(",") if x and not parse_cidrs(x)]
        if bad:
            raise HTTPException(400, f"无效网段：{', '.join(bad)}")
        _site_row(db).lan_cidrs = text or None
        site_engine(db).set_lan(text or get_settings().lan_cidrs)
    for key, value in changes.items():
        _put(db, key, value)
    changed = bool(changes)
    if req.integrations_site is not None:
        slug = req.integrations_site.strip() or DEFAULT_SITE
        if db.get(Site, slug) is None:
            raise HTTPException(400, "站点不存在")
        _put(db, integrations.SITE_KEY, slug)
        changed = True
    if changed:
        db.flush()
        integrations.apply({k: _get(db, k, None) for k in (*integrations.KEYS, integrations.SITE_KEY)})
    if req.rules_auto_update is not None:
        _put(db, "rules_auto_update", "1" if req.rules_auto_update else "0")
    if req.app_auto_update is not None:
        _put(db, "app_auto_update", "1" if req.app_auto_update else "0")
    share_changed = False
    if req.share_hub_url is not None:
        v = req.share_hub_url.strip().rstrip("/")
        if v and not v.startswith(("http://", "https://")):
            raise HTTPException(400, "社区主站地址要以 https:// 或 http:// 开头")
        if v != _get(db, "share_hub_url", ""):
            _put(db, "share_hub_url", v)
            share_changed = True
    if req.share_enabled is not None:
        _put(db, "share_enabled", "1" if req.share_enabled else "0")
        share_changed = True
    if share_changed:
        db.commit()
        from app import share
        share.apply_settings(db)
        share.kick(share.run_once)
    if req.wan_interface is not None:
        _site_row(db).wan_interface = req.wan_interface.strip() or None
    oplog.log(db, request, user, "settings", req.model_dump(exclude_none=True))
    if req.wan_interface is not None or req.lan_cidrs is not None:
        registry.load(db)  # 提交后再等重载锁，避免与删站等待的落库互锁
    return get_settings_api(db)


# ---------- 系统状态 ----------
@router.get("/system")
def system(db: Session = Depends(get_db)):
    engine, poller = site_engine(db), site_poller(db)   # 多站点：当前站点的采集状态
    st = engine.stats
    now = int(time.time())
    return {
        "version": __version__,
        "dashboard_title": _get(db, "dashboard_title", ""),
        "memory_counts": engine.memory_counts(),
        "collector": {
            "flows": st["flows"], "flows_dropped": st["flows_dropped"], "bytes": st["bytes_seen"],
            "last_flow": st["last_flow"], "exporters": st["exporters"],
            "decoder": engine.decoder.stats, "templates": len(engine.decoder.templates),
            "flow_ok": bool(st["last_flow"] and now - st["last_flow"] < 180),
        },
        "dns": {"packets": st["dns_packets"], "answers": st["dns_answers"], "last": st["last_dns"],
                "entries": len(engine.dns), "ok": bool(st["last_dns"] and now - st["last_dns"] < 600),
                "servers": sorted(({"ip": ip, "answers": n, "last": ts, "lan": engine.is_lan(ip)}
                                   for ip, (n, ts) in list(engine.dns_servers.items())),
                                  key=lambda x: x["answers"], reverse=True)[:8]},
        "sni": {"tls": st["sni_tls"], "quic": st["sni_quic"], "last": st["last_sni"],
                "ok": bool(st["last_sni"] and now - st["last_sni"] < 600)},
        # 流量靠什么认出域名（按字节）：conn 本连接 SNI、pair 本终端 DNS/SNI、ip 全网 IP 表、none 没有域名
        "match": dict(st["match"]),
        "router": poller.status(),
        "ros_check": poller.check(),
        **{name: p.status() for name, p in integrations.pollers().items()},
        "local": local_status(),
        "asn": asndb.status(),
        "proxied_skipped": st["proxied_skipped"], "dns_mosdns": st["dns_mosdns"],
        "generic_apps": sorted(GENERIC_APPS),
        # 疑似下挂路由器（双重 NAT）：按今天的流量判断（debug25）
        "nat": stats.nat_suspect(db, *timeutil.range_bounds("today")),
    }


# ---------- 识别库：来源、版本、自动更新 ----------
def _library(db):
    from app.classify.lists import lists
    from app.classify.local import local
    from app.classify.sources import sources
    from app.classify.updater import updater
    c = engine.classifier
    base_ids = {a["id"] for a in c._base_apps}
    v2_apps = c._extra.get("apps", [])
    v2_domains = sum(len(x.get("domains", [])) + len(x.get("full", [])) for x in v2_apps + c._extra.get("extend", []))
    base_domains = sum(len(a.get("domains", [])) for a in c._base_apps)
    third = {r["id"]: r for r in lists.rows()}
    return {
        "auto": _get(db, "rules_auto_update", "1") != "0",
        "total_apps": len(c.apps),
        "total_domains": len(c.domains) + len(c.full) + len(lists.bm7_suffix) + len(lists.bm7_full) + len(lists.cat),
        # 按识别顺序排列（前端给每行编号）
        "sources": [
            {"id": "curated", "apps": len(base_ids), "domains": base_domains, "version": __version__,
             "license": "MIT", "url": "https://github.com/suyijun8182/ros-dpi"},
            {"id": "v2fly", "apps": len(v2_apps), "domains": v2_domains, "license": "MIT",
             "url": "https://github.com/v2fly/domain-list-community", **updater.status()},
            *[third[k] for k in ("bm7",) if k in third],
            {"id": "asn", "license": "PDDL v1.0", "url": "https://iptoasn.com", "asns": len(c.asn_apps), **asndb.status()},
            *[third[k] for k in ("hagezi", "ut1") if k in third],
            *sources.rows(),
            # 本地自学习库（debug15）：本网络实测的 IP→应用 记忆，排在所有公开库之后做兜底
            {"id": "local", "license": "本地实测", "url": "https://github.com/suyijun8182/ros-dpi",
             "ips": len(local.ips), "domains": len(local.domains), "updated": local.updated},
        ],
    }


@router.get("/library")
def library(db: Session = Depends(get_db)):
    return _library(db)


@router.get("/system/deployments")
def system_deployments(db: Session = Depends(get_db)):
    """社区共享状态 + 全球部署量（设置页 → 外部数据源 → 社区共享库）"""
    from app import share
    return share.status(db)


@router.get("/system/update")
def system_update_status(db: Session = Depends(get_db)):
    """Linux 二进制部署的版本检测（debug18）：当前版本 vs GitHub 最新 Release"""
    from app import selfupdate
    return {**selfupdate.status(__version__), "auto": _get(db, "app_auto_update", "0") == "1", "tz": get_settings().tz}


@router.post("/system/update")
def system_update_run(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """一键自更新（仅 Linux 二进制部署）：下载新版本 → 校验 SHA256 → 备份旧版 → 原子替换 → 自动重启服务"""
    from app import selfupdate
    try:
        res = selfupdate.perform(__version__)
    except selfupdate.Busy as e:
        raise HTTPException(409, str(e))
    except Exception as e:  # noqa: BLE001  perform 已把失败转成可读的 RuntimeError；兜底防 500
        oplog.log(db, request, user, "self_update", {"error": str(e)[:200]}, ok=False)
        raise HTTPException(400, str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}")
    oplog.log(db, request, user, "self_update", res)
    return res


@router.post("/library/update")
def library_update(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """立即检查识别库更新（v2fly 规则 + ASN 库 + 补充库），返回最新状态"""
    if not heavy_job_lock.acquire(blocking=False):
        raise HTTPException(409, "后台识别库维护正在进行，请稍后重试")
    try:
        return _update_library(request, user, db)
    finally:
        heavy_job_lock.release()


def _update_library(request, user, db):
    from app.classify.sources import sources
    from app.classify.updater import updater
    updater.check(force=True, reload=engine.reload_classifier)
    if get_settings().asn_db:
        asndb.update()
    sources.update(force=True)
    from app.classify.lists import lists
    lists.update(force=True)
    oplog.log(db, request, user, "library_update", {"result": updater.state.get("result")})
    try:
        from app.reclass import auto_reclassify
        set_site(db, None)
        with reclaim_after():
            res = auto_reclassify(engine, db)
        if res:
            db.commit()
            oplog.log(db, request, user, "reclassify", res)
    except Exception as e:  # noqa: BLE001  重算失败不影响更新结果
        db.rollback()
        print(f"[reclass] 手动更新后自动重算失败：{type(e).__name__}: {e}", flush=True)
    return _library(db)


_TEST_TIMEOUT = 12.0
_test_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="source-test")


@router.post("/integrations/test")
def integrations_test():
    """并行等待当前配置的轮询，超时后仍由后台完成。"""
    deadline = time.monotonic() + _TEST_TIMEOUT
    sources = integrations.pollers()
    jobs = {}

    def start(p):
        if not p.enabled:
            return
        job = p.poll(executor=_test_pool)
        if job is not None:
            jobs[job] = p

    for p in sources.values():
        start(p)
    while jobs:
        done, _ = wait(jobs, timeout=max(0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            break
        for job in done:
            p = jobs.pop(job)
            # 旧配置的响应已丢弃，剩余时间内按新配置补测。
            if not job.result() and not p.last and time.monotonic() < deadline:
                start(p)
    return {name: p.status() for name, p in sources.items()}


class RosTestIn(BaseModel):
    url: str | None = Field(None, max_length=255)
    user: str | None = Field(None, max_length=64)
    password: str | None = Field(None, max_length=255)
    verify_tls: bool | None = None


@router.post("/ros/test")
def ros_test(req: RosTestIn | None = None, db: Session = Depends(get_db)):
    if req is not None and req.url is not None:
        url = _ros_url(req.url)
        cfg = _ros_cfg(db)
        user = req.user.strip() if req.user is not None else cfg["ros_user"]
        if not user:
            return {"ok": False, "error": ros_poller.MISSING_USER}
        if not req.password and not _same_origin(url, cfg["ros_url"]):
            return {"ok": False, "error": "地址改了，请重新输入密码再测试"}
        return site_poller(db).probe(url, user, req.password or cfg["ros_password"],
                                    cfg["ros_verify_tls"] if req.verify_tls is None else req.verify_tls)
    poller = site_poller(db)
    if not poller.enabled:
        raise HTTPException(400, "还没有配置 RouterOS API，请在 系统设置 → RouterOS API 填写")
    poller.poll()
    return poller.status()
