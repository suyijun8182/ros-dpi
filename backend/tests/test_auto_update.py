"""程序自动更新：开关默认关闭、发布满 24 小时才装、起不来自动换回旧版且不再重装。"""
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import database, main, selfupdate, updateguard
from app.main import app
from app.models import OpLog
from tests.test_selfupdate import _admin, fake  # noqa: F401


@pytest.fixture
def old_release(monkeypatch):
    monkeypatch.setitem(selfupdate._state, "published", int(time.time()) - 2 * 86400)


def test_auto_installs_and_marks_pending(fake, old_release):  # noqa: F811
    res = selfupdate.auto_update("0.6.0")
    assert res["ok"] and fake["restarted"] == 1
    assert os.path.exists(f"{fake['exe']}.pending")


def test_auto_skips_fresh_same_and_unsupported(fake, monkeypatch):  # noqa: F811
    monkeypatch.setitem(selfupdate._state, "published", int(time.time()) - 3600)
    assert selfupdate.auto_update("0.6.0") is None      # 刚发布
    monkeypatch.setitem(selfupdate._state, "published", 1)
    assert selfupdate.auto_update("9.9.9") is None      # 已是最新
    monkeypatch.setattr(selfupdate, "_frozen", lambda: False)
    assert selfupdate.auto_update("0.6.0") is None      # Docker / 源码运行
    assert fake["restarted"] == 0 and fake["exe"].read_bytes() == b"old-binary"


def test_rollback_after_repeated_failed_starts(fake, old_release):  # noqa: F811
    exe = str(fake["exe"])
    selfupdate.auto_update("0.6.0")
    for _ in range(updateguard.MAX_STARTS):
        assert not updateguard.on_start("9.9.9", exe)
    assert updateguard.on_start("9.9.9", exe)
    assert fake["exe"].read_bytes() == b"old-binary" and not os.path.exists(exe + ".pending")
    assert not updateguard.on_start("0.6.0", exe)       # 旧版正常启动
    assert selfupdate.status("0.6.0")["failed"] == "9.9.9"
    assert selfupdate.auto_update("0.6.0") is None and fake["restarted"] == 1   # 不再自动装同一版
    assert selfupdate.perform("0.6.0")["ok"]            # 手动仍可再试
    assert selfupdate.status("0.6.0")["failed"] == ""


def test_confirm_ends_watch(fake, old_release):  # noqa: F811
    exe = str(fake["exe"])
    selfupdate.auto_update("0.6.0")
    updateguard.on_start("9.9.9", exe)
    updateguard.confirm(exe)
    for _ in range(10):
        assert not updateguard.on_start("9.9.9", exe)
    assert fake["exe"].read_bytes() != b"old-binary"


def test_guard_ignores_stale_or_broken_record(tmp_path):
    exe = tmp_path / "ros-dpi"
    exe.write_bytes(b"manual")
    (tmp_path / "ros-dpi.bak").write_bytes(b"old")
    for text in ('{"to": "1.0.0", "starts": 9}', "broken", "[]"):
        (tmp_path / "ros-dpi.pending").write_text(text)
        assert not updateguard.on_start("2.0.0", str(exe))
        assert exe.read_bytes() == b"manual" and not (tmp_path / "ros-dpi.pending").exists()


def test_switch_controls_job_and_logs(monkeypatch):
    calls = []

    def run(cur):
        calls.append(cur)
        return {"ok": True, "message": "已更新"}
    monkeypatch.setattr(selfupdate, "auto_update", run)
    monkeypatch.setattr(selfupdate, "latest_release", lambda: ("0.0.1", ""))
    with TestClient(app) as c:
        h = _admin(c)
        assert c.get("/api/system/update", headers=h).json()["auto"] is False
        main._auto_update_app()
        assert calls == []
        assert c.put("/api/settings", json={"app_auto_update": True}, headers=h).status_code == 200
        assert c.get("/api/system/update", headers=h).json()["auto"] is True
        main._auto_update_app()
        assert len(calls) == 1

        def bad(cur):
            raise RuntimeError("取不到最新版本")
        monkeypatch.setattr(selfupdate, "auto_update", bad)
        with pytest.raises(RuntimeError):
            main._auto_update_app()
        with database.session() as db:
            rows = db.query(OpLog).filter(OpLog.user == "auto", OpLog.action == "self_update").order_by(OpLog.id).all()
            assert [r.ok for r in rows][-2:] == [1, 0]
        c.put("/api/settings", json={"app_auto_update": False}, headers=h)
        assert c.get("/api/system/update", headers=h).json()["auto"] is False
