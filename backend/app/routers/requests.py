"""按站点导入 JSON Lines 请求日志并查询实际请求路径。"""
import hashlib
import ipaddress
import json
import re
from decimal import Decimal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import database, oplog, timeutil
from app.database import get_db
from app.models import RequestLog
from app.security import current_user, require_admin
from app.sitectx import SiteCtx, site_ctx

router = APIRouter(prefix="/api/audit/requests", tags=["audit"], dependencies=[Depends(current_user), Depends(site_ctx)])
MAX_BYTES = 1024 * 1024
MAX_ROWS = 2000
HOST = re.compile(r"(?:[a-zA-Z0-9-]+\.)*[a-zA-Z0-9-]+\.?")


def _text(obj, key, pattern):
    value = obj.get(key)
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(key)
    return value


def _record(obj, site, source):
    if not isinstance(obj, dict):
        raise ValueError("JSON object")
    rid = _text(obj, "id", r"[A-Za-z0-9._:-]{1,128}")
    method = _text(obj, "method", r"[A-Z][A-Z0-9_-]{0,31}")
    scheme = _text(obj, "scheme", r"https?|wss?")
    authority = _text(obj, "authority", r"[A-Za-z0-9.\[\]:-]{1,260}")
    try:
        parts = urlsplit("//" + authority)
        host = parts.hostname or ""
        if ":" in host:
            host_part = "[" + host + "]"
            host = str(ipaddress.IPv6Address(host))
        elif HOST.fullmatch(host) and len(host) <= 253:
            host_part = host
        else:
            raise ValueError
        port = parts.port
        if not re.fullmatch(re.escape(host_part) + r"(:[0-9]{1,5})?", authority, re.I) or port == 0:
            raise ValueError
    except ValueError:
        raise ValueError("authority") from None
    try:
        client = str(ipaddress.ip_address(_text(obj, "client", r"[a-fA-F0-9:.]{1,45}")))
    except ValueError:
        raise ValueError("client") from None
    raw_path = obj.get("path")
    if not isinstance(raw_path, str):
        raise ValueError("path")
    path = raw_path.partition("?")[0].partition("#")[0]
    if not path.startswith("/") or len(path) > 4096 or re.search(r"[\x00-\x20\x7f\\\ud800-\udfff]", path):
        raise ValueError("path")
    timestamp = str(obj.get("ts", ""))
    if not re.fullmatch(r"[0-9]{1,11}(?:\.[0-9]{1,9})?", timestamp):
        raise ValueError("ts")
    ms = int(Decimal(timestamp) * 1000)
    status = obj.get("status")
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError("status")
    return {"site": site, "source": source, "event_key": hashlib.sha256(f"{source}\0{rid}".encode()).hexdigest(),
            "ts": ms // 1000, "millis": ms % 1000, "client": client, "hostname": host.rstrip("."),
            "url": f"{scheme}://{authority}{path}", "method": method, "status": status}


async def _body(request: Request, _: str = Depends(require_admin)):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "每次最多导入 1 MiB")
        data.extend(chunk)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(422, "请使用 UTF-8 编码的 JSONL 文件") from None


@router.post("/import")
def import_logs(request: Request, source: str = Query(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$"),
                content: str = Depends(_body), ctx: SiteCtx = Depends(site_ctx),
                user: str = Depends(require_admin), db: Session = Depends(get_db)):
    from app.sites import registry
    if len(registry.info) > 1 and not request.query_params.get("site"):
        raise HTTPException(400, "导入时请选择目标站点")
    rows = []
    for number, line in enumerate(content.split("\n"), 1):
        if not line.strip():
            continue
        if len(rows) >= MAX_ROWS:
            raise HTTPException(413, "每次最多导入 2000 条请求")
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            raise HTTPException(422, f"第 {number} 行 JSON 格式错误") from None
        try:
            rows.append(_record(obj, ctx.slug, source))
        except ValueError as exc:
            raise HTTPException(422, f"第 {number} 行字段无效：{exc}") from None
    if not rows:
        raise HTTPException(422, "文件没有请求记录")
    for i in range(0, len(rows), 64):
        # 主键包含站点及来源内的请求标识，只回写相同的键，保留第一次观察到的内容。
        database.upsert_add(db, RequestLog.__table__, rows[i:i + 64], ["site", "event_key"], [], ["event_key"])
    oplog.log(db, request, user, "import_requests", {"site": ctx.slug, "source": source, "rows": len(rows)})
    return {"processed": len(rows)}


@router.get("")
def request_logs(range: str = Query("today", pattern="^(today|yesterday|week|month|last7|last30)$"),
                 start: int | None = Query(None, ge=0, le=100000000000), end: int | None = Query(None, ge=0, le=100000000000),
                 client: str = Query("", max_length=45), hostname: str = Query("", max_length=253),
                 page: int = Query(1, ge=1, le=1000000), db: Session = Depends(get_db)):
    if (start is None) != (end is None) or (start is not None and start >= end):
        raise HTTPException(422, "请选择有效的起止时间")
    if start is None:
        start, end = timeutil.range_bounds(range)
    stmt = select(RequestLog).where(RequestLog.ts >= start, RequestLog.ts < end)
    if hostname:
        hostname = hostname.lower().strip("[]").rstrip(".")
        if ":" in hostname:
            try:
                hostname = str(ipaddress.IPv6Address(hostname))
            except ValueError:
                raise HTTPException(422, "目标 IPv6 地址格式错误") from None
        stmt = stmt.where(RequestLog.hostname == hostname)
    if client:
        try:
            stmt = stmt.where(RequestLog.client == str(ipaddress.ip_address(client)))
        except ValueError:
            raise HTTPException(422, "客户端 IP 格式错误") from None
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = db.scalars(stmt.order_by(RequestLog.ts.desc(), RequestLog.millis.desc(), RequestLog.event_key)
                         .offset((page - 1) * 50).limit(50))
    return {"total": total, "size": 50, "rows": [
        {"key": r.event_key, "time": r.ts + r.millis / 1000, "source": r.source, "client": r.client,
         "method": r.method, "url": r.url, "status": r.status} for r in records]}
