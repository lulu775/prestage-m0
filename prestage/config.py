"""配置与硬上限。

这里的"硬上限"不是建议，是安全属性的一部分：
- 原始数据留存不允许超过 30 天（TTL 是隐私的主要防线）
- 采集频率不允许高于 4 Hz（防止变成录屏的替代品）
- 事件体量不允许超过 20000 条/天（防止拖慢机器）
任何超出的配置在构造时直接拒绝，而不是运行时警告。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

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


@dataclass(frozen=True)
class Config:
    # ---- 存储 ----
    data_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("LOCALAPPDATA", str(Path.home()))
        )
        / "PreStage"
    )

    # ---- 留存 ----
    raw_ttl_days: int = 7
    episode_ttl_days: int = 90
    purge_interval_h: float = 6.0        # 长跑时每隔多久自动清一次过期数据

    # ---- 采集节奏 ----
    poll_interval_s: float = 1.0
    recent_files_poll_s: float = 5.0
    clipboard_poll_s: float = 5.0
    max_events_per_day: int = 5_000

    # ---- 隐私开关 ----
    encrypt: bool = True
    harden_acl: bool = True             # 数据目录改成"仅当前用户"
    store_title_hash: bool = False      # 默认连哈希都不存
    enable_clipboard: bool = True       # 只记"类型"，永不读内容
    enable_recent_files: bool = True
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
        if self.poll_interval_s < HARD_CAPS["min_poll_interval_s"]:
            raise ConfigError(
                f"poll_interval_s 不得低于 {HARD_CAPS['min_poll_interval_s']}"
                "（再快就不再是行为采样，而是录屏的替代品）"
            )
        if not (1 <= self.max_events_per_day <= HARD_CAPS["max_events_per_day"]):
            raise ConfigError("max_events_per_day 超限")
        if not (1 <= self.idle_gap_min <= 180):
            raise ConfigError("idle_gap_min 必须在 1..180 之间")
        if not (0 <= self.purge_interval_h <= 168):
            raise ConfigError("purge_interval_h 必须在 0..168 之间（0 = 关闭自动清除）")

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
