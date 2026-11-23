"""冷启动窗口（A 方案）测试。

不依赖 episode：一次 unlock = 一个样本，窗口默认 10 分钟。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from prestage import coldstart
from prestage.config import Config
from prestage.crypto import make_vault
from prestage.store import RawEvent, Store

BASE = 1_700_000_000_000
MIN = 60_000


def _mk_store(events: list[RawEvent]) -> Store:
    cfg = Config(
        data_dir=Path(tempfile.mkdtemp(prefix="prestage-cold-")),
        max_events_per_day=20_000,
    )
    store = Store(cfg, make_vault(True)).open()
    store.add_events(events)
    return store


def _unlock(t: int) -> RawEvent:
    return RawEvent(t, "unlock", {"trigger": "state"})


def _fg(t: int, app: str = "a.exe") -> RawEvent:
    return RawEvent(t, "foreground", {"app": app, "dwell_ms": 0})


class TestBasic(unittest.TestCase):
    def test_two_windows_and_medians(self):
        t = BASE
        evs = [
            _unlock(t),
            _fg(t + 5_000), _fg(t + 20_000), _fg(t + 40_000),
            RawEvent(t + 600_000, "heartbeat", {}),
            _unlock(t + 20 * MIN),
            _fg(t + 20 * MIN + 10_000),
            RawEvent(t + 20 * MIN + 600_000, "heartbeat", {}),
        ]
        store = _mk_store(evs)
        try:
            res = coldstart.evaluate(store, stable_s=60, bootstrap_iters=100)
            self.assertEqual(res.unlocks, 2)
            self.assertEqual(res.skipped_duplicate, 0)
            self.assertEqual(res.censored, 0)
            self.assertEqual(res.windows, 2)
            self.assertEqual(res.measured, 2)
            self.assertEqual(res.no_foreground, 0)
            self.assertEqual(res.no_stable, 0)
            self.assertAlmostEqual(res.median_s, 25.0)
            self.assertAlmostEqual(res.switches_before_median, 1.0)
            self.assertAlmostEqual(res.switches_in_window_median, 2.0)
            self.assertAlmostEqual(res.first5_median, 2.0)
            self.assertAlmostEqual(res.stable_ratio, 1.0)
        finally:
            store.close()

    def test_dedup_within_min_gap(self):
        t = BASE
        evs = [
            _unlock(t),
            _unlock(t + 60_000),          # 60s 后重复解锁：跳过
            _fg(t + 70_000),
            RawEvent(t + 600_000, "heartbeat", {}),
        ]
        store = _mk_store(evs)
        try:
            res = coldstart.evaluate(store, stable_s=60, bootstrap_iters=50)
            self.assertEqual(res.unlocks, 2)
            self.assertEqual(res.skipped_duplicate, 1)
            self.assertEqual(res.windows, 1)
            self.assertEqual(res.measured, 1)
            self.assertAlmostEqual(res.median_s, 70.0)
        finally:
            store.close()

    def test_censored_window(self):
        t = BASE
        store = _mk_store([_unlock(t), _fg(t + 10_000)])
        try:
            res = coldstart.evaluate(store, stable_s=60)
            self.assertEqual(res.unlocks, 1)
            self.assertEqual(res.censored, 1)
            self.assertEqual(res.windows, 0)
            self.assertEqual(res.measured, 0)
        finally:
            store.close()

    def test_no_foreground(self):
        t = BASE
        store = _mk_store([
            _unlock(t),
            RawEvent(t + 600_000, "heartbeat", {}),
        ])
        try:
            res = coldstart.evaluate(store, stable_s=60)
            self.assertEqual(res.windows, 1)
            self.assertEqual(res.no_foreground, 1)
            self.assertEqual(res.measured, 0)
            self.assertEqual(res.stable_ratio, 0.0)
        finally:
            store.close()


class TestLockAndThreshold(unittest.TestCase):
    def test_lock_caps_window(self):
        t = BASE
        store = _mk_store([
            _unlock(t),
            _fg(t + 5_000),
            RawEvent(t + 40_000, "lock", {"trigger": "state"}),
            RawEvent(t + 600_000, "heartbeat", {}),
        ])
        try:
            # 窗口被 40s 的锁屏截断：最后一个应用只持续 35s
            r30 = coldstart.evaluate(store, stable_s=30, bootstrap_iters=50)
            self.assertEqual(r30.measured, 1)
            self.assertAlmostEqual(r30.median_s, 5.0)
            r60 = coldstart.evaluate(store, stable_s=60, bootstrap_iters=50)
            self.assertEqual(r60.measured, 0)
            self.assertEqual(r60.no_stable, 1)
            self.assertEqual(r60.stable_ratio, 0.0)
        finally:
            store.close()

    def test_window_is_configurable(self):
        t = BASE
        store = _mk_store([
            _unlock(t),
            _fg(t + 5_000),
            RawEvent(t + 120_000, "heartbeat", {}),
        ])
        try:
            # 120s 的窗口里，最后一个前台持续 115s → 60s 阈值稳定
            r = coldstart.evaluate(
                store, stable_s=60, window_s=120, bootstrap_iters=50
            )
            self.assertEqual(r.measured, 1)
            # 30s 窗口时，窗口在 30s 结束，前台只持续 25s → 不稳定
            r_short = coldstart.evaluate(
                store, stable_s=30, window_s=30, bootstrap_iters=50
            )
            self.assertEqual(r_short.measured, 0)
            self.assertEqual(r_short.no_stable, 1)
        finally:
            store.close()


class TestEdges(unittest.TestCase):
    def test_empty_db(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp(prefix="prestage-cold-")))
        with Store(cfg, make_vault(True)) as store:
            res = coldstart.evaluate(store)
            self.assertEqual(res.unlocks, 0)
            self.assertEqual(res.windows, 0)
            json.dumps(res.as_dict(), ensure_ascii=False)

    def test_report_contains_key_lines(self):
        t = BASE
        store = _mk_store([
            _unlock(t),
            _fg(t + 10_000),
            RawEvent(t + 600_000, "heartbeat", {}),
        ])
        try:
            res = coldstart.evaluate(store, stable_s=60)
            text = coldstart.format_report(res)
            self.assertIn("冷启动窗口", text)
            self.assertIn("unlock 总数", text)
            self.assertIn("进入统计", text)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
