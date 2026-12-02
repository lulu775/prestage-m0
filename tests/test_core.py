"""核心逻辑测试：配置硬上限、脱敏、切分、检索。

这些测试不涉及"安全边界"，只保证逻辑正确。
安全边界的测试在 test_security.py。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from prestage.config import REPO_ROOT, Config, ConfigError
from prestage.episode import build, segment
from prestage.predict import predict, similarity
from prestage.sanitize import (
    display_label,
    hash_text,
    is_excluded,
    normalize_path,
    resource_key,
    route_resource,
)
from prestage.crypto import make_vault
from prestage.sensors import RecentFilesSensor
from prestage.store import RawEvent, Store


def _cfg(**kw) -> Config:
    d = Path(tempfile.mkdtemp(prefix="prestage-test-"))
    return Config(data_dir=d, **kw)


class TestConfigCaps(unittest.TestCase):
    def test_ttl_over_cap_rejected(self):
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), raw_ttl_days=31)

    def test_ttl_zero_rejected(self):
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), raw_ttl_days=0)

    def test_poll_too_fast_rejected(self):
        # 比 4Hz 更快就不再是行为采样了
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), poll_interval_s=0.1)

    def test_volume_cap_too_high_rejected(self):
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), max_events_per_day=50_000)

    def test_defaults_are_safe(self):
        cfg = _cfg()
        self.assertTrue(cfg.encrypt)
        # 0.3 的边界是"代码里没有存标题的入口"：不是关门落锁，而是根本没有门
        self.assertFalse(hasattr(cfg, "store_title_hash"))
        self.assertLessEqual(cfg.raw_ttl_days, 7)
        self.assertGreaterEqual(cfg.poll_interval_s, 0.25)

    def test_data_dir_auto_excluded(self):
        cfg = _cfg()
        self.assertTrue(any(str(cfg.data_dir).lower() in e
                            for e in cfg.excludes()))

    def test_default_data_dir_is_inside_project(self):
        """默认数据目录必须在项目里，不能散到 %LOCALAPPDATA%。"""
        cfg = Config()
        self.assertTrue(
            str(cfg.data_dir).lower().startswith(str(REPO_ROOT).lower())
        )
        self.assertEqual(cfg.data_dir.name, "data")

    def test_cli_can_set_recent_files_poll(self):
        """experiment 口径：--recent-files-poll-s 1.0 必须真的进到 Config。"""
        from types import SimpleNamespace

        from prestage.cli import _make_cfg

        base = dict(data_dir=None, insecure=False, no_acl=False, verbose=False)
        default = _make_cfg(SimpleNamespace(recent_files_poll_s=None, **base))
        self.assertEqual(default.recent_files_poll_s, 5.0)
        fast = _make_cfg(SimpleNamespace(recent_files_poll_s=1.0, **base))
        self.assertEqual(fast.recent_files_poll_s, 1.0)
        # 越界仍然由 Config 拒绝，不能从 CLI 绕过硬下限
        with self.assertRaises(ConfigError):
            _make_cfg(SimpleNamespace(recent_files_poll_s=0.1, **base))


class TestSanitize(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_path("C:/a//b\\c"), "C:\\a\\b\\c")
        self.assertEqual(normalize_path('  "C:\\a\\b"  '), "C:\\a\\b")

    def test_excluded(self):
        ex = (os.path.normcase("C:\\Temp"),)
        self.assertTrue(is_excluded("C:\\Temp\\x.txt", ex))
        self.assertTrue(is_excluded("c:\\temp\\x.txt", ex))
        self.assertFalse(is_excluded("C:\\Temporary\\x.txt", ex))

    def test_label_strips_directories(self):
        label = display_label("C:\\Users\\bob\\秘密\\离婚协议_v3.docx")
        self.assertNotIn("\\", label)
        self.assertNotIn("Users", label)
        self.assertIn("离婚协议", label)

    def test_resource_key_url_strips_query(self):
        k = resource_key("url", "https://ex.com/a/b?token=SECRET&x=1#frag")
        self.assertNotIn("SECRET", k)
        self.assertEqual(k, "ex.com/a/b")

    def test_route(self):
        self.assertEqual(route_resource("https://x.com")[0], "url")
        self.assertEqual(route_resource("C:\\a\\b.py")[0], "file")
        self.assertEqual(route_resource("C:\\Windows\\notepad.exe")[0], "app")
        self.assertEqual(route_resource("C:\\Users\\bob\\proj")[0], "dir")

    def test_hash_is_salted(self):
        self.assertNotEqual(hash_text("a", b"1"), hash_text("a", b"2"))


class TestSegmentation(unittest.TestCase):
    def setUp(self):
        self.cfg = _cfg(idle_gap_min=15)

    def _ev(self, ts, kind, payload=None):
        return RawEvent(ts, kind, payload or {})

    def test_gap_splits(self):
        base = 1_700_000_000_000
        evs = [
            self._ev(base, "unlock"),
            self._ev(base + 60_000, "foreground", {"app": "C:\\a\\x.exe"}),
            # 间隔 40 分钟，超过 15 分钟阈值
            self._ev(base + 40 * 60_000, "foreground", {"app": "C:\\a\\y.exe"}),
        ]
        drafts = segment(evs, self.cfg)
        self.assertEqual(len(drafts), 2)
        self.assertEqual(drafts[1].trigger, "idle_gap")

    def test_unlock_splits(self):
        base = 1_700_000_000_000
        evs = [
            self._ev(base, "foreground", {"app": "C:\\a\\x.exe"}),
            self._ev(base + 1_000, "unlock"),
            self._ev(base + 2_000, "foreground", {"app": "C:\\a\\y.exe"}),
        ]
        drafts = segment(evs, self.cfg)
        self.assertEqual(len(drafts), 2)
        self.assertEqual(drafts[1].trigger, "unlock")

    def test_lock_closes(self):
        base = 1_700_000_000_000
        evs = [
            self._ev(base, "unlock"),
            self._ev(base + 1_000, "lock"),
            self._ev(base + 2_000, "foreground", {"app": "C:\\a\\y.exe"}),
        ]
        self.assertEqual(len(segment(evs, self.cfg)), 2)

    def test_build_working_set(self):
        base = 1_700_000_000_000
        evs = [
            self._ev(base, "unlock"),
            self._ev(base + 5_000, "foreground", {"app": "C:\\a\\code.exe"}),
            self._ev(base + 9_000, "file_open", {"name": "a.md"}),
            self._ev(base + 12_000, "file_open", {"name": "a.md"}),  # 重复
        ]
        ids = {"app": 1, "file": 2}
        eps, working = build(evs, self.cfg, lambda t, r: ids[t])
        self.assertEqual(len(eps), 1)
        self.assertEqual(len(working), 2)
        # first_touch 是相对起点
        self.assertEqual(working[0][2], 5_000)
        self.assertEqual(working[1][2], 9_000)


class TestPredict(unittest.TestCase):
    def _hist(self, i, ts, fp, working):
        return {"started_at": ts, "fingerprint": fp, "working": working}

    def test_leakage_guard(self):
        """未来样本绝不能被用来预测过去——这是离线指标最容易自欺的地方。"""
        now = 1_700_000_000_000
        fp = {"trigger": "unlock", "dow": 0, "bucket": 18, "net": "n",
              "prev_app": "a.exe", "prev_res_type": "app", "app_seq": ["a.exe"]}
        history = [self._hist(0, now + 1, fp, {999: 1000})]
        self.assertEqual(predict(history, fp, now), [])

    def test_identical_fingerprint_predicts(self):
        now = 1_700_000_000_000
        fp = {"trigger": "unlock", "dow": 0, "bucket": 18, "net": "n",
              "prev_app": "a.exe", "prev_res_type": "app",
              "app_seq": ["a.exe", "b.exe"]}
        history = [
            self._hist(i, now - (i + 1) * 86_400_000, fp, {1: 1000, 2: 2000})
            for i in range(5)
        ]
        out = predict(history, fp, now)
        self.assertTrue(out)
        self.assertEqual(out[0].resource_id, 1)
        self.assertIn("相似会话", out[0].explain)

    def test_similarity_symmetric(self):
        a = {"trigger": "unlock", "dow": 1, "bucket": 4, "net": "n",
             "prev_app": "x.exe", "prev_res_type": "file", "app_seq": ["a", "b"]}
        b = {"trigger": "unlock", "dow": 1, "bucket": 6, "net": "m",
             "prev_app": "y.exe", "prev_res_type": "file", "app_seq": ["a", "c"]}
        self.assertAlmostEqual(
            similarity(a, b, 1000, 2000), similarity(b, a, 2000, 1000), places=9
        )

    def test_deterministic(self):
        now = 1_700_000_000_000
        fp = {"trigger": "unlock", "dow": 0, "bucket": 18, "net": "n",
              "prev_app": "a.exe", "prev_res_type": "app", "app_seq": ["a.exe"]}
        # 用不同的字典插入顺序构造，输出必须一致
        history = [
            self._hist(0, now - 1000, fp, {1: 10, 2: 20}),
            self._hist(1, now - 86400_000, fp, {2: 10, 3: 20}),
        ]
        r1 = [(c.resource_id, round(c.p, 9)) for c in predict(history, fp, now)]
        r2 = [(c.resource_id, round(c.p, 9)) for c in predict(history, fp, now)]
        self.assertEqual(r1, r2)
        # p 是"相似会话里用到它的加权占比"，落在 (0,1]，但总和不必为 1
        for c in predict(history, fp, now):
            self.assertGreater(c.p, 0.0)
            self.assertLessEqual(c.p, 1.0)


class TestSensors(unittest.TestCase):
    def test_foreground_emits_on_transition_only(self):
        from prestage.sensors import ForegroundSensor

        cfg = _cfg()
        sensor = ForegroundSensor(cfg)
        a, b = "C:\\apps\\a.exe", "C:\\apps\\b.exe"
        with mock.patch("prestage.win32api.foreground_process", return_value=(1, a)):
            self.assertEqual(len(sensor.poll(1000)), 1)   # 首次建立基线
            self.assertEqual(sensor.poll(2000), [])       # 没变，不产生事件
        with mock.patch("prestage.win32api.foreground_process", return_value=(2, b)):
            evs = sensor.poll(9000)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].payload["app"], b)
        self.assertEqual(evs[0].payload["dwell_ms"], 8000)

    def test_recent_files_baseline_then_only_new(self):
        from prestage.sensors import RecentFilesSensor

        d = Path(tempfile.mkdtemp())
        old = d / "旧文档.docx.lnk"
        old.write_text("x", encoding="utf-8")
        os.utime(old, (1_600_000_000, 1_600_000_000))

        cfg = _cfg()
        sensor = RecentFilesSensor(cfg)
        sensor._dir = str(d)

        now = 1_700_000_000_000
        self.assertEqual(sensor.poll(now), [])            # 基线不回放历史

        new = d / "新文档.docx.lnk"
        new.write_text("x", encoding="utf-8")
        now2 = int(time.time() * 1000)
        os.utime(new, (now2 / 1000, now2 / 1000))

        evs = sensor.poll(now2)
        self.assertEqual([e.payload["name"] for e in evs], ["新文档.docx"])


    def test_session_hysteresis_ignores_single_blip(self):
        from prestage.sensors import SessionSensor

        sensor = SessionSensor()
        states = iter(
            ["unlocked", "locked", "unlocked", "locked", "locked", "unknown"]
        )
        with mock.patch("prestage.win32api.desktop_state",
                        side_effect=lambda: next(states)):
            first = sensor.poll(1)      # 首次建立基线
            blip = sensor.poll(2)       # 闪一下 → 不动
            back = sensor.poll(3)       # 回到原状态 → 不动
            pending = sensor.poll(4)    # 第 1 次 locked
            confirmed = sensor.poll(5)  # 第 2 次 locked → 翻转
            unknown = sensor.poll(6)    # 未知 → 保持

        self.assertEqual([e.kind for e in first], ["unlock"])
        self.assertEqual(blip, [])
        self.assertEqual(back, [])
        self.assertEqual(pending, [])
        self.assertEqual([e.kind for e in confirmed], ["lock"])
        self.assertEqual(unknown, [])

    def test_desktop_state_signals(self):
        from prestage import win32api

        cases = [
            ((1, "C:\\Windows\\System32\\LogonUI.exe"), "locked"),
            ((1, "C:\\Windows\\System32\\LockApp.exe"), "locked"),
            ((1, "C:\\Windows\\System32\\consent.exe"), "unknown"),
            ((1, "C:\\apps\\code.exe"), "unlocked"),
        ]
        for ret, expected in cases:
            with mock.patch.object(win32api, "foreground_process", return_value=ret):
                self.assertEqual(win32api.desktop_state(), expected, ret)




# --------------------------------------------------------------------------
# 0.3 回归：配置校验 / 切分边界 / Recent 去重 / 单日上限的持久性
# --------------------------------------------------------------------------
class TestConfigValidation(unittest.TestCase):
    """NaN 也必须被拦：`nan < 0.25` 是 False，会骗过朴素的比较。"""

    def test_nan_poll_interval_rejected(self):
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), poll_interval_s=float("nan"))

    def test_zero_recent_files_poll_rejected(self):
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), recent_files_poll_s=0.0)

    def test_zero_clipboard_poll_rejected(self):
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), clipboard_poll_s=0.0)

    def test_nan_purge_interval_rejected(self):
        with self.assertRaises(ConfigError):
            Config(data_dir=Path("x"), purge_interval_h=float("nan"))


class TestEpisodeEdges(unittest.TestCase):
    def setUp(self):
        self.cfg = _cfg(idle_gap_min=15)

    def test_lock_after_gap_does_not_create_lock_only_episode(self):
        base = 1_700_000_000_000
        evs = [
            RawEvent(base, "foreground", {"app": "C:/a/x.exe"}),
            RawEvent(base + 3_600_000, "lock", {}),
            RawEvent(base + 3_700_000, "foreground", {"app": "C:/a/y.exe"}),
        ]
        drafts = segment(evs, self.cfg)
        self.assertEqual(len(drafts), 2)
        # 锁到达时已经空了 1 小时：它只结束旧段，不进入旧段
        self.assertEqual([e.kind for e in drafts[0].events], ["foreground"])
        self.assertEqual(drafts[0].ended_at, base)
        self.assertEqual([e.kind for e in drafts[1].events], ["foreground"])

        eps, _ = build(evs, self.cfg, lambda t, r: 1)
        # 下一段的 prev 必须指向真正的前一段，而不是一个只含 lock 的空壳
        self.assertEqual(eps[1]["fingerprint"]["prev_app"], "x.exe")
        self.assertEqual(eps[1]["fingerprint"]["prev_res_type"], "app")

    def test_heartbeat_does_not_hold_episode_open(self):
        """heartbeat 是存活信号：10 分钟一条，不能把 15 分钟的 gap 堵死。"""
        base = 1_700_000_000_000
        evs = [
            RawEvent(base, "unlock", {}),
            RawEvent(base + 1_000, "foreground", {"app": "C:/a/x.exe"}),
        ]
        # 50 分钟里采集器每 10 分钟报一次"我还在"，但用户没有动作
        for i in range(1, 6):
            evs.append(RawEvent(base + i * 600_000, "heartbeat", {}))
        evs.append(RawEvent(base + 3_000_000, "foreground", {"app": "C:/a/y.exe"}))

        drafts = segment(evs, self.cfg)
        self.assertEqual(len(drafts), 2)
        # heartbeat 不进 episode，也不延长它
        self.assertEqual([e.kind for e in drafts[0].events], ["unlock", "foreground"])
        self.assertEqual(drafts[0].ended_at, base + 1_000)
        # 第二段从"用户真的又动了"那一刻起算，而不是从某条心跳起算
        self.assertEqual(drafts[1].started_at, base + 3_000_000)
        self.assertEqual(drafts[1].trigger, "idle_gap")

    def test_heartbeat_alone_is_not_an_episode(self):
        base = 1_700_000_000_000
        evs = [RawEvent(base + i * 600_000, "heartbeat", {}) for i in range(10)]
        self.assertEqual(segment(evs, self.cfg), [])

    def test_network_context_is_inherited_across_episodes(self):
        base = 1_700_000_000_000
        evs = [
            RawEvent(base, "unlock", {}),
            RawEvent(base + 1_000, "network_change", {"net": "net:home"}),
            RawEvent(base + 2_000, "foreground", {"app": "C:/a/a.exe"}),
            # 40 分钟空档：切出新 episode，但网络没变，指纹应继承
            RawEvent(base + 2_400_000, "foreground", {"app": "C:/a/b.exe"}),
        ]
        eps, _ = build(evs, self.cfg, lambda t, r: 1)
        self.assertEqual(len(eps), 2)
        self.assertEqual(eps[0]["fingerprint"]["net"], "net:home")
        self.assertEqual(eps[1]["fingerprint"]["net"], "net:home")


class TestRecentFilesDedup(unittest.TestCase):
    def test_same_mtime_emits_once(self):
        d = Path(tempfile.mkdtemp(prefix="prestage-recent-"))
        target = d / "a.lnk"
        target.write_bytes(b"")
        sensor = RecentFilesSensor(_cfg())
        sensor._dir = str(d)
        sensor._resolve = False
        now = int(time.time() * 1000)

        self.assertEqual(sensor.poll(now), [])          # 首轮只建基线
        self.assertEqual(sensor.poll(now + 250), [])    # 同 mtime 不重复
        # 同一个 .lnk 被更新：必须再产生一条事件
        os.utime(target, (now / 1000 + 5, now / 1000 + 5))
        self.assertEqual(len(sensor.poll(now + 600)), 1)


class TestStoreLimits(unittest.TestCase):
    """单日上限的真相必须在库里，而不是进程内的一个字典。"""

    @staticmethod
    def _noon_ms() -> int:
        from datetime import datetime

        return int(
            datetime.now().replace(hour=12, minute=0, second=0,
                                   microsecond=0).timestamp() * 1000
        )

    def test_cap_survives_reopen(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp()), max_events_per_day=3)
        vault = make_vault(True)
        base = self._noon_ms()
        with Store(cfg, vault) as s:
            ins, drop = s.add_events([RawEvent(base + i, "x", {}) for i in range(3)])
            self.assertEqual((ins, drop), (3, 0))
        # 模拟进程重启：新连接必须从库里的计数继续，而不是从 0 开始
        with Store(cfg, vault) as s:
            self.assertEqual(s.add_events([RawEvent(base + 10, "x", {})]), (0, 1))
            self.assertEqual(s.event_count(), 3)

    def test_cap_survives_purge(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp()), max_events_per_day=3)
        base = self._noon_ms()
        with Store(cfg, make_vault(True)) as s:
            s.add_events([RawEvent(base + i, "x", {}) for i in range(3)])
            s.purge(now_ms=base)      # 事件还没过期，计数不能被清空
            self.assertEqual(s.add_events([RawEvent(base + 10, "x", {})]), (0, 1))
            self.assertEqual(s.event_count(), 3)

    def test_cap_resets_after_wipe(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp()), max_events_per_day=2)
        base = self._noon_ms()
        with Store(cfg, make_vault(True)) as s:
            s.add_events([RawEvent(base + i, "x", {}) for i in range(2)])
            s.wipe()               # 换了库文件，旧计数必须失效
            self.assertEqual(
                s.add_events([RawEvent(base + i, "x", {}) for i in range(2)]),
                (2, 0),
            )

    def test_upsert_is_committed_on_close(self):
        cfg = Config(data_dir=Path(tempfile.mkdtemp()))
        with Store(cfg, make_vault(True)) as s:
            rid = s.upsert_resource("file", "C:/a/b.docx")
            label = s.resource_label(rid)
        with Store(cfg, make_vault(True)) as s:
            self.assertEqual(s.resource_label(rid), label)

    def test_ledger_failure_does_not_fail_committed_write(self):
        """缺陷 A：提交成功之后账本写不进去，不能把整批数据判成写失败。"""
        cfg = Config(data_dir=Path(tempfile.mkdtemp()), max_events_per_day=2)
        base = self._noon_ms()
        boom = sqlite3.OperationalError("database is locked")
        with Store(cfg, make_vault(True)) as s:
            with mock.patch.object(s, "ledger", side_effect=boom):
                ins, drop = s.add_events(
                    [RawEvent(base + i, "x", {}) for i in range(3)]
                )
            # 返回值不受账本影响：2 条已提交，1 条被限流
            self.assertEqual((ins, drop), (2, 1))
            self.assertEqual(s.event_count(), 2)
            # 缓存/库计数也没被那次异常带歪
            day = time.strftime("%Y-%m-%d", time.localtime(base / 1000))
            self.assertEqual(s.day_count(day), 2)
            with mock.patch.object(s, "ledger", side_effect=boom):
                self.assertEqual(
                    s.add_events([RawEvent(base + 10, "x", {})]), (0, 1)
                )
            self.assertEqual(s.event_count(), 2)


if __name__ == "__main__":
    unittest.main()
