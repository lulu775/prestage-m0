"""长跑验证测试。

不是真的跑 24 小时——是用合成时钟把"跑很久"压缩成"跑很多次"。
抓的是**结构性泄漏**（句柄、线程、内存单调增长），不是抖动。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from prestage import soak
from prestage.config import Config
from prestage.crypto import make_vault
from prestage.store import Store


class TestSoak(unittest.TestCase):
    def _store(self) -> Store:
        return Store(Config(data_dir=Path(tempfile.mkdtemp())),
                     make_vault(True))

    def test_no_structural_leak_over_1500_ticks(self):
        with self._store() as s:
            report = soak.run(s, ticks=1_500, purge_every=500)
            self.assertEqual(report.ticks, 1_500)
            self.assertGreater(report.events, 0)
            self.assertTrue(report.passed, f"长跑不通过：{report.failures}")
            self.assertLessEqual(
                report.handles_end - report.handles_start, soak.MAX_HANDLE_GROWTH
            )
            self.assertLessEqual(report.threads_end - report.threads_start,
                                 soak.MAX_THREAD_GROWTH)

    def test_failing_sensor_path_does_not_leak(self):
        with self._store() as s:
            report = soak.run(s, ticks=600, purge_every=0)
            # boom 探针每 tick 抛一次，走的是异常路径
            self.assertTrue(report.passed, report.failures)

    def test_purge_keeps_db_bounded(self):
        with self._store() as s:
            report = soak.run(s, ticks=1_200, purge_every=300)
            self.assertEqual(report.purges, 3)   # 1200 ticks / 每 300 一次
            # 1200 条事件，加密后也就几百 KB；超过 8MB 说明有东西没被清
            self.assertLess(report.db_bytes, 8 * 1024 * 1024)

    def test_report_is_serializable(self):
        with self._store() as s:
            d = soak.run(s, ticks=50).as_dict()
            self.assertIn("handles", d)
            self.assertIn("passed", d)
            self.assertEqual(len(d["working_set_mb"]), 3)


if __name__ == "__main__":
    unittest.main()
