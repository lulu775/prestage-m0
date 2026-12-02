"""命令行入口。

用法：
    python -m prestage doctor
    python -m prestage run --minutes 30
    python -m prestage analyze
    python -m prestage replay
    python -m prestage report
    python -m prestage purge
    python -m prestage wipe

所有写入路径都在 --data-dir 下（默认 <项目根>/data）。
出网守卫在 main() 里无条件安装——没有"关掉它"的开关。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import (
    coldstart,
    doctor,
    episode,
    launches,
    logsafe,
    metrics,
    netguard,
    openloops,
    recovery,
    replay,
    soak,
    stability,
)
from . import __version__
from .collector import Collector
from .config import Config
from .crypto import make_vault
from .store import Store


def _setup_console() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _make_cfg(args) -> Config:
    extra = {}
    # 实验期必须把最近文件轮询压到 1s：默认 5s 会把主指标中位数抬高约 2.5s，
    # 在 10s 的决策门上就是 25% 的系统性偏差（analysis-spec.md §3）。
    poll = getattr(args, "recent_files_poll_s", None)
    if poll is not None:
        extra["recent_files_poll_s"] = poll
    # 新采集面：只有显式打开才采（默认关），免得"随手跑一下"就把
    # 对话框历史里的文件路径收进来。
    if getattr(args, "enable_comdlg_files", False):
        extra["enable_comdlg_files"] = True
    cfg = Config(
        data_dir=Path(args.data_dir).expanduser() if args.data_dir else
        Config().data_dir,
        encrypt=not args.insecure,
        harden_acl=not getattr(args, "no_acl", False),
        verbose=getattr(args, "verbose", False),
        **extra,
    )
    return cfg


def _open(args) -> tuple[Config, Store]:
    cfg = _make_cfg(args)
    if cfg.encrypt:
        vault = make_vault(True)          # 拿不到 DPAPI 会直接抛，fail closed
    else:
        vault = make_vault(False)
    store = Store(cfg, vault).open()
    return cfg, store


# --------------------------------------------------------------------------
def cmd_doctor(args) -> int:
    cfg = _make_cfg(args)
    store = None
    open_error = None
    try:
        # 自检本身必须在"库打不开"时也能跑：DPAPI 不可用 / schema 不兼容时，
        # 先 _open 再检查会让 doctor 在报出原因之前就异常退出。
        try:
            store = Store(cfg, make_vault(cfg.encrypt)).open()
        except Exception as exc:
            open_error = f"{type(exc).__name__}: {logsafe.redact(str(exc))}"
        checks = doctor.run(cfg, store)
        if open_error:
            # 库打不开本身就必须是一条 critical 结论；否则 doctor 会在
            # "跳过所有库内检查"之后报"全部正常"，这是最危险的假阴性。
            checks.insert(0, doctor.Check(
                "存储可打开", False, open_error, critical=True
            ))
        print(doctor.format_checks(checks))
        if not doctor.all_ok(checks):
            print("存在必须修的问题。")
            return 2
        return 0
    finally:
        if store is not None:
            store.close()


def cmd_run(args) -> int:
    cfg, store = _open(args)
    try:
        if store.is_insecure() and args.insecure:
            print("⚠️  明文模式：库里没有任何加密。仅用于调试。", file=sys.stderr)
        col = Collector(cfg, store)
        minutes = args.minutes
        print(f"采集开始：{minutes} 分钟，数据目录 {cfg.data_dir}")
        stats = col.run(duration_s=minutes * 60 if minutes else None)
        line = (
            f"采集结束：ticks={stats.ticks} events={stats.events} "
            f"dropped={stats.dropped} errors={stats.errors} "
            f"store_errors={stats.store_errors}"
        )
        if stats.busy_errors:
            # BUSY 是"别的连接持锁"，不是故障：批次已经补写了，单独说清楚，
            # 免得用户把 busy=3 当成三次数据丢失。
            line += f" busy={stats.busy_errors}（持锁重试，批次已补写）"
        print(line)
        if stats.per_sensor:
            for name, n in sorted(stats.per_sensor.items()):
                print(f"  {name:<14} {n}")
        if stats.halted:
            # 非零退出：脚本/计划任务能立刻发现"跑完了但一条没写进去"。
            print(f"❌ 采集已停止：{stats.halt_reason}", file=sys.stderr)
            print(f"   停机标记：{recovery.mark_path(cfg)}", file=sys.stderr)
            print("   处理磁盘/权限问题后重新启动；旧标记会在下次干净运行时清除。",
                  file=sys.stderr)
            return 5
        return 0
    finally:
        store.close()


def cmd_analyze(args) -> int:
    cfg, store = _open(args)
    try:
        events = list(store.iter_events())
        if not events:
            print("库里没有事件。先跑 `run`。")
            return 1
        eps, working = episode.build(
            events, cfg, lambda rtype, raw: store.upsert_resource(rtype, raw)
        )
        ids = store.replace_episodes(eps, working)
        loops = openloops.rebuild(store)
        print(
            f"分析完成：{len(events)} 条事件 → {len(ids)} 个 episode，"
            f"{len(working)} 条工作集，{loops} 条未闭合循环"
        )
        return 0
    finally:
        store.close()


def cmd_replay(args) -> int:
    cfg, store = _open(args)
    try:
        res = replay.evaluate(store)
        if args.json:
            print(json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
        else:
            print(replay.format_report(res))
        return 0 if res.passed else 3
    finally:
        store.close()


def cmd_metrics(args) -> int:
    cfg, store = _open(args)
    try:
        res = metrics.evaluate(store, bootstrap_iters=args.bootstrap)
        if args.json:
            print(json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
        else:
            print(metrics.format_report(res))
        return 0
    finally:
        store.close()


def cmd_sensitivity(args) -> int:
    cfg, store = _open(args)
    try:
        events = list(store.iter_events())
        if not events:
            print("库里没有事件。先跑 `run`。")
            return 1
        gaps = (
            tuple(int(g) for g in str(args.gaps).split(",") if g.strip())
            if args.gaps else (2, 5, 10, 15, 30, 60, 120)
        )
        rows = metrics.sensitivity(events, cfg, gaps)
        if args.json:
            print(json.dumps(
                [r.as_dict() for r in rows], ensure_ascii=False, indent=2
            ))
        else:
            print(metrics.format_sensitivity(rows))
        return 0
    finally:
        store.close()


def cmd_stability(args) -> int:
    cfg, store = _open(args)
    try:
        res = stability.evaluate(
            store, stable_s=args.stable_s, bootstrap_iters=args.bootstrap
        )
        if args.json:
            print(json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
        else:
            print(stability.format_report(res))
        return 0
    finally:
        store.close()


def cmd_coldstart(args) -> int:
    cfg, store = _open(args)
    try:
        thresholds = args.stable_s or [30.0, 60.0]
        results = {
            s: coldstart.evaluate(
                store,
                stable_s=s,
                window_s=args.window_min * 60,
                min_gap_s=args.min_gap_min * 60,
                bootstrap_iters=args.bootstrap,
            )
            for s in thresholds
        }
        if args.json:
            print(json.dumps(
                {
                    "window_min": args.window_min,
                    "min_gap_min": args.min_gap_min,
                    "results": {str(k): v.as_dict() for k, v in results.items()},
                },
                ensure_ascii=False,
                indent=2,
            ))
        else:
            blocks = [coldstart.format_report(r) for r in results.values()]
            print("\n\n".join(blocks))
        return 0
    finally:
        store.close()


def cmd_launches(args) -> int:
    cfg, store = _open(args)
    try:
        res = launches.evaluate(
            store,
            horizon_s=args.horizon_min * 60,
            match_s=args.match_s,
        )
        if args.json:
            print(json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
        else:
            print(launches.format_report(res))
        return 0
    finally:
        store.close()


def cmd_report(args) -> int:
    cfg, store = _open(args)
    try:
        print(f"数据目录  {cfg.data_dir}")
        print(f"事件总量  {store.event_count()} 条"
              f"（留存 {cfg.raw_ttl_days} 天）")
        print(f"加密      {store.meta('vault')}"
              f"{'  ⚠️ 明文' if store.is_insecure() else ''}")
        print()

        loops = store.open_loops(limit=args.limit)
        print(f"─ 未闭合的循环（近似）{len(loops)} 条 ─")
        for _rid, label, ts, weight in loops:
            when = time.strftime("%m-%d %H:%M", time.localtime(ts / 1000))
            print(f"  {weight:5.2f}  {when}  {label}")
        if not loops:
            print("  （空）")
        print()

        print("─ 账本（最近 15 条）─")
        for row in store.ledger_rows(15):
            when = time.strftime("%m-%d %H:%M:%S", time.localtime(row["ts"] / 1000))
            print(f"  {when}  {row['action']:<16} {row['detail']}")
        print()
        print("─ 说明 ─")
        print("  报告只显示短标签，不显示完整路径（路径在库里，加密的）。")
        return 0
    finally:
        store.close()


def cmd_soak(args) -> int:
    cfg, store = _open(args)
    try:
        report = soak.run(store, ticks=args.ticks, purge_every=args.purge_every)
        print(soak.format_report(report))
        return 0 if report.passed else 4
    finally:
        store.close()


def cmd_purge(args) -> int:
    cfg, store = _open(args)
    try:
        result = store.purge()
        print(
            f"清除完成：事件 -{result['events_deleted']}，"
            f"episode -{result['episodes_deleted']}"
        )
        return 0
    finally:
        store.close()


def cmd_wipe(args) -> int:
    cfg, store = _open(args)
    try:
        store.wipe()
        print(f"已清空：{cfg.db_path}")
        return 0
    finally:
        store.close()


def cmd_export(args) -> int:
    cfg, store = _open(args)
    try:
        print("⚠️  导出内容含解密后的资源标签（明文），不要放进共享目录或云同步盘。",
              file=sys.stderr)
        out = {
            "exported_at": int(time.time() * 1000),
            "episodes": len(store.episodes()),
            "resources": [
                {"id": rid, "type": rtype, "label": label}
                for rid, rtype, label in store.all_resources()
            ],
            "open_loops": [
                {"label": label, "weight": w}
                for _rid, label, _ts, w in store.open_loops(limit=200)
            ],
        }
        text = json.dumps(out, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"已导出到 {args.out}")
        else:
            print(text)
        return 0
    finally:
        store.close()


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="prestage", description="预置层 M0：只采集、不打扰"
    )
    p.add_argument("--data-dir", default=None, help="数据目录")
    p.add_argument("--insecure", action="store_true", help="关闭加密（仅调试）")
    p.add_argument("--no-acl", action="store_true",
                   help="不做目录权限收紧（只在非 NTFS 卷上才该用）")
    p.add_argument("--verbose", action="store_true")
    p.add_argument(
        "--recent-files-poll-s", type=float, default=None,
        help="最近文件轮询间隔（秒）。实验期建议 1.0；默认 5.0 会抬高主指标约 2.5s",
    )
    p.add_argument(
        "--enable-comdlg-files", action="store_true",
        help="额外采集'打开/保存'对话框历史（ComDlg32）。默认关；这是一片新采集面",
    )
    p.add_argument("--version", action="version",
                   version=f"prestage {__version__}")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("doctor", help="自检")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("run", help="采集")
    sp.add_argument("--minutes", type=float, default=0, help="0 = 一直跑")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("analyze", help="切 episode / 建工作集 / 重建 open loops")
    sp.set_defaults(func=cmd_analyze)

    sp = sub.add_parser("replay", help="离线回放评估")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_replay)

    sp = sub.add_parser("metrics", help="主指标 time_to_first_file_open（决策门）")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--bootstrap", type=int, default=2_000,
                    help="bootstrap 重采样次数（0 = 关掉，退回点估计）")
    sp.set_defaults(func=cmd_metrics)

    sp = sub.add_parser(
        "sensitivity",
        help="主指标对 idle_gap_min 的敏感性（单点值不能引用，只能引区间）",
    )
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--gaps", default=None,
                    help="逗号分隔的 gap 分钟数，默认 2,5,10,15,30,60,120")
    sp.set_defaults(func=cmd_sensitivity)

    sp = sub.add_parser(
        "stability", help="上下文稳定时间（代理指标，不依赖 file_open）"
    )
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--stable-s", type=float, default=60.0,
                    help="连续停留多久算稳定（默认 60s）")
    sp.add_argument("--bootstrap", type=int, default=2_000,
                    help="bootstrap 重采样次数（0 = 关掉）")
    sp.set_defaults(func=cmd_stability)

    sp = sub.add_parser(
        "coldstart", help="冷启动窗口：每次 unlock 后 N 分钟（A 方案）"
    )
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--window-min", type=float, default=10.0,
                    help="每次 unlock 后看多久（默认 10 分钟）")
    sp.add_argument("--min-gap-min", type=float, default=5.0,
                    help="两次 unlock 少于这个间隔视为重复（默认 5 分钟）")
    sp.add_argument("--stable-s", type=float, action="append", default=None,
                    help="连续停留多久算稳定；可重复，默认 30 和 60")
    sp.add_argument("--bootstrap", type=int, default=2_000,
                    help="bootstrap 重采样次数（0 = 关掉）")
    sp.set_defaults(func=cmd_coldstart)

    sp = sub.add_parser(
        "launches", help="启动预测：用户主动启动占比 + 解锁后 top-k"
    )
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--horizon-min", type=float, default=5.0,
                    help="解锁后看多久（默认 5 分钟）")
    sp.add_argument("--match-s", type=float, default=10.0,
                    help="启动后多久内出现同名前台，算用户主动启动")
    sp.set_defaults(func=cmd_launches)

    sp = sub.add_parser("report", help="可读报告")
    sp.add_argument("--limit", type=int, default=12)
    sp.set_defaults(func=cmd_report)

    sp = sub.add_parser("purge", help="按 TTL 清除")
    sp.set_defaults(func=cmd_purge)

    sp = sub.add_parser("soak", help="长跑验证（句柄/内存/线程）")
    sp.add_argument("--ticks", type=int, default=20_000)
    sp.add_argument("--purge-every", type=int, default=2_000)
    sp.set_defaults(func=cmd_soak)

    sp = sub.add_parser("wipe", help="彻底清空")
    sp.set_defaults(func=cmd_wipe)

    sp = sub.add_parser("export", help="导出派生数据")
    sp.add_argument("--out", default=None)
    sp.set_defaults(func=cmd_export)

    return p


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    # 先装守卫，再做任何可能触发网络的事
    netguard.install()
    args = build_parser().parse_args(argv)
    logsafe.setup(verbose=getattr(args, "verbose", False))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except Exception as exc:
        # 异常消息里可能带路径，出去之前必须脱敏；用 str 而不是 repr，
        # 免得输出变成 SecurityViolation("...") 这种套娃。
        print(
            f"错误：{type(exc).__name__}: {logsafe.redact(str(exc))}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
