import asyncio
import mimetypes
import os
import tracemalloc
from contextlib import asynccontextmanager, nullcontext
from threading import Thread
from datetime import datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers

from app import __version__, database, integrations, ros_poller
from app.asn import asndb
from app.collector import start_listeners
from app.config import get_settings
from app.engine import engine
from app.memory import MemoryProfile, heavy_job_lock, measure_job, reclaim_after
from app.models import Setting
from app.respcache import ClearCacheOnWrite
from app.sites import registry
from app import audit  # noqa: F401  挂上审计（engine.audit）
from app.routers import admin, auth, diag, monitors, setup, stats
from app.routers import share as share_router
from app.routers import sites as sites_router
from app.routers import audit as audit_router
from app.routers import requests as requests_router
from app.routers import compliance as compliance_router
from app.routers import people as people_router
from app import devtype
from app.security import ensure_admin

FRONTEND_DIR = os.environ.get("FRONTEND_DIR", os.path.join(os.path.dirname(__file__), "..", "frontend_dist"))


def _safe(fn, name, *, heavy=False, interval_seconds=0):
    def run():
        with (heavy_job_lock if heavy else nullcontext()), measure_job(name, interval_seconds=interval_seconds):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                print(f"[job-error] {name} 失败：{type(e).__name__}: {e}", flush=True)
    return run


def _apply_saved():
    """重新应用保存的配置：站点（RouterOS / LAN / WAN）和外部数据源"""
    registry.load()
    with database.session() as db:
        keys = (*integrations.KEYS, integrations.SITE_KEY)
        saved = dict(db.query(Setting.key, Setting.value).filter(Setting.key.in_(keys)).all())
    integrations.apply(saved)


def _restore_sites():
    registry.awaiting_db = True
    try:
        _apply_saved()
    except Exception as ex:  # noqa: BLE001
        print(f"[startup] 加载站点或外部数据源失败：{type(ex).__name__}: {ex}", flush=True)
        if registry.awaiting_db:
            return
    registry.awaiting_db = False
    _restore_steps((("load_state", registry.load_state),))


def _on_db_ready():

    """数据库连接成功后同步恢复数据库设置，识别库在后台加载。"""
    ensure_admin()   # 建管理员失败要报出来（安装向导靠这个提示）
    with heavy_job_lock:
        _restore_sites()
        # 重连可能由 HTTP 请求触发，加载大库不能占用请求线程。
        Thread(target=_restore_db_state, name="rosdpi-db-startup", daemon=True).start()
    print("[startup] 数据库已连接", flush=True)


def _restore_db_state():
    with heavy_job_lock:
        _restore_steps((("rule_cache", _load_rule_cache), ("share_lib", _safe(_share_startup, "share-cache")),
                        ("local_db", _safe(_refresh_local, "local-db-startup"))))


def _restore_steps(steps):
    """每一步独立记录错误，让后续初始化仍可进行。"""
    for name, fn in steps:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print(f"[startup] {name} 失败：{type(e).__name__}: {e}", flush=True)


def _load_rule_cache():
    from app.classify.lists import lists
    from app.classify.sources import sources

    s = get_settings()
    if s.asn_db and not asndb.rows:
        _safe(asndb.load, "asn-cache")()
    if (s.china_db or s.iplist_db) and not sources.state:
        _safe(sources.load, "extra-cache")()
    if s.bm7_db or s.hagezi_db or s.ut1_db:
        _safe(lists.load, "rule-list-cache")()


def _refresh_local():
    """本地自学习库（debug15）：从 host_domain_day 重建 IP→应用 长期记忆（启动 + 每小时），热加载"""
    if not database.is_configured():
        return
    from app.classify.local import local
    with reclaim_after(), database.session() as db:
        local.load(db, engine.classifier)
        db.commit()


def _auto_update_on() -> bool:
    """识别规则页的「自动更新」开关（默认开启）：管 v2fly、ASN 库和补充库的定期更新"""
    if not database.is_configured():
        return False
    with database.session() as db:
        row = db.get(Setting, "rules_auto_update")
    return row is None or row.value != "0"


