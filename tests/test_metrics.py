"""主指标测试：口径、分母、排除、覆盖率、决策门。

合成数据只验证"算得对不对"，不证明任何现实数字。
所有时间都从固定基准出发，不依赖运行时的时钟。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from statistics import median

from prestage import episode, metrics
from prestage.config import Config
from prestage.crypto import make_vault
from prestage.store import RawEvent, Store

BASE = 1_700_000_000_000          # 2023-11-14 左右，固定
MIN = 60_000


def _mk_store(events: list[RawEvent]) -> Store:
    cfg = Config(
        data_dir=Path(tempfile.mkdtemp(prefix="prestage-metrics-")),
        max_events_per_day=20_000,
    )
    store = Store(cfg, make_vault(True)).open()
    store.add_events(events)
    eps, working = episode.build(
        list(store.iter_events()), cfg, store.upsert_resource
    )
    store.replace_episodes(eps, working)
    return store


def _sitting(
    start: int,
    file_after_s: float | None,
    length_s: int,
    app: str = "C:/x/a.exe",
) -> list[RawEvent]:
    """一次"坐下来"：解锁 → 前台 → （可选）开文件 → 锁屏。"""
    evs = [
        RawEvent(start, "unlock", {"trigger": "state"}),
        RawEvent(start + 1_000, "foreground", {"app": app}),
    ]
    if file_after_s is not None:
        evs.append(
            RawEvent(start + int(file_after_s * 1000), "file_open", {"name": "a.md"})
        )
    evs.append(RawEvent(start + length_s * 1000, "lock", {"trigger": "state"}))
    return evs


class TestDenominator(unittest.TestCase):
    def test_buckets_are_exclusive_and_reported(self):
        t = BASE
        evs: list[RawEvent] = []
        evs += _sitting(t, 5, 60)                  # 5s   → 分母
        evs += _sitting(t + 2 * MIN, 45, 120)      # 45s  → 分母
        evs += _sitting(t + 4 * MIN, None, 90)     # 无 file → 单列
        evs += _sitting(t + 6 * MIN, 2, 10)        # <30s → 单列
        evs += [                                   # 末尾没有 lock → 右删失
            RawEvent(t + 8 * MIN, "unlock", {"trigger": "state"}),
            RawEvent(t + 8 * MIN + 1_000, "foreground", {"app": "C:/x/a.exe"}),
            RawEvent(t + 8 * MIN + 7_000, "file_open", {"name": "b.md"}),
        ]
        store = _mk_store(evs)
        try:
            res = metrics.evaluate(store)
            self.assertEqual(res.episodes, 5)
            self.assertEqual(res.measured, 2)
            self.assertEqual(res.short, 1)
            self.assertEqual(res.no_file, 1)
            self.assertEqual(res.censored, 1)
            self.assertAlmostEqual(res.median_s, 25.0)
            self.assertAlmostEqual(res.no_file_ratio, 1 / 3)
            # 样本不足 10 个：只能写数据不足
            self.assertEqual(res.verdict.code, "insufficient")
        finally:
            store.close()

    def test_empty_db_is_safe(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp(prefix="prestage-metrics-")))
        with Store(cfg, make_vault(True)) as store:
            res = metrics.evaluate(store)
            self.assertEqual(res.episodes, 0)
            self.assertEqual(res.measured, 0)
            self.assertEqual(res.verdict.code, "insufficient")
            json.dumps(res.as_dict(), ensure_ascii=False)   # 必须可序列化


class TestBootstrapAndGate(unittest.TestCase):
    def test_ci_is_deterministic_and_brackets_median(self):
        vals = [3.0, 8.0, 12.0, 20.0, 25.0, 31.0, 44.0]
        a = metrics.bootstrap_median_ci(vals, iters=500)
        b = metrics.bootstrap_median_ci(vals, iters=500)
        self.assertEqual(a, b)
        self.assertLessEqual(a[0], median(vals))
        self.assertGreaterEqual(a[1], median(vals))

    def test_single_value_ci_collapses(self):
        self.assertEqual(metrics.bootstrap_median_ci([7.5]), (7.5, 7.5))

    def test_gate_thresholds(self):
        self.assertEqual(metrics.decide(5, 3, 8, 50).code, "stop")
        # 阈值本身算进"候选"：10 和 30 都是闭区间端点
        self.assertEqual(metrics.decide(10, 10, 10, 50).code, "candidates")
        self.assertEqual(metrics.decide(30, 30, 30, 50).code, "candidates")
        self.assertEqual(metrics.decide(29.5, 22, 30.0, 50).code, "candidates")
        self.assertEqual(metrics.decide(40, 32, 55, 50).code, "m1")

    def test_gate_refuses_to_call_it_when_ci_crosses(self):
        # CI 跨过 10s：不能写"接近不做"，只能写"数据不足"
        self.assertEqual(metrics.decide(20, 8, 25, 50).code, "insufficient")
        # CI 跨过 30s
        self.assertEqual(metrics.decide(25, 15, 33, 50).code, "insufficient")
        # 样本太少
        self.assertEqual(metrics.decide(5, 3, 8, 9).code, "insufficient")
        self.assertEqual(metrics.decide(0, 0, 0, 0).code, "insufficient")


class TestSteadyBehaviour(unittest.TestCase):
    def test_steady_20s_lands_in_candidates(self):
        t = BASE
        evs: list[RawEvent] = []
        for i in range(12):
            evs += _sitting(t + i * 2 * MIN, 20, 60)
        store = _mk_store(evs)
        try:
            res = metrics.evaluate(store)
            self.assertEqual(res.measured, 12)
            self.assertAlmostEqual(res.median_s, 20.0)
            self.assertAlmostEqual(res.ci_low_s, 20.0)
            self.assertAlmostEqual(res.ci_high_s, 20.0)
            self.assertEqual(res.verdict.code, "candidates")
        finally:
            store.close()

    def test_forty_minute_single_app_zero_switch(self):
        """40 分钟单应用零切换：输入上"深度专注"与"人已离开"同信号。

        当前切分只认事件间隔，这种会话会落进 <30s 的单列。这是已知的口径
        限制（见 analysis-spec.md），不能把它误算进分母，也不能把它吹成 40 分钟。
        """
        t = BASE
        evs = [
            RawEvent(t, "unlock", {"trigger": "state"}),
            RawEvent(t + 1_000, "foreground", {"app": "C:/x/code.exe"}),
            RawEvent(t + 40 * MIN, "lock", {"trigger": "state"}),
        ]
        store = _mk_store(evs)
        try:
            res = metrics.evaluate(store)
            self.assertEqual(res.episodes, 1)
            self.assertEqual(res.short, 1)
            self.assertEqual(res.no_file, 0)
            self.assertEqual(res.measured, 0)
        finally:
            store.close()


class TestCoverage(unittest.TestCase):
    def test_coverage_deducts_locked_time(self):
        t = BASE
        evs: list[RawEvent] = []
        for i in range(4):
            evs += _sitting(t + i * 2 * MIN, 10, 60)
        store = _mk_store(evs)
        try:
            store.ledger("collector_started", "test", ts=t - 1_000)
            store.ledger("collector_stopped", "test", ts=t + 8 * MIN)
            res = metrics.evaluate(store)
            # 窗口 ≈ 8 分钟，其中一半时间是锁屏 → 有效覆盖 ≈ 50%
            self.assertAlmostEqual(res.wall_s, (8 * MIN + 1_000) / 1000, places=0)
            self.assertAlmostEqual(res.coverage, 0.5, delta=0.05)
            self.assertAlmostEqual(res.locked_s, 4 * 60, delta=1)
        finally:
            store.close()

    def test_two_run_segments_are_summed(self):
        """kill 重启之后是两段采集：覆盖率必须按两段分别计入。"""
        t = BASE
        store = _mk_store(
            _sitting(t, 10, 60) + _sitting(t + 20 * MIN, 10, 60)
        )
        try:
            store.ledger("collector_started", "seg1", ts=t - 1_000)
            store.ledger("collector_stopped", "seg1", ts=t + 6 * MIN)
            store.ledger("collector_started", "seg2", ts=t + 20 * MIN)
            store.ledger("collector_stopped", "seg2", ts=t + 26 * MIN)

            runs = metrics._run_intervals(store.ledger_all(), t + 26 * MIN)
            self.assertEqual(
                runs,
                [(t - 1_000, t + 6 * MIN), (t + 20 * MIN, t + 26 * MIN)],
            )
            res = metrics.evaluate(store)
            # 两段各 6 分钟（第一段多了 1 秒的启动前余量）
            self.assertAlmostEqual(res.run_s, 721, delta=1)
            self.assertIsNotNone(res.coverage)
            self.assertGreater(res.coverage, 0.0)
        finally:
            store.close()

    def test_orphan_run_stops_at_last_event(self):
        """强杀/关机没有 collector_stopped：不能把关机过夜算成运行。"""
        h = 3600 * 1000
        t = BASE
        rows = [
            {"action": "collector_started", "ts": t},
            {"action": "collector_started", "ts": t + 13 * h},
            {"action": "collector_stopped", "ts": t + 14 * h},
            {"action": "collector_started", "ts": t + 15 * h},
        ]
        ev_ts = [t + 1_000, t + 5_000, t + 13 * h + 1_000, t + 15 * h + 2_000]
        runs = metrics._run_intervals(rows, t + 16 * h, ev_ts)
        # 第一段没有 stopped：只算到最后一次观测，13 小时关机不算
        self.assertEqual(runs[0], (t, t + 5_000))
        # 第二段有 stopped：以账本为准
        self.assertEqual(runs[1], (t + 13 * h, t + 14 * h))
        # 第三段是当前仍在跑的：算到最后一次事件
        self.assertEqual(runs[2], (t + 15 * h, t + 15 * h + 2_000))

        # 没有事件能证明跑过：宁可算 0，不要用下一次启动兜底
        self.assertEqual(metrics._run_intervals(rows[:2], t + 16 * h, []), [])

    def test_no_ledger_means_unknown_coverage(self):
        t = BASE
        store = _mk_store(_sitting(t, 12, 60))
        try:
            res = metrics.evaluate(store)
            self.assertIsNone(res.coverage)
        finally:
            store.close()


class TestSensitivity(unittest.TestCase):
    """主指标的敏感性：episode 边界是估出来的，结论必须看它稳不稳。"""

    def _events(self) -> list[RawEvent]:
        # 6 段不带锁屏的"坐下来"，每段 35s、间隔 20 分钟
        t = BASE
        evs: list[RawEvent] = []
        for i in range(6):
            start = t + i * 20 * MIN
            evs.append(RawEvent(start, "foreground", {"app": "C:/x/a.exe"}))
            evs.append(RawEvent(start + 35_000, "file_open", {"name": "a.md"}))
        return evs

    def test_gap_sweep_changes_then_stabilizes(self):
        cfg = Config(
            data_dir=Path(tempfile.mkdtemp(prefix="prestage-sens-")),
            max_events_per_day=20_000,
        )
        rows = metrics.sensitivity(self._events(), cfg, (5, 15, 30, 60))
        self.assertEqual([r.gap_min for r in rows], [5, 15, 30, 60])
        # 20 分钟的间隔：gap 5/15 切 6 段，gap 30/60 并成 1 段
        self.assertEqual([r.episodes for r in rows], [6, 6, 1, 1])
        # 每段 35s，全部进分母；中位数 = 35s（从段首算，不是从 file 时刻算）
        self.assertEqual([r.measured for r in rows], [6, 6, 1, 1])
        self.assertAlmostEqual(rows[0].median_s, 35.0)
        # 6 个样本 < 10：判定只能是数据不足
        self.assertEqual(rows[0].verdict.code, "insufficient")

        text = metrics.format_sensitivity(rows)
        self.assertIn("敏感性", text)
        self.assertIn("单点", text)
        json.dumps([r.as_dict() for r in rows], ensure_ascii=False)

    def test_empty_events_is_safe(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp(prefix="prestage-sens-")))
        rows = metrics.sensitivity([], cfg, (5, 15))
        # 每个参数都给一行全零：表格比空列表更能说明"这里真的没有数据"
        self.assertEqual([r.gap_min for r in rows], [5, 15])
        self.assertTrue(all(r.episodes == 0 and r.measured == 0 for r in rows))
        self.assertTrue(all(r.verdict.code == "insufficient" for r in rows))
        self.assertIn("数据不足", metrics.format_sensitivity(rows))


if __name__ == "__main__":
    unittest.main()
