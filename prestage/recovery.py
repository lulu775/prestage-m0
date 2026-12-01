"""跨进程的"存储已不可用"标记。

磁盘满时数据目录本身写不进去，所以停机标记不能放在数据目录里；但它也不该
散到 %TEMP%：放在数据目录的**同级** `.prestage-state/`，默认就是项目根下的
`.prestage-state/`，整个项目仍然是一个文件夹。
标记里只放数据目录的哈希、失败次数、错误类型和时间：不放路径明文，
也不放任何事件内容。`doctor` 用同一个哈希算出同一路径。

文件一直保留到下一次**干净结束**的采集（`Collector.run` 结束时清除）；
这样用户第二天打开 doctor，仍能看到"上次运行失败了 N 次"。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from .config import Config

MARK_PREFIX = "prestage-storage-failure-"


def state_dir(cfg: Config) -> Path:
    """失败标记目录：数据目录的同级，不在数据目录里面。"""
    return Path(cfg.data_dir).resolve().parent / ".prestage-state"


def mark_path(cfg: Config) -> Path:
    """按数据目录哈希定位标记，避免把路径明文写进文件名。"""
    key = hashlib.sha256(
        str(cfg.data_dir).casefold().encode("utf-8")
    ).hexdigest()[:12]
    return state_dir(cfg) / f"{MARK_PREFIX}{key}.json"


def write_mark(
    cfg: Config,
    *,
    failures: int,
    error_type: str,
    ts_ms: int | None = None,
) -> Path:
    """写停机标记。写不进去时抛 OSError，由调用方决定只记日志。"""
    path = mark_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts_ms": int(ts_ms if ts_ms is not None else time.time() * 1000),
        "failures": int(failures),
        "error": str(error_type)[:80],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def read_mark(cfg: Config) -> dict | None:
    """读标记；不存在返回 None，损坏返回 {"corrupt": True}。"""
    path = mark_path(cfg)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {"corrupt": True}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"corrupt": True}
    return data if isinstance(data, dict) else {"corrupt": True}


def clear_mark(cfg: Config) -> None:
    """删标记；删不掉不算错误（下次还会被读到）。"""
    try:
        mark_path(cfg).unlink()
    except (FileNotFoundError, OSError):
        pass
