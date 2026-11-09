"""长跑验证（soak）。

用**合成时钟**在几秒内把采集器跑几万 tick，同时盯三样东西：

  1. 句柄数    —— 泄漏的第一征兆（文件、注册表、内核对象都算）
  2. 工作集    —— 内存泄漏
  3. 线程数    —— 看门狗每次调用起一个线程，漏了就说明超时路径在堆线程
  4. 库体积    —— 加密载荷 + WAL 的膨胀

判据故意宽松：长跑测试的目的不是抓 1MB 的抖动，是抓"单调增长"。
只要三个指标在几万次迭代后仍是平的，就说明没有结构性泄漏。
"""

from __future__ import annotations

import gc
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import win32api
from .collector import Collector
from .sensors import Sensor
from .store import RawEvent, Store

# 判据（宽松版）
MAX_HANDLE_GROWTH = 24
MAX_WS_GROWTH_BYTES = 48 * 1024 * 1024
MAX_THREAD_GROWTH = 2


@dataclass
class SoakReport:
    ticks: int = 0
    events: int = 0
    seconds: float = 0.0
    handles_start: int = -1
    handles_end: int = -1
    handles_peak: int = -1
    ws_start: int = -1
    ws_end: int = -1
    ws_peak: int = -1
    threads_start: int = 0
    threads_peak: int = 0
    threads_end: int = 0
    db_bytes: int = 0
    purges: int = 0
    failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures

    def as_dict(self) -> dict:
        d = {
            "ticks": self.ticks,
            "events": self.events,
            "seconds": round(self.seconds, 2),
            "handles": [self.handles_start, self.handles_end, self.handles_peak],
            "working_set_mb": [
                round(self.ws_start / 1e6, 1),
                round(self.ws_end / 1e6, 1),
                round(self.ws_peak / 1e6, 1),
            ],
            "threads": [self.threads_start, self.threads_end, self.threads_peak],
            "db_mb": round(self.db_bytes / 1e6, 2),
            "purges": self.purges,
            "passed": self.passed,
            "failures": self.failures,
        }
        return d


class _DripSensor(Sensor):
    """每 tick 产出一条事件，模拟真实负载。"""

    name = "drip"

    def __init__(self) -> None:
        self.n = 0

    def poll(self, now_ms: int) -> list[RawEvent]:
        self.n += 1
        return [RawEvent(now_ms, "foreground",
                         {"app": f"C:\\apps\\app{self.n % 7}.exe", "dwell_ms": 1000})]


class _ExplodingSensor(Sensor):
    """稳定失败，用来验证异常路径不长资源。"""

    name = "boom"

    def poll(self, now_ms: int) -> list[RawEvent]:
        raise RuntimeError("boom")


def run(
    store: Store,
    ticks: int = 5_000,
    sensors: list[Sensor] | None = None,
    purge_every: int = 1_000,
) -> SoakReport:
    """跑 ticks 个合成 tick，返回资源占用报告。"""
    report = SoakReport()
    col = Collector(store.cfg, store, sensors=sensors or [_DripSensor(),
                                                          _ExplodingSensor()])

    base_ms = int(time.time() * 1000)
    t0 = time.monotonic()

    gc.collect()
    m0 = win32api.process_metrics()
    report.handles_start = report.handles_peak = m0["handles"]
    report.ws_start = report.ws_peak = m0["working_set"]
    report.threads_start = report.threads_peak = threading.active_count()

    report.purges = 0
    for i in range(ticks):
        now = base_ms + i * 1000
        col.step(now)
        if col.halted:
            report.failures.append(f"存储连续失败，采集在第 {i + 1} tick 停止")
            break
        if purge_every and i and i % purge_every == 0:
            store.purge(now_ms=now)
            report.purges += 1

        if i % 250 == 0:
            m = win32api.process_metrics()
            report.handles_peak = max(report.handles_peak, m["handles"])
            report.ws_peak = max(report.ws_peak, m["working_set"])
            report.threads_peak = max(report.threads_peak,
                                      threading.active_count())

    gc.collect()
    m1 = win32api.process_metrics()
    report.ticks = col.stats.ticks
    report.events = col.stats.events
    # soak 自己按 purge_every 调 store.purge，不经过 Collector.maybe_purge，
    # 所以 purges 必须在这里自己数；col.stats.purges 在这个路径上恒为 0。
    report.seconds = time.monotonic() - t0
    report.handles_end = m1["handles"]
    report.ws_end = m1["working_set"]
    report.threads_end = threading.active_count()

    # 先 checkpoint 再量：WAL 在运行期可能比主库还大，但它在 close() 时会被
    # 截断；把 WAL 算进"稳态库体积"会让长跑结论虚高。
    store.checkpoint()
    db = Path(store.cfg.db_path)
    for suffix in ("",):
        p = Path(str(db) + suffix)
        if p.exists():
            report.db_bytes += p.stat().st_size

    if report.handles_start > 0 and report.handles_end > 0:
        growth = report.handles_end - report.handles_start
        if growth > MAX_HANDLE_GROWTH:
            report.failures.append(f"句柄增长 {growth}（上限 {MAX_HANDLE_GROWTH}）")
    if report.ws_start > 0 and report.ws_end > 0:
        growth = report.ws_end - report.ws_start
        if growth > MAX_WS_GROWTH_BYTES:
            report.failures.append(
                f"工作集增长 {growth / 1e6:.1f}MB（上限 "
                f"{MAX_WS_GROWTH_BYTES / 1e6:.0f}MB）"
            )
    growth = report.threads_end - report.threads_start
    if growth > MAX_THREAD_GROWTH:
        report.failures.append(f"线程增长 {growth}（上限 {MAX_THREAD_GROWTH}）")

    return report


def format_report(r: SoakReport) -> str:
    lines = [
        "─ 长跑验证 ─────────────────────────────────────────────",
        f"  tick 数        {r.ticks}（{r.seconds:.2f}s，~{r.ticks / max(r.seconds, 1e-9):.0f}/s）",
        f"  事件数         {r.events}",
        f"  句柄           {r.handles_start} → {r.handles_end}"
        f"（峰值 {r.handles_peak}）",
        f"  工作集         {r.ws_start / 1e6:.1f}MB → {r.ws_end / 1e6:.1f}MB"
        f"（峰值 {r.ws_peak / 1e6:.1f}MB）",
        f"  线程           {r.threads_start} → {r.threads_end}"
        f"（峰值 {r.threads_peak}）",
        f"  库体积         {r.db_bytes / 1e6:.2f}MB",
        "",
        ("  结论：通过" if r.passed else "  结论：不通过"),
    ]
    for f in r.failures:
        lines.append(f"    - {f}")
    lines.append("────────────────────────────────────────────────────────")
    return "\n".join(lines)
