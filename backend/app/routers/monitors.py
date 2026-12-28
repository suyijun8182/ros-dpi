"""本站点的自定义协议监控。"""
import heapq
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import monitors, oplog, stats, timeutil
from app.database import get_db
from app.models import FlowMonitor, MonitorHour, MonitorPeerDay
from app.routers.stats import RANGES, _trend_gran
from app.security import current_user
from app.sitectx import SiteCtx, site_ctx

router = APIRouter(prefix="/api/monitors", tags=["monitors"], dependencies=[Depends(current_user), Depends(site_ctx)])


def _fields(m):
    return {"id": m.id, "name": m.name, "enabled": bool(m.enabled), "proto": m.proto, "src": m.src,
            "sport": m.sport, "dst": m.dst, "dport": m.dport, "created": m.created}


def _get(db, mid):
    row = db.get(FlowMonitor, mid)
    if row is None:
        raise HTTPException(404, "监控项不存在")
    return row


def _validate(data):
    try:
        return monitors.normalize(data)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def _total(up, down, flows):
    return {"up": int(up), "down": int(down), "total": int(up) + int(down), "flows": int(flows)}


@router.get("")
def list_monitors(range: str = Query("today", pattern=RANGES), db: Session = Depends(get_db),
                  ctx: SiteCtx = Depends(site_ctx)):
    rows = db.scalars(select(FlowMonitor).order_by(FlowMonitor.id)).all()
    if not rows:
        return []
    start, end = timeutil.range_bounds(range)
    t = MonitorHour
    q = select(t.monitor, func.sum(t.up), func.sum(t.down), func.sum(t.flows)).where(
        t.ts >= start, t.ts < end).group_by(t.monitor)
    totals = {mid: _total(u, d, f) for mid, u, d, f in db.execute(q)}
    last = dict(db.execute(select(t.monitor, func.max(t.last)).group_by(t.monitor)).all())
    rates = ctx.engine.monitor_rate
    out = []
    for m in rows:
        up, down = rates.get(m.id, (0, 0)) if m.enabled else (0, 0)
        out.append({**_fields(m), **totals.get(m.id, _total(0, 0, 0)),
                    "rate_up": up, "rate_down": down, "last": last.get(m.id)})
    return out


@router.post("")
def add_monitor(req: dict, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db),
                ctx: SiteCtx = Depends(site_ctx)):
    values = _validate(req)
    engine = ctx.engine
    # 站点内串行改规则，避免并发新建越过上限、删除与落库交错。
    with engine._flush_lock:
        if engine._retired:
            raise HTTPException(404, "站点不存在")
        if db.scalar(select(func.count()).select_from(FlowMonitor)) >= monitors.MAX_MONITORS:
            raise HTTPException(400, f"每个站点最多可建 {monitors.MAX_MONITORS} 条监控")
        m = FlowMonitor(**values, created=int(time.time()))
        db.add(m)
        db.flush()
        oplog.log(db, request, user, "monitor_add", {"site": ctx.slug, **_fields(m)})
        monitors.reload(engine, db)
        return _fields(m)


@router.put("/{mid}")
def edit_monitor(mid: int, req: dict, request: Request, user: str = Depends(current_user),
                 db: Session = Depends(get_db), ctx: SiteCtx = Depends(site_ctx)):
    engine = ctx.engine
    with engine._flush_lock:
        m = _get(db, mid)
        for k, v in _validate(req).items():
            setattr(m, k, v)
        oplog.log(db, request, user, "monitor_edit", {"site": ctx.slug, **_fields(m)})
        monitors.reload(engine, db)
        return _fields(m)


@router.delete("/{mid}")
def delete_monitor(mid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db),
                   ctx: SiteCtx = Depends(site_ctx)):
    engine = ctx.engine
    with engine._flush_lock:
        m = _get(db, mid)
        for t in (MonitorHour, MonitorPeerDay):
            db.execute(delete(t).where(t.monitor == mid))
        db.delete(m)
        oplog.log(db, request, user, "monitor_delete", {"site": ctx.slug, "id": mid, "name": m.name})
        engine.forget_monitor_locked(mid)
        monitors.reload(engine, db)
    return {"ok": True}


def _peers(db, mid, start, end):
    t = MonitorPeerDay
    fields = (t.src, t.sport, t.dst, t.dport, t.proto, t.host)
    up, down = func.sum(t.up), func.sum(t.down)
    q = select(*fields, up, down, func.sum(t.flows), func.max(t.last)).where(
        t.monitor == mid, t.ts >= start, t.ts < end).group_by(*fields)
    count = db.scalar(select(func.count()).select_from(q.subquery()))
    rows = db.execute(q.order_by((up + down).desc(), *fields).limit(200))
    return [{"src": src, "sport": sport, "dst": dst, "dport": dport, "proto": proto,
             "host": host, **_total(u, d, f), "last": last}
            for src, sport, dst, dport, proto, host, u, d, f, last in rows], count


def _matching_sessions(engine, rule):
    for s in engine.session_list():
        local = monitors.Endpoint(s["host_ip"], s["host_port"] if s["host_port"] is not None else -1)
        remote = monitors.Endpoint(s["remote"], s["port"])
        pair = rule.match(local, remote, s["proto"])
        if pair:
            src, dst = pair
            yield {**s, "src": src.ip, "sport": max(0, src.port), "dst": dst.ip, "dport": max(0, dst.port)}


@router.get("/{mid}")
def detail(mid: int, range: str = Query("today", pattern=RANGES), db: Session = Depends(get_db),
           ctx: SiteCtx = Depends(site_ctx)):
    m = _get(db, mid)
    start, end = timeutil.range_bounds(range)
    gran = _trend_gran(range)
    t = MonitorHour
    rows = db.execute(select(t.ts, t.up, t.down, t.flows).where(t.monitor == mid, t.ts >= start, t.ts < end)).all()
    total = _total(sum(r.up for r in rows), sum(r.down for r in rows), sum(r.flows for r in rows))
    trend = stats.hourly_trend(((r.ts, r.up, r.down) for r in rows), gran, start, end)
    peers, count = _peers(db, mid, start, end)
    live = heapq.nlargest(100, _matching_sessions(ctx.engine, monitors.Rule(m)), key=lambda s: s["rate_up"] + s["rate_down"])
    meta = stats.host_meta(db, {r["host"] for r in peers + live if r["host"]})
    for r in peers + live:
        r["host_name"] = meta.get(r["host"], {}).get("name")
    return {"monitor": _fields(m), "total": total, "trend": trend, "gran": gran,
            "peers": peers, "peers_total": count, "live": live}
