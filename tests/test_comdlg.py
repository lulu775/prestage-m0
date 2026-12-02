"""对话框历史探针（ComDlg32）：只看"新选了什么文件"，不看内容。

全部用 mock，不依赖真注册表——测试里绝不能读用户自己的 MRU。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from prestage import win32api
from prestage.config import Config
from prestage.sensors import ComDlgSensor, build_sensors


def _cfg(**kw) -> Config:
    kw.setdefault("enable_comdlg_files", True)
    return Config(
        data_dir=Path(tempfile.mkdtemp(prefix="prestage-comdlg-")),
        enable_clipboard=False,
        enable_recent_files=False,
        **kw,
    )


def _patched(snaps, paths):
    return (
        mock.patch.object(win32api, "comdlg_mru_blobs", side_effect=snaps),
        mock.patch.object(
            win32api, "shell_path_from_pidl", side_effect=lambda b: paths.get(b)
        ),
    )


class TestComDlgSensor(unittest.TestCase):
    def test_baseline_then_new_slot(self):
        sensor = ComDlgSensor(_cfg())
        snaps = [
            {("docx", "0"): b"a"},
            {("docx", "0"): b"a", ("docx", "1"): b"b"},
            {("docx", "0"): b"a", ("docx", "1"): b"b"},
        ]
        paths = {b"a": r"C:\x\a.docx", b"b": r"C:\x\b.docx"}
        p1, p2 = _patched(snaps, paths)
        with p1, p2:
            self.assertEqual(sensor.poll(1_000), [])      # 首轮只建基线
            evs = sensor.poll(10_000)                     # 间隔 > 5s
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0].kind, "file_open")
            self.assertEqual(evs[0].payload["name"], r"C:\x\b.docx")
            self.assertEqual(evs[0].payload["source"], "comdlg")
            # 内容没变：不重复 emit
            self.assertEqual(sensor.poll(20_000), [])

    def test_slot_overwrite_is_detected(self):
        """MRU 满了会覆盖最老的槽位：键名不变，内容变，必须当成新文件。"""
        sensor = ComDlgSensor(_cfg())
        snaps = [
            {("docx", "0"): b"old"},
            {("docx", "0"): b"new"},
        ]
        paths = {b"old": r"C:\x\old.docx", b"new": r"C:\x\new.docx"}
        p1, p2 = _patched(snaps, paths)
        with p1, p2:
            sensor.poll(1_000)
            evs = sensor.poll(10_000)
            self.assertEqual([e.payload["name"] for e in evs], [r"C:\x\new.docx"])

    def test_poll_interval_is_respected(self):
        sensor = ComDlgSensor(_cfg(comdlg_poll_s=5.0))
        with mock.patch.object(
            win32api, "comdlg_mru_blobs", return_value={}
        ) as scan:
            sensor.poll(1_000)          # 第一次扫
            self.assertEqual(scan.call_count, 1)
            sensor.poll(2_000)          # 5s 内：不扫
            self.assertEqual(scan.call_count, 1)
            sensor.poll(7_000)          # 超过 5s：再扫
            self.assertEqual(scan.call_count, 2)

    def test_unresolvable_and_excluded_are_skipped(self):
        sensor = ComDlgSensor(
            _cfg(excluded_paths=(r"C:\Users\x\AppData\Local\Temp",))
        )
        snaps = [
            {},
            {
                ("a", "0"): b"bad",        # 解析失败
                ("a", "1"): b"tmp",        # 被排除前缀挡住
                ("a", "2"): b"ok",
            },
        ]
        paths = {b"tmp": r"C:\Users\x\AppData\Local\Temp\t.txt", b"ok": r"C:\y\ok.txt"}
        p1, p2 = _patched(snaps, paths)
        with p1, p2:
            sensor.poll(1_000)
            evs = sensor.poll(10_000)
            self.assertEqual([e.payload["name"] for e in evs], [r"C:\y\ok.txt"])

    def test_emit_is_capped(self):
        sensor = ComDlgSensor(_cfg())
        big = {(f"e{i}", "0"): bytes([i]) for i in range(40)}
        paths = {bytes([i]): rf"C:\z\{i}.txt" for i in range(40)}
        p1, p2 = _patched([{}, big], paths)
        with p1, p2:
            sensor.poll(1_000)
            evs = sensor.poll(10_000)
            self.assertEqual(len(evs), ComDlgSensor.MAX_EMIT)


class TestBuildSensorsGate(unittest.TestCase):
    def test_comdlg_is_off_by_default(self):
        names = {s.name for s in build_sensors(_cfg(enable_comdlg_files=False))}
        self.assertNotIn("comdlg", names)
        names = {s.name for s in build_sensors(_cfg())}
        self.assertIn("comdlg", names)


if __name__ == "__main__":
    unittest.main()
