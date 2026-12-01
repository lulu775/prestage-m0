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

# SQLite 主错误码（扩展码 & 0xFF 之后）。
SQLITE_BUSY = 5
SQLITE_LOCKED = 6
SQLITE_READONLY = 8
SQLITE_FULL = 13

# BUSY / LOCKED 不是故障：别的连接（备份、杀毒、另一个 analyze）只是暂时
# 持锁。这类错误不计入停机 streak，批次留在内存里等下一轮补写；退避更保守，
# 因为锁通常几秒内就放开了。
BUSY_ERROR_CODES = (SQLITE_BUSY, SQLITE_LOCKED)
BUSY_RETRY_BASE_S = 2.0
BUSY_RETRY_MAX_S = 30.0

# 只读 / 磁盘满：重试不会好，立刻停机。等满 5 次才停只会多刷 4 条日志。
FATAL_ERROR_CODES = (SQLITE_READONLY, SQLITE_FULL)


def sqlite_main_code(exc: BaseException) -> int | None:
    """取 SQLite 主错误码；不是 SQLite 异常就返回 None。

    Python 3.11+ 的 sqlite3 异常带 `sqlite_errorcode`（可能是扩展码，
    例如 BUSY_RECOVERY=261），低 8 位才是主码。
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if not isinstance(code, int):
        return None
    return code & 0xFF


@dataclass
class Stats:
    ticks: int = 0
    events: int = 0
    dropped: int = 0
    errors: int = 0
    store_errors: int = 0
    busy_errors: int = 0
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
        # BUSY / LOCKED 专用状态：不写进去的批次留在这里，下一轮合并重试。
        self._busy_streak = 0
        self._busy_waiting = False
        self._pending: list[RawEvent] = []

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
        if self._halted:
            return
        # 上一轮因为 BUSY 没写进去的批次接回来一起写；老的在前，保持事件顺序。
        if self._pending:
            batch = self._pending + batch
            self._pending = []
        if not batch:
            return
        # 退避窗口内不碰存储。BUSY 的批次已经攒着了，继续留住；普通故障
        # （磁盘满/IO 错误）的批次继续丢弃——攒下来只会把内存也吃掉。
        if now_ms < self._retry_at_ms:
            if self._busy_waiting:
                self._retain(batch)
            else:
                self.stats.dropped += len(batch)
            return
        try:
            inserted, dropped = self.store.add_events(batch)
        except Exception as exc:
            self._on_store_error(exc, batch, now_ms)
            return
        # 写成功才重置：一次成功就说明磁盘/锁的瞬时问题过去了。
        if self._fail_streak or self._busy_streak:
            log.info(
                "存储写入恢复（此前连续失败 %d 次，忙等 %d 次）",
                self._fail_streak,
                self._busy_streak,
            )
        self._fail_streak = 0
        self._busy_streak = 0
        self._busy_waiting = False
        self._retry_at_ms = 0
        self.stats.events += inserted
        self.stats.dropped += dropped

    def _retain(self, batch: list[RawEvent]) -> None:
        """把没写进去的批次留在内存里等下一轮补写；有硬上限。

        上限复用 max_queue：忙等通常只有几秒，攒不到这么多；真攒到上限说明
        锁了很久，这时候丢新事件也比吃光内存好。
        """
        if not batch:
            return
        room = HARD_CAPS["max_queue"] - len(self._pending)
        if room <= 0:
            self.stats.dropped += len(batch)
            return
        if len(batch) > room:
            self.stats.dropped += len(batch) - room
            batch = batch[:room]
        self._pending.extend(batch)

    def _on_store_error(
        self, exc: BaseException, batch: list[RawEvent], now_ms: int
    ) -> None:
        """按 SQLite 错误码分流。三类错误的处置完全不同。"""
        main = sqlite_main_code(exc)
        self.stats.errors += 1
        self.stats.store_errors += 1

        if main in FATAL_ERROR_CODES:
            # 只读 / 磁盘满：重试不会好。立刻停机，别让用户以为采集还在跑。
            self.stats.dropped += len(batch)
            self._halt(
                now_ms,
                type(exc).__name__,
                failures=1,
                reason=f"存储不可写（{type(exc).__name__}，SQLite 错误码 {main}），立即停止",
            )
            return

        if main in BUSY_ERROR_CODES:
            # 别的连接持锁：不是故障，不停机、不丢批次，长退避后重试。
            self.stats.busy_errors += 1
            self._busy_streak += 1
            self._busy_waiting = True
            self._retain(batch)
            delay_s = min(
                BUSY_RETRY_MAX_S,
                BUSY_RETRY_BASE_S * (2 ** (self._busy_streak - 1)),
            )
            self._retry_at_ms = now_ms + int(delay_s * 1000)
            log.debug(
                "存储忙（连续 %d 次），%ds 后重试：%s",
                self._busy_streak,
                int(delay_s),
                type(exc).__name__,
            )
            return

        # 其它（IO 错误、未知 SQLite 码）：普通退避 + 连续失败上限停机。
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

    def _halt(
        self,
        now_ms: int,
        error_type: str,
        *,
        failures: int | None = None,
        reason: str | None = None,
    ) -> None:
        """连续失败到上限（或遇到不可恢复错误）：停机，并留下数据目录之外能看到的证据。

        停机不是"放弃"：磁盘满时继续跑只会让用户以为采集正常。标记文件
        必须写在数据目录同级的 .prestage-state/，因为数据目录这时正是写不进去的那一个。
        """
        if self._halted:
            return
        n = self._fail_streak if failures is None else int(failures)
        self._halted = True
        # 停机时手里还可能攥着 BUSY 期间攒下的批次：它们写不出去了，
        # 必须计入 dropped，不能既不写库也不记账。
        if self._pending:
            self.stats.dropped += len(self._pending)
            self._pending.clear()
        self._halt_reason = reason or f"连续 {n} 次写入失败（{error_type}）"
        self.stats.halted = True
        self.stats.halt_reason = self._halt_reason
        try:
            path = recovery.write_mark(
                self.cfg,
                failures=n,
                error_type=error_type,
                ts_ms=now_ms,
            )
            # 日志会脱敏路径，只报文件名；完整路径由 CLI / doctor 打印。
            log.error("存储连续失败 %d 次，采集停止；标记：%s", n, path.name)
        except OSError as exc:
            log.error("存储连续失败 %d 次，采集停止；停机标记也写不进去：%s",
                      n, type(exc).__name__)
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
        # _pending 不清：那是上一轮 BUSY 没写进去的事件，这一轮要补写。
        self._fail_streak = 0
        self._busy_streak = 0
        self._busy_waiting = False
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
        if (
            not self._halted
            # BUSY 只说明别人在写，数据最终写进去了，不算失败；只有非 BUSY
            # 的存储错误才阻止清除旧标记。
            and self.stats.store_errors == self.stats.busy_errors
            and self.stats.ticks
        ):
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
