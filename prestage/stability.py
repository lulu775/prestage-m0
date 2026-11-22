"""上下文稳定时间（B 方案）：不依赖 file_open 的代理指标。

主指标 `time_to_first_file_open` 依赖 `file_open`，而 `file_open` 只来自
Windows Recent——VS Code / 终端 / 浏览器的打开根本不进那里。在补文件级信号
之前，先用现有的 `foreground` 事件回答一个更粗的问题：

    一次会话开始后，多久进入"稳定前台"？在此之前切了几次？

它不是决策门，只回答"app 级有没有明显抖动"：
- 连 app 级都很快稳定 → 文件级信号不值得为它上 ETW；
- 明显抖动 → 再考虑补文件级信号。

口径见 `analysis-spec.md` §13。只读，不写库，不改 schema。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from statistics import median

from .metrics import (
    DEFAULT_BOOTSTRAP_ITERS,
    bootstrap_median_ci,
    percentile,
)
from .store import Store

MIN_EPISODE_S = 30.0
STABLE_S = 60.0
MIN_SAMPLES = 10

FIRST_WINDOW_MS = 5 * 60 * 1000


@dataclass
class StabilityResult:
    episodes: int = 0
    measured: int = 0
    median_s: float = 0.0
    ci_low_s: float = 0.0
    ci_high_s: float = 0.0
    p25_s: float = 0.0
    p75_s: float = 0.0
    switches_before_median: float = 0.0
    switches_all_median: float = 0.0
    switches_per_hour_median: float = 0.0
    first5_median: float = 0.0
    no_foreground: int = 0
    no_stable: int = 0
    short: int = 0
    censored: int = 0
    stable_s: float = STABLE_S
    stable_ratio: float = 0.0
    verdict_code: str = ""
    verdict_text: str = ""

    @property
    def with_foreground(self) -> int:
        return self.measured + self.no_stable

    def as_dict(self) -> dict:
        return {
            "episodes": self.episodes,
            "measured": self.measured,
            "stable_s": self.stable_s,
            "median_s": round(self.median_s, 2),
            "ci95_s": [round(self.ci_low_s, 2), round(self.ci_high_s, 2)],
            "p25_s": round(self.p25_s, 2),
            "p75_s": round(self.p75_s, 2),
            "switches_before_stable_median": round(self.switches_before_median, 1),
            "switches_all_median": round(self.switches_all_median, 1),
            "switches_per_hour_median": round(self.switches_per_hour_median, 1),
            "first5_switches_median": round(self.first5_median, 1),
            "excluded": {
                "no_foreground": self.no_foreground,
                "never_stable": self.no_stable,
                "short_lt_30s": self.short,
                "right_censored": self.censored,
            },
            "stable_ratio": round(self.stable_ratio, 4),
            "verdict": {"code": self.verdict_code, "text": self.verdict_text},
        }


def _effective_dwells(fgs: list, episode_end: int) -> list[int]:
    """每个前台事件持续了多久（到下一次切换 / 会话结束）。

    不用 sensor 里的 dwell_ms：最后一个前台事件的 dwell_ms 恒为 0，会把
    "用户最后停在哪个应用"整个丢掉。这里用时间戳重算，最后一个用会话结束时间。
    """
    out = []
    for i, ev in enumerate(fgs):
        nxt = fgs[i + 1].ts if i + 1 < len(fgs) else episode_end
        out.append(max(0, int(nxt) - int(ev.ts)))
    return out


def decide(res: StabilityResult) -> tuple[str, str]:
    if res.episodes == 0:
        return ("insufficient", "数据不足：还没有 episode（先跑 analyze）")
    if res.with_foreground == 0:
        return ("insufficient", "没有可分析的会话（全都没有前台切换）")
    if res.with_foreground < 5:
        return (
            "insufficient",
            f"有前台事件的会话只有 {res.with_foreground} 个，只能看方向",
        )
    if res.stable_ratio < 0.5:
        return (
            "unsettled",
            f"{res.stable_s:.0f}s 内稳定率只有 {res.stable_ratio:.0%}："
            "多数长会话一直在切换，不是「没东西可找」，是「没坐下来」",
        )
    if res.measured < MIN_SAMPLES:
        return (
            "insufficient",
            f"稳定样本 {res.measured} 个（少于 {MIN_SAMPLES} 个），只能看方向",
        )
    if res.median_s <= 10 and res.switches_before_median <= 1:
        return ("smooth", "app 级看不出摩擦：先别为文件级信号上 ETW")
    if res.median_s <= 30 and res.switches_before_median <= 5:
        return ("slight", "有轻微摩擦：值得补一个更细的信号再判断")
    return ("thrash", "明显抖动：先看冷启动/解锁的 episode，再补文件级信号")


def evaluate(
    store: Store,
    *,
    stable_s: float = STABLE_S,
    min_episode_s: float = MIN_EPISODE_S,
    bootstrap_iters: int = DEFAULT_BOOTSTRAP_ITERS,
) -> StabilityResult:
    """算上下文稳定时间。只读，不写库。"""
    episodes = store.episodes()
    res = StabilityResult(episodes=len(episodes), stable_s=stable_s)
    if not episodes:
        res.verdict_code, res.verdict_text = decide(res)
        return res

    events = list(store.iter_events())
    fgs = [ev for ev in events if ev.kind == "foreground"]

    last = episodes[-1]
    last_id = int(last["id"])
    last_start = int(last["started_at"])
    last_has_lock = any(ev.kind == "lock" and ev.ts >= last_start for ev in events)

    # 事件按 ts 升序；episode 不重叠。用起点二分把前台事件分到 episode。
    starts = [int(ep["started_at"]) for ep in episodes]
    per_episode: list[list] = [[] for _ in episodes]

    for ev in fgs:
        idx = bisect_right(starts, int(ev.ts)) - 1
        if idx < 0:
            continue
        end = int(episodes[idx]["ended_at"] or episodes[idx]["started_at"])
        if ev.ts <= end:
            per_episode[idx].append(ev)

    t_stable: list[float] = []
    switches_before: list[float] = []
    switches_all: list[float] = []
    switches_per_hour: list[float] = []
    first5: list[float] = []
    threshold_ms = stable_s * 1000

    for idx, row in enumerate(episodes):
        ep_id = int(row["id"])
        started = int(row["started_at"])
        ended = int(row["ended_at"] or started)
        duration_s = max(0, ended - started) / 1000.0

        if ep_id == last_id and not last_has_lock:
            res.censored += 1
            continue
        if duration_s < min_episode_s:
            res.short += 1
            continue

        seq = per_episode[idx]
        if not seq:
            # 没有任何前台切换：可能一直在同一个应用里（好事），不是坏信号。
            res.no_foreground += 1
            continue

        dwells = _effective_dwells(seq, ended)
        switches_all.append(float(len(seq)))
        # 按小时归一：10 分钟和 7.6 小时的会话不能直接比总次数。
        switches_per_hour.append(
            len(seq) / max(duration_s / 3600.0, 1e-9)
        )
        first5.append(
            float(sum(1 for ev in seq if ev.ts - started <= FIRST_WINDOW_MS))
        )

        stable_at = next(
            (i for i, dwell in enumerate(dwells) if dwell >= threshold_ms),
            None,
        )
        if stable_at is None:
            res.no_stable += 1
            continue

        res.measured += 1
        t_stable.append((seq[stable_at].ts - started) / 1000.0)
        switches_before.append(float(stable_at))

    if res.measured:
        res.median_s = median(t_stable)
        res.ci_low_s, res.ci_high_s = bootstrap_median_ci(
            t_stable, iters=bootstrap_iters
        )
        res.p25_s = percentile(t_stable, 0.25)
        res.p75_s = percentile(t_stable, 0.75)
        res.switches_before_median = median(switches_before)
    if switches_all:
        res.switches_all_median = median(switches_all)
    if switches_per_hour:
        res.switches_per_hour_median = median(switches_per_hour)
    if first5:
        res.first5_median = median(first5)
    denom = res.measured + res.no_stable
    res.stable_ratio = (res.measured / denom) if denom else 0.0
    res.verdict_code, res.verdict_text = decide(res)
    return res


def _fmt(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{seconds / 60:.1f}分钟"


def format_report(res: StabilityResult) -> str:
    if res.measured:
        median_line = (
            f"  稳定时间中位数     {_fmt(res.median_s)}   "
            f"[95% CI {_fmt(res.ci_low_s)} – {_fmt(res.ci_high_s)}]"
        )
        q_line = f"  P25 / P75          {_fmt(res.p25_s)} / {_fmt(res.p75_s)}"
    else:
        median_line = "  稳定时间中位数     —（没有进入统计的样本）"
        q_line = "  P25 / P75          —"

    lines = [
        "─ 上下文稳定时间（代理指标，不依赖 file_open）─────────",
        f"  episode 总数       {res.episodes}",
        f"  有前台事件          {res.with_foreground}",
        f"  稳定阈值            {res.stable_s:.0f}s",
        median_line,
        q_line,
        f"  稳定前切换次数      {res.switches_before_median:.1f}（中位数）",
        f"  切换频率            {res.switches_per_hour_median:.1f} 次/小时（中位数）",
        f"  前 5 分钟切换       {res.first5_median:.1f}（中位数）",
        "",
        "  ─ 单列 ─",
        f"  无前台事件          {res.no_foreground} 个（可能一直在同一应用）",
        f"  阈值内未稳定        {res.no_stable} 个（一直在切换）",
        f"  时长 < 30s          {res.short} 个",
        f"  右删失              {res.censored} 个",
        f"  稳定率              {res.stable_ratio:.0%}"
        "（稳定 / 有前台切换的长会话）",
        "",
        "  ─ 参考判读（不是决策门）─",
        f"  {res.verdict_text}",
        "────────────────────────────────────────────────────────",
    ]
    return "\n".join(lines)
