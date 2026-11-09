"""六个探针。

每个探针只做一件事：把系统状态的一次变化变成一条事件。
探针里没有业务逻辑，也没有 IO 之外的副作用。

所有探针的共同约束：
  - 永不读取内容（标题、剪贴板内容、文件内容）
  - 永不发起网络请求
  - 单次调用必须在毫秒级返回；可能阻塞的调用走 _Guarded 的看门狗
"""

from __future__ import annotations

import os
import threading
import time
from typing import Callable

from . import win32api
from .config import Config
from .logsafe import get as _get_logger
from .store import RawEvent


class Sensor:
    name = "base"

    def poll(self, now_ms: int) -> list[RawEvent]:  # pragma: no cover - interface
        return []

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------
# 看门狗：防止某个系统调用把整个采集器冻住
# --------------------------------------------------------------------------
class _Guarded:
    """在子线程里执行单次调用，超时就丢弃这一拍。

    某些 Win32 调用（尤其是剪贴板）在别的进程持锁时会阻塞很久。
    采集器是常驻后台进程，被一次系统调用冻住 = 用户觉得机器卡了。
    宁可少采一拍，也不能卡。卡满 max_stuck 次就永久停用这个探针。
    """

    def __init__(self, timeout_s: float = 0.2, max_stuck: int = 8) -> None:
        self.timeout_s = timeout_s
        self.max_stuck = max_stuck
        self.stuck = 0
        self.disabled = False

    def call(self, fn: Callable[[], object]):
        if self.disabled:
            return None
        box: dict[str, object] = {}
        done = threading.Event()

        def run() -> None:
            try:
                box["v"] = fn()
            except Exception:
                box["v"] = None
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        if not done.wait(self.timeout_s):
            self.stuck += 1
            if self.stuck >= self.max_stuck:
                self.disabled = True
                _get_logger("sensors").warning(
                    "剪贴板探测连续 %d 次超时，已停用该探针（不影响其它采集）",
                    self.stuck,
                )
            return None
        return box.get("v")


# --------------------------------------------------------------------------
# 1. 前台窗口 -> 事件
# --------------------------------------------------------------------------
class ForegroundSensor(Sensor):
    name = "foreground"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._excludes = cfg.excludes()
        self._last_path: str | None = None
        self._last_since: int = 0

    def poll(self, now_ms: int) -> list[RawEvent]:
        cur = win32api.foreground_process()
        if not cur:
            return []
        _pid, path = cur
        if is_excluded_path(path, self._excludes):
            # 排除应用既不产生事件，也不能"占住"上一个应用的位置：
            # 否则切回原应用时不会被识别成新切换，整个排除时段还会被
            # 算进上一个应用的 dwell。清空基线，回来时重新开一段。
            self._last_path = None
            return []

        if self._last_path is None:
            self._last_path = path
            self._last_since = now_ms
            return [RawEvent(now_ms, "foreground", {"app": path, "dwell_ms": 0})]

        if path != self._last_path:
            dwell = max(0, now_ms - self._last_since)
            prev = self._last_path
            self._last_path = path
            self._last_since = now_ms
            return [
                RawEvent(
                    now_ms, "foreground",
                    {"app": path, "dwell_ms": dwell, "prev": prev},
                )
            ]
        return []


def is_excluded_path(path: str, excludes: tuple[str, ...]) -> bool:
    from .sanitize import is_excluded

    return is_excluded(path, excludes)


# --------------------------------------------------------------------------
# 2. 锁屏 / 解锁
# --------------------------------------------------------------------------
class SessionSensor(Sensor):
    """锁屏 / 解锁。

    加迟滞（连续 CONFIRM 次读数一致才翻转）：UAC 弹窗、显示器休眠、
    远程桌面重连都会让状态闪一下，闪一下就切 episode 会把一次会话劈成两半。
    """

    name = "session"
    CONFIRM = 2

    def __init__(self) -> None:
        self._stable: str | None = None
        self._candidate: str | None = None
        self._count = 0

    def poll(self, now_ms: int) -> list[RawEvent]:
        state = win32api.desktop_state()
        if state == "unknown":
            return []                      # 拿不准就保持原状态

        if self._stable is None:
            self._stable = state
            return [RawEvent(now_ms, self._kind(state), {"trigger": "start"})]

        if state == self._stable:
            self._candidate, self._count = None, 0
            return []

        if state == self._candidate:
            self._count += 1
        else:
            self._candidate, self._count = state, 1

        if self._count < self.CONFIRM:
            return []

        self._stable, self._candidate, self._count = state, None, 0
        return [RawEvent(now_ms, self._kind(state), {"trigger": "confirmed"})]

    @staticmethod
    def _kind(state: str) -> str:
        return "lock" if state == "locked" else "unlock"


# --------------------------------------------------------------------------
# 3. 空闲
# --------------------------------------------------------------------------
class IdleSensor(Sensor):
    name = "idle"
    IDLE_START_S = 60.0
    IDLE_END_S = 5.0

    def __init__(self) -> None:
        self._idle = False

    def poll(self, now_ms: int) -> list[RawEvent]:
        age = win32api.last_input_age_s()
        if not self._idle and age >= self.IDLE_START_S:
            self._idle = True
            return [RawEvent(now_ms, "idle_start", {"idle_s": round(age, 1)})]
        if self._idle and age <= self.IDLE_END_S:
            self._idle = False
            return [RawEvent(now_ms, "idle_end", {"idle_s": round(age, 1)})]
        return []


