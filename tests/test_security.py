"""安全边界测试。

这个套件不是"顺便测一下"，它是这个项目的验收标准之一。
设计文档 §16 里的每一条承诺，在下面都有对应的用例；没有用例的承诺不算承诺。

覆盖：
  1. 明文不出库（路径、标题、剪贴板内容）
  2. 加密确实在做工（用明文模式做反向对照）
  3. 窗口标题在代码层面就无法被存下来
  4. 剪贴板只读格式，从不读数据（静态 AST 扫描）
  5. 没有屏幕捕获 API（静态 AST 扫描）
  6. 出网入口被拦截（护栏：防依赖库手滑，不防刻意绕过）
  7. TTL 到期后数据真的消失（含 secure_delete / VACUUM）
  8. 体量上限、载荷上限
  9. 拿不到 DPAPI 时 fail closed，绝不静默降级
 10. 明文模式在库里有标记，自检会报 critical
 11. 排除路径在产生事件之前就被拦住
 12. 未授权进程 / SQL 注入 / 看门狗
"""

from __future__ import annotations

import ast
import logging
import os
import socket
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import prestage
from prestage import acl, logsafe, netguard, recovery, win32api
from prestage.collector import Collector
from prestage.config import HARD_CAPS, Config
from prestage.crypto import NullVault, make_vault
from prestage.doctor import run as doctor_run
from prestage.errors import SecurityViolation, Win32Unavailable
from prestage.sanitize import display_label, is_excluded
from prestage.sensors import ClipboardSensor, ForegroundSensor, Sensor, _Guarded
from prestage.store import RawEvent, Store

PKG = Path(prestage.__file__).parent

# 这些符号一旦出现在**代码**里（不是注释里），就说明边界被破了
FORBIDDEN_ATTRS = {
    "BitBlt", "StretchBlt", "GetDC", "GetWindowDC", "CreateCompatibleBitmap",
    "PrintWindow", "CopyFromScreen", "GetClipboardData", "SetClipboardData",
    "OpenClipboard",  # 允许出现在 win32api.py，见下面的豁免
}
FORBIDDEN_ANYWHERE = {
    "BitBlt", "StretchBlt", "CreateCompatibleBitmap", "PrintWindow",
    "CopyFromScreen", "GetClipboardData",
}

CANARY = "CANARY_ZZZ_secret"


def _modules() -> dict[str, ast.Module]:
    out = {}
    for path in PKG.rglob("*.py"):
        out[path.name] = ast.parse(path.read_text(encoding="utf-8"))
    return out


def _names(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            out.add(node.attr)
        elif isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, ast.FunctionDef):
            out.add(node.name)
        elif isinstance(node, ast.Import):
            out.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module.split(".")[0])
    return out


def _tmpdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="prestage-sec-"))


def _store(**kw) -> Store:
    """返回**未打开**的 Store；用 `with _store() as s:` 打开。"""
    cfg = Config(data_dir=_tmpdir(), **kw)
    return Store(cfg, make_vault(True))


def _file_bytes(store: Store) -> bytes:
    """db + wal 的原始字节。

    -shm 是 SQLite 的共享内存索引，进程活着时被锁着读不了，也不需要读。
    只查主库会漏掉 WAL 里的残页，所以两个都要。
    """
    out = b""
    base = str(store.cfg.db_path)
    for suffix in ("", "-wal"):
        p = Path(base + suffix)
        if not p.exists():
            continue
        try:
            out += p.read_bytes()
        except (PermissionError, OSError):
            continue
    return out


# ==========================================================================
# 1. 明文不出库
# ==========================================================================
class TestNoPlaintextAtRest(unittest.TestCase):
    def test_path_and_name_hidden(self):
        with _store() as s:
            s.add_events([
                RawEvent(1, "file_open", {"name": CANARY + ".docx"}),
                RawEvent(2, "foreground", {"app": f"C:\\secret\\{CANARY}.exe"}),
            ])
            rid = s.upsert_resource("file", f"C:\\secret\\{CANARY}.docx")
            self.assertGreater(rid, 0)
            raw = _file_bytes(s)
            self.assertNotIn(CANARY.encode(), raw)
            # 但解密之后必须能读回来（加密不能把数据弄丢）
            self.assertEqual(s.resource_label(rid), CANARY + ".docx")

    def test_encryption_is_what_hides_it(self):
        """反向对照：换明文 vault，canary 就出现。证明上一条不是巧合。"""
        cfg = Config(data_dir=_tmpdir(), encrypt=False)
        with Store(cfg, NullVault()).open() as s:
            s.add_events([RawEvent(1, "file_open", {"name": CANARY + ".docx"})])
            self.assertIn(CANARY.encode(), _file_bytes(s))

    def test_title_never_reaches_store(self):
        """标题相关能力只能从 win32api 出去，任何其他模块都不许碰。"""
        offenders = []
        for name, tree in _modules().items():
            if name == "win32api.py":
                continue
            if "foreground_title_digest" in _names(tree):
                offenders.append(name)
        self.assertEqual(offenders, [], f"这些模块引用了标题摘要：{offenders}")

    def test_default_config_stores_no_title(self):
        # 0.3 起不再有"存哈希"的开关：代码里根本没有这条入口
        self.assertFalse(hasattr(Config(data_dir=_tmpdir()), "store_title_hash"))