def _share_cycle():
    """社区共享库：普通实例向社区主站心跳、上报、拉库；主站在进程内聚合（见 app/share.py）"""
    if not database.is_configured():
        return
    from app import share
    with database.session() as db:
        res = share.cycle(engine, db)
        db.commit()
    if res:
        print(f"[share] 社区共享已同步{'（本实例是社区主站）' if share.is_hub() else ''}：已部署 {res['total']} 台"
              f"（在线 {res['online']}），社区库 {res['community_ips'] + res['community_domains']} 条", flush=True)


def _share_startup():
    """启动时先用上次缓存的社区库，定时任务负责后续同步。"""
    from app import share
    if not share.is_hub():
        with database.session() as db:
            if not share.sharing_on(db):
                share.apply_settings(db)
                return
            base, previous = share.hub_url(db), share._setting(db, "share_client_hub")
        share.load_cached_library(base, previous)


def _auto_update_rules():
    """v2fly 规则自动更新；更新器内部保证一天最多检查一次"""
    if _auto_update_on():
        from app.classify.updater import updater
        updater.check(reload=engine.reload_classifier)


def _auto_update_app():
    """程序自动更新（仅 Linux 二进制部署，默认关闭）；结果记到操作日志"""
    if not database.is_configured():
        return
    from app import oplog, selfupdate
    with database.session() as db:
        row = db.get(Setting, "app_auto_update")
        if row is None or row.value != "1":
            return
    try:
        res = selfupdate.auto_update(__version__)
    except selfupdate.Busy:
        return
    except RuntimeError as e:
        with database.session() as db:
            oplog.log(db, None, "auto", "self_update", {"error": str(e)[:200]}, ok=False)
        raise
    if res:
        with database.session() as db:
            oplog.log(db, None, "auto", "self_update", res)
        print(f"[update] {res['message']}", flush=True)


def _confirm_update():
    """数据库已连上（含表结构升级），更新后的版本算运行正常"""
    if database.is_configured():
        from app import updateguard
        updateguard.confirm()


def _auto_reclassify():
    """识别库更新或过了零点后自动重算历史分类（debug14）：指纹没变就不动，变了才重算"""
    if not _auto_update_on():
        return
    from app.reclass import auto_reclassify
    with reclaim_after(), database.session() as db:
        res = auto_reclassify(engine, db)
        db.commit()
    if res:
        print(f"[reclass] 识别规则有更新，已自动重算历史分类：搬移 {res['bytes_moved'] / 1e6:.1f} MB"
              f"（{res['seconds']}s）", flush=True)


def _auto_update_db(fn):
    """ASN / 补充库的定期下载跟随同一个开关；关掉后只用已下载的数据，手动「立即检查更新」仍然可用"""
    def run():
        if _auto_update_on():
            fn()
    return run


