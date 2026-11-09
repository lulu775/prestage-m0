"""合成数据集：只用来验证管线，不用来证明结论。

真实数字要等两周真采集。这里造一份"行为有规律、但带噪声"的数据，
目的是：
  1. 把 episode → 指纹 → 检索 → recall 这条链路跑通
  2. 验证"规律越强，recall 越高"这个方向是对的
  3. 给测试提供一个可重复的固定输入

⚠️ 合成数据上跑出来的 recall 没有任何现实意义，别拿它当依据。
"""

from __future__ import annotations

import random
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from prestage.config import Config          # noqa: E402
from prestage.crypto import make_vault      # noqa: E402
from prestage.store import RawEvent, Store  # noqa: E402

VSCODE = r"C:\Program Files\Microsoft VS Code\Code.exe"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
EXPLORER = r"C:\Windows\explorer.exe"
TERMINAL = r"C:\Windows\System32\WindowsTerminal.exe"
OUTLOOK = r"C:\Program Files\Microsoft Office\root\Office16\OUTLOOK.EXE"
BILI = r"C:\Program Files\Bilibili\bilibili.exe"
STEAM = r"C:\Program Files (x86)\Steam\steam.exe"

WORK_A = {
    "apps": [VSCODE, CHROME, EXPLORER],
    "files": ["设计文档-v0.1.md", "store.py", "predict.py", "schema.sql"],
    "net": "net:office",
}
WORK_B = {
    "apps": [CHROME, TERMINAL, OUTLOOK],
    "files": ["周报.xlsx", "评审记录.md"],
    "net": "net:office",
}
NIGHT = {
    "apps": [VSCODE, CHROME],
    "files": ["predict.py", "episode.py"],
    "net": "net:home",
}
WEEKEND = {
    "apps": [BILI, STEAM, CHROME],
    "files": [],
    "net": "net:home",
}

NOVEL_FILES = ["临时笔记.md", "会议纪要.docx", "budget-2026.xlsx", "debug.log"]


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _sitting(
    start: datetime, routine: dict, rng: random.Random, novelty: bool
) -> list[RawEvent]:
    evs: list[RawEvent] = []
    t = start

    evs.append(RawEvent(_ms(t), "unlock", {"trigger": "state"}))
    evs.append(RawEvent(_ms(t), "network_change", {"net": routine["net"]}))
    t += timedelta(seconds=rng.randint(2, 8))

    # 开场：先开主应用，再依次打开当天的文件，中间夹杂浏览器
    apps = list(routine["apps"])
    files = list(routine["files"])
    if novelty and files:
        files[rng.randrange(len(files))] = rng.choice(NOVEL_FILES)

    plan: list[tuple[str, str]] = []
    if apps:
        plan.append(("app", apps[0]))
    for f in files[:3]:
        plan.append(("file", f))
    if len(apps) > 1:
        plan.append(("app", apps[1]))
    for f in files[3:]:
        plan.append(("file", f))
    for a in apps[2:]:
        plan.append(("app", a))
    if len(plan) > 2:
        tail = plan[1:]
        rng.shuffle(tail)
        plan = [plan[0]] + tail

    for kind, value in plan:
        t += timedelta(seconds=rng.randint(15, 240))
        if kind == "app":
            evs.append(RawEvent(_ms(t), "foreground",
                                {"app": value, "dwell_ms": rng.randint(60_000, 900_000)}))
        else:
            evs.append(RawEvent(_ms(t), "file_open", {"name": value}))

    t += timedelta(seconds=rng.randint(60, 600))
    evs.append(RawEvent(_ms(t), "lock", {"trigger": "state"}))
    return evs


def generate(days: int = 21, seed: int = 7, novelty_rate: float = 0.2) -> list[RawEvent]:
    rng = random.Random(seed)
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    events: list[RawEvent] = []

    for d in range(days, 0, -1):
        day = today - timedelta(days=d)
        weekday = day.weekday() < 5

        if weekday:
            sits = [(9, rng.randint(0, 35)), (14, rng.randint(0, 30))]
            if rng.random() < 0.25:
                sits.append((20, rng.randint(0, 60)))
            routines = [WORK_A, WORK_B, NIGHT][: len(sits)]
        else:
            sits = [(10, rng.randint(0, 90))]
            routines = [WEEKEND]

        for (hour, jitter), routine in zip(sits, routines):
            start = day.replace(hour=hour) + timedelta(minutes=jitter)
            events.extend(
                _sitting(start, routine, rng, novelty=rng.random() < novelty_rate)
            )

    events.sort(key=lambda e: e.ts)
    return events


def write_to_store(events: list[RawEvent], data_dir: Path) -> int:
    cfg = Config(data_dir=data_dir, max_events_per_day=20_000)
    with Store(cfg, make_vault(True)) as store:
        inserted, dropped = store.add_events(events)
        store.ledger("synthetic", f"写入 {inserted} 条合成事件")
    return inserted


def main(argv: list[str]) -> int:
    data_dir = Path(argv[1]) if len(argv) > 1 else Path("./.prestage-synth")
    days = int(argv[2]) if len(argv) > 2 else 21
    events = generate(days=days)
    n = write_to_store(events, data_dir)
    print(f"合成数据：{len(events)} 条事件（去重后写入 {n}），目录 {data_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
