"""启动自检。

这台机器上跑的东西会读你的行为，所以它必须在启动前就证明自己没做错事。
`doctor` 的每一条检查都对应设计文档里的一条安全承诺，而不是随便加的健康检查。
"""

from __future__ import annotations

import os
import platform
import time
from dataclasses import dataclass

from . import acl, netguard, recovery, win32api
from .config import HARD_CAPS, REPO_ROOT, Config
from .crypto import make_vault, selftest
from .errors import Win32Unavailable
from .store import Store


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    critical: bool = False


def _is_under(path: str, root: str) -> bool:
    """True if *path* is *root* itself or a descendant（前缀边界安全）。"""
    p = os.path.normcase(os.path.abspath(path))
    r = os.path.normcase(os.path.abspath(root)).rstrip(os.sep)
    return p == r or p.startswith(r + os.sep)


def run(cfg: Config, store: Store | None = None) -> list[Check]:
    checks: list[Check] = []

    checks.append(
        Check(
            "平台",
            platform.system() == "Windows",
            f"{platform.system()} {platform.release()}",
            critical=True,
        )
    )

    elevated = win32api.is_elevated()
    checks.append(
        Check(
            "非管理员运行",
            not elevated,
            "当前是普通用户权限" if not elevated
            else "以管理员身份运行——爆炸半径被放大了，不建议",
        )
    )

    # 加密
    try:
        vault = make_vault(True)
        ok = selftest(vault)
        checks.append(Check("静态加密 (DPAPI)", ok, f"vault={vault.name} 自检{'通过' if ok else '失败'}",
                            critical=True))
    except Win32Unavailable as exc:
        checks.append(Check("静态加密 (DPAPI)", False, str(exc), critical=True))

    if store is not None:
        checks.append(
            Check(
                "库内加密标记",
                not store.is_insecure(),
                "insecure=1（明文落盘！）" if store.is_insecure() else "insecure=0",
                critical=True,
            )
        )
        n = store.event_count()
        checks.append(Check("事件存量", True, f"{n} 条"))

    # 上一次运行是否因为存储写不进去而停机。这条检查必须在库打不开时也能报：
    # 标记在 .prestage-state/，不依赖 store。
    mark = recovery.read_mark(cfg)
    if mark is not None:
        if mark.get("corrupt"):
            checks.append(Check(
                "上次运行存储失败", False,
                "停机标记无法解析（文件可能损坏）", critical=True,
            ))
        else:
            try:
                when = time.strftime(
                    "%Y-%m-%d %H:%M",
                    time.localtime(int(mark.get("ts_ms", 0)) / 1000),
                )
            except (TypeError, ValueError, OSError):
                when = "未知时间"
            checks.append(Check(
                "上次运行存储失败", False,
                f"连续 {mark.get('failures', '?')} 次写入失败（{when}，"
                f"{mark.get('error', '?')}）；采集已停机。"
                f"标记：{recovery.mark_path(cfg)}",
                critical=True,
            ))

    # 文件系统权限
    if cfg.harden_acl:
        ok_dir, why_dir = acl.verify(str(cfg.data_dir))
        checks.append(Check("数据目录 ACL", ok_dir, why_dir, critical=True))
        if store is not None:
            ok_db, why_db = acl.verify(str(cfg.db_path), require_protected=False)
            checks.append(Check("库文件 ACL", ok_db, why_db, critical=True))
    else:
        checks.append(
            Check("数据目录 ACL", False,
                  "harden_acl 已关闭——同机其他用户可能读到库文件", critical=False)
        )

    # TTL
    checks.append(
        Check(
            "原始数据留存",
            1 <= cfg.raw_ttl_days <= HARD_CAPS["raw_ttl_days"],
            f"{cfg.raw_ttl_days} 天（上限 {HARD_CAPS['raw_ttl_days']}）",
            critical=True,
        )
    )

    # 出网
    try:
        netguard.install()
        checks.append(Check("出网守卫", netguard.installed(), "socket 出网入口已拦截"))
    except Exception as exc:  # pragma: no cover
        checks.append(Check("出网守卫", False, f"安装失败：{exc}", critical=True))

    # 数据目录
    data_dir = str(cfg.data_dir)
    repo = str(REPO_ROOT)
    local = os.environ.get("LOCALAPPDATA", "")
    under_repo = _is_under(data_dir, repo)
    under_user = _is_under(data_dir, local) if local else False
    checks.append(
        Check(
            "数据目录位置",
            under_repo or under_user,
            f"{data_dir}（项目目录内，自包含）" if under_repo
            else (data_dir if under_user
                  else f"{data_dir}（不在项目目录 / LOCALAPPDATA 下）"),
        )
    )

    checks.append(
        Check(
            "排除路径",
            len(cfg.excludes()) >= 2,
            f"{len(cfg.excludes())} 条前缀",
        )
    )

    return checks


def all_ok(checks: list[Check]) -> bool:
    return all(c.ok for c in checks if c.critical)


def format_checks(checks: list[Check]) -> str:
    lines = ["─ 自检 ─────────────────────────────────────────────────"]
    for c in checks:
        mark = "✓" if c.ok else ("✗" if c.critical else "!")
        flag = "" if c.ok else ("  ← 必须修" if c.critical else "  ← 建议修")
        lines.append(f"  {mark} {c.name:<14} {c.detail}{flag}")
    lines.append("────────────────────────────────────────────────────────")
    return "\n".join(lines)
