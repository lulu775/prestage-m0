"""process_start 探针测试：只做 PID 差分，不打开进程。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from prestage import win32api
from prestage.config import Config
from prestage.sensors import ProcessSensor, build_sensors


def _cfg(**kw) -> Config:
    return Config(
        data_dir=Path(tempfile.mkdtemp(prefix="prestage-proc-")),
        enable_clipboard=False,
        enable_recent_files=False,
        **kw,
    )


class TestProcessSensor(unittest.TestCase):
    def test_baseline_then_new(self):
        sensor = ProcessSensor(_cfg())
        snaps = [
            [{"pid": 1, "name": "a.exe"}, {"pid": 2, "name": "b.exe"}],
            [
                {"pid": 1, "name": "a.exe", "ppid": 0},
                {"pid": 2, "name": "b.exe", "ppid": 0},
                {"pid": 3, "name": "new.exe", "ppid": 2},
            ],
            [{"pid": 1, "name": "a.exe"}, {"pid": 3, "name": "new.exe"}],
        ]
        with mock.patch.object(win32api, "list_processes", side_effect=snaps), \
                mock.patch.object(
                    win32api, "visible_process_ids", return_value={3}
                ), \
                mock.patch.object(
                    win32api, "foreground_process", return_value=(3, r"C:\x\new.exe")
                ):
            self.assertEqual(sensor.poll(1_000), [])       # 首轮只建基线
            evs = sensor.poll(2_000)
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0].kind, "process_start")
            self.assertEqual(evs[0].payload["app"], "new.exe")
            self.assertEqual(evs[0].payload["parent"], "b.exe")
            self.assertTrue(evs[0].payload["visible"])
            self.assertTrue(evs[0].payload["foreground"])
            self.assertEqual(sensor.poll(3_000), [])       # 同一 PID 不重复

    def test_system_processes_are_filtered(self):
        sensor = ProcessSensor(_cfg())
        snap = [
            [{"pid": 1, "name": "a.exe"}],
            [{"pid": 1, "name": "a.exe"}, {"pid": 2, "name": "svchost.exe"}],
        ]
        with mock.patch.object(win32api, "list_processes", side_effect=snap), \
                mock.patch.object(win32api, "visible_process_ids", return_value=set()), \
                mock.patch.object(win32api, "foreground_process", return_value=None):
            sensor.poll(1_000)
            self.assertEqual(sensor.poll(2_000), [])

    def test_empty_snapshot_does_not_flood(self):
        sensor = ProcessSensor(_cfg())
        snaps = [
            [],
            [{"pid": 7, "name": "x.exe"}],
            [{"pid": 7, "name": "x.exe"}, {"pid": 8, "name": "y.exe"}],
        ]
        with mock.patch.object(win32api, "list_processes", side_effect=snaps), \
                mock.patch.object(win32api, "visible_process_ids", return_value={8}), \
                mock.patch.object(win32api, "foreground_process", return_value=None):
            self.assertEqual(sensor.poll(1_000), [])   # 快照失败，不建基线
            self.assertEqual(sensor.poll(2_000), [])   # 第一次成功：建基线
            evs = sensor.poll(3_000)
            self.assertEqual([e.payload["app"] for e in evs], ["y.exe"])
            self.assertTrue(evs[0].payload["visible"])
            self.assertFalse(evs[0].payload["foreground"])

    def test_background_child_is_suppressed(self):
        """svchost 拉起的后台子进程不能落库，否则日上限会被刷爆。"""
        sensor = ProcessSensor(_cfg())
        snaps = [
            [{"pid": 2, "name": "svchost.exe"}],
            [
                {"pid": 2, "name": "svchost.exe"},
                {"pid": 3, "name": "child.exe", "ppid": 2},
            ],
        ]
        with mock.patch.object(win32api, "list_processes", side_effect=snaps), \
                mock.patch.object(win32api, "visible_process_ids", return_value=set()), \
                mock.patch.object(win32api, "foreground_process", return_value=None):
            sensor.poll(1_000)
            self.assertEqual(sensor.poll(2_000), [])

    def test_user_shell_child_is_candidate(self):
        """从 explorer 启动的进程即使窗口还没出现，也要先落下来。"""
        sensor = ProcessSensor(_cfg())
        snaps = [
            [{"pid": 1, "name": "explorer.exe"}],
            [
                {"pid": 1, "name": "explorer.exe"},
                {"pid": 3, "name": "app.exe", "ppid": 1},
            ],
        ]
        with mock.patch.object(win32api, "list_processes", side_effect=snaps), \
                mock.patch.object(win32api, "visible_process_ids", return_value=set()), \
                mock.patch.object(win32api, "foreground_process", return_value=None):
            sensor.poll(1_000)
            evs = sensor.poll(2_000)
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0].payload["app"], "app.exe")
            self.assertEqual(evs[0].payload["parent"], "explorer.exe")

    def test_own_pid_is_ignored(self):
        sensor = ProcessSensor(_cfg())
        snaps = [
            [],
            [{"pid": os.getpid(), "name": "python.exe"}],
        ]
        with mock.patch.object(win32api, "list_processes", side_effect=snaps), \
                mock.patch.object(win32api, "visible_process_ids", return_value=set()), \
                mock.patch.object(win32api, "foreground_process", return_value=None):
            sensor.poll(1_000)
            self.assertEqual(sensor.poll(2_000), [])

    def test_build_sensors_switch(self):
        names = [s.name for s in build_sensors(_cfg(enable_processes=True))]
        self.assertIn("processes", names)
        names = [s.name for s in build_sensors(_cfg(enable_processes=False))]
        self.assertNotIn("processes", names)


@unittest.skipUnless(win32api.IS_WINDOWS, "Windows only")
class TestRealSnapshot(unittest.TestCase):
    def test_snapshot_contains_self(self):
        procs = win32api.list_processes()
        self.assertTrue(procs)
        self.assertTrue(any(int(p["pid"]) == os.getpid() for p in procs))
        self.assertIsInstance(win32api.visible_process_ids(), set)


if __name__ == "__main__":
    unittest.main()
