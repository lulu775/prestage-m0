"""启动预测的分析：`process_start` 能回答什么。

只回答三个问题（都是观察，不是因果）：
1. 用户主动启动占全部进程启动的比例；
2. 每次 unlock 后 5 分钟，top-1/top-3 能不能命中"下一个启动的 app"，
   和"最常启动" / "上次的 app"两个基线比；
3. 启动到前台的中位延迟——这是冷启动时间的**粗代理**，不是预热收益；
   真要算收益得做 A/B（预取 vs 不预取），本模块不做。

口径见 `analysis-spec.md` §15（v0.3.5）。
"""

from __future__ import annotations

import os
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from statistics import median

from .store import Store

HORIZON_S = 300.0
MATCH_S = 10.0
DELAY_CAP_S = 60.0

# 这些父进程启动的子进程，默认不是“用户从桌面启动了一个应用”：
# 是代理、shell、脚本、解释器拉起的工具进程。数据和判断分开：
# 事件里仍然保留 parent，分析层可以改这个集合重算。
_AUTOMATION_PARENTS = frozenset({
    "deepseek harness.exe", "powershell.exe", "cmd.exe",
    "openconsole.exe", "windowsterminal.exe", "python.exe",
})

# 只认“从桌面/任务栏/开始菜单/搜索”启动的 GUI 应用：
# 这些入口的父进程是 explorer 或 shell 体验宿主。
# 从终端里敲命令拉起的 app 不在此列（会漏，但不会被代理的子进程污染）。
_USER_SHELLS = frozenset({
    "explorer.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "shellexperiencehost.exe",
})


def _base(p: object) -> str:
    return os.path.basename(str(p).replace("\\", "/")).casefold()


@dataclass
class LaunchResult:
    launches: int = 0
    automation_launches: int = 0
    legacy_launches: int = 0
    user_launches: int = 0
    ui_share: float = 0.0
    distinct_apps: int = 0
    top_apps: list[tuple[str, int]] = field(default_factory=list)
    start_to_foreground_median_s: float = 0.0
    unlock_cases: int = 0
    horizon_s: float = HORIZON_S
    match_s: float = MATCH_S
    freq_top1: float = 0.0
    freq_top3: float = 0.0
    freq_recall3: float = 0.0
    last_top1: float = 0.0
    last_top3: float = 0.0
    last_recall3: float = 0.0

    def as_dict(self) -> dict:
        return {
            "launches": self.launches,
            "automation_launches": self.automation_launches,
            "legacy_launches": self.legacy_launches,
            "user_launches": self.user_launches,
            "ui_share": round(self.ui_share, 4),
            "distinct_apps": self.distinct_apps,
            "top_apps": [{"app": a, "count": n} for a, n in self.top_apps],
            "start_to_foreground_median_s": round(
                self.start_to_foreground_median_s, 2
            ),
            "unlock": {
                "cases": self.unlock_cases,
                "horizon_s": self.horizon_s,
                "freq_baseline": {
                    "top1": round(self.freq_top1, 4),
                    "top3": round(self.freq_top3, 4),
                    "recall3": round(self.freq_recall3, 4),
                },
                "last_app_baseline": {
                    "top1": round(self.last_top1, 4),
                    "top3": round(self.last_top3, 4),
                    "recall3": round(self.last_recall3, 4),
                },
            },
        }


