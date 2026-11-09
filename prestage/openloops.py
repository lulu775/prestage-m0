"""未闭合的循环（open loops）。

设计文档 §9 说过：决定你打开电脑后干什么的，往往不是"历史频率"，
而是"昨天那几个没关掉的东西"。所以这个结构不依赖统计，只依赖记账，
冷启动第一天就能用。

M0 的诚实局限：现在只能从"最近碰过"推断，没有文件句柄级别的关闭信号，
所以不可能知道"你保存了没有"。等 M1 接上文件句柄监视之后才有真闭合。
这里用时间衰减 + 未再触碰来近似，并在报告里明确标成近似。
"""

from __future__ import annotations

import math
import time

from .store import Store

HALF_LIFE_DAYS = 3.0
LOOKBACK_DAYS = 14
MAX_LOOPS = 50


def rebuild(store: Store, now_ms: int | None = None) -> int:
    """从事件流重建 open_loop 表，返回条目数。"""
    now = now_ms or int(time.time() * 1000)
    floor = now - LOOKBACK_DAYS * 86_400_000

    # key -> (last_ts, 原始写法)
    last_touch: dict[tuple[str, str], tuple[int, str]] = {}
    for ev in store.iter_events(since_ms=floor):
        if ev.kind == "foreground":
            rtype, raw = "app", str(ev.payload.get("app", ""))
        elif ev.kind == "file_open":
            rtype, raw = "file", str(ev.payload.get("name", ""))
        else:
            continue
        if not raw:
            continue
        key = (rtype, raw.casefold())
        prev = last_touch.get(key)
        if prev is None or ev.ts > prev[0]:
            last_touch[key] = (ev.ts, raw)

    scored: list[tuple[float, str, str, int]] = []
    for (rtype, _cfold), (ts, raw) in last_touch.items():
        days = max(0.0, (now - ts) / 86_400_000)
        weight = math.exp(-days * math.log(2) / HALF_LIFE_DAYS)
        if weight < 0.01:
            continue
        scored.append((weight, rtype, raw, ts))

    scored.sort(key=lambda x: (-x[0], -x[3]))
    rows = []
    for weight, rtype, raw, ts in scored[:MAX_LOOPS]:
        try:
            rid = store.upsert_resource(rtype, raw, now_ms=ts)
        except ValueError:
            continue
        rows.append((rid, ts, round(weight, 6)))

    store.replace_open_loops(rows)
    store.ledger("openloops", f"重建 {len(rows)} 条未闭合循环")
    return len(rows)
