"""自更新后的启动保护：新版本连续几次启动不了，就换回旧二进制（无人值守的自动更新必须能自己恢复）。

更新时在二进制旁边写 <binary>.pending；每次启动计数，运行正常后删除。计数超过上限说明新版本一直崩溃：
把 <binary>.bak 换回来、记下失败的版本并退出，systemd 按 Restart=always 用旧版拉起。
在入口最先执行，所以只用标准库；新版本要能走到这里，二进制本身损坏的情况由更新前的 SHA256 校验排除。
"""
import json
import os
import sys

MAX_STARTS = 3


def _exe() -> str:
    return os.path.realpath(sys.executable)


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _remove(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def begin(exe: str, version: str):
    """换上新二进制之前调用"""
    _remove(exe + ".failed")
    _write(exe + ".pending", {"to": version, "starts": 0})


def cancel(exe: str):
    _remove(exe + ".pending")


def failed_version(exe: str | None = None) -> str:
    """上次更新后起不来、已被退回的版本；没有则为空"""
    return str(_read((exe or _exe()) + ".failed").get("version") or "")


def on_start(current: str, exe: str | None = None) -> bool:
    """启动时计数；返回 True 表示已换回旧版，调用方应立即退出"""
    exe = exe or _exe()
    pending = exe + ".pending"
    if not os.path.exists(pending):
        return False
    try:
        state = _read(pending)
        if state.get("to") != current:   # 之后又手工换过二进制，这份记录作废
            _remove(pending)
            return False
        starts = int(state.get("starts") or 0) + 1
        if starts <= MAX_STARTS or not os.path.exists(exe + ".bak"):
            _write(pending, {"to": current, "starts": starts})
            return False
        _write(exe + ".failed", {"version": current})
        os.replace(exe + ".bak", exe)
        _remove(pending)
    except (OSError, ValueError) as e:   # 保护机制自己出错不能挡住启动
        print(f"[update] 启动检查失败：{type(e).__name__}: {e}", flush=True)
        return False
    print(f"[update] v{current} 连续 {MAX_STARTS} 次没能正常运行，已换回旧版本", flush=True)
    return True


def confirm(exe: str | None = None):
    """新版本已正常运行：结束观察"""
    cancel(exe or _exe())
