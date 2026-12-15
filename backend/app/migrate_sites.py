"""0.7.0 多站点迁移：给按站点隔离的表加 site 列（需要时重建主键），建默认站点，给已有普通用户授权默认站点。

在 create_all 之后、add_missing_columns 之前执行；SQLite 还要检查旧版重建中断留下的表。
数据多时重建主键会比较久（MySQL 要重建整张表），期间平台不可用，日志里有每张表的进度。
"""
import time

from sqlalchemy import Integer, inspect, text

from app.models import DEFAULT_SITE

# 表名 -> 新主键（site 在最前）；None 表示只加普通列
PK_TABLES = {
    "traffic_minute": ("site", "ts", "host", "app"),
    "traffic_hour": ("site", "ts", "host", "app"),
    "traffic_day": ("site", "ts", "host", "app"),
    "host_domain_day": ("site", "ts", "host", "domain"),
    "unmatched_day": ("site", "ts", "host", "proto", "port", "kind", "app"),
    "hosts": ("site", "key"),
    "host_names": ("site", "kind", "value"),
    "person_devices": ("site", "host"),
}
COL_TABLES = ("access_log", "audit_events", "people", "departments", "accuracy_probes")
SITE_KEYS = ("ros_url", "ros_user", "ros_password", "ros_verify_tls", "lan_cidrs", "wan_interface")


def _q(name: str) -> str:
    return f"`{name}`" if name else name


def _log(msg: str):
    print(f"[migrate] {msg}", flush=True)


def migrate(engine, metadata) -> bool:
    """返回是否做了迁移"""
    insp = inspect(engine)
    todo = [t for t in (*PK_TABLES, *COL_TABLES)
            if insp.has_table(t) and "site" not in {c["name"] for c in insp.get_columns(t)}]
    did = False
    if todo:
        did = True
        _log("0.7.0 多站点迁移开始：给 %d 张表加站点列。数据多时需要几分钟甚至更久，请勿中断；"
             "升级前请确认已备份数据库" % len(todo))
        mysql = engine.dialect.name == "mysql"
        for name in todo:
            t0 = time.time()
            with engine.begin() as conn:
                rows = conn.execute(text(f"SELECT COUNT(*) FROM {_q(name)}")).scalar() or 0
                _log(f"{name}：{rows} 行 …")
                table = metadata.tables[name]
                if name in PK_TABLES or name == "departments":
                    if mysql:
                        _mysql_rebuild(conn, insp, name, table)
                    else:
                        _sqlite_rebuild(conn, name, table)
                else:
                    conn.exec_driver_sql(f"ALTER TABLE {_q(name)} ADD COLUMN `site` VARCHAR(32) NOT NULL "
                                         f"DEFAULT '{DEFAULT_SITE}'")
            _log(f"{name}：完成（{time.time() - t0:.1f}s）")
    if engine.dialect.name == "sqlite":
        # create_all 可能已补建带 site 的空表，不能只看新表的列。
        tables = set(insp.get_table_names())
        for name in (*PK_TABLES, "departments"):
            if f"{name}__pre070" in tables:
                with engine.begin() as conn:
                    rows = _sqlite_rebuild(conn, name, metadata.tables[name], recover=True)
                if rows is not None:
                    _log(f"{name}：已从 {name}__pre070 恢复 {rows} 行")
                    did = True
    if _ensure_default_site(engine):
        did = True
    if todo:
        _log("0.7.0 多站点迁移完成")
    return did


def _mysql_rebuild(conn, insp, name, table):
    pk = ", ".join(_q(c) for c in PK_TABLES.get(name, ()))
    parts = [f"ADD COLUMN `site` VARCHAR(32) NOT NULL DEFAULT '{DEFAULT_SITE}' FIRST"]
    if name == "departments":
        # 旧的 name 唯一索引换成 (site, name)
        for u in insp.get_unique_constraints(name):
            if u["column_names"] == ["name"]:
                parts.append(f"DROP INDEX {_q(u['name'])}")
        for i in insp.get_indexes(name):
            if i.get("unique") and i["column_names"] == ["name"]:
                if f"DROP INDEX {_q(i['name'])}" not in parts:
                    parts.append(f"DROP INDEX {_q(i['name'])}")
        parts.append("ADD CONSTRAINT `uq_dept_site_name` UNIQUE (`site`, `name`)")
    else:
        parts += ["DROP PRIMARY KEY", f"ADD PRIMARY KEY ({pk})"]
    conn.exec_driver_sql(f"ALTER TABLE {_q(name)} " + ", ".join(parts))


def _sqlite_rebuild(conn, name, table, recover=False):
    # pysqlite 默认到第一条 DML 才开事务，必须在删索引、改名之前显式开始。
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    insp = inspect(conn)
    tmp = f"{name}__pre070"
    if recover and not insp.has_table(tmp):
        return  # 等锁期间其它进程已恢复
    source = tmp if recover else name
    old = {c["name"] for c in insp.get_columns(source)}
    if not recover and "site" in old:
        return
    if recover and name == "departments" and insp.has_table(name):
        if not _restore_departments(conn):
            return
    # SQLite 索引名全库唯一。
    for i in insp.get_indexes(source):
        if i.get("name") and not i["name"].startswith("sqlite_autoindex"):
            conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{i["name"]}"')
    if not recover:
        conn.exec_driver_sql(f'ALTER TABLE "{name}" RENAME TO "{tmp}"')
    if not recover or not insp.has_table(name):
        table.create(conn)
        target = set(table.c.keys())
    else:
        target = {c["name"] for c in insp.get_columns(name)}
        for idx in table.indexes:
            if set(idx.columns.keys()) <= target:
                idx.create(conn, checkfirst=True)

    cols = ["site"]
    values = ["?"]
    for col in table.columns:
        if col.name == "site" or col.name not in target:
            continue
        if col.name in old:
            values.append(_q(col.name))
        elif not col.nullable:
            values.append("0" if isinstance(col.type, Integer) else "''")
        else:
            continue
        cols.append(col.name)
    # WHERE 1 消除 SQLite 对 SELECT 后 ON（JOIN / UPSERT）的歧义。
    sql = (f'INSERT INTO "{name}" ({", ".join(map(_q, cols))}) '
           f'SELECT {", ".join(values)} FROM "{tmp}" WHERE 1')
    if recover:
        sql += _sqlite_conflict(name, old.intersection(cols))
    conn.exec_driver_sql(sql, (DEFAULT_SITE,))
    rows = conn.exec_driver_sql(f'SELECT COUNT(*) FROM "{tmp}"').scalar() if recover else None
    conn.exec_driver_sql(f'DROP TABLE "{tmp}"')
    return rows