def _reconnect():
    # 有配置但连接断开 / 启动时没连上：后台定期重试，不需要用户重走安装向导
    if not database.is_configured() and database.configured_url():
        database.connect_from_saved(force=True)
    elif registry.awaiting_db and database.is_configured() and not database._connect_lock.locked():
        with heavy_job_lock:
            if registry.awaiting_db:
                _restore_sites()


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    profile = MemoryProfile() if os.environ.get("ROSDPI_MEMPROFILE") == "1" else None
    own_tracing = profile is not None and not tracemalloc.is_tracing()
    if own_tracing:
        tracemalloc.start(25)
    database.add_ready_hook(_on_db_ready)
    url = database.configured_url()
    if url:
        if not database.is_configured():
            registry.restore_snapshot(url)
        # 放到后台连接，网页可以立刻打开（MySQL 未就绪时会重试约 1 分钟，之后由 _reconnect 接手）
        asyncio.get_running_loop().run_in_executor(None, lambda: database.connect_from_saved(force=True, retries=20))
    else:
        ros_poller.apply({})
        print("[startup] 未配置数据库，请在网页安装向导中填写 MySQL 信息", flush=True)

    transports = await start_listeners(registry, s.ipfix_port, s.tzsp_port)
    sched = BackgroundScheduler(timezone=s.tz, executors={"heavy": ThreadPoolExecutor(1)})
    started = datetime.now(sched.timezone)

    def schedule_heavy(fn, name, trigger, *, interval_seconds=0, **schedule):
        if trigger == "interval":
            interval_seconds = timedelta(hours=schedule.get("hours", 0), minutes=schedule.get("minutes", 0),
                                         seconds=schedule.get("seconds", 0)).total_seconds()
        # 等待前一个重任务结束可能超过 APScheduler 默认的 1 秒，仍应执行已到期的任务。
        sched.add_job(_safe(fn, name, heavy=True, interval_seconds=interval_seconds), trigger, executor="heavy",
                      max_instances=1, coalesce=True, misfire_grace_time=None, **schedule)

    if profile is not None:
        sched.add_job(_safe(profile.report, "memprofile", interval_seconds=3600), "interval", hours=1,
                      max_instances=1, coalesce=True)
    sched.add_job(_safe(registry.flush, "flush"), "cron", second=0, max_instances=1, coalesce=True)
    sched.add_job(_safe(audit.auditor.flush_deferred, "notify-deferred"), "cron", second=30, max_instances=1, coalesce=True)
    sched.add_job(_safe(registry.cleanup, "cleanup", interval_seconds=3600), "cron", minute=17, max_instances=1)
    sched.add_job(_safe(registry.cleanup_memory, "memory-cleanup", interval_seconds=300), "interval", minutes=5,
                  max_instances=1, coalesce=True)
    sched.add_job(_safe(_reconnect, "db-reconnect"), "interval", seconds=30, max_instances=1, coalesce=True)
    # 外部数据源：没配置时 poll() 直接返回
    sched.add_job(_safe(integrations.singbox.poll, "singbox"), "interval", seconds=5, max_instances=1, coalesce=True)
    sched.add_job(_safe(integrations.mosdns.poll, "mosdns"), "interval", seconds=5, max_instances=1, coalesce=True)
    sched.add_job(_safe(integrations.localdns.poll, "localdns"), "interval", seconds=5, max_instances=1, coalesce=True)
    sched.add_job(_safe(integrations.adguard.poll, "adguard"), "interval", seconds=5, max_instances=1, coalesce=True)
    schedule_heavy(_refresh_local, "local-db", "interval", hours=1)
    schedule_heavy(_share_cycle, "share", "interval", minutes=30, next_run_time=started + timedelta(minutes=5))
    # 识别库更新 / 过了零点后的自动重算：指纹没变时开销只有一次设置查询。启动后等 15 分钟再跑第一次，
    # 第三方库、ASN、国内列表是在后台线程加载的，不能用没加载完的识别器去算历史
    schedule_heavy(_auto_reclassify, "auto-reclass", "interval", hours=1,
                   next_run_time=started + timedelta(minutes=15))
    schedule_heavy(_auto_update_rules, "rules-update", "interval", hours=6,
                   next_run_time=started + timedelta(minutes=4))
    # 程序自动更新：凌晨 4 点起随机错开半小时；放在 heavy 队列，不会在历史重算等长任务中途重启
    schedule_heavy(_auto_update_app, "app-update", "cron", hour=4, minute=0, jitter=1800)
    sched.add_job(_safe(_confirm_update, "update-confirm"), "interval", minutes=2, max_instances=1, coalesce=True)
    # 审计报表：日报每天 08:00 推送昨天的，周报每周一 08:30 推送近 7 天的（在审计 → 报表里开启）
    sched.add_job(_safe(lambda: audit.push_report("daily"), "report-daily", interval_seconds=86400), "cron", hour=8, minute=0)
    # 终端类型：每小时按主机名、MAC 厂商、最近用过的应用重新识别；MAC 厂商库每 30 天更新
    schedule_heavy(devtype.refresh_all, "devtype", "cron", minute=7, interval_seconds=3600)
    schedule_heavy(devtype.oui.update if s.oui_db else devtype.oui.load, "oui-db", "interval", hours=24)
    schedule_heavy(devtype.startup, "devtype-startup", "date", run_date=started + timedelta(minutes=6))
    sched.add_job(_safe(lambda: audit.push_report("weekly"), "report-weekly", interval_seconds=7 * 86400),
                  "cron", day_of_week="mon", hour=8, minute=30)
    if s.asn_db:
        schedule_heavy(_auto_update_db(asndb.update), "asn-db", "interval", hours=6,
                       next_run_time=started + timedelta(minutes=1))
    # 补充识别库：国内域名列表 + 官方 IP 段（sources.py，只做兜底；没配置的来源直接跳过）
    from app.classify.sources import sources as extra_sources
    if s.china_db or s.iplist_db:
        # 每 6 小时看一次，文件满一天才重新下载（间隔和过期时间都是 24 小时会因几秒误差拖成两天）
        schedule_heavy(_auto_update_db(extra_sources.update), "extra-db", "interval", hours=6,
                       next_run_time=started + timedelta(minutes=2))
    # 第三方规则库：blackmatrix7（应用级）、Hagezi / UT1（分类级），见 classify/lists.py
    from app.classify.lists import lists as rule_lists
    if s.bm7_db or s.hagezi_db or s.ut1_db:
        schedule_heavy(_auto_update_db(rule_lists.update), "rule-lists", "interval", hours=6,
                       next_run_time=started + timedelta(minutes=3))
    rate_seconds = max(s.ros_rate_seconds, 2)
    sched.add_job(_safe(registry.sample_all, "ros-rate", interval_seconds=rate_seconds),
                  "interval", seconds=rate_seconds, max_instances=1, coalesce=True)
    sched.add_job(_safe(registry.poll_all, "ros-poll", interval_seconds=s.ros_poll_seconds),
                  "interval", seconds=s.ros_poll_seconds, max_instances=1, coalesce=True)
    asyncio.get_running_loop().run_in_executor(None, registry.poll_all)
    if not os.environ.get("ROSDPI_NO_JOBS"):  # 测试里不跑后台任务，避免整点落库打乱测试数据
        sched.start()
    print(f"[startup] ROS-DPI {__version__} 已启动，Web 端口 {s.http_port}", flush=True)
    from app.security import setup_code
    print(f"[startup] 首次设置的安装码：{setup_code()}（只有从公网地址打开安装向导时才需要；内网访问不用）", flush=True)
    yield
    if sched.running:
        sched.shutdown(wait=False)   # 不等长任务（历史重算可能跑几分钟）；落库之间由 engine 的落库锁串行
    for t in transports:
        t.close()
    from app.capture import capture
    _safe(capture.stop, "capture")()   # 正在抓包采样：收尾写好 pcap 和识别结果
    _safe(lambda: registry.flush(final=True), "flush")()  # 关闭前把还没结束的访问也写进访问日志
    if own_tracing:
        tracemalloc.stop()


