"""episode 切分与情境指纹。

一个 episode = "一次坐下来"。这是整个系统的时间单位：
训练的样本、评估的样本、将来准备的触发点，都是它。

切分规则（或关系）：
  a) 解锁
  b) 锁屏
  c) 事件间隔 > idle_gap_min

`heartbeat` 不参与切分（见 LIVENESS_KINDS）：它是采集器的存活信号，
不是用户活动。让它参与 gap 判断，规则 (c) 就永远不会触发。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .config import Config
from .store import RawEvent

ResourceResolver = Callable[[str, str], int]

# 只表示"采集器还活着"的事件：既不进 episode，也不刷新 gap。
# heartbeat 每 10 分钟一条（collector.HEARTBEAT_MS），比 idle_gap_min(15) 还密；
# 一旦让它参与切分，规则 (c) 永不成立，episode 会退化成"从解锁到锁屏"——
# 实测最长 12.6 小时，主指标里的"到第一次打开文件的时间"就失去参照点。
# 存活信号只用于 metrics 的 coverage 观测，那边的口径不受这里影响。
LIVENESS_KINDS = frozenset({"heartbeat"})


@dataclass
class EpisodeDraft:
    started_at: int
    ended_at: int
    trigger: str
    events: list[RawEvent]


def _basename(p: str) -> str:
    return os.path.basename(p.replace("\\", "/")).casefold()


def segment(events: list[RawEvent], cfg: Config) -> list[EpisodeDraft]:
    """把事件流切成 episode。输入必须已按 ts 升序。"""
    events = [ev for ev in events if ev.kind not in LIVENESS_KINDS]
    if not events:
        return []

    gap_ms = cfg.idle_gap_min * 60_000
    drafts: list[EpisodeDraft] = []
    cur: list[RawEvent] = []
    trigger = "start"

    def flush(end_ts: int) -> None:
        nonlocal cur, trigger
        if cur:
            drafts.append(
                EpisodeDraft(
                    started_at=cur[0].ts, ended_at=end_ts,
                    trigger=trigger, events=cur,
                )
            )
        cur = []
        trigger = "resume"

    for ev in events:
        # 锁屏先处理：它就是"这一段结束"的信号。若先做 gap 判断再 append，
        # 会产出一个只含 lock 的 episode，并让下一段的 prev 指向它
        # （prev_app / prev_res_type 全部丢失）。
        if ev.kind == "lock":
            if cur:
                if ev.ts - cur[-1].ts > gap_ms:
                    # 空档早就结束了这一段，锁只是补一个句号：不要把 1 小时
                    # 的空白并进 episode，更不要让它把上一段拖长。
                    flush(cur[-1].ts)
                else:
                    cur.append(ev)
                    flush(ev.ts)
            continue

        if cur and ev.kind == "unlock":
            flush(cur[-1].ts)
            trigger = "unlock"
        elif cur and ev.ts - cur[-1].ts > gap_ms:
            flush(cur[-1].ts)
            trigger = "idle_gap"

        cur.append(ev)

    flush(cur[-1].ts if cur else 0)
    return drafts


def _fingerprint(
    draft: EpisodeDraft, prev: EpisodeDraft | None, prev_net: str | None = None
) -> dict:
    dt = datetime.fromtimestamp(draft.started_at / 1000)
    net = None
    for ev in draft.events:
        if ev.kind == "network_change":
            net = ev.payload.get("net")
            break
    if net is None:
        # network_change 只在"变网"时产生，绝大多数 episode 里没有这条事件。
        # 不继承上一次已知的网络，W_NET 会永远打 0 分，等于这个特征不存在。
        net = prev_net

    prev_app = None
    prev_res_type = None
    if prev is not None:
        for ev in reversed(prev.events):
            if ev.kind == "foreground":
                prev_app = _basename(str(ev.payload.get("app", "")))
                prev_res_type = "app"
            elif ev.kind == "file_open":
                if prev_res_type is None:
                    prev_res_type = "file"

    apps: list[str] = []
    for ev in draft.events:
        if ev.kind == "foreground":
            name = _basename(str(ev.payload.get("app", "")))
            if name and (not apps or apps[-1] != name):
                apps.append(name)
        if len(apps) >= 12:
            break

    return {
        "trigger": draft.trigger,
        "dow": dt.weekday(),
        "bucket": (dt.hour * 60 + dt.minute) // 30,
        "net": net,
        "prev_app": prev_app,
        "prev_res_type": prev_res_type,
        "app_seq": apps,
    }


def build(
    events: list[RawEvent], cfg: Config, resolve: ResourceResolver
) -> tuple[list[dict], list[tuple]]:
    """返回 (episodes, working)。

    working 的每一项是 (episode 的 1-based 下标, resource_id, first_touch_ms)。
    """
    drafts = segment(events, cfg)
    episodes: list[dict] = []
    working: list[tuple] = []

    prev_net: str | None = None
    for idx, draft in enumerate(drafts):
        prev = drafts[idx - 1] if idx > 0 else None
        fp = _fingerprint(draft, prev, prev_net)
        if fp["net"] is not None:
            prev_net = fp["net"]

        # 工作集：本 episode 里第一次被碰到的资源，按时间排序
        seen: dict[tuple[str, str], int] = {}
        for ev in draft.events:
            pair: tuple[str, str] | None = None
            if ev.kind == "foreground":
                raw = str(ev.payload.get("app", ""))
                if raw:
                    pair = ("app", raw)
            elif ev.kind == "file_open":
                raw = str(ev.payload.get("name", ""))
                if raw:
                    pair = ("file", raw)
            if pair is None:
                continue
            key = (pair[0], pair[1].casefold())
            if key in seen:
                continue
            seen[key] = ev.ts - draft.started_at

        for (rtype, raw), offset in sorted(seen.items(), key=lambda kv: kv[1]):
            rid = resolve(rtype, raw)
            if rid:
                working.append((idx + 1, rid, offset))

        episodes.append(
            {
                "started_at": draft.started_at,
                "ended_at": draft.ended_at,
                "trigger": draft.trigger,
                "fingerprint": fp,
            }
        )

    return episodes, working
