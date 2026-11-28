"""启动分析（launches）测试：只验证口径，不依赖真实采集。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from prestage import launches
from prestage.config import Config
from prestage.crypto import make_vault
from prestage.store import RawEvent, Store

BASE = 1_700_000_000_000


def _mk_store(events: list[RawEvent]) -> Store:
    cfg = Config(
        data_dir=Path(tempfile.mkdtemp(prefix="prestage-launch-")),
        max_events_per_day=20_000,
    )
    store = Store(cfg, make_vault(True)).open()
    store.add_events(events)
    return store


def _start(
    t: int, name: str, visible: bool = True, parent: str = "explorer.exe"
) -> RawEvent:
    return RawEvent(
        t,
        "process_start",
        {
            "app": name,
            "parent": parent,
            "visible": visible,
            "foreground": False,
        },
    )


def _fg(t: int, name: str) -> RawEvent:
    return RawEvent(t, "foreground", {"app": rf"C:\x\{name}", "dwell_ms": 0})


def _unlock(t: int) -> RawEvent:
    return RawEvent(t, "unlock", {"trigger": "state"})


class TestLaunches(unittest.TestCase):
    def _scenario(self) -> list[RawEvent]:
        t = BASE
        u = t + 600_000
        return [
            _start(t, "old.exe"), _fg(t, "old.exe"),
            _start(t + 60_000, "a.exe"), _fg(t + 61_000, "a.exe"),
            _start(t + 120_000, "a.exe"), _fg(t + 121_000, "a.exe"),
            _unlock(u),
            _start(u + 5_000, "a.exe"), _fg(u + 6_000, "a.exe"),
            _start(u + 30_000, "b.exe"), _fg(u + 31_000, "b.exe"),
            _start(
                u + 40_000, "c.exe", visible=False, parent="powershell.exe"
            ),  # 自动化子进程，不算用户启动
        ]

    def test_ui_share_and_top_apps(self):
        store = _mk_store(self._scenario())
        try:
            res = launches.evaluate(store)
            self.assertEqual(res.launches, 6)
            self.assertEqual(res.automation_launches, 1)
            self.assertEqual(res.user_launches, 5)
            self.assertAlmostEqual(res.ui_share, 5 / 6, places=4)
            self.assertEqual(res.distinct_apps, 3)
            self.assertEqual(dict(res.top_apps)["a.exe"], 3)
            self.assertEqual(dict(res.top_apps)["old.exe"], 1)
            self.assertAlmostEqual(res.start_to_foreground_median_s, 1.0)
        finally:
            store.close()

    def test_unlock_baselines(self):
        store = _mk_store(self._scenario())
        try:
            res = launches.evaluate(store)
            self.assertEqual(res.unlock_cases, 1)
            # 历史里 a 出现 2 次、old 1 次 → 频率基线 top1=a
            self.assertAlmostEqual(res.freq_top1, 1.0)
            self.assertAlmostEqual(res.freq_top3, 1.0)
            self.assertAlmostEqual(res.freq_recall3, 0.5)
            # unlock 前最后一个前台是 a → 上次应用基线也命中
            self.assertAlmostEqual(res.last_top1, 1.0)
            self.assertAlmostEqual(res.last_top3, 1.0)
            self.assertAlmostEqual(res.last_recall3, 0.5)
        finally:
            store.close()

    def test_no_history_means_no_unlock_cases(self):
        t = BASE
        store = _mk_store([
            _unlock(t),
            _start(t + 5_000, "a.exe"), _fg(t + 6_000, "a.exe"),
        ])
        try:
            res = launches.evaluate(store)
            self.assertEqual(res.launches, 1)
            self.assertEqual(res.unlock_cases, 0)  # 不能拿同一段当自己的历史
        finally:
            store.close()

    def test_background_only_is_not_user_initiated(self):
        t = BASE
        store = _mk_store([
            _start(t, "svc.exe", visible=False),
        ])
        try:
            res = launches.evaluate(store)
            self.assertEqual(res.launches, 1)
            self.assertEqual(res.user_launches, 0)
            self.assertAlmostEqual(res.ui_share, 0.0)
        finally:
            store.close()

    def test_automation_parent_is_not_user_initiated(self):
        t = BASE
        store = _mk_store([
            _start(t, "tool.exe", visible=True, parent="powershell.exe"),
        ])
        try:
            res = launches.evaluate(store)
            self.assertEqual(res.launches, 1)
            self.assertEqual(res.automation_launches, 1)
            self.assertEqual(res.user_launches, 0)
        finally:
            store.close()

    def test_non_shell_parent_is_not_user_initiated(self):
        t = BASE
        store = _mk_store([
            _start(t, "uwp.exe", visible=True, parent="svchost.exe"),
        ])
        try:
            res = launches.evaluate(store)
            self.assertEqual(res.launches, 1)
            self.assertEqual(res.automation_launches, 0)
            self.assertEqual(res.user_launches, 0)
        finally:
            store.close()

    def test_legacy_events_without_parent_are_excluded(self):
        t = BASE
        store = _mk_store([
            RawEvent(
                t, "process_start",
                {"app": "x.exe", "visible": True, "foreground": True},
            ),
        ])
        try:
            res = launches.evaluate(store)
            self.assertEqual(res.launches, 1)
            self.assertEqual(res.legacy_launches, 1)
            self.assertEqual(res.user_launches, 0)
        finally:
            store.close()

    def test_empty(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp(prefix="prestage-launch-")))
        with Store(cfg, make_vault(True)) as store:
            res = launches.evaluate(store)
            self.assertEqual(res.launches, 0)
            json.dumps(res.as_dict(), ensure_ascii=False)
            self.assertIn("还没有 process_start", launches.format_report(res))

    def test_report_contains_key_lines(self):
        store = _mk_store(self._scenario())
        try:
            text = launches.format_report(launches.evaluate(store))
            self.assertIn("用户主动启动", text)
            self.assertIn("自动化子进程", text)
            self.assertIn("频率基线 top-3", text)
            self.assertIn("启动→前台中位延迟", text)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
