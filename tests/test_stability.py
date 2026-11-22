"""上下文稳定时间（B 方案）测试。

全部用合成时间，不依赖真实时钟；只验证口径和边界，不证明现实数字。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from prestage import episode, stability
from prestage.config import Config
from prestage.crypto import make_vault
from prestage.store import RawEvent, Store

BASE = 1_700_000_000_000


def _mk_store(events: list[RawEvent]) -> Store:
    cfg = Config(
        data_dir=Path(tempfile.mkdtemp(prefix="prestage-stab-")),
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
    start: int, fgs: list[tuple[float, str]], length_s: int
) -> list[RawEvent]:
    """unlock → foreground(s) → lock。fgs 是 (相对秒, 应用名)。"""
    evs = [RawEvent(start, "unlock", {"trigger": "state"})]
    for off, app in fgs:
        evs.append(
            RawEvent(
                start + int(off * 1000),
                "foreground",
                # 故意给 0：stability 不依赖 sensor 的 dwell_ms，
                # 它用时间戳重算（最后一个前台要算到会话结束）。
                {"app": app, "dwell_ms": 0},
            )
        )
    evs.append(RawEvent(start + length_s * 1000, "lock", {"trigger": "state"}))
    return evs


class TestBuckets(unittest.TestCase):
    def test_buckets_and_medians(self):
        t = BASE
        evs: list[RawEvent] = []
        evs += _sitting(t, [(5, "a.exe")], 120)                 # 5s 稳定
        evs += _sitting(
            t + 180_000, [(10, "a.exe"), (20, "b.exe"), (50, "c.exe")], 200
        )                                                       # 50s 稳定，前面切 2 次
        evs += _sitting(t + 440_000, [], 120)                   # 无前台事件
        evs += _sitting(
            t + 620_000, [(10, "a.exe"), (20, "b.exe")], 60
        )                                                       # 一直没稳定（b 只有 40s）
        evs += _sitting(t + 740_000, [(2, "a.exe")], 10)        # 太短
        evs += [                                                # 末尾无 lock：右删失
            RawEvent(t + 800_000, "unlock", {"trigger": "state"}),
            RawEvent(
                t + 805_000, "foreground", {"app": "a.exe", "dwell_ms": 0}
            ),
        ]
        store = _mk_store(evs)
        try:
            res = stability.evaluate(store, bootstrap_iters=100)
            self.assertEqual(res.episodes, 6)
            self.assertEqual(res.measured, 2)
            self.assertEqual(res.no_foreground, 1)
            self.assertEqual(res.no_stable, 1)
            self.assertEqual(res.short, 1)
            self.assertEqual(res.censored, 1)
            self.assertAlmostEqual(res.median_s, 27.5)
            self.assertAlmostEqual(res.switches_before_median, 1.0)
            # 有前台切换的 3 个长会话：1 / 3 / 2 次，中位数 2
            self.assertAlmostEqual(res.switches_all_median, 2.0)
            # 按小时归一：1/120s=30，3/200s=54，2/60s=120 → 中位数 54
            self.assertAlmostEqual(res.switches_per_hour_median, 54.0)
            self.assertAlmostEqual(res.first5_median, 2.0)
            self.assertAlmostEqual(res.stable_ratio, 2 / 3, places=4)
            # 有前台事件的只有 3 个，只能看方向
            self.assertEqual(res.verdict_code, "insufficient")
        finally:
            store.close()

    def test_no_foreground_is_reported_separately(self):
        """没有前台切换不是缺失：可能一直在同一个应用里。"""
        store = _mk_store(_sitting(BASE, [], 120))
        try:
            res = stability.evaluate(store)
            self.assertEqual(res.no_foreground, 1)
            self.assertEqual(res.measured, 0)
            self.assertEqual(res.no_stable, 0)
            self.assertEqual(res.verdict_code, "insufficient")
        finally:
            store.close()


class TestSteadyAndThreshold(unittest.TestCase):
    def _twelve(self, length_s: int) -> Store:
        evs: list[RawEvent] = []
        for i in range(12):
            evs += _sitting(BASE + i * 180_000, [(20, "a.exe")], length_s)
        return _mk_store(evs)

    def test_steady_20s_is_slight(self):
        store = self._twelve(120)
        try:
            res = stability.evaluate(store, bootstrap_iters=200)
            self.assertEqual(res.measured, 12)
            self.assertAlmostEqual(res.median_s, 20.0)
            self.assertAlmostEqual(res.ci_low_s, 20.0)
            self.assertAlmostEqual(res.ci_high_s, 20.0)
            self.assertAlmostEqual(res.switches_before_median, 0.0)
            self.assertAlmostEqual(res.stable_ratio, 1.0)
            self.assertEqual(res.verdict_code, "slight")
        finally:
            store.close()

    def test_threshold_changes_result(self):
        store = self._twelve(60)   # 前台在 20s，会话 60s → 最后一个应用持续 40s
        try:
            strict = stability.evaluate(store, stable_s=60, bootstrap_iters=100)
            self.assertEqual(strict.measured, 0)
            self.assertEqual(strict.no_stable, 12)
            self.assertAlmostEqual(strict.stable_ratio, 0.0)
            self.assertEqual(strict.verdict_code, "unsettled")

            loose = stability.evaluate(store, stable_s=20, bootstrap_iters=100)
            self.assertEqual(loose.measured, 12)
            self.assertAlmostEqual(loose.median_s, 20.0)
            self.assertEqual(loose.verdict_code, "slight")
        finally:
            store.close()


class TestEdges(unittest.TestCase):
    def test_empty_db(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp(prefix="prestage-stab-")))
        with Store(cfg, make_vault(True)) as store:
            res = stability.evaluate(store)
            self.assertEqual(res.episodes, 0)
            self.assertEqual(res.verdict_code, "insufficient")
            json.dumps(res.as_dict(), ensure_ascii=False)

    def test_report_contains_key_lines(self):
        store = _mk_store(_sitting(BASE, [(5, "a.exe")], 120))
        try:
            res = stability.evaluate(store)
            text = stability.format_report(res)
            self.assertIn("上下文稳定时间", text)
            self.assertIn("稳定阈值", text)
            self.assertIn("参考判读", text)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