# --------------------------------------------------------------------------
# 4. 网络身份
# --------------------------------------------------------------------------
class NetworkSensor(Sensor):
    name = "network"

    def __init__(self) -> None:
        self._last: str | None = None

    def poll(self, now_ms: int) -> list[RawEvent]:
        nid = win32api.network_id()
        if self._last is None:
            self._last = nid
            return [RawEvent(now_ms, "network_change", {"net": nid})]
        if nid != self._last:
            prev = self._last
            self._last = nid
            return [RawEvent(now_ms, "network_change", {"net": nid, "prev": prev})]
        return []


# --------------------------------------------------------------------------
# 5. 最近打开的文档（来自 shell 的 Recent 目录）
# --------------------------------------------------------------------------
class RecentFilesSensor(Sensor):
    """监视 %APPDATA%\\Microsoft\\Windows\\Recent 下的 .lnk。

    为什么不用 RecentDocs 注册表：Win11 起那里面存的是二进制 shell item，
    解析它要 COM，容易炸。.lnk 的文件名本身就是文档名，够用且稳。

    路径解析：.lnk 内部的 LinkInfo 里有 LocalBasePath + CommonPathSuffix，
    拼起来就是完整路径（见 prestage/lnk.py）。解析失败就回退到文件名，
    不猜、不编。
    """

    name = "recent_files"
    SLACK_MS = 2_000
    MAX_EMIT = 20

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._dir = os.path.join(
            os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Recent"
        )
        # name -> 已处理过的 .lnk mtime(ms)。基线快照也记在这里：
        # 同一 mtime 只允许产出一条事件，重复轮询不能重复 emit。
        self._last_emit: dict[str, int] | None = None
        self._emit_from = 0
        self._excludes = cfg.excludes()
        self._resolve = True

    def _scan(self) -> dict[str, int]:
        out: dict[str, int] = {}
        try:
            with os.scandir(self._dir) as it:
                for entry in it:
                    low = entry.name.lower()
                    if not low.endswith(".lnk"):
                        continue
                    if entry.name.startswith("~$"):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    out[entry.name[:-4]] = int(st.st_mtime * 1000)
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
            return {}
        return out

    def _target_of(self, name: str) -> str | None:
        """把 .lnk 的文件名解析成目标完整路径。失败返回 None。"""
        if not self._resolve:
            return None
        from . import lnk

        return lnk.read(os.path.join(self._dir, name + ".lnk"))

    def poll(self, now_ms: int) -> list[RawEvent]:
        entries = self._scan()
        if self._last_emit is None:
            # 首次快照只建立基线，不回放历史——否则第一次启动会灌进几百条噪音
            self._last_emit = dict(entries)
            self._emit_from = now_ms
            return []

        cutoff = self._emit_from - self.SLACK_MS
        fresh = [
            (name, mtime)
            for name, mtime in entries.items()
            if mtime >= cutoff and mtime > self._last_emit.get(name, -1)
        ]
        self._emit_from = now_ms
        fresh.sort(key=lambda x: x[1])
        fresh = fresh[-self.MAX_EMIT:]

        events = []
        for name, mtime in fresh:
            # 先记账再解析：同一个 .lnk 即使解析失败，也不该在每轮轮询里重试
            self._last_emit[name] = mtime
            target = self._target_of(name)
            if target:
                if is_excluded_path(target, self._excludes):
                    continue
                events.append(RawEvent(now_ms, "file_open", {"name": target}))
            else:
                if is_excluded_path(name, self._excludes):
                    continue
                events.append(RawEvent(now_ms, "file_open", {"name": name}))
        # 只保留当前仍存在的 .lnk，避免字典随着时间无限增长
        self._last_emit = {
            name: mtime for name, mtime in self._last_emit.items() if name in entries
        }
        return events


# --------------------------------------------------------------------------
# 6. 剪贴板"类型"
# --------------------------------------------------------------------------
class ClipboardSensor(Sensor):
    """只记录剪贴板里发生了"什么类别"的变化。

    ⚠️ 只调用 GetClipboardSequenceNumber 和 IsClipboardFormatAvailable。
    从不调用 GetClipboardData。这条边界由 test_security 的 canary 用例守着。
    """

    name = "clipboard"

    def __init__(self) -> None:
        self._last_seq: int | None = None
        self._guard = _Guarded(timeout_s=0.2, max_stuck=8)

    def poll(self, now_ms: int) -> list[RawEvent]:
        seq = win32api.clipboard_sequence()
        if self._last_seq is None:
            self._last_seq = seq
            return []
        if seq == self._last_seq:
            return []
        self._last_seq = seq
        kind = self._guard.call(win32api.clipboard_kind)
        if not kind:
            return []
        return [RawEvent(now_ms, "clipboard", {"kind": kind})]


def build_sensors(cfg: Config) -> list[Sensor]:
    sensors: list[Sensor] = [
        SessionSensor(),
        ForegroundSensor(cfg),
        IdleSensor(),
        NetworkSensor(),
    ]
    if cfg.enable_recent_files:
        sensors.append(RecentFilesSensor(cfg))
    if cfg.enable_clipboard:
        sensors.append(ClipboardSensor())
    return sensors