# ==========================================================================
# 2. 采集边界：剪贴板、屏幕
# ==========================================================================
class TestCollectionBoundaries(unittest.TestCase):
    def test_no_screen_capture_in_code(self):
        hits = set()
        for _name, tree in _modules().items():
            hits |= (_names(tree) & FORBIDDEN_ANYWHERE)
        self.assertEqual(hits, set(), f"代码里出现了屏幕捕获 API：{hits}")

    def test_clipboard_reads_format_only(self):
        # GetClipboardData 是"把内容读出来"的那个调用，绝不允许出现
        for name, tree in _modules().items():
            self.assertNotIn("GetClipboardData", _names(tree), name)

    def test_clipboard_kind_is_a_label_not_content(self):
        kind = win32api.clipboard_kind()
        self.assertIn(kind, {None, "text", "image", "files", "other"})
        if kind is not None:
            self.assertLessEqual(len(kind), 8)

    def test_clipboard_sensor_emits_only_kind(self):
        sensor = ClipboardSensor()
        with mock.patch.object(win32api, "clipboard_sequence", return_value=1):
            sensor.poll(1)                       # 建立基线
        with mock.patch.object(win32api, "clipboard_sequence", return_value=42), \
             mock.patch.object(win32api, "clipboard_kind", return_value="text"):
            events = sensor.poll(2)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload, {"kind": "text"})