def _sqlite_conflict(name, common):
    """新表可能已运行很久，冲突时只合并两边都有的列。"""
    if name == "departments":
        return " ON CONFLICT(site, name) DO NOTHING"
    updates = []
    for col in sorted(common - set(PK_TABLES[name])):
        c = _q(col)
        if col in ("up", "down", "flows", "bytes"):
            expr = f"{c} + excluded.{c}"
        elif col in ("app", "base", "alias", "dtype"):
            expr = f"coalesce(nullif({c}, ''), excluded.{c}, {c})"
        elif col == "first_seen":
            expr = f"coalesce(min({c}, excluded.{c}), {c}, excluded.{c})"
        elif name == "hosts" and "last_seen" in common:
            expr = ("CASE WHEN excluded.last_seen IS NOT NULL "
                    "AND (last_seen IS NULL OR excluded.last_seen > last_seen) "
                    f"THEN coalesce(excluded.{c}, {c}) ELSE {c} END")
        else:
            continue  # host_names、person_devices 以新表为准
        updates.append(f"{c} = {expr}")
    keys = ", ".join(map(_q, PK_TABLES[name]))
    action = "UPDATE SET " + ", ".join(updates) if updates else "NOTHING"
    return f" ON CONFLICT({keys}) DO {action}"


def _restore_departments(conn):
    """同名合并时只改默认站点的引用。旧 id 已被占用时，无法区分新旧人员，整表留待人工处理。"""
    sql = conn.exec_driver_sql
    conflict = sql("SELECT o.id FROM departments__pre070 o JOIN departments d ON d.id=o.id "
                   "WHERE d.site<>? OR d.name<>o.name LIMIT 1", (DEFAULT_SITE,)).scalar()
    if conflict is not None:
        rows = sql("SELECT COUNT(*) FROM departments__pre070").scalar()
        _log(f"部门 id={conflict} 已被占用，无法判断人员归属，保留 departments__pre070（{rows} 行）请人工核对")
        return False
    remap = dict(sql("SELECT o.id,d.id FROM departments__pre070 o JOIN departments d ON d.name=o.name "
                     "WHERE d.site=? AND d.id<>o.id", (DEFAULT_SITE,)).all())
    if not remap:
        return True
    insp = inspect(conn)
    if insp.has_table("people"):
        for old, new in remap.items():
            sql("UPDATE people SET dept_id=? WHERE site=? AND dept_id=?", (new, DEFAULT_SITE, old))
    if insp.has_table("audit_rules"):
        # 旧版规则没有 site，适用于全部站点。
        query = "SELECT id,hosts FROM audit_rules WHERE hosts LIKE '%dept:%'"
        if "site" in {c["name"] for c in insp.get_columns("audit_rules")}:
            query += " AND (site IS NULL OR site='' OR site=?)"
            rules = sql(query, (DEFAULT_SITE,)).all()
        else:
            rules = sql(query).all()
        tokens = {f"dept:{old}": f"dept:{new}" for old, new in remap.items()}
        for rid, hosts in rules:
            updated = ",".join(tokens.get(t, t) for t in hosts.split(","))
            if updated != hosts:
                sql("UPDATE audit_rules SET hosts=? WHERE id=?", (updated, rid))
    return True


def _ensure_default_site(engine) -> bool:
    """没有任何站点时建默认站点：RouterOS / LAN / WAN 配置从 settings 表搬过来（环境变量不搬，运行时作为默认站点的后备）；
    已有的普通用户授权默认站点"""
    from app.models import Setting, Site, User, UserSite
    from sqlalchemy.orm import Session

    with Session(engine) as db:
        if db.query(Site.slug).first() is not None:
            return False
        saved = dict(db.query(Setting.key, Setting.value).filter(Setting.key.in_(SITE_KEYS)).all())
        db.add(Site(slug=DEFAULT_SITE, name="默认站点", sources="",
                    ros_url=saved.get("ros_url") or None, ros_user=saved.get("ros_user") or None,
                    ros_password=saved.get("ros_password") or None,
                    ros_verify_tls=(1 if saved.get("ros_verify_tls") in ("1", "true", "True") else
                                    0 if "ros_verify_tls" in saved else None),
                    lan_cidrs=saved.get("lan_cidrs") or None, wan_interface=saved.get("wan_interface") or None,
                    enabled=1, sort=0, created=int(time.time())))
        # 这几项改由站点保存，从全局设置里删掉（以后网页改的是站点行）
        db.query(Setting).filter(Setting.key.in_(SITE_KEYS)).delete(synchronize_session=False)
        for (uid,) in db.query(User.id).filter(User.role == "user").all():
            db.add(UserSite(user_id=uid, site=DEFAULT_SITE))
        db.commit()
    _log("已建默认站点")
    return True
