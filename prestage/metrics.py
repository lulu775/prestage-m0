"""主指标：time_to_first_file_open。

M0 的全部目的就是回答一个问题——人坐下来之后，找东西的时间到底有多长。
`replay` 回答的是"猜得准不准"，这里回答的是"值不值得猜"。

口径见 `analysis-spec.md`，实现只做那一条公式，不多做解释：

    time_to_first_file_open
        = min(first_touch of file 资源) - episode.started_at

分母：时长 ≥ 30s、有 file_open、且不是右删失的 episode。
其余全部单列，不静默跳过。

这个模块**不写库、不改 schema**：它只读 episode / working_set / event / ledger。
"""

from __future__ import annotations

import bisect
import math
import random
from dataclasses import dataclass, field
from statistics import median

from .store import Store

# 分母下限：短于 30s 的会话既不能证明有、也不能证明没有，别并进分母。
MIN_EPISODE_S = 30.0

# 决策门（HANDOVER §6）。
GATE_LOW_S = 10.0
GATE_HIGH_S = 30.0

# 少于这么多有效样本时，中位数没有意义，直接说"数据不足"。
MIN_SAMPLES = 10

DEFAULT_BOOTSTRAP_ITERS = 2_000
DEFAULT_BOOTSTRAP_SEED = 20_261_120


@dataclass
class Verdict:
    code: str          # insufficient / stop / candidates / m1
    text: str


@dataclass
class MetricsResult:
    episodes: int = 0
    measured: int = 0
    values_s: list[float] = field(default_factory=list)
    median_s: float = 0.0
    ci_low_s: float = 0.0
    ci_high_s: float = 0.0
    p25_s: float = 0.0
    p75_s: float = 0.0
    short: int = 0                 # 时长 < 30s
    no_file: int = 0               # 时长 ≥ 30s 但没有 file_open
    censored: int = 0              # 右删失（最后一个 episode 没有 lock）
    no_file_ratio: float = 0.0     # no_file / (measured + no_file)
    wall_s: float = 0.0            # 观察窗口（墙钟）
    run_s: float = 0.0             # 采集器运行时长
    locked_s: float = 0.0          # 采集运行期间的锁屏时长（coverage 用）
    coverage: float | None = None  # (run - locked) / wall；账本缺失时为 None
    verdict: Verdict = field(
        default_factory=lambda: Verdict("insufficient", "数据不足")
    )

    def as_dict(self) -> dict:
        return {
            "episodes": self.episodes,
            "measured": self.measured,
            "median_s": round(self.median_s, 2),
            "ci95_s": [round(self.ci_low_s, 2), round(self.ci_high_s, 2)],
            "p25_s": round(self.p25_s, 2),
            "p75_s": round(self.p75_s, 2),
            "excluded": {
                "short_lt_30s": self.short,
                "no_file_open": self.no_file,
                "right_censored": self.censored,
            },
            "no_file_ratio": round(self.no_file_ratio, 4),
            "coverage": {
                "wall_s": round(self.wall_s, 1),
                "run_s": round(self.run_s, 1),
                "locked_s": round(self.locked_s, 1),
                "ratio": None if self.coverage is None else round(self.coverage, 4),
            },
            "verdict": {"code": self.verdict.code, "text": self.verdict.text},
            "gate": {"low_s": GATE_LOW_S, "high_s": GATE_HIGH_S},
        }


