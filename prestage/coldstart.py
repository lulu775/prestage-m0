"""冷启动窗口（A 方案）：每次解锁后的固定窗口。

为什么换单位：episode 按 `idle_gap` 切，而实际使用里一天可能只有一个 14 小时
的 episode——3 天攒不到 10 个样本。这里不看 episode，直接看每次 `unlock`
之后的 `window_s` 秒（默认 10 分钟），**一次 unlock = 一个样本**。

这是看到数据之后换的口径。按 `analysis-spec.md` 的规矩：
- 新增，不替换旧指标；`stability` 的旧结果保留；
- 写进 `analysis-spec.md`，版本 0.3.4，说明为什么换、换了什么、局限在哪。

只读，不写库，不改 schema。
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median

from .metrics import (
    DEFAULT_BOOTSTRAP_ITERS,
    bootstrap_median_ci,
    percentile,
)
from .store import Store

WINDOW_S = 600.0       # 一次 unlock 后看多久
MIN_GAP_S = 300.0      # 两次 unlock 少于这个间隔，视为重复/抖动，跳过后者
STABLE_S = 60.0
MIN_SAMPLES = 10
FIRST_WINDOW_MS = 5 * 60 * 1000


@dataclass
class ColdStartResult:
    stable_s: float = STABLE_S
    window_s: float = WINDOW_S
    min_gap_s: float = MIN_GAP_S
    unlocks: int = 0
    skipped_duplicate: int = 0
    censored: int = 0
    windows: int = 0         # 去重且窗口完整，进入统计的窗口数
    measured: int = 0
    no_foreground: int = 0
    no_stable: int = 0
    median_s: float = 0.0
    ci_low_s: float = 0.0
    ci_high_s: float = 0.0
    p25_s: float = 0.0
    p75_s: float = 0.0
    switches_before_median: float = 0.0
    switches_in_window_median: float = 0.0
    first5_median: float = 0.0
    stable_ratio: float = 0.0

    @property
    def with_foreground(self) -> int:
        return self.measured + self.no_stable

    def as_dict(self) -> dict:
        return {
            "stable_s": self.stable_s,
            "window_s": self.window_s,
            "min_gap_s": self.min_gap_s,
            "unlocks": self.unlocks,
            "skipped_duplicate": self.skipped_duplicate,
            "censored": self.censored,
            "windows": self.windows,
            "measured": self.measured,
            "median_s": round(self.median_s, 2),
            "ci95_s": [round(self.ci_low_s, 2), round(self.ci_high_s, 2)],
            "p25_s": round(self.p25_s, 2),
            "p75_s": round(self.p75_s, 2),
            "switches_before_stable_median": round(self.switches_before_median, 1),
            "switches_in_window_median": round(self.switches_in_window_median, 1),
            "first5_switches_median": round(self.first5_median, 1),
            "excluded": {
                "no_foreground": self.no_foreground,
                "never_stable": self.no_stable,
                "right_censored": self.censored,
            },
            "stable_ratio": round(self.stable_ratio, 4),
        }


def _effective_dwells(seq: list, window_end: int) -> list[int]:
    """每个前台事件的持续时长：到下一次切换，或到窗口结束。"""
    out = []
    for i, ev in enumerate(seq):
        nxt = seq[i + 1].ts if i + 1 < len(seq) else window_end
        out.append(max(0, int(nxt) - int(ev.ts)))
    return out


def _keep_unlocks(unlocks: list[int], min_gap_s: float) -> tuple[list[int], int]:
    """按 min_gap 去重；连续重复的 unlock 只保留第一个。"""
    kept: list[int] = []
    skipped = 0
    gap_ms = min_gap_s * 1000
    for ts in sorted(unlocks):
        if kept and ts - kept[-1] < gap_ms:
            skipped += 1
            continue
        kept.append(ts)
    return kept, skipped


def evaluate(
    store: Store,
    *,
    stable_s: float = STABLE_S,
    window_s: float = WINDOW_S,
    min_gap_s: float = MIN_GAP_S,
    bootstrap_iters: int = DEFAULT_BOOTSTRAP_ITERS,
) -> ColdStartResult:
    """算一个阈值下的冷启动窗口。只读。"""
    res = ColdStartResult(
        stable_s=stable_s, window_s=window_s, min_gap_s=min_gap_s
    )
    events = list(store.iter_events())
    if not events:
        return res

    fgs = [e for e in events if e.kind == "foreground"]
    unlocks = [e.ts for e in events if e.kind == "unlock"]
    locks = sorted(e.ts for e in events if e.kind == "lock")
    last_ts = events[-1].ts

    res.unlocks = len(unlocks)
    kept, res.skipped_duplicate = _keep_unlocks(unlocks, min_gap_s)

    t_stable: list[float] = []
    switches_before: list[float] = []
    switches_in_window: list[float] = []
    first5: list[float] = []
    threshold_ms = stable_s * 1000
    window_ms = window_s * 1000

    for unlock in kept:
        end = unlock + window_ms
        # 窗口被中途的锁屏截断：人已经离开，不能继续算"稳定"
        for lock_ts in locks:
            if lock_ts > unlock:
                if lock_ts < end:
                    end = lock_ts
                break
        # 窗口没有完整观测到（采集器停/数据截止）→ 右删失
        if last_ts < end:
            res.censored += 1
            continue
        res.windows += 1

        seq = [e for e in fgs if unlock <= e.ts <= end]
        if not seq:
            res.no_foreground += 1
            continue

        dwells = _effective_dwells(seq, end)
        switches_in_window.append(float(len(seq)))
        first5.append(
            float(sum(1 for e in seq if e.ts - unlock <= FIRST_WINDOW_MS))
        )
        stable_at = next(
            (i for i, d in enumerate(dwells) if d >= threshold_ms), None
        )
        if stable_at is None:
            res.no_stable += 1
            continue

        res.measured += 1
        t_stable.append((seq[stable_at].ts - unlock) / 1000.0)
        switches_before.append(float(stable_at))

    if res.measured:
        res.median_s = median(t_stable)
        res.ci_low_s, res.ci_high_s = bootstrap_median_ci(
            t_stable, iters=bootstrap_iters
        )
        res.p25_s = percentile(t_stable, 0.25)
        res.p75_s = percentile(t_stable, 0.75)
        res.switches_before_median = median(switches_before)
    if switches_in_window:
        res.switches_in_window_median = median(switches_in_window)
    if first5:
        res.first5_median = median(first5)
    denom = res.measured + res.no_stable
    res.stable_ratio = (res.measured / denom) if denom else 0.0
    return res


def _fmt(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{seconds / 60:.1f}分钟"


def format_report(res: ColdStartResult) -> str:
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
        f"─ 冷启动窗口（每次 unlock 后 {res.window_s / 60:.0f} 分钟，"
        f"阈值 {res.stable_s:.0f}s）",
        f"  unlock 总数        {res.unlocks}",
        f"  跳过重复解锁        {res.skipped_duplicate}"
        f"（{res.min_gap_s / 60:.0f} 分钟内）",
        f"  窗口不完整          {res.censored}",
        f"  进入统计            {res.windows}",
        median_line,
        q_line,
        f"  稳定前切换          {res.switches_before_median:.1f}（中位数）",
        f"  窗口内切换          {res.switches_in_window_median:.1f}（中位数）",
        f"  前 5 分钟切换       {res.first5_median:.1f}（中位数）",
        "",
        "  ─ 单列 ─",
        f"  无前台事件          {res.no_foreground} 个（可能一直在同一应用）",
        f"  阈值内未稳定        {res.no_stable} 个（一直在切换）",
        f"  稳定率              {res.stable_ratio:.0%}"
        "（稳定 / 有前台切换的窗口）",
        "",
        "  ─ 说明 ─",
        f"  窗口样本 {res.windows} 个"
        + (f"（少于 {MIN_SAMPLES} 个，只能看方向）" if res.windows < MIN_SAMPLES else ""),
        "────────────────────────────────────────────────────────",
    ]
    return "\n".join(lines)
