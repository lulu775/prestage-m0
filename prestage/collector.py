"""采集器：把探针的输出攒成批，写进库里。

它是个哑管道——不做判断、不做预测、不做准备动作。
M0 阶段它的全部价值是"留下可离线评估的数据"，所以它的设计目标是：
  1. 绝不拖慢前台（每次 tick 的工作量有硬上限）
  2. 绝不因为单个探针出错而整体挂掉
  3. 绝不无限增长（体量上限 + 有界队列 + 定期 purge）
  4. 可以随时停，停的时候不丢已经采到的

`step(now_ms)` 是给长跑测试用的：它让你用合成时钟在几秒内跑完几万 tick，
而不用真的等几小时。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from .config import HARD_CAPS, Config
from .logsafe import get as _get_logger
from .sensors import Sensor, build_sensors
from .store import RawEvent, Store

log = _get_logger("collector")

HEARTBEAT_MS = 10 * 60 * 1000


@dataclass
class Stats:
    ticks: int = 0
    events: int = 0
    dropped: int = 0
    errors: int = 0
    purges: int = 0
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
        self._due: dict[str, int] = {}
        self._last_purge = 0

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
    # 单步：长跑测试和主循环共用这一条路径，保证测的就是跑的
    # ------------------------------------------------------------------
    def step(self, now_ms: int) -> list[RawEvent]:
        batch = self._tick(now_ms)
        self._flush(batch)
        self.stats.ticks += 1
        return batch

    def _tick(self, now_ms: int) -> list[RawEvent]:
        batch: list[RawEvent] = []
        for sensor in self.sensors:
            if now_ms < self._due.get(sensor.name, 0):
                continue
            self._due[sensor.name] = now_ms + self._interval_ms(sensor)
            try:
                events = sensor.poll(now_ms)
            except Exception as exc:
                # 只记类型名。异常消息里可能带路径，日志是明文泄漏最常见的地方。
                self.stats.errors += 1
                log.debug("探针 %s 出错：%s", sensor.name, type(exc).__name__)
                continue
            if not events:
                continue
            # 单拍事件量必须有硬上限：某个探针一旦失控（比如一次性扫出几万条
            # 历史记录），不能让它把内存和写库时间一起拖垮。
            room = HARD_CAPS["max_queue"] - len(batch)
            if room <= 0:
                self.stats.dropped += len(events)
                log.warning("单拍事件超过上限 %d，丢弃 %d 条",
                            HARD_CAPS["max_queue"], len(events))
                continue
            if len(events) > room:
                self.stats.dropped += len(events) - room
                log.warning("单拍事件被截断：保留 %d，丢弃 %d",
                            room, len(events) - room)
                events = events[:room]
            batch.extend(events)
            self.stats.per_sensor[sensor.name] = (
                self.stats.per_sensor.get(sensor.name, 0) + len(events)
            )
        return batch

    def _flush(self, batch: list[RawEvent]) -> None:
        if not batch:
            return
        try:
            inserted, dropped = self.store.add_events(batch)
        except Exception as exc:
            # 存储层出错（磁盘满 / 库被占用 / schema 不对）不能把整条采集链路
            # 带走：丢掉这一批、记数、继续跑，用户在 collected_stopped 账本里
            # 能看到 errors，下次 doctor 也能看到。
            self.stats.errors += 1
            log.warning("写入失败，丢弃本批 %d 条：%s",
                        len(batch), type(exc).__name__)
            return
        self.stats.events += inserted
        self.stats.dropped += dropped

    def maybe_purge(self, now_ms: int) -> bool:
        """按配置的间隔跑一次 TTL 清除。长跑时靠它兜住库的体积。"""
        interval = int(self.cfg.purge_interval_h * 3600 * 1000)
        if interval <= 0 or now_ms - self._last_purge < interval:
            return False
        self._last_purge = now_ms
        try:
            self.store.purge(now_ms=now_ms)
        except Exception as exc:
            log.warning("purge 失败：%s", type(exc).__name__)
            return False
        self.stats.purges += 1
        return True

    # ------------------------------------------------------------------
    def run(self, duration_s: float | None = None) -> Stats:
        """阻塞运行。duration_s 到了、或者 stop() 被调用就返回。"""
        # 允许同一个 Collector 在 stop() 之后再次 run()：Event 是粘滞的，
        # 不清掉的话第二次 run 会立刻退出，看起来像"什么都没发生"。
        self._stop.clear()
        self.stats = Stats(started_at=int(time.time() * 1000))
        self._due.clear()
        self._last_purge = self.stats.started_at
        deadline = (
            time.monotonic() + duration_s if duration_s is not None else None
        )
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
                batch = self._tick(now_ms)

                if now_ms >= next_heartbeat:
                    next_heartbeat = now_ms + HEARTBEAT_MS
                    batch.append(RawEvent(now_ms, "heartbeat", {
                        "ticks": self.stats.ticks,
                        "events": self.stats.events,
                        "errors": self.stats.errors,
                    }))

                self._flush(batch)
                self.maybe_purge(now_ms)

                self.stats.ticks += 1
                self._sleep_until(now_ms + int(tick_s * 1000))
        finally:
            self.stats.stopped_at = int(time.time() * 1000)
            for sensor in self.sensors:
                try:
                    sensor.close()
                except Exception:
                    pass
            try:
                self.store.ledger(
                    "collector_stopped",
                    f"ticks={self.stats.ticks} events={self.stats.events} "
                    f"dropped={self.stats.dropped} errors={self.stats.errors}",
                )
            except Exception as exc:
                # 收尾账本失败不能盖掉真正的异常（磁盘满时 _flush 已经报过警）
                log.warning("收尾账本写入失败：%s", type(exc).__name__)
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