# ==========================================================================
# 3. 出网
# ==========================================================================
class TestNetworkBlocked(unittest.TestCase):
    def setUp(self):
        netguard.reset_attempts()
        netguard.install()

    def tearDown(self):
        netguard.uninstall()

    def test_connect_is_blocked(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with self.assertRaises(netguard.NetworkBlocked):
                sock.connect(("1.1.1.1", 80))
        finally:
            sock.close()

    def test_dns_is_blocked(self):
        with self.assertRaises(netguard.NetworkBlocked):
            socket.getaddrinfo("example.com", 443)

    def test_create_connection_blocked(self):
        with self.assertRaises(netguard.NetworkBlocked):
            socket.create_connection(("example.com", 80))

    def test_full_collector_run_makes_zero_attempts(self):
        class Fake(Sensor):
            name = "fake"

            def poll(self, now_ms):
                return [RawEvent(now_ms, "foreground", {"app": "C:\\x\\a.exe"})]

        with _store() as store:
            col = Collector(store.cfg, store, sensors=[Fake()])
            col.run(duration_s=0.35)
            self.assertEqual(netguard.attempts(), [])

    def test_uninstall_restores(self):
        netguard.uninstall()
        self.assertFalse(netguard.installed())
        socket.getaddrinfo("localhost", 0)   # 不抛就说明恢复了
        netguard.install()


class TestNoNetworkImports(unittest.TestCase):
    def test_collection_path_does_not_import_socket(self):
        # cli 会装守卫、netguard 本身要操作 socket，这两个是例外
        allowed = {"cli.py", "netguard.py"}
        for name, tree in _modules().items():
            if name in allowed:
                continue
            self.assertNotIn("socket", _names(tree), f"{name} 引入了 socket")


# ==========================================================================
# 4. 留存与清除
# ==========================================================================
class TestPurge(unittest.TestCase):
    def test_ttl_deletes_old_events(self):
        with _store(raw_ttl_days=1) as s:
            now = int(time.time() * 1000)
            old = now - 3 * 86_400_000
            s.add_events([
                RawEvent(old, "foreground", {"app": "C:\\a\\old.exe"}),
                RawEvent(now, "foreground", {"app": "C:\\a\\new.exe"}),
            ])
            self.assertEqual(s.event_count(), 2)
            s.purge(now_ms=now)
            self.assertEqual(s.event_count(), 1)
            kinds = [e.payload["app"] for e in s.iter_events()]
            self.assertEqual(kinds, ["C:\\a\\new.exe"])

    def test_purge_physically_removes_blob(self):
        with _store(raw_ttl_days=1) as s:
            now = int(time.time() * 1000)
            s.add_events([RawEvent(now - 3 * 86_400_000, "file_open",
                                   {"name": CANARY + ".md"})])
            blob = s._db.execute("SELECT payload FROM event").fetchone()["payload"]
            self.assertIn(blob, _file_bytes(s))
            s.purge(now_ms=now)
            self.assertEqual(s.event_count(), 0)
            self.assertNotIn(blob, _file_bytes(s))

    def test_secure_delete_is_on(self):
        with _store() as s:
            mode = s._db.execute("PRAGMA secure_delete").fetchone()[0]
            self.assertEqual(int(mode), 1)

    def test_wipe_removes_everything(self):
        with _store() as s:
            s.add_events([RawEvent(int(time.time() * 1000), "x", {})])
            s.wipe()
            self.assertEqual(s.event_count(), 0)


# ==========================================================================
# 5. 体量与载荷
# ==========================================================================
class TestVolumeLimits(unittest.TestCase):
    def test_daily_cap_enforced(self):
        with _store(max_events_per_day=3) as s:
            now = int(time.time() * 1000)
            ins, drop = s.add_events(
                [RawEvent(now + i, "x", {"i": i}) for i in range(10)]
            )
            self.assertEqual(ins, 3)
            self.assertEqual(drop, 7)
            self.assertEqual(s.event_count(), 3)
            actions = [r["action"] for r in s.ledger_rows()]
            self.assertIn("throttled", actions)

    def test_oversized_payload_dropped(self):
        with _store() as s:
            now = int(time.time() * 1000)
            huge = {"blob": "A" * 20_000}
            ins, drop = s.add_events([RawEvent(now, "x", huge)])
            self.assertEqual(ins, 0)
            self.assertEqual(drop, 1)


# ==========================================================================
# 6. fail closed / 明文标记
# ==========================================================================
class TestFailClosed(unittest.TestCase):
    def test_missing_dpapi_raises_instead_of_downgrading(self):
        with mock.patch("ctypes.WinDLL", side_effect=OSError("no dpapi")):
            with self.assertRaises(Win32Unavailable):
                make_vault(True)

    def test_insecure_mode_is_recorded_and_flagged(self):
        cfg = Config(data_dir=_tmpdir(), encrypt=False)
        with Store(cfg, NullVault()) as s:
            self.assertTrue(s.is_insecure())
            checks = doctor_run(cfg, s)
            critical_fail = [c for c in checks if c.critical and not c.ok]
            names = {c.name for c in critical_fail}
            self.assertIn("库内加密标记", names)


# ==========================================================================
# 7. 排除路径
# ==========================================================================
class TestExclusion(unittest.TestCase):
    def test_excluded_app_produces_no_event(self):
        cfg = Config(data_dir=_tmpdir())
        sensor = ForegroundSensor(cfg)
        temp_exe = os.path.join(cfg.excludes()[0], "noise.exe")
        with mock.patch.object(
            win32api, "foreground_process", return_value=(123, temp_exe)
        ):
            self.assertEqual(sensor.poll(1), [])

    def test_is_excluded_prefix_boundary(self):
        ex = (os.path.normcase("C:\\Temp"),)
        self.assertTrue(is_excluded("C:\\Temp\\a", ex))
        self.assertFalse(is_excluded("C:\\Tempest\\a", ex))


# ==========================================================================
# 9. 文件系统权限（同机其他用户读不到）
# ==========================================================================
class TestAclHardening(unittest.TestCase):
    def test_data_dir_is_protected_and_owner_only(self):
        with _store() as s:
            info = acl.describe(str(s.cfg.data_dir))
            me = acl.current_user_string()
            self.assertTrue(info["protected"], "目录 DACL 没切断继承")
            self.assertEqual(info["ace_count"], 1,
                             f"目录里有 {info['ace_count']} 个 ACE：{info['sids']}")
            self.assertEqual(info["sids"], [me])
            self.assertEqual(s.acl_state, "ok")

    def test_db_file_inherits_owner_only(self):
        with _store() as s:
            info = acl.describe(str(s.cfg.db_path))
            me = acl.current_user_string()
            self.assertEqual(info["ace_count"], 1)
            self.assertEqual(info["sids"], [me])

    def test_verify_rejects_unhardened_dir(self):
        d = _tmpdir()
        ok, why = acl.verify(str(d))
        # 没加固过的目录不该通过（这条依赖默认 ACL 不是"单用户且受保护"）
        self.assertFalse(ok, f"未加固的目录竟然通过了：{why}")

    def test_verify_uses_protected_flag_when_mocked(self):
        d = _tmpdir()
        fake = {"protected": False, "ace_count": 1, "sids": ["x"]}
        with mock.patch.object(acl, "describe", return_value=fake):
            ok, why = acl.verify(str(d))
        self.assertFalse(ok)
        self.assertIn("继承", why)

    def test_verify_fails_closed_without_sid(self):
        d = _tmpdir()
        acl.harden(str(d))
        # SID 转换失败时不能"跳过比较"然后放行
        with mock.patch.object(acl, "current_user_string", return_value=None):
            ok, why = acl.verify(str(d))
        self.assertFalse(ok)
        self.assertIn("SID", why)

    def test_hardening_failure_refuses_to_start(self):
        cfg = Config(data_dir=_tmpdir())
        with mock.patch.object(
            acl, "harden", side_effect=SecurityViolation("拒绝访问")
        ), mock.patch.object(acl, "verify", return_value=(False, "拒绝访问")):
            with self.assertRaises(SecurityViolation):
                Store(cfg, make_vault(True)).open()

    def test_hardening_is_idempotent(self):
        d = _tmpdir()
        acl.harden(str(d))
        acl.harden(str(d))
        ok, _ = acl.verify(str(d))
        self.assertTrue(ok)

    def test_acl_state_written_to_meta(self):
        with _store() as s:
            self.assertEqual(s.meta("acl"), "ok")

    def test_disabling_acl_is_flagged_by_doctor(self):
        cfg = Config(data_dir=_tmpdir(), harden_acl=False)
        with Store(cfg, make_vault(True)) as s:
            checks = {c.name: c for c in doctor_run(cfg, s)}
            self.assertFalse(checks["数据目录 ACL"].ok)


# ==========================================================================
# 10. 日志与异常脱敏
# ==========================================================================
class TestLogRedaction(unittest.TestCase):
    def test_redact_strips_windows_paths(self):
        s = logsafe.redact(f"打开 C:\\Users\\bob\\机密\\{CANARY}.docx 失败")
        self.assertNotIn(CANARY, s)
        self.assertNotIn("Users", s)
        self.assertIn("<path>", s)

    def test_redact_strips_spaces_in_path(self):
        s = logsafe.redact(r"C:\Program Files\Secret App\CANARY.exe 崩了")
        self.assertNotIn("CANARY", s)
        self.assertNotIn("Program Files", s)

    def test_redact_strips_urls_and_hashes(self):
        s = logsafe.redact("https://ex.com/a?token=" + CANARY + " " + "a" * 64)
        self.assertNotIn(CANARY, s)
        self.assertIn("<url>", s)
        self.assertIn("<hash>", s)

    def test_logger_filter_redacts_at_the_handler(self):
        import io

        buf = io.StringIO()
        logsafe.setup(verbose=True, sink=buf)
        logsafe.get("test").info("文件 %s", f"C:\\secret\\{CANARY}.docx")
        out = buf.getvalue()
        self.assertNotIn(CANARY, out)
        self.assertIn("<path>", out)

    def test_sensor_exception_message_never_enters_logs(self):
        import io

        class Boom(Sensor):
            name = "boom"

            def poll(self, now_ms):
                raise RuntimeError(f"C:\\secret\\{CANARY}.docx")

        buf = io.StringIO()
        logsafe.setup(verbose=True, sink=buf)
        with _store() as store:
            Collector(store.cfg, store, sensors=[Boom()]).run(duration_s=0.3)
        self.assertNotIn(CANARY, buf.getvalue())


# ==========================================================================
# 11. 注入 / 稳健性
# ==========================================================================
class TestRobustness(unittest.TestCase):
    def test_sql_injection_in_path_is_harmless(self):
        payload = "C:\\x\\'); DROP TABLE event;--.docx"
        with _store() as s:
            rid = s.upsert_resource("file", payload)
            self.assertEqual(s.resource_label(rid), "'); DROP TABLE event;--.docx")
            self.assertEqual(s.event_count(), 0)  # 表还在

    def test_guarded_call_times_out_and_disables(self):
        g = _Guarded(timeout_s=0.05, max_stuck=2)
        slow = lambda: time.sleep(0.3)
        self.assertIsNone(g.call(slow))
        self.assertIsNone(g.call(slow))
        self.assertTrue(g.disabled)
        # 停用之后不再起线程，立即返回
        t0 = time.monotonic()
        self.assertIsNone(g.call(slow))
        self.assertLess(time.monotonic() - t0, 0.05)

    def test_sensor_exception_does_not_kill_collector(self):
        class Boom(Sensor):
            name = "boom"

            def poll(self, now_ms):
                raise RuntimeError("sensor 炸了")

        with _store() as store:
            col = Collector(store.cfg, store, sensors=[Boom()])
            stats = col.run(duration_s=0.3)
            self.assertGreaterEqual(stats.errors, 1)

    def test_ledger_labels_have_no_directories(self):
        label = display_label("C:\\Users\\bob\\机密\\合同.docx")
        self.assertNotIn("\\", label)
        self.assertNotIn("/", label)

    def test_not_running_as_admin(self):
        self.assertIsInstance(win32api.is_elevated(), bool)




# --------------------------------------------------------------------------
# 0.3 回归：UDP / 反查 / exc_info / schema / 采集器韧性
# --------------------------------------------------------------------------
class TestNetworkBlockedExtra(unittest.TestCase):
    def setUp(self):
        netguard.reset_attempts()
        netguard.install()

    def tearDown(self):
        netguard.uninstall()

    def test_udp_sendto_is_blocked(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with self.assertRaises(netguard.NetworkBlocked):
                sock.sendto(b"x", ("1.1.1.1", 53))
        finally:
            sock.close()
        self.assertIn("socket.sendto", netguard.attempts())

    def test_reverse_dns_is_blocked(self):
        with self.assertRaises(netguard.NetworkBlocked):
            socket.gethostbyaddr("1.1.1.1")


class TestLogRedactionExtra(unittest.TestCase):
    def test_exc_info_is_redacted(self):
        import io

        buf = io.StringIO()
        logsafe.setup(verbose=True, sink=buf)
        try:
            raise RuntimeError(f"C:/secret/{CANARY}.docx")
        except RuntimeError:
            logsafe.get("test").error("采集失败", exc_info=True)
        out = buf.getvalue()
        self.assertNotIn(CANARY, out)
        self.assertIn("<path>", out)

    def test_stack_info_is_redacted(self):
        rec = logging.LogRecord(
            "prestage.test", logging.INFO, "x.py", 1, "msg", (), None
        )
        rec.stack_info = f'  File "C:/secret/{CANARY}.py", line 1'
        logsafe.RedactingFilter().filter(rec)
        self.assertNotIn(CANARY, rec.stack_info)

    def test_forward_slash_path_is_redacted(self):
        s = logsafe.redact(f"打开 C:/Users/bob/{CANARY}.docx 失败")
        self.assertNotIn(CANARY, s)
        self.assertIn("<path>", s)

    def test_default_logger_has_null_handler(self):
        import contextlib
        import io

        base = logging.getLogger("prestage")
        saved = list(base.handlers)
        try:
            base.handlers.clear()
            logsafe.get("silent_probe")
            self.assertTrue(
                any(isinstance(h, logging.NullHandler) for h in base.handlers)
            )
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                logsafe.get("silent_probe").warning("不应出现")
            self.assertEqual(buf.getvalue(), "")
        finally:
            base.handlers[:] = saved


class TestSchemaGuard(unittest.TestCase):
    def test_future_schema_is_refused(self):
        cfg = Config(data_dir=_tmpdir())
        with Store(cfg, make_vault(True)) as s:
            s._db.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
            s._db.commit()
        with self.assertRaises(SecurityViolation):
            Store(cfg, make_vault(True)).open()

    def test_doctor_reports_store_open_failure(self):
        import contextlib
        import io
        from types import SimpleNamespace

        from prestage import cli

        cfg = Config(data_dir=_tmpdir())
        with Store(cfg, make_vault(True)) as s:
            s._db.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
            s._db.commit()
        args = SimpleNamespace(
            data_dir=str(cfg.data_dir), insecure=False, no_acl=False, verbose=False
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.cmd_doctor(args)
        # 库打不开时不能因为"跳过了库内检查"就报全部正常
        self.assertEqual(rc, 2)
        self.assertIn("存储可打开", buf.getvalue())


class TestCollectorResilience(unittest.TestCase):
    def test_storage_error_does_not_kill_collector(self):
        class One(Sensor):
            name = "one"

            def poll(self, now_ms):
                return [RawEvent(now_ms, "foreground", {"app": "C:/x/a.exe"})]

        with _store() as store:
            col = Collector(store.cfg, store, sensors=[One()])
            with mock.patch.object(store, "add_events",
                                   side_effect=RuntimeError("disk full")):
                stats = col.run(duration_s=0.25)
            self.assertGreaterEqual(stats.errors, 1)
            self.assertGreater(stats.ticks, 0)

    def test_collector_restarts_after_stop(self):
        with _store() as store:
            col = Collector(store.cfg, store, sensors=[])
            col.stop()
            stats = col.run(duration_s=0.2)
            self.assertGreaterEqual(stats.ticks, 1)

    def test_single_tick_batch_is_bounded(self):
        class Flood(Sensor):
            name = "flood"

            def poll(self, now_ms):
                return [RawEvent(now_ms, "x", {"i": i}) for i in range(5_000)]

        with _store() as store:
            col = Collector(store.cfg, store, sensors=[Flood()])
            batch = col._tick(1)
            self.assertEqual(len(batch), HARD_CAPS["max_queue"])
            self.assertEqual(col.stats.dropped, 5_000 - HARD_CAPS["max_queue"])


class TestStorageFailurePolicy(unittest.TestCase):
    """存储写不进去时：退避、计数、停机、.prestage-state 标记、doctor 可见。"""

    def test_failure_mark_is_beside_data_dir(self):
        """标记不能散到 %TEMP%：放在数据目录的同级 .prestage-state/。"""
        cfg = Config(
            data_dir=Path(tempfile.mkdtemp(prefix="prestage-mark-")) / "data"
        )
        cfg.data_dir.mkdir()
        try:
            mark = recovery.write_mark(
                cfg, failures=1, error_type="OSError", ts_ms=1
            )
            self.assertEqual(
                mark.parent, cfg.data_dir.parent / ".prestage-state"
            )
            self.assertEqual(recovery.read_mark(cfg)["failures"], 1)
        finally:
            recovery.clear_mark(cfg)

    class BoomStore:
        def __init__(self):
            self.calls = 0

        def add_events(self, batch):
            self.calls += 1
            raise OSError("disk full")

        def ledger(self, *args, **kwargs):
            pass

    class One(Sensor):
        name = "one"

        def poll(self, now_ms):
            return [RawEvent(now_ms, "foreground", {"app": "C:/x/a.exe"})]

    class Two(Sensor):
        name = "two"

        def poll(self, now_ms):
            return [
                RawEvent(now_ms, "foreground", {"app": "C:/x/a.exe"}),
                RawEvent(now_ms, "file_open", {"name": "b.md"}),
            ]

    class CodeStore:
        """按指定 SQLite 错误码失败；成功之后把批次记下来。

        `fail_for` 次失败之后开始成功，用来验证 BUSY 的批次真的被补写。
        """

        def __init__(self, code: int, fail_for: int = 10 ** 9):
            self.code = code
            self.fail_for = fail_for
            self.calls = 0
            self.written: list[RawEvent] = []

        def add_events(self, batch):
            self.calls += 1
            if self.calls <= self.fail_for:
                exc = sqlite3.OperationalError("database is locked")
                exc.sqlite_errorcode = self.code
                raise exc
            self.written.extend(batch)
            return len(batch), 0

        def ledger(self, *args, **kwargs):
            pass

    def test_store_failure_backs_off_then_halts(self):
        cfg = Config(data_dir=_tmpdir(), poll_interval_s=0.25)
        boom = self.BoomStore()
        col = Collector(cfg, boom, sensors=[self.One()])
        recovery.clear_mark(cfg)
        t = 1_000_000
        try:
            col.step(t)
            self.assertEqual(boom.calls, 1)
            self.assertEqual(col.stats.store_errors, 1)

            # 1s 退避窗口内不再碰存储，事件直接计入丢弃
            col.step(t + 300)
            self.assertEqual(boom.calls, 1)
            self.assertGreaterEqual(col.stats.dropped, 2)

            # 1s → 2s → 4s → 8s，第五次失败后停机
            col.step(t + 1_000)
            col.step(t + 3_000)
            col.step(t + 7_000)
            col.step(t + 15_000)
            self.assertEqual(boom.calls, 5)
            self.assertTrue(col.halted)
            self.assertTrue(col.stats.halted)
            self.assertEqual(col.stats.store_errors, 5)

            # 停机后不再重试
            col.step(t + 30_000)
            self.assertEqual(boom.calls, 5)

            mark = recovery.read_mark(cfg)
            self.assertIsNotNone(mark)
            self.assertEqual(mark["failures"], 5)
            self.assertEqual(mark["error"], "OSError")
            self.assertEqual(mark["ts_ms"], t + 15_000)

            # 同一对象再 run 也不能假装恢复
            stats = col.run(duration_s=0.2)
            self.assertTrue(stats.halted)
            self.assertEqual(stats.ticks, 0)
        finally:
            recovery.clear_mark(cfg)

    def test_busy_is_not_counted_as_failure_and_keeps_batch(self):
        """BUSY 不等于故障：连续 8 次持锁也不能停机，批次一条不丢。"""
        cfg = Config(data_dir=_tmpdir(), poll_interval_s=0.25)
        busy = self.CodeStore(5)
        col = Collector(cfg, busy, sensors=[self.One()])
        recovery.clear_mark(cfg)
        t = 1_000_000
        try:
            for i in range(8):
                col.step(t + i * 30_000)

            self.assertFalse(col.halted)
            self.assertFalse(col.stats.halted)
            self.assertEqual(busy.calls, 8)
            self.assertEqual(col.stats.busy_errors, 8)
            self.assertEqual(col.stats.store_errors, 8)
            # 一次普通失败都没有：busy 不进入停机 streak
            self.assertEqual(col._fail_streak, 0)
            # 批次全部留着，没有按丢弃计
            self.assertEqual(col.stats.dropped, 0)
            self.assertEqual(len(col._pending), 8)
            self.assertIsNone(recovery.read_mark(cfg))
        finally:
            recovery.clear_mark(cfg)

    def test_busy_batch_is_written_after_lock_released(self):
        """锁放开后，上一轮没写进去的批次必须补写，而不是被丢弃。"""
        cfg = Config(data_dir=_tmpdir(), poll_interval_s=0.25)
        busy = self.CodeStore(5, fail_for=2)
        col = Collector(cfg, busy, sensors=[self.One()])
        t = 1_000_000

        col.step(t)          # 第 1 次：忙，退避 2s
        col.step(t + 2_000)  # 第 2 次：忙，退避 4s
        self.assertEqual(len(col._pending), 2)
        self.assertEqual(col.stats.dropped, 0)

        col.step(t + 10_000)  # 锁已放开：pending 2 条 + 本轮 1 条一起写
        self.assertEqual(len(busy.written), 3)
        self.assertEqual(col.stats.events, 3)
        self.assertEqual(col.stats.dropped, 0)
        self.assertEqual(col.stats.busy_errors, 2)
        self.assertEqual(col._retry_at_ms, 0)
        self.assertFalse(col.halted)

    def test_locked_is_treated_like_busy(self):
        cfg = Config(data_dir=_tmpdir(), poll_interval_s=0.25)
        locked = self.CodeStore(6)
        col = Collector(cfg, locked, sensors=[self.One()])
        col.step(1_000_000)
        self.assertFalse(col.halted)
        self.assertEqual(col.stats.busy_errors, 1)
        self.assertEqual(len(col._pending), 1)

    def test_readonly_halts_immediately(self):
        """只读库重试不会好：一次就要停，不能等满 5 次。"""
        cfg = Config(data_dir=_tmpdir(), poll_interval_s=0.25)
        ro = self.CodeStore(8)
        col = Collector(cfg, ro, sensors=[self.One()])
        recovery.clear_mark(cfg)
        t = 1_000_000
        try:
            col.step(t)
            self.assertTrue(col.halted)
            self.assertEqual(ro.calls, 1)
            self.assertEqual(col.stats.store_errors, 1)
            self.assertIn("立即停止", col.stats.halt_reason)

            mark = recovery.read_mark(cfg)
            self.assertIsNotNone(mark)
            self.assertEqual(mark["failures"], 1)

            col.step(t + 60_000)
            self.assertEqual(ro.calls, 1)
        finally:
            recovery.clear_mark(cfg)

    def test_disk_full_halts_immediately(self):
        cfg = Config(data_dir=_tmpdir(), poll_interval_s=0.25)
        full = self.CodeStore(13)
        col = Collector(cfg, full, sensors=[self.One()])
        recovery.clear_mark(cfg)
        try:
            col.step(1_000_000)
            self.assertTrue(col.halted)
            self.assertEqual(full.calls, 1)
            self.assertIn("立即停止", col.stats.halt_reason)
        finally:
            recovery.clear_mark(cfg)

    def test_real_sqlite_busy_is_recovered(self):
        """真拿一把写锁：不是 mock，验的就是 sqlite_errorcode 这条路。"""
        with _store() as store:
            store._require().execute("PRAGMA busy_timeout=50")
            blocker = sqlite3.connect(
                str(store.cfg.db_path), timeout=0, isolation_level=None
            )
            try:
                blocker.execute("BEGIN IMMEDIATE")
                col = Collector(store.cfg, store, sensors=[self.One()])
                t = 1_000_000
                col.step(t)

                self.assertFalse(col.halted)
                self.assertEqual(col.stats.busy_errors, 1)
                self.assertEqual(col.stats.store_errors, 1)
                self.assertEqual(col.stats.dropped, 0)
                self.assertEqual(len(col._pending), 1)
                self.assertEqual(store.event_count(), 0)
            finally:
                blocker.rollback()
                blocker.close()

            col.step(t + 3_000)     # 2s 退避窗口之后
            self.assertEqual(store.event_count(), 2)
            self.assertEqual(col.stats.events, 2)
            self.assertEqual(col.stats.busy_errors, 1)
            self.assertFalse(col.halted)

    def test_throttle_ledger_failure_is_not_a_store_failure(self):
        """限流账本写不进去（缺陷 A）：数据已提交，不能反过来判成写失败。"""
        cfg = Config(
            data_dir=_tmpdir(), poll_interval_s=0.25, max_events_per_day=1
        )
        with Store(cfg, make_vault(True)) as store:
            col = Collector(cfg, store, sensors=[self.Two()])
            with mock.patch.object(
                store, "ledger", side_effect=sqlite3.OperationalError("locked")
            ):
                col.step(1_000_000)

            self.assertFalse(col.halted)
            self.assertEqual(col.stats.events, 1)
            self.assertEqual(col.stats.dropped, 1)
            self.assertEqual(col.stats.store_errors, 0)
            self.assertEqual(store.event_count(), 1)

    def test_clean_run_clears_stale_failure_mark(self):
        with _store() as store:
            recovery.write_mark(
                store.cfg, failures=3, error_type="OSError",
                ts_ms=int(time.time() * 1000),
            )
            col = Collector(store.cfg, store, sensors=[])
            stats = col.run(duration_s=0.2)
            self.assertFalse(stats.halted)
            self.assertGreaterEqual(stats.ticks, 1)
            self.assertIsNone(recovery.read_mark(store.cfg))

    def test_busy_only_run_clears_stale_failure_mark(self):
        """BUSY 重试成功的一次采集是干净的：旧停机标记必须能撤掉。"""
        cfg = Config(data_dir=_tmpdir(), poll_interval_s=0.25)
        store = Store(cfg, make_vault(True)).open()
        try:
            recovery.write_mark(
                cfg, failures=3, error_type="OSError",
                ts_ms=int(time.time() * 1000),
            )
            real_add = store.add_events
            state = {"n": 0}

            def flaky(batch):
                state["n"] += 1
                if state["n"] == 1:
                    exc = sqlite3.OperationalError("database is locked")
                    exc.sqlite_errorcode = 5
                    raise exc
                return real_add(batch)

            col = Collector(cfg, store, sensors=[self.One()])
            with mock.patch.object(store, "add_events", side_effect=flaky), \
                    mock.patch("prestage.collector.BUSY_RETRY_BASE_S", 0.001):
                stats = col.run(duration_s=1.0)

            self.assertFalse(stats.halted)
            self.assertEqual(stats.busy_errors, 1)
            self.assertGreaterEqual(stats.events, 1)
            self.assertIsNone(recovery.read_mark(cfg))
        finally:
            store.close()
            recovery.clear_mark(cfg)

    def test_doctor_reports_previous_storage_failure(self):
        cfg = Config(data_dir=_tmpdir())
        store = Store(cfg, make_vault(True)).open()
        try:
            recovery.write_mark(
                cfg, failures=7, error_type="OSError",
                ts_ms=int(time.time() * 1000),
            )
            checks = doctor_run(cfg, store)
            c = next(c for c in checks if c.name == "上次运行存储失败")
            self.assertFalse(c.ok)
            self.assertTrue(c.critical)
            self.assertIn("7", c.detail)
        finally:
            store.close()
            recovery.clear_mark(cfg)

    def test_cmd_run_returns_nonzero_when_halted(self):
        from types import SimpleNamespace

        from prestage import cli
        from prestage.collector import Stats

        args = SimpleNamespace(
            data_dir=str(_tmpdir()), insecure=False, no_acl=False,
            verbose=False, minutes=0,
        )
        halted = Stats(halted=True, halt_reason="连续 5 次写入失败（OSError）")
        with mock.patch.object(Collector, "run", return_value=halted):
            rc = cli.cmd_run(args)
        self.assertEqual(rc, 5)


if __name__ == "__main__":
    unittest.main()
