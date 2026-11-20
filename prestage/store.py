"""SQLite 存储层。

关键安全属性（每条都有测试守着）：
1. 事件载荷整体加密后才落盘，库里没有明文路径/标题。
2. 资源 key 只以 (不可逆哈希, 密文) 两列存在，查询靠哈希，显示靠解密。
3. `secure_delete=ON` + WAL checkpoint + VACUUM：删除是真删除。
4. 单日事件量超过上限就丢，不排队、不重试。
5. 明文模式必须在库里留 `insecure=1` 标记，doctor 会一直报。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator

from .config import Config, HARD_CAPS
from .crypto import Vault
from .errors import SecurityViolation, Win32Unavailable
from .logsafe import get as _get_logger
from .sanitize import display_label, hash_text, resource_key
from . import acl

SCHEMA_VERSION = 1

log = _get_logger("store")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event(
    id      INTEGER PRIMARY KEY,
    ts      INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    day     TEXT NOT NULL,
    payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_ts  ON event(ts);
CREATE INDEX IF NOT EXISTS idx_event_day ON event(day);

CREATE TABLE IF NOT EXISTS resource(
    id         INTEGER PRIMARY KEY,
    rtype      TEXT NOT NULL,
    key_hash   TEXT NOT NULL,
    key_enc    BLOB NOT NULL,
    label_enc  BLOB NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    UNIQUE(rtype, key_hash)
);

CREATE TABLE IF NOT EXISTS episode(
    id           INTEGER PRIMARY KEY,
    started_at   INTEGER NOT NULL,
    ended_at     INTEGER,
    trigger      TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    prep_enabled INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_episode_start ON episode(started_at);

CREATE TABLE IF NOT EXISTS working_set(
    episode_id  INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    first_touch INTEGER NOT NULL,
    use_count   INTEGER NOT NULL DEFAULT 1,
    dwell_ms    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(episode_id, resource_id)
);

CREATE TABLE IF NOT EXISTS open_loop(
    id          INTEGER PRIMARY KEY,
    resource_id INTEGER NOT NULL,
    opened_at   INTEGER NOT NULL,
    closed_at   INTEGER,
    close_reason TEXT,
    weight      REAL NOT NULL DEFAULT 1.0
);
CREATE INDEX IF NOT EXISTS idx_loop_open ON open_loop(closed_at);

CREATE TABLE IF NOT EXISTS ledger(
    id     INTEGER PRIMARY KEY,
    ts     INTEGER NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class RawEvent:
    ts: int
    kind: str
    payload: dict

    def to_json(self) -> str:
        return json.dumps(self.payload, ensure_ascii=False, separators=(",", ":"))


def _now_ms() -> int:
    return int(time.time() * 1000)


def _day_of(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d")


class Store:
    def __init__(self, cfg: Config, vault: Vault) -> None:
        self.cfg = cfg
        self.vault = vault
        self._db: sqlite3.Connection | None = None
        self._salt: bytes = b""
        self._day_counts: dict[str, int] = {}
        self._acl_state: str = "off"

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def open(self) -> "Store":
        if self._db is not None:
            self.close()
        Path(self.cfg.data_dir).mkdir(parents=True, exist_ok=True)
        self._acl_state = "off"
        # 计数缓存必须跟着连接生命周期走。换了库文件却留着旧计数，
        # 会让"每日上限"在错误的基数上继续累加（wipe 之后的典型症状是当天再也写不进去）。
        self._day_counts.clear()
        if self.cfg.harden_acl:
            self._harden_acl()
        db = sqlite3.connect(str(self.cfg.db_path), timeout=5.0)
        db.row_factory = sqlite3.Row
        # secure_delete 必须在任何写入之前设置，否则旧的明文页不会被清零
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(_SCHEMA)
        self._db = db
        try:
            self._bootstrap_meta()
            if self.cfg.harden_acl:
                self._harden_db_file(db)
        except Exception:
            # 打不开就彻底放手：别把半初始化的连接留给调用方（Windows 上也才能删文件）
            db.close()
            self._db = None
            raise
        return self

    def _harden_db_file(self, db: sqlite3.Connection) -> None:
        """把库文件本身也收成"仅当前用户"。

        目录 DACL 只对之后新建的文件生效；旧版本或别人建的 db 可能带着
        继承来的宽权限。这里先尝试显式加固，再用 verify 判断*有效*权限：
        加固失败但继承已经够紧时不误杀，真的漏了才拒绝启动。
        """
        path = str(self.cfg.db_path)
        try:
            acl.harden(path)
        except (SecurityViolation, Win32Unavailable):
            pass
        ok, why = acl.verify(path, require_protected=False)
        self._acl_state = "ok" if ok else f"fail:{why}"
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            ("acl", self._acl_state),
        )
        db.commit()
        if not ok:
            raise SecurityViolation(f"库文件 ACL 校验失败：{why}")

    def _harden_acl(self) -> None:
        """把关目录的 DACL 收紧。失败就拒绝启动，不静默放行。"""
        try:
            acl.harden(str(self.cfg.data_dir))
        except (SecurityViolation, Win32Unavailable) as exc:
            raise SecurityViolation(
                f"数据目录 ACL 加固失败：{exc}。"
                "如果这个卷不是 NTFS，请显式关闭 harden_acl。"
            ) from exc
        ok, why = acl.verify(str(self.cfg.data_dir))
        if not ok:
            raise SecurityViolation(f"数据目录 ACL 校验失败：{why}")
        self._acl_state = "ok"

    def _bootstrap_meta(self) -> None:
        db = self._require()
        row = db.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if row is not None:
            try:
                found = int(row["value"])
            except (TypeError, ValueError):
                found = -1
            if found != SCHEMA_VERSION:
                raise SecurityViolation(
                    f"库里的 schema 版本是 {row['value']!r}，本程序只认 "
                    f"{SCHEMA_VERSION}。请先备份数据目录，"
                    "然后删除 prestage.db（及其 -wal/-shm）再重来。"
                )
        db.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )
        db.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)",
            ("install_id", os.urandom(16).hex()),
        )
        # 加盐哈希用的盐，per-install，跨机器不可比对
        cur = db.execute("SELECT value FROM meta WHERE key='salt'").fetchone()
        if cur is None:
            salt = os.urandom(32)
            db.execute(
                "INSERT INTO meta(key,value) VALUES(?,?)", ("salt", salt.hex())
            )
            self._salt = salt
        else:
            self._salt = bytes.fromhex(cur["value"])
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            ("insecure", "0" if self.vault.secure else "1"),
        )
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            ("vault", self.vault.name),
        )
        db.commit()

    def checkpoint(self) -> None:
        """把 WAL 并回主库并截断。

        长跑统计库体积时必须先做这一步：WAL 在运行期可能比主库还大，
        但 close() 时会截断，直接量 db+wal 会把"稳态磁盘占用"报高一大截。
        """
        db = self._db
        if db is None:
            return
        try:
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass

    def close(self) -> None:
        if self._db is not None:
            try:
                # upsert_resource 是"调用方负责提交"的轻量写入；关库前兜一次，
                # 避免分析结果在 close() 时被静默回滚。
                self._db.commit()
            except sqlite3.Error:
                pass
            self.checkpoint()
            self._db.close()
            self._db = None

    def __enter__(self) -> "Store":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    def _require(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError("Store 未打开")
        return self._db

    # ------------------------------------------------------------------
    # 元信息
    # ------------------------------------------------------------------
    @property
    def salt(self) -> bytes:
        return self._salt

    @property
    def acl_state(self) -> str:
        return self._acl_state

    def meta(self, key: str) -> str | None:
        row = self._require().execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def is_insecure(self) -> bool:
        return self.meta("insecure") == "1"

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    def add_events(self, events: Iterable[RawEvent]) -> tuple[int, int]:
        """写入一批事件，返回 (写入数, 丢弃数)。

        体量上限是硬的：超过当天上限的事件直接丢，不排队。
        丢的时候写一条 ledger，让用户能查到"我被限流了"。
        """
        db = self._require()
        inserted = dropped = 0
        cap = self.cfg.max_events_per_day
        max_bytes = HARD_CAPS["max_payload_bytes"]

        rows = []
        planned: dict[str, int] = {}
        for ev in events:
            day = _day_of(ev.ts)
            # 上限的真相在库里，内存字典只是缓存：进程重启 / purge / wipe 之后
            # 它都可能为空，直接拿它当基数会把"当日上限"悄悄退化成"每进程上限"。
            used = self.day_count(day) + planned.get(day, 0)
            if used + 1 > cap:
                dropped += 1
                continue
            # 先判上限再加密：被限流的事件没必要走一遍 DPAPI
            blob = self.vault.protect(ev.to_json().encode("utf-8"))
            if len(blob) > max_bytes:
                dropped += 1
                continue
            rows.append((ev.ts, ev.kind, day, blob))
            planned[day] = planned.get(day, 0) + 1

        if rows:
            with db:
                db.executemany(
                    "INSERT INTO event(ts,kind,day,payload) VALUES(?,?,?,?)", rows
                )
            inserted = len(rows)
            # 只有真的提交成功才更新缓存；失败时缓存保持原样，
            # 下一次写入仍然从库里的真实计数出发。
            for day, n in planned.items():
                self._day_counts[day] = self._day_counts.get(day, 0) + n
        if dropped:
            # 账本写失败不能反过来把**已经提交成功**的这批写入判成失败：
            # 那会让采集器少记 stats.events、误加 fail_streak，最后把健康的
            # 采集器一路推到停机。数据已经落盘，账本只是尽力而为。
            self.ledger_quietly(
                "throttled",
                f"丢弃 {dropped} 条事件（当日上限 {cap} 或单条超长）",
                ts=_now_ms(),
            )
        return inserted, dropped

    def iter_events(self, since_ms: int = 0) -> Iterator[RawEvent]:
        cur = self._require().execute(
            "SELECT ts,kind,payload FROM event WHERE ts >= ? ORDER BY ts ASC",
            (since_ms,),
        )
        for row in cur:
            try:
                payload = json.loads(self.vault.unprotect(row["payload"]))
            except Exception:
                continue
            yield RawEvent(ts=row["ts"], kind=row["kind"], payload=payload)

    def event_count(self) -> int:
        row = self._require().execute("SELECT COUNT(*) AS c FROM event").fetchone()
        return int(row["c"])

    def day_count(self, day: str) -> int:
        if day in self._day_counts:
            return self._day_counts[day]
        row = self._require().execute(
            "SELECT COUNT(*) AS c FROM event WHERE day=?", (day,)
        ).fetchone()
        n = int(row["c"])
        self._day_counts[day] = n
        return n

    # ------------------------------------------------------------------
    # 资源
    # ------------------------------------------------------------------
    def upsert_resource(self, rtype: str, raw: str, now_ms: int | None = None) -> int:
        """按 (类型, 归一化 key) 去重。key 只以哈希 + 密文存在。"""
        db = self._require()
        key = resource_key(rtype, raw)
        if not key:
            raise ValueError("空资源")
        kh = hash_text(f"{rtype}\x00{key}", self._salt)
        row = db.execute(
            "SELECT id FROM resource WHERE rtype=? AND key_hash=?", (rtype, kh)
        ).fetchone()
        if row:
            db.execute(
                "UPDATE resource SET last_seen=? WHERE id=?",
                (now_ms or _now_ms(), row["id"]),
            )
            return int(row["id"])
        # label 用**原始写法**生成，保留大小写；key 用归一化+折叠后的值做身份识别
        label = display_label(raw) or display_label(key) or key
        cur = db.execute(
            "INSERT INTO resource(rtype,key_hash,key_enc,label_enc,first_seen,last_seen)"
            " VALUES(?,?,?,?,?,?)",
            (
                rtype, kh,
                self.vault.protect(key.encode("utf-8")),
                self.vault.protect(label.encode("utf-8")),
                now_ms or _now_ms(), now_ms or _now_ms(),
            ),
        )
        return int(cur.lastrowid)

    def resource_label(self, resource_id: int) -> str:
        row = self._require().execute(
            "SELECT label_enc FROM resource WHERE id=?", (resource_id,)
        ).fetchone()
        if not row:
            return "?"
        try:
            return self.vault.unprotect(row["label_enc"]).decode("utf-8")
        except Exception:
            return "?"

    def resource_key_of(self, resource_id: int) -> str:
        row = self._require().execute(
            "SELECT key_enc FROM resource WHERE id=?", (resource_id,)
        ).fetchone()
        if not row:
            return ""
        try:
            return self.vault.unprotect(row["key_enc"]).decode("utf-8")
        except Exception:
            return ""

    def all_resources(self) -> list[tuple[int, str, str]]:
        rows = self._require().execute(
            "SELECT id,rtype,label_enc FROM resource"
        ).fetchall()
        out = []
        for r in rows:
            try:
                label = self.vault.unprotect(r["label_enc"]).decode("utf-8")
            except Exception:
                label = "?"
            out.append((int(r["id"]), r["rtype"], label))
        return out

    # ------------------------------------------------------------------
    # 账本
    # ------------------------------------------------------------------
    def ledger(self, action: str, detail: str, ts: int | None = None) -> None:
        # 立刻提交：账本是"用户能查到"的凭据，不能因为进程被强杀而丢
        db = self._require()
        db.execute(
            "INSERT INTO ledger(ts,action,detail) VALUES(?,?,?)",
            (ts or _now_ms(), action, detail),
        )
        db.commit()

    def ledger_quietly(
        self, action: str, detail: str, ts: int | None = None
    ) -> bool:
        """尽最大努力写一条账本；失败只记日志，不影响调用方已完成的工作。

        用在"数据已经提交成功，账本只是附加凭据"的位置（限流记录、purge 记录）。
        这里如果让异常冒出去，一次**成功的写入**会被一次账本写入失败判成失败：
        采集器少记一整批 stats.events，还会误加失败计数。数据比账本重要。
        """
        try:
            self.ledger(action, detail, ts=ts)
            return True
        except Exception as exc:
            # 只记类型名：异常消息里可能带数据库路径。
            log.debug("账本写入失败（%s），已忽略", type(exc).__name__)
            try:
                self._require().rollback()
            except Exception:
                pass
            return False

    def ledger_rows(self, limit: int = 200) -> list[sqlite3.Row]:
        return list(
            self._require()
            .execute("SELECT ts,action,detail FROM ledger ORDER BY id DESC LIMIT ?", (limit,))
            .fetchall()
        )

    def ledger_all(self) -> list[sqlite3.Row]:
        """全部账本，按写入顺序（老 → 新）。覆盖率要靠它拼出采集运行区间。"""
        return list(
            self._require()
            .execute("SELECT ts,action,detail FROM ledger ORDER BY id ASC")
            .fetchall()
        )

    # ------------------------------------------------------------------
    # 留存 / 清除
    # ------------------------------------------------------------------
    def purge(self, now_ms: int | None = None) -> dict:
        """按 TTL 删除原始事件与过期 episode，然后真正把空间还回去。"""
        db = self._require()
        now = now_ms or _now_ms()
        ev_cutoff = now - self.cfg.raw_ttl_days * 86_400_000
        ep_cutoff = now - self.cfg.episode_ttl_days * 86_400_000

        with db:
            ev_deleted = db.execute(
                "DELETE FROM event WHERE ts < ?", (ev_cutoff,)
            ).rowcount
            old_eps = [
                r["id"]
                for r in db.execute(
                    "SELECT id FROM episode WHERE started_at < ?", (ep_cutoff,)
                ).fetchall()
            ]
            if old_eps:
                qs = ",".join("?" * len(old_eps))
                db.execute(f"DELETE FROM working_set WHERE episode_id IN ({qs})", old_eps)
                db.execute(f"DELETE FROM episode WHERE id IN ({qs})", old_eps)
            # 失效的 open_loop（资源已被删）
            db.execute(
                "DELETE FROM open_loop WHERE resource_id NOT IN (SELECT id FROM resource)"
            )

        self._day_counts.clear()
        try:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("VACUUM")
        except sqlite3.Error:
            pass
        if ev_deleted:
            # 删除已经提交；账本写不进去不能再让 purge() 报失败。
            self.ledger_quietly("purged", f"删除 {ev_deleted} 条过期原始事件")
        return {"events_deleted": ev_deleted, "episodes_deleted": len(old_eps)}

    def wipe(self) -> None:
        """彻底清空（用户说"忘掉我"时调用）。删库重来。"""
        db = self._require()
        db.close()
        self._db = None
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.cfg.db_path) + suffix)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        self.open()

    # ------------------------------------------------------------------
    # 分析结果写入（episode / working_set / open_loop）
    # ------------------------------------------------------------------
    def replace_episodes(
        self, episodes: list[dict], working: list[tuple]
    ) -> list[int]:
        """整批重算 episode。

        working 里的第一个字段是 episodes 列表里的 **1-based 下标**，
        不假定 episode 表会从 1 开始分配 id（DELETE 之后 rowid 复用行为不可依赖）。
        """
        db = self._require()
        ids: list[int] = []
        with db:
            db.execute("DELETE FROM working_set")
            db.execute("DELETE FROM episode")
            for e in episodes:
                cur = db.execute(
                    "INSERT INTO episode(started_at,ended_at,trigger,fingerprint,"
                    "prep_enabled) VALUES(?,?,?,?,?)",
                    (
                        e["started_at"], e["ended_at"], e["trigger"],
                        json.dumps(e["fingerprint"], ensure_ascii=False),
                        int(e.get("prep_enabled", 0)),
                    ),
                )
                ids.append(int(cur.lastrowid))

            rows = []
            for item in working:
                ep_idx, rid, first_touch = item[0], item[1], item[2]
                use_count = item[3] if len(item) > 3 else 1
                dwell = item[4] if len(item) > 4 else 0
                if 1 <= ep_idx <= len(ids):
                    rows.append((ids[ep_idx - 1], rid, first_touch, use_count, dwell))
            if rows:
                db.executemany(
                    "INSERT OR REPLACE INTO working_set"
                    "(episode_id,resource_id,first_touch,use_count,dwell_ms)"
                    " VALUES(?,?,?,?,?)",
                    rows,
                )
        return ids

    def replace_open_loops(self, rows: list[tuple]) -> None:
        """rows: (resource_id, opened_at, weight)"""
        db = self._require()
        with db:
            db.execute("DELETE FROM open_loop")
            if rows:
                db.executemany(
                    "INSERT INTO open_loop(resource_id,opened_at,weight)"
                    " VALUES(?,?,?)",
                    rows,
                )

    def open_loops(self, limit: int = 20) -> list[tuple[int, str, int, float]]:
        rows = self._require().execute(
            "SELECT resource_id, opened_at, weight FROM open_loop"
            " ORDER BY weight DESC, opened_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            (int(r["resource_id"]), self.resource_label(int(r["resource_id"])),
             int(r["opened_at"]), float(r["weight"]))
            for r in rows
        ]

    def episodes(self) -> list[sqlite3.Row]:
        return list(
            self._require()
            .execute("SELECT * FROM episode ORDER BY started_at ASC")
            .fetchall()
        )

    def working_set_of(self, episode_id: int) -> dict[int, int]:
        """resource_id -> first_touch(ms)"""
        rows = self._require().execute(
            "SELECT resource_id, first_touch FROM working_set WHERE episode_id=?",
            (episode_id,),
        ).fetchall()
        return {int(r["resource_id"]): int(r["first_touch"]) for r in rows}
