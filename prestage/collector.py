"""采集器：把探针的输出攒成批，写进库里。

它是个哑管道——不做判断、不做预测、不做准备动作。
M0 阶段它的全部价值是"留下可离线评估的数据"，所以它的设计目标是：
  1. 绝不拖慢前台（每次 tick 的工作量有硬上限）
  2. 绝不因为单个探针出错而整体挂掉
  3. 绝不无限增长（体量上限 + 有界队列）
  4. 可以随时停，停的时候不丢已经采到的
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from .config import Config
from .sensors import Sensor, build_sensors
from .store import RawEvent, Store

HEARTBEAT_MS = 10 * 60 * 1000


@dataclass
class Stats:
    ticks: int = 0
    events: int = 0
    dropped: int = 0
    errors: int = 0
    started_at: int = 0
    stopped_at: int = 0
    per_sensor: dict[str, int] = field(default_factory=dict)


class Collector:
    def __init__(
        self, cfg: Config, store: Store, sensors: list[Sensor] | None = None
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.sensors = sensors if sensors is not None else build_sensors(cfg)
        self.stats = Stats()
        self._stop = threading.Event()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    def _interval_ms(self, sensor: Sensor) -> int:
        if sensor.name == "recent_files":
            return int(self.cfg.recent_files_poll_s * 1000)
        if sensor.name == "clipboard":
            return int(self.cfg.clipboard_poll_s * 1000)
        return int(self.cfg.poll_interval_s * 1000)

    # ------------------------------------------------------------------
    def run(self, duration_s: float | None = None) -> Stats:
        """阻塞运行。duration_s 到了、或者 stop() 被调用就返回。"""
        self.stats = Stats(started_at=int(time.time() * 1000))
        deadline = (
            time.monotonic() + duration_s if duration_s is not None else None
        )
        due = {s.name: 0 for s in self.sensors}
        next_heartbeat = self.stats.started_at + HEARTBEAT_MS
        tick_s = max(0.1, self.cfg.poll_interval_s)

        self.store.ledger(
            "collector_started",
            f"{len(self.sensors)} 个探针，间隔 {self.cfg.poll_interval_s}s",
        )

        try:
            while not self._stop.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    break
                now_ms = int(time.time() * 1000)
                batch: list[RawEvent] = []

                for sensor in self.sensors:
                    if now_ms < due.get(sensor.name, 0):
                        continue
                    due[sensor.name] = now_ms + self._interval_ms(sensor)
                    try:
                        events = sensor.poll(now_ms)
                    except Exception:
                        self.stats.errors += 1
                        continue
                    if events:
                        batch.extend(events)
                        self.stats.per_sensor[sensor.name] = (
                            self.stats.per_sensor.get(sensor.name, 0) + len(events)
                        )

                if now_ms >= next_heartbeat:
                    next_heartbeat = now_ms + HEARTBEAT_MS
                    batch.append(RawEvent(now_ms, "heartbeat", {
                        "ticks": self.stats.ticks,
                        "events": self.stats.events,
                        "errors": self.stats.errors,
                    }))

                if batch:
                    inserted, dropped = self.store.add_events(batch)
                    self.stats.events += inserted
                    self.stats.dropped += dropped

                self.stats.ticks += 1
                self._sleep_until(now_ms + int(tick_s * 1000))
        finally:
            self.stats.stopped_at = int(time.time() * 1000)
            for sensor in self.sensors:
                try:
                    sensor.close()
                except Exception:
                    pass
            self.store.ledger(
                "collector_stopped",
                f"ticks={self.stats.ticks} events={self.stats.events} "
                f"dropped={self.stats.dropped} errors={self.stats.errors}",
            )
        return self.stats

    def _sleep_until(self, target_ms: int) -> None:
        # 用 Event.wait 而不是 sleep：stop() 能立刻打断，进程不会卡在退出上
        remaining = target_ms / 1000.0 - time.time()
        if remaining > 0:
            self._stop.wait(min(remaining, 2.0))

    # ------------------------------------------------------------------
    def run_in_thread(self, duration_s: float | None = None) -> threading.Thread:
        t = threading.Thread(
            target=self.run, kwargs={"duration_s": duration_s}, daemon=True
        )
        t.start()
        return t