def percentile(values: list[float], q: float) -> float:
    """线性插值分位数；空列表返回 0。"""
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def bootstrap_median_ci(
    values: list[float],
    *,
    iters: int = DEFAULT_BOOTSTRAP_ITERS,
    alpha: float = 0.05,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> tuple[float, float]:
    """95% bootstrap 置信区间（百分位法，固定种子 → 可重复）。

    样本 < 2 时区间退化为点估计。bootstrap 不是给样本"补数据"，它只把
    "这点样本估出来的中位数有多不稳"画出来——CI 跨过阈值就写数据不足。
    """
    if not values:
        return (0.0, 0.0)
    if len(values) == 1 or iters <= 0:
        return (values[0], values[0])
    rng = random.Random(seed)
    n = len(values)
    meds = []
    for _ in range(iters):
        sample = [values[rng.randrange(n)] for _ in range(n)]
        meds.append(median(sample))
    meds.sort()
    lo_idx = min(iters - 1, max(0, int(alpha / 2 * iters)))
    hi_idx = min(iters - 1, max(0, int((1 - alpha / 2) * iters) - 1))
    return (meds[lo_idx], meds[hi_idx])


def decide(
    median_s: float, ci_low_s: float, ci_high_s: float, measured: int
) -> Verdict:
    """决策门：先看样本量，再看 CI 是否跨阈值，最后才看中位数。"""
    if measured <= 0:
        return Verdict("insufficient", "数据不足：没有进入分母的 episode")
    if measured < MIN_SAMPLES:
        return Verdict(
            "insufficient",
            f"数据不足：有效样本 {measured} 个（少于 {MIN_SAMPLES} 个）",
        )
    # CI 跨过任何一条阈值 → 只能说"数据不足"，不能说"接近不做"。
    if ci_low_s < GATE_LOW_S < ci_high_s:
        return Verdict(
            "insufficient",
            f"数据不足：95% CI 跨过 {GATE_LOW_S:.0f}s 阈值"
            f"（{ci_low_s:.1f}–{ci_high_s:.1f}s）",
        )
    if ci_low_s < GATE_HIGH_S < ci_high_s:
        return Verdict(
            "insufficient",
            f"数据不足：95% CI 跨过 {GATE_HIGH_S:.0f}s 阈值"
            f"（{ci_low_s:.1f}–{ci_high_s:.1f}s）",
        )
    if median_s < GATE_LOW_S:
        return Verdict("stop", "中位数 < 10s → 不做执行层，recall 再高也不做")
    if median_s <= GATE_HIGH_S:
        return Verdict("candidates", "10–30s → 只做候选提示，不做自动执行")
    return Verdict("m1", "中位数 > 30s → 值得进 M1")


@dataclass
class SensitivityRow:
    gap_min: int
    episodes: int
    long_episodes: int
    measured: int
    no_file: int
    short: int
    median_s: float
    ci_low_s: float
    ci_high_s: float
    verdict: Verdict

    def as_dict(self) -> dict:
        return {
            "gap_min": self.gap_min,
            "episodes": self.episodes,
            "long_episodes": self.long_episodes,
            "measured": self.measured,
            "no_file": self.no_file,
            "short_lt_30s": self.short,
            "median_s": round(self.median_s, 2),
            "ci95_s": [round(self.ci_low_s, 2), round(self.ci_high_s, 2)],
            "verdict": self.verdict.code,
        }


def sensitivity(
    events: list,
    cfg: "Config",
    gaps: tuple[int, ...] = (2, 5, 10, 15, 30, 60, 120),
) -> list[SensitivityRow]:
    """主指标对 `idle_gap_min` 的敏感性。

    只用内存里的原始事件重切 episode，不读也不写库。它回答的是
    「换一个切分参数，结论会不会翻」——因为 episode 的边界本身是估出来的，
    主指标的单点值也就跟着估。用法写在 `analysis-spec.md` §1：
    **方向要稳，单点不许当结论。**
    """
    from .episode import segment

    rows: list[SensitivityRow] = []
    for gap in gaps:
        drafts = segment(events, cfg.with_overrides(idle_gap_min=gap))
        vals: list[float] = []
        short = no_file = long_n = 0
        for d in drafts:
            dur_s = (d.ended_at - d.started_at) / 1000.0
            files = [e.ts for e in d.events if e.kind == "file_open"]
            if dur_s < MIN_EPISODE_S:
                short += 1
                continue
            long_n += 1
            if files:
                vals.append((min(files) - d.started_at) / 1000.0)
            else:
                no_file += 1
        if vals:
            med = median(vals)
            lo, hi = bootstrap_median_ci(vals)
            verdict = decide(med, lo, hi, len(vals))
        else:
            med = lo = hi = 0.0
            verdict = decide(0.0, 0.0, 0.0, 0)
        rows.append(
            SensitivityRow(
                gap_min=gap, episodes=len(drafts), long_episodes=long_n,
                measured=len(vals), no_file=no_file, short=short,
                median_s=med, ci_low_s=lo, ci_high_s=hi, verdict=verdict,
            )
        )
    return rows


def format_sensitivity(rows: list[SensitivityRow]) -> str:
    if not rows:
        return "没有可比的事件。先跑 `run` 和 `analyze`。"
    lines = [
        "─ 主指标对 idle_gap_min 的敏感性 ──────────────────────────────",
        "  gap_min  episode  ≥30s  分母  无file  <30s    中位s        CI95(s)   判定",
    ]
    for r in rows:
        lines.append(
            f"  {r.gap_min:>7} {r.episodes:>8} {r.long_episodes:>5} {r.measured:>5}"
            f" {r.no_file:>7} {r.short:>5} {r.median_s:>8.1f}"
            f" {r.ci_low_s:>7.0f} – {r.ci_high_s:>6.0f}   {r.verdict.code}"
        )
    meds = [r.median_s for r in rows if r.measured > 0]
    codes = {r.verdict.code for r in rows if r.measured > 0}
    lines.append("")
    if meds:
        ratio = max(meds) / min(meds) if min(meds) > 0 else float("inf")
        lines.append(
            f"  中位数跨度 {min(meds):.0f}–{max(meds):.0f}s（{ratio:.1f} 倍）；"
            f"判定集合 = {sorted(codes)}"
        )
        if len(codes) == 1:
            lines.append("  → 判定在所有参数下一致，方向可用；**单点值不可引用，只能引区间**。")
        else:
            lines.append("  → 判定随参数变化：只报『数据不足』，不做方向结论。")
    else:
        lines.append("  没有任何参数下进入分母：数据不足。")
    lines.append("──────────────────────────────────────────────────────────────")
    return "\n".join(lines)


def _overlap_ms(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    return max(0, min(a_end, b_end) - max(a_start, b_start))


def _last_event_before(event_ts: list[int], limit: int, floor: int) -> int:
    """[floor, limit) 内最后一个事件时间；没有就返回 floor（算 0，不假装采到）。"""
    idx = bisect.bisect_left(event_ts, limit) - 1
    if idx >= 0 and event_ts[idx] >= floor:
        return event_ts[idx]
    return floor


def _run_intervals(
    ledger_rows: list,
    window_end_fallback: int,
    event_ts: list[int] | None = None,
) -> list[tuple[int, int]]:
    """从账本里拼出采集器的运行区间。

    正常是一对 collector_started / collector_stopped。进程被强杀（关机、注销、
    taskkill）时只有 started，没有 stopped——这时**不能**把区间拉到下一次启动：
    那会把关机/注销的整夜算成"在采集"，覆盖率直接虚高。只能算到这一轮最后
    一次观测到的事件（heartbeat 每 10 分钟一条，最多低估 10 分钟）。
    """
    event_ts = sorted(event_ts or [])
    intervals: list[tuple[int, int]] = []
    start: int | None = None
    for row in ledger_rows:
        action = row["action"]
        ts = int(row["ts"])
        if action == "collector_started":
            if start is None:
                start = ts
            else:
                # 上一轮没有 stopped（崩溃）：算到最后一次观测到的事件
                end = _last_event_before(event_ts, ts, start)
                if end > start:
                    intervals.append((start, end))
                start = ts
        elif action == "collector_stopped" and start is not None:
            if ts > start:
                intervals.append((start, ts))
            start = None
    if start is not None:
        # +1ms 让"恰好发生在窗口末尾"的事件也算进来
        end = _last_event_before(event_ts, window_end_fallback + 1, start)
        if end > start:
            intervals.append((start, end))
    return intervals


def _lock_intervals(events: list, window_end: int) -> list[tuple[int, int]]:
    """锁屏 → 解锁。末尾只有 lock 没有 unlock 时，算到窗口末尾。"""
    out: list[tuple[int, int]] = []
    start: int | None = None
    for ev in events:
        if ev.kind == "lock" and start is None:
            start = ev.ts
        elif ev.kind == "unlock" and start is not None:
            if ev.ts > start:
                out.append((start, ev.ts))
            start = None
    if start is not None:
        end = max(start, window_end)
        if end > start:
            out.append((start, end))
    return out


def evaluate(
    store: Store,
    *,
    bootstrap_iters: int = DEFAULT_BOOTSTRAP_ITERS,
    min_episode_s: float = MIN_EPISODE_S,
) -> MetricsResult:
    """算主指标。只读，不写库。"""
    episodes = store.episodes()
    res = MetricsResult(episodes=len(episodes))
    if not episodes:
        res.verdict = Verdict("insufficient", "数据不足：还没有 episode（先跑 analyze）")
        return res

    rtype_of = {rid: rtype for rid, rtype, _label in store.all_resources()}

    # 右删失只看最后一个 episode：它没有 lock 就说明观察还在半路。
    last = episodes[-1]
    last_id = int(last["id"])
    last_start = int(last["started_at"])
    events = list(store.iter_events(since_ms=0))
    last_has_lock = any(
        ev.kind == "lock" and ev.ts >= last_start for ev in events
    )

    for row in episodes:
        ep_id = int(row["id"])
        started = int(row["started_at"])
        ended = int(row["ended_at"] or started)
        duration_s = max(0, ended - started) / 1000.0
        file_offsets = [
            offset
            for rid, offset in store.working_set_of(ep_id).items()
            if rtype_of.get(rid) == "file"
        ]
        if ep_id == last_id and not last_has_lock:
            res.censored += 1
            continue
        if duration_s < min_episode_s:
            res.short += 1
            continue
        if not file_offsets:
            res.no_file += 1
            continue
        res.values_s.append(min(file_offsets) / 1000.0)

    res.measured = len(res.values_s)
    long_total = res.measured + res.no_file
    res.no_file_ratio = (res.no_file / long_total) if long_total else 0.0

    if res.values_s:
        res.median_s = median(res.values_s)
        res.ci_low_s, res.ci_high_s = bootstrap_median_ci(
            res.values_s, iters=bootstrap_iters
        )
        res.p25_s = percentile(res.values_s, 0.25)
        res.p75_s = percentile(res.values_s, 0.75)
        res.verdict = decide(
            res.median_s, res.ci_low_s, res.ci_high_s, res.measured
        )
    else:
        res.verdict = decide(0.0, 0.0, 0.0, 0)

    # ---- 覆盖率：墙钟 − 锁屏 − 进程未运行 --------------------------------
    event_ts = [ev.ts for ev in events]
    last_ep = int(episodes[-1]["ended_at"] or last_start)
    last_event = event_ts[-1] if event_ts else 0
    runs = _run_intervals(
        store.ledger_all(), max(last_ep, last_event), event_ts
    )
    first_ep = int(episodes[0]["started_at"])
    window_start = min([first_ep] + [s for s, _ in runs])
    window_end = max([last_ep, last_event] + [e for _, e in runs])
    if window_end > window_start:
        res.wall_s = (window_end - window_start) / 1000.0
        run_ms = sum(
            _overlap_ms(s, e, window_start, window_end) for s, e in runs
        )
        res.run_s = run_ms / 1000.0
        locks = _lock_intervals(events, window_end)
        if runs:
            # 只统计/扣减"采集中且锁屏"的那一段：锁屏时本来就没在采集的
            # 时间不能减两次，否则覆盖率会被系统性低估。
            locked_in_run_ms = sum(
                _overlap_ms(s, e, ls, le) for s, e in runs for ls, le in locks
            )
            res.locked_s = locked_in_run_ms / 1000.0
            covered_ms = max(0, run_ms - locked_in_run_ms)
            res.coverage = min(1.0, covered_ms / (window_end - window_start))
    return res


def _format_duration(seconds: float) -> str:
    """人读的时长：不到 1 小时用分钟，否则用小时。"""
    if seconds < 3600:
        return f"{seconds / 60:.1f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def format_report(res: MetricsResult) -> str:
    if res.measured:
        median_line = (
            f"  中位数             {res.median_s:.2f}s   "
            f"[95% CI {res.ci_low_s:.1f} – {res.ci_high_s:.1f}s]"
        )
        quartile_line = f"  P25 / P75          {res.p25_s:.2f}s / {res.p75_s:.2f}s"
    else:
        median_line = "  中位数             —（没有进入分母的样本）"
        quartile_line = "  P25 / P75          —"

    lines = [
        "─ 主指标 time_to_first_file_open ───────────────────────",
        f"  episode 总数       {res.episodes}",
        f"  进入分母           {res.measured}",
        median_line,
        quartile_line,
        "",
        "  ─ 单列（不进分母，不许静默跳过）─",
        f"  时长 < 30s         {res.short} 个",
        f"  时长 ≥ 30s 无 file_open  {res.no_file} 个"
        f"（占长会话 {res.no_file_ratio:.1%}）",
        f"  右删失（末尾无 lock）    {res.censored} 个",
        "",
        "  ─ 覆盖 ─",
    ]
    if res.coverage is None:
        lines.append("  覆盖率             未知（账本里没有采集运行记录）")
    else:
        lines.append(
            f"  观察窗口            {_format_duration(res.wall_s)}"
            f"（运行 {_format_duration(res.run_s)}，"
            f"运行中锁屏 {_format_duration(res.locked_s)}）"
        )
        lines.append(f"  有效覆盖            {res.coverage:.1%}")
    lines += [
        "",
        "  ─ 决策门 ─",
        f"  {res.verdict.text}",
        "────────────────────────────────────────────────────────",
    ]
    return "\n".join(lines)
