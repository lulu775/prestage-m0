"""配置与硬上限。

这里的"硬上限"不是建议，是安全属性的一部分：
- 原始数据留存不允许超过 30 天（TTL 是隐私的主要防线）
- 采集频率不允许高于 4 Hz（防止变成录屏的替代品）
- 事件体量不允许超过 20000 条/天（防止拖慢机器）
任何超出的配置在构造时直接拒绝，而不是运行时警告。
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

# 项目根目录：数据、日志、失败标记都放在它下面，不往 %LOCALAPPDATA% / %TEMP% 散。
REPO_ROOT = Path(__file__).resolve().parent.parent

# --------------------------------------------------------------------------
# 硬上限。改这里需要改测试，这是故意的。
# --------------------------------------------------------------------------
HARD_CAPS = {
    "raw_ttl_days": 30,
    "episode_ttl_days": 365,
    "max_events_per_day": 20_000,
    "min_poll_interval_s": 0.25,
    "max_payload_bytes": 8_192,
    "max_queue": 4_096,
}

# 用户从桌面 / 任务栏 / 开始菜单 / 搜索启动 GUI 应用时，父进程是这些 shell。
USER_SHELLS = frozenset({
    "explorer.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "shellexperiencehost.exe",
})

# 代理 / shell / 解释器 / 终端拉起的进程：不是"用户点了应用图标"。
AUTOMATION_PARENTS = frozenset({
    "deepseek harness.exe", "powershell.exe", "cmd.exe",
    "openconsole.exe", "windowsterminal.exe", "python.exe",
})

# 默认排除的路径前缀。这些地方写满了临时文件、缓存、和别人的东西，
# 采集它们只会稀释信号，同时放大隐私面。
_DEFAULT_EXCLUDES = (
    "%TEMP%",
    "%LOCALAPPDATA%\\Temp",
    "%APPDATA%\\Microsoft\\Windows\\Recent\\AutomaticDestinations",
    "%APPDATA%\\Microsoft\\Windows\\Recent\\CustomDestinations",
)


class ConfigError(ValueError):
    """配置违反硬上限或安全约束。"""


def _expand(p: str) -> str:
    return os.path.normcase(os.path.expandvars(os.path.expanduser(p)))


def _is_finite_number(value: object) -> bool:
    """True only for real, finite numbers.

    `float("nan") < 0.25` 是 False，所以单靠 `<` 比较会把 NaN 当成合法值
    混进采集循环，最后表现成"探针永远不触发"或"队列永不排空"。
    """
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


@dataclass(frozen=True)
class Config:
    # ---- 存储 ----
    # 自包含：默认写到 <项目根>/data。不再用 %LOCALAPPDATA%，避免库/日志
    # 散落在项目目录之外。
    data_dir: Path = field(default_factory=lambda: REPO_ROOT / "data")

    # ---- 留存 ----
    raw_ttl_days: int = 7
    episode_ttl_days: int = 90
    purge_interval_h: float = 6.0        # 长跑时每隔多久自动清一次过期数据

    # ---- 采集节奏 ----
    poll_interval_s: float = 1.0
    recent_files_poll_s: float = 5.0
    comdlg_poll_s: float = 5.0
    clipboard_poll_s: float = 5.0
    max_events_per_day: int = 5_000

    # ---- 隐私开关 ----
    encrypt: bool = True
    harden_acl: bool = True             # 数据目录改成"仅当前用户"
    enable_clipboard: bool = True       # 只记"类型"，永不读内容
    enable_recent_files: bool = True
    # 对话框历史（ComDlg32\OpenSavePidlMRU）：和 Recent 同类数据（用户自己选的文件
    # 路径），但覆盖面大得多。作为新采集面默认关闭，需要显式 --enable-comdlg-files。
    enable_comdlg_files: bool = False
    enable_processes: bool = True       # 只记 exe 名，不读命令行
    excluded_paths: tuple[str, ...] = _DEFAULT_EXCLUDES

    # ---- 行为 ----
    idle_gap_min: int = 15
    verbose: bool = False

    def __post_init__(self) -> None:
        if not (1 <= self.raw_ttl_days <= HARD_CAPS["raw_ttl_days"]):
            raise ConfigError(
                f"raw_ttl_days 必须在 1..{HARD_CAPS['raw_ttl_days']} 之间"
            )
        if not (1 <= self.episode_ttl_days <= HARD_CAPS["episode_ttl_days"]):
            raise ConfigError("episode_ttl_days 超限")
        # 所有节奏参数都要先过"有限、正数、不低于硬下限"这三关。
        # 只写 `< min` 会漏掉 NaN（比较结果为 False），所以先做类型/有限性检查。
        floor = HARD_CAPS["min_poll_interval_s"]
        for name in ("poll_interval_s", "recent_files_poll_s", "comdlg_poll_s",
                     "clipboard_poll_s"):
            value = getattr(self, name)
            if not _is_finite_number(value) or value < floor:
                raise ConfigError(
                    f"{name} 必须是 ≥{floor} 的有限秒数"
                    "（再快就不再是行为采样，而是录屏的替代品）"
                )
        if not _is_finite_number(self.purge_interval_h) or not (
            0 <= self.purge_interval_h <= 168
        ):
            raise ConfigError("purge_interval_h 必须在 0..168 之间（0 = 关闭自动清除）")
        if not (1 <= self.max_events_per_day <= HARD_CAPS["max_events_per_day"]):
            raise ConfigError("max_events_per_day 超限")
        if not (1 <= self.idle_gap_min <= 180):
            raise ConfigError("idle_gap_min 必须在 1..180 之间")

    # -- 派生路径 --
    @property
    def db_path(self) -> Path:
        return self.data_dir / "prestage.db"

    def excludes(self) -> tuple[str, ...]:
        """归一化后的排除前缀，额外把本工具自己的数据目录也排除掉。"""
        items = [_expand(p) for p in self.excluded_paths]
        items.append(_expand(str(self.data_dir)))
        return tuple(i for i in items if i)

    def with_overrides(self, **kw) -> "Config":
        return replace(self, **kw)
