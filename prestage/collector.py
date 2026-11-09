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

from . import recovery
from .config import HARD_CAPS, Config
from .logsafe import get as _get_logger
from .sensors import Sensor, build_sensors
from .store import RawEvent, Store

log = _get_logger("collector")

HEARTBEAT_MS = 10 * 60 * 1000

# 存储失败策略：退避重试，连续失败到上限就停机。
# 不能每个 tick 都重试——磁盘满的时候那等于 1Hz 刷日志，而且永远不会恢复。
STORE_RETRY_BASE_S = 1.0
STORE_RETRY_MAX_S = 60.0
STORE_MAX_CONSECUTIVE_FAILURES = 5


@dataclass
class Stats:
    ticks: int = 0
    events: int = 0
    dropped: int = 0
    errors: int = 0
    store_errors: int = 0
    purges: int = 0
    started_at: int = 0
    stopped_at: int = 0
    halted: bool = False
    halt_reason: str = ""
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
        # 存储失败状态：连续失败次数、下次允许重试的时间、是否已停机。
        self._fail_streak = 0
        self._retry_at_ms = 0
        self._halted = False
        self._halt_reason = ""

    # ------------------------------------------------------------------
    @property
    def halted(self) -> bool:
        return self._halted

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
        if self._halted:
            return []
        batch = self._tick(now_ms)
        self._flush(batch, now_ms)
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

    def _flush(self, batch: list[RawEvent], now_ms: int) -> None:
        if not batch or self._halted:
            return
        # 退避窗口内不碰存储：磁盘已经满了，每个 tick 重试只会刷日志，
        # 而且会把唯一还能写日志的力气也耗掉。事件按丢弃计，仍然算进统计。
        if now_ms < self._retry_at_ms:
            self.stats.dropped += len(batch)
            return
        try:
            inserted, dropped = self.store.add_events(batch)
        except Exception as exc:
            self.stats.errors += 1
            self.stats.store_errors += 1
            self.stats.dropped += len(batch)
            self._fail_streak += 1
            delay_s = min(
                STORE_RETRY_MAX_S,
                STORE_RETRY_BASE_S * (2 ** (self._fail_streak - 1)),
            )
            self._retry_at_ms = now_ms + int(delay_s * 1000)
            log.warning(
                "写入失败（连续 %d 次），%ds 后重试：%s",
                self._fail_streak,
                int(delay_s),
                type(exc).__name__,
            )
            if self._fail_streak >= STORE_MAX_CONSECUTIVE_FAILURES:
                self._halt(now_ms, type(exc).__name__)
            return
        # 写成功才重置：一次成功就说明磁盘/锁的瞬时问题过去了。
        if self._fail_streak:
            log.info("存储写入恢复（此前连续失败 %d 次）", self._fail_streak)
            self._fail_streak = 0
            self._retry_at_ms = 0
        self.stats.events += inserted
        self.stats.dropped += dropped

    def _halt(self, now_ms: int, error_type: str) -> None:
        """连续失败到上限：停机，并留下数据目录之外能看到的证据。

        停机不是"放弃"：磁盘满时继续跑只会让用户以为采集正常。标记文件
        必须写在 %TEMP%，因为数据目录这时正是写不进去的那一个。
        """
        if self._halted:
            return
        self._halted = True
        self._halt_reason = (
            f"连续 {self._fail_streak} 次写入失败（{error_type}）"
        )
        self.stats.halted = True
        self.stats.halt_reason = self._halt_reason
        try:
            path = recovery.write_mark(
                self.cfg,
                failures=self._fail_streak,
                error_type=error_type,
                ts_ms=now_ms,
            )
            # 日志会脱敏路径，只报文件名；完整路径由 CLI / doctor 打印。
            log.error("存储连续失败 %d 次，采集停止；标记：%s",
                      self._fail_streak, path.name)
        except OSError as exc:
            log.error("存储连续失败 %d 次，采集停止；停机标记也写不进去：%s",
                      self._fail_streak, type(exc).__name__)
        try:
            self.store.ledger("collector_halted", self._halt_reason)
        except Exception:
            # 磁盘满时 ledger 必然失败；标记文件已经承担了"跨进程可见"的职责。
            pass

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
        if self._halted:
            # 已经因连续写入失败停机：同一对象再 run 也不该假装采集恢复了。
            self.stats.halted = True
            self.stats.halt_reason = self._halt_reason
            return self.stats
        # 新的一轮从"立刻允许重试"开始；跨 run 保留旧退避没有意义。
        self._fail_streak = 0
        self._retry_at_ms = 0
        self._due.clear()
        self._last_purge = self.stats.started_at
        deadline = (
            time.monotonic() + duration_s if duration_s is not None else None
        )
        next_heartbeat = self.stats.started_at + HEARTBEAT_MS
        tick_s = max(0.1, self.cfg.poll_interval_s)

        try:
            self.store.ledger(
                "collector_started",
                f"{len(self.sensors)} 个探针，间隔 {self.cfg.poll_interval_s}s",
            )
        except Exception as exc:
            # 启动账本失败不应阻止采集：真正的写入错误由 _flush 的退避策略处理。
            log.warning("启动账本写入失败：%s", type(exc).__name__)

        try:
            while not self._stop.is_set() and not self._halted:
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

                self._flush(batch, now_ms)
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
                    f"dropped={self.stats.dropped} errors={self.stats.errors} "
                    f"halted={self.stats.halted}",
                )
            except Exception as exc:
                # 收尾账本失败不能盖掉真正的异常（磁盘满时 _flush 已经报过警）
                log.warning("收尾账本写入失败：%s", type(exc).__name__)
        if not self._halted and self.stats.store_errors == 0 and self.stats.ticks:
            # 这一轮是干净的：上一次运行留下的失败标记可以撤了。
            recovery.clear_mark(self.cfg)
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
