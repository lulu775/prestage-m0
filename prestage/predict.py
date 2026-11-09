"""检索式预测：相似 episode 的核加权投票。

刻意不用生成模型。理由写在设计文档 §10.1：
可解释、可增量、可遗忘，比高 5 个点的准确率值钱得多。

这个模块是全流程里唯一"有智能"的地方，所以它必须是纯函数 ——
给定同样的 history 和 fingerprint，永远给出同样结果，方便复现和审计。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

TAU_MS = 30 * 24 * 3600 * 1000   # 时间衰减半程
SIGMA_BUCKET = 4.0               # 时间桶的高斯核宽度（格）

W_TRIGGER = 0.15
W_NET = 0.15
W_PREV_APP = 0.20
W_PREV_TYPE = 0.10
W_DOW = 0.05
W_TIME = 0.15
A_SEQ = 0.30
B_DECAY = 0.20

DEFAULT_K = 20


@dataclass(frozen=True)
class Candidate:
    resource_id: int
    p: float          # 相似 episode 里用到它的加权占比（0..1，**不是**分布，和不为 1）
    hits: int
    pool: int

    @property
    def explain(self) -> str:
        return f"{self.hits}/{self.pool} 个相似会话用到它"


def _bigrams(seq: list[str]) -> set[tuple[str, str]]:
    return {(seq[i], seq[i + 1]) for i in range(len(seq) - 1)}


def _jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)


def _bucket_kernel(a: int, b: int) -> float:
    d = abs(a - b) % 48
    d = min(d, 48 - d)
    return math.exp(-(d * d) / (2 * SIGMA_BUCKET * SIGMA_BUCKET))


def _eq(a, b, w: float) -> float:
    return w if (a is not None and a == b) else 0.0


def similarity(fp_a: dict, fp_b: dict, t_a: int, t_b: int) -> float:
    """两个 episode 的情境相似度。0 表示完全不相关。"""
    seq_a = _bigrams(list(fp_a.get("app_seq") or []))
    seq_b = _bigrams(list(fp_b.get("app_seq") or []))

    s = 0.0
    s += _eq(fp_a.get("trigger"), fp_b.get("trigger"), W_TRIGGER)
    s += _eq(fp_a.get("net"), fp_b.get("net"), W_NET)
    s += _eq(fp_a.get("prev_app"), fp_b.get("prev_app"), W_PREV_APP)
    s += _eq(fp_a.get("prev_res_type"), fp_b.get("prev_res_type"), W_PREV_TYPE)
    s += _eq(fp_a.get("dow"), fp_b.get("dow"), W_DOW)
    s += W_TIME * _bucket_kernel(
        int(fp_a.get("bucket", 0)), int(fp_b.get("bucket", 0))
    )
    s += A_SEQ * _jaccard(seq_a, seq_b)
    s += B_DECAY * math.exp(-abs(t_a - t_b) / TAU_MS)
    return s


def predict(
    history: list[dict],
    fingerprint: dict,
    now_ms: int,
    k: int = DEFAULT_K,
) -> list[Candidate]:
    """history 每项：{'started_at': int, 'fingerprint': dict, 'working': dict[rid,int]}

    **泄漏防护**：只用 started_at < now_ms 的样本。这一条如果写错，
    离线指标会好看得离谱，上线立刻打回原形。所以这里直接跳过，不靠调用方自觉。
    """
    scored: list[tuple[float, dict]] = []
    for item in history:
        if item["started_at"] >= now_ms:
            continue
        s = similarity(fingerprint, item["fingerprint"], now_ms, item["started_at"])
        if s > 0:
            scored.append((s, item))

    if not scored:
        return []
    scored.sort(key=lambda x: -x[0])
    top = scored[:k]
    total = sum(s for s, _ in top)
    if total <= 0:
        return []

    agg: dict[int, float] = {}
    count: dict[int, int] = {}
    for s, item in top:
        for rid in item["working"]:
            agg[rid] = agg.get(rid, 0.0) + s
            count[rid] = count.get(rid, 0) + 1

    out = [
        Candidate(resource_id=rid, p=agg[rid] / total, hits=count[rid], pool=len(top))
        for rid in agg
    ]
    out.sort(key=lambda c: (-c.p, -c.hits, c.resource_id))
    return out