app = FastAPI(title="ROS-DPI", version=__version__, lifespan=lifespan)
app.add_middleware(ClearCacheOnWrite)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    # 详情只进日志；返回给客户端的只有异常类型，避免带出内部路径 / SQL 等信息
    print(f"[error] {request.method} {request.url.path}: {exc!r}")
    return JSONResponse(status_code=500, content={"detail": f"服务器内部错误：{type(exc).__name__}"})


for r in (setup.router, auth.router, stats.router, monitors.router, admin.router, audit_router.router, people_router.router,
          compliance_router.router, share_router.router, diag.router, sites_router.router, requests_router.router):
    app.include_router(r)


@app.get("/api/health")
def health():
    return {"ok": True, "version": __version__}


REVALIDATE = {"Cache-Control": "no-cache"}   # 每次向服务器确认有没有新版本，升级后不用强制刷新


class Assets(StaticFiles):
    """构建产物：文件名带内容哈希，内容变了名字就变，浏览器可以一直缓存。
    构建时另存了一份 .gz（见 vite.config.js），支持压缩的浏览器直接发它，不占运行时 CPU"""

    async def get_response(self, path, scope):
        gz = None
        if "gzip" in Headers(scope=scope).get("accept-encoding", "") and "range" not in Headers(scope=scope):
            full, st = self.lookup_path(path + ".gz")
            if st:
                gz = FileResponse(full, stat_result=st, media_type=mimetypes.guess_type(path)[0],
                                  headers={"Content-Encoding": "gzip"})
        r = gz or await super().get_response(path, scope)
        r.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        r.headers["Vary"] = "Accept-Encoding"
        return r


if os.path.isdir(FRONTEND_DIR):
    app.mount("/assets", Assets(directory=os.path.join(FRONTEND_DIR, "assets")), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        root = os.path.realpath(FRONTEND_DIR)
        f = os.path.realpath(os.path.join(root, path))
        if path and f.startswith(root + os.sep) and os.path.isfile(f):
            return FileResponse(f, headers=REVALIDATE)
        if path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), headers=REVALIDATE)