def evaluate(
    store: Store,
    *,
    horizon_s: float = HORIZON_S,
    match_s: float = MATCH_S,
) -> LaunchResult:
    events = list(store.iter_events())
    res = LaunchResult(horizon_s=horizon_s, match_s=match_s)
    starts = [e for e in events if e.kind == "process_start"]
    if not starts:
        return res

    fgs = [e for e in events if e.kind == "foreground"]
    fg_ts = [e.ts for e in fgs]
    fg_by_app: dict[str, list[int]] = {}
    for e in fgs:
        fg_by_app.setdefault(_base(e.payload.get("app", "")), []).append(e.ts)

    match_ms = match_s * 1000
    delay_cap_ms = DELAY_CAP_S * 1000

    def user_initiated(ev) -> bool:
        parent = _base(ev.payload.get("parent", ""))
        if parent in _AUTOMATION_PARENTS:
            return False
        if parent not in _USER_SHELLS:
            # svchost / ApplicationFrameHost / 未知父进程：无法证明是用户点的，
            # 暂时不算。宁可漏，不要拿代理自己的窗口充数。
            return False
        if ev.payload.get("visible") or ev.payload.get("foreground"):
            return True
        arr = fg_by_app.get(_base(ev.payload.get("app", "")), [])
        i = bisect_left(arr, ev.ts)
        return i < len(arr) and arr[i] <= ev.ts + match_ms

    automation = [
        e for e in starts
        if _base(e.payload.get("parent", "")) in _AUTOMATION_PARENTS
    ]
    legacy = [
        e for e in starts if not _base(e.payload.get("parent", ""))
    ]
    user = [
        e for e in starts
        if _base(e.payload.get("parent", "")) in _USER_SHELLS
        and user_initiated(e)
    ]
    res.launches = len(starts)
    res.automation_launches = len(automation)
    res.legacy_launches = len(legacy)
    res.user_launches = len(user)
    res.ui_share = (len(user) / len(starts)) if starts else 0.0

    counter = Counter(_base(e.payload.get("app", "")) for e in user)
    res.distinct_apps = len(counter)
    res.top_apps = counter.most_common(8)

    delays: list[float] = []
    for e in user:
        arr = fg_by_app.get(_base(e.payload.get("app", "")), [])
        i = bisect_left(arr, e.ts)
        if i < len(arr) and arr[i] <= e.ts + delay_cap_ms:
            delays.append((arr[i] - e.ts) / 1000.0)
    if delays:
        res.start_to_foreground_median_s = median(delays)

    # 解锁后 horizon 内，实际启动的 app vs 两个基线
    unlocks = sorted(e.ts for e in events if e.kind == "unlock")
    horizon_ms = horizon_s * 1000
    for u in unlocks:
        actual = [e for e in user if u <= e.ts <= u + horizon_ms]
        if not actual:
            continue
        history = Counter(
            _base(e.payload.get("app", "")) for e in user if e.ts < u
        )
        if not history:
            continue
        pred = [a for a, _n in history.most_common(3)]
        actual_first = _base(actual[0].payload.get("app", ""))
        actual_set = {_base(e.payload.get("app", "")) for e in actual}

        res.unlock_cases += 1
        res.freq_top1 += 1.0 if pred[0] == actual_first else 0.0
        res.freq_top3 += 1.0 if actual_first in pred else 0.0
        res.freq_recall3 += len(set(pred) & actual_set) / len(actual_set)

        # 上次应用基线：unlock 前最后一个前台 app
        i = bisect_left(fg_ts, u) - 1
        last = _base(fgs[i].payload.get("app", "")) if i >= 0 else ""
        res.last_top1 += 1.0 if last == actual_first else 0.0
        res.last_top3 += 1.0 if last == actual_first else 0.0
        res.last_recall3 += (1.0 if last in actual_set else 0.0) / len(actual_set)

    if res.unlock_cases:
        n = res.unlock_cases
        res.freq_top1 /= n
        res.freq_top3 /= n
        res.freq_recall3 /= n
        res.last_top1 /= n
        res.last_top3 /= n
        res.last_recall3 /= n
    return res


def _pct(x: float) -> str:
    return f"{x:.1%}"


def format_report(res: LaunchResult) -> str:
    if not res.launches:
        return (
            "─ 启动（process_start）─\n"
            "  还没有 process_start 事件。\n"
            "  采集器需要重启一次才会加载新探针。\n"
            "────────────────────────────────────────────────────────"
        )

    apps = "、".join(f"{a}×{n}" for a, n in res.top_apps[:6])
    lines = [
        "─ 启动（process_start）─────────────────────────────────",
        f"  启动事件            {res.launches}",
        f"  自动化子进程        {res.automation_launches}"
        "（shell / 代理 / 解释器拉起）",
        f"  旧的缺父进程事件    {res.legacy_launches}"
        "（加 parent 之前采的，不计入用户启动）",
        f"  用户主动启动        {res.user_launches}（{_pct(res.ui_share)}）"
        "（explorer/开始菜单/搜索启动）",
        f"  不同应用            {res.distinct_apps}",
        f"  Top 应用            {apps}",
        f"  启动→前台中位延迟   {res.start_to_foreground_median_s:.1f}s"
        "（粗代理，不是预热收益）",
        "",
        f"  ─ 解锁后 {res.horizon_s / 60:.0f} 分钟 ─",
        f"  有启动的解锁        {res.unlock_cases}",
    ]
    if res.unlock_cases:
        lines += [
            f"  频率基线 top-1      {_pct(res.freq_top1)}",
            f"  频率基线 top-3      {_pct(res.freq_top3)}",
            f"  频率基线 recall@3   {_pct(res.freq_recall3)}",
            f"  上次应用 top-1      {_pct(res.last_top1)}",
            f"  上次应用 top-3      {_pct(res.last_top3)}",
        ]
    else:
        lines.append("  还没有足够的解锁/启动样本")
    lines.append("────────────────────────────────────────────────────────")
    return "\n".join(lines)
