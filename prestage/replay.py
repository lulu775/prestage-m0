"""离线回放：在真实数据上算"如果当时准备了，会怎样"。

这是整个 M0 的核心产出。它回答设计文档 §17.2 那个唯一的问题：
  top-10 命中率够不够 30%？
不够就别写执行层。

同时报告"新颖率"——如果每次坐下来有一半东西是以前没碰过的，
那不是模型不行，是行为本来就不重复，谁都救不了。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from statistics import median

from .predict import DEFAULT_K, predict
from .store import Store

CHECKPOINT_RECALL = 0.30

# 单条命中最多算 60 秒收益。这是个**故意的天花板**：
# 一个资源第一次被碰到是在第 20 分钟，不代表提前准备能省 20 分钟——
# 你可能前 19 分钟在干别的。不设上限的话这个数字会大到荒谬。
SAVED_CAP_S = 60.0


@dataclass
class ReplayResult:
    episodes: int = 0
    evaluated: int = 0
    recall: dict[int, float] = field(default_factory=dict)
    precision: dict[int, float] = field(default_factory=dict)
    coverage: dict[int, float] = field(default_factory=dict)
    ttfa_median_s: float = 0.0
    est_saved_median_s: float = 0.0
    novelty_rate: float = 0.0
    pool_size_mean: float = 0.0
    passed: bool = False

    def as_dict(self) -> dict:
        return {
            "episodes": self.episodes,
            "evaluated": self.evaluated,
            "recall": {str(k): round(v, 4) for k, v in self.recall.items()},
            "precision": {str(k): round(v, 4) for k, v in self.precision.items()},
            "coverage": {str(k): round(v, 4) for k, v in self.coverage.items()},
            "ttfa_median_s": round(self.ttfa_median_s, 2),
            "est_saved_median_s": round(self.est_saved_median_s, 2),
            "novelty_rate": round(self.novelty_rate, 4),
            "pool_size_mean": round(self.pool_size_mean, 1),
            "checkpoint_passed": self.passed,
            "checkpoint_threshold": CHECKPOINT_RECALL,
        }


def load_history(store: Store) -> list[dict]:
    """从库里读出全部 episode（含工作集），按时间升序。"""
    out: list[dict] = []
    for row in store.episodes():
        try:
            fp = json.loads(row["fingerprint"])
        except Exception:
            fp = {}
        out.append(
            {
                "started_at": int(row["started_at"]),
                "fingerprint": fp,
                "working": store.working_set_of(int(row["id"])),
            }
        )
    return out


def evaluate(
    store: Store, ks: tuple[int, ...] = (1, 5, 10), pool_k: int = DEFAULT_K
) -> ReplayResult:
    hist = load_history(store)
    res = ReplayResult(episodes=len(hist))
    if len(hist) < 2:
        return res

    sums = {k: 0.0 for k in ks}
    prec = {k: 0.0 for k in ks}
    cov = {k: 0 for k in ks}
    ttfa: list[float] = []
    saved: list[float] = []
    novelty: list[float] = []
    pools: list[int] = []
    evaluated = 0

    for i in range(1, len(hist)):
        cur = hist[i]
        actual = set(cur["working"].keys())
        if not actual:
            continue
        evaluated += 1
        preds = predict(hist[:i], cur["fingerprint"], cur["started_at"], k=pool_k)
        # 打分池是"实际参与评分的 episode 数"，不是历史总条数 i：
        # 低于阈值、没有工作集的样本根本不会进池子。
        pools.append(preds[0].pool if preds else 0)

        for k in ks:
            top = {c.resource_id for c in preds[:k]}
            hits = len(top & actual)
            sums[k] += hits / len(actual)
            prec[k] += hits / k if k else 0.0
            if hits:
                cov[k] += 1

        # TTFA 基线：本 episode 第一次实质操作发生在第几秒
        first_touches = [v for v in cur["working"].values()]
        if first_touches:
            ttfa.append(min(first_touches) / 1000.0)

        # 估算收益上限：命中的资源，它在原本时间线上等待的时长（每条封顶 60s）
        offset = cur["working"]
        saved_this = sum(
            min(offset[c.resource_id], SAVED_CAP_S * 1000) / 1000.0
            for c in preds[:10]
            if c.resource_id in actual
        )
        saved.append(saved_this)

        # 新颖率：这个 episode 里有多少资源是从未出现过的
        seen_before = set()
        for prev in hist[:i]:
            seen_before |= set(prev["working"].keys())
        novelty.append(len(actual - seen_before) / len(actual))

    if evaluated == 0:
        return res

    res.evaluated = evaluated
    for k in ks:
        res.recall[k] = sums[k] / evaluated
        res.precision[k] = prec[k] / evaluated
        res.coverage[k] = cov[k] / evaluated
    res.ttfa_median_s = median(ttfa) if ttfa else 0.0
    res.est_saved_median_s = median(saved) if saved else 0.0
    res.novelty_rate = sum(novelty) / len(novelty)
    res.pool_size_mean = sum(pools) / len(pools)
    res.passed = res.recall.get(10, 0.0) >= CHECKPOINT_RECALL
    return res


def format_report(res: ReplayResult) -> str:
    lines = [
        "─ 离线回放 ─────────────────────────────────────────────",
        f"  episode 总数      {res.episodes}",
        f"  参与评估          {res.evaluated}",
        f"  相似池平均大小    {res.pool_size_mean:.1f}",
        f"  新颖率            {res.novelty_rate:.1%}  （从未出现过的资源占比）",
        f"  TTFA 中位数       {res.ttfa_median_s:.2f}s",
        f"  估算可省          {res.est_saved_median_s:.2f}s / episode",
        "",
        "  k      recall    precision   coverage",
    ]
    for k in sorted(res.recall):
        lines.append(
            f"  {k:<6} {res.recall[k]:>6.1%}    {res.precision[k]:>6.1%}"
            f"      {res.coverage[k]:>6.1%}"
        )
    verdict = "通过" if res.passed else "未通过"
    lines += [
        "",
        f"  检查点 recall@10 >= {CHECKPOINT_RECALL:.0%}  →  {verdict}",
        "────────────────────────────────────────────────────────",
    ]
    return "\n".join(lines)
