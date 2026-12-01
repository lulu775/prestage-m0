# 交接文档

> 预置层（Pre-Stage Layer）· M0
> 版本 0.3.7 ｜ 166 个测试全绿 ｜ 交接日期 2026-12-01

**如果你只读三份**：这份 → `设计文档-v0.1.md`（为什么做）→ `analysis-spec.md`（数据出来怎么判）。
安全边界在哪看 `promises.md`。

---

## 1. 一句话说清这是什么

一个**只做准备、不做决定、不打扰**的系统级中间层的研究原型。

当前在 **M0**：只采集、只离线评估，**没有任何"准备"动作，没有 UI，没有执行权**。
M0 的全部目的，是回答一个问题——

> 人坐下来之后的"找东西"时间，到底有多长？够不够养活一个系统。

**这个问题还没有答案。** 已采 8 天（约 178 小时观察窗口）；主指标有 11 个样本
（中位 7 分钟），但 67.6% 的长会话没有 `file_open`，覆盖率只有 44.6%；
coldstart 已有 21 个窗口；启动预测刚修完过滤器，等 3–5 天。
先用 app 级看方向，再决定补什么信号。

---

## 2. 现在到哪一步了

| 阶段 | 状态 |
|---|---|
| 设计（M0 方案） | ✅ 冻结在 `设计文档-v0.1.md`（含附录 A 的实现偏差） |
| 采集层 | ✅ 7 个探针，166 个测试，长跑 2 万 tick 无泄漏 |
| 离线分析管线 | ✅ episode 切分 / 检索式预测 / recall@k |
| 主指标 | ✅ `metrics`：`time_to_first_file_open` + 95% CI + 覆盖率 + 决策门 |
| 代理指标 | ✅ `stability`：episode 单位的 app 级稳定时间 |
| 冷启动窗口 | ✅ `coldstart`：每次 unlock 后 10 分钟（A 方案，21 个窗口） |
| 启动预测 | ✅ `process_start` + `launches`；第一版过滤缺陷已修，19:03 重新采样 |
| 安全边界 | ✅ 按三桶定稿（`promises.md`） |
| 分析口径 | ✅ **已落成 `analysis-spec.md`**，实现与测试同步 |
| 存储故障 | ✅ 缺陷 A/B 已修：BUSY 不再误停机，批次会补写 |
| 开机自启 | ✅ 本机已装用户级任务计划 `PreStage M0`（登录后 30s，隐藏窗口，普通权限） |
| **真实数据** | ⚠️ **约 4,000 条事件**（7 天 TTL）；40 个 episode；coldstart 21 个窗口；process_start 0（过滤修复后 19:03 重新开始） |
| 执行层（L0/L1） | ❌ 按设计，**在数据出来之前不许写** |

---

## 3. 资产清单

```
<项目根>\                  ← git 仓库，唯一工作副本（旧副本 <旧副本> 已删除）
├── HANDOVER.md                 ← 本文件
├── README.md                   ← 怎么跑
├── analysis-spec.md            ← 分析口径定稿：跑数据前必读
├── CHANGELOG.md                ← v0.1 → v0.3.7 每一处修改的理由
├── promises.md                 ← 承诺表：不变量 / 护栏 / 非目标 / 可靠性
├── 设计文档-v0.1.md             ← 设计与论证（第 20 节是一页纸总结）
├── prestage\                   ← 26 个 .py（含 `__init__` / `__main__`）
├── tests\                      ← 166 个用例（含 metrics / stability / coldstart / processes / launches）
├── tools\                      ← 合成数据、出网冒烟、开机自启启动器/安装脚本
├── data\                       ← 运行时库 + 日志（不进 git；数据/日志都在项目内）
├── .prestage-state\            ← 存储失败标记（不进 git）
└── backup\                     ← Ollama 启动项 + v0.3.1 历史快照（不进 git）
```

**git 历史**（每个提交对应一次实质变更）：

```
本次   v0.3.7  process_start 只落候选 + 清 1.16 万噪声              164 → 166 测试
上次   v0.3.6  自包含：数据/日志/失败标记收进项目                 162 → 164 测试
       v0.3.5  启动预测：process_start 探针 + launches          147 → 162 测试
       v0.3.4  冷启动窗口 coldstart（A 方案）                     139 → 147 测试
       v0.3.3  代理指标 stability + coverage 修复                 132 → 139 测试
2bc41f9  v0.3.2  修缺陷 A/B + 主指标 metrics + analysis-spec     111 → 132 测试
dc8894d  v0.3.1  存储故障可见化 + 三桶承诺表                        106 → 111 测试
c43c44a  v0.3.0  第二轮自审，19 处缺陷修复                           84 → 106 测试
46c5bb6  v0.2.0  版本号 + 变更记录
4d8bb85  v0.2    修掉 M0 交付时列出的五个短板                        55 → 84 测试
e4af820  M0      采集层 + 离线回放 + 29 条安全测试
```

---

## 4. 怎么跑

```powershell
$py = "python"                        # 3.12+，无第三方依赖
$env:PYTHONPATH = "<项目根>"

& $py -m prestage doctor              # 自检（12 项，任一 critical 红就别跑）
& $py -m prestage run --minutes 30    # 采集
& $py -m prestage analyze             # 切 episode / 建工作集
& $py -m prestage replay              # recall@k（exit 0=过检查点，3=没过）
& $py -m prestage metrics             # 主指标 + 决策门（M0 的真正产出）
& $py -m prestage stability           # 代理指标：episode 单位稳定时间
& $py -m prestage coldstart           # A 方案：每次 unlock 后 10 分钟
& $py -m prestage coldstart --stable-s 30   # 只看 30s 阈值
& $py -m prestage launches            # 启动预测：占比 + 解锁后 top-k
& $py -m prestage report              # 人话报告
& $py -m prestage soak --ticks 20000  # 长跑验证
```

`coldstart` 现在有 **21 个窗口**（26 次 unlock，4 次重复跳过，1 个窗口不完整）：
30s 阈值中位数 **2.0s**（95% CI 0.0–12.1s），稳定前 0 切，稳定率 100%；
60s 阈值中位数 **7.0s**（95% CI 0.0–49.3s），稳定前 1 切，稳定率 95%。
早期 14 个窗口时的 11.1s / 75s 已经被这 21 个窗口取代：方向是 **app 级没有
分钟级摩擦**。

`stability`（episode 单位）作为对照：40 个 episode，34 个有前台，60s 中位数 3.8s
（95% CI 0.0–45.3s），4 个"阈值内未稳定"，稳定率 88%；判读与 coldstart 一致：
app 级看不出摩擦。

`launches` 的第一版在 12-01 19:00 修正：第一版把**所有**新进程都落库
（11-29 单日 4,117 条，顶满日上限并挤掉前台事件），已改为只落候选 GUI 启动，
并清掉 11,671 条噪声。现在 `process_start=0`，从 19:03 重新采样；
等 3–5 天再看用户主动占比 / 解锁后 top-3 / 启动→前台延迟。

实验期必须加这个开关（否则主指标被系统性抬高约 2.5s）：

```powershell
& $py -m prestage --recent-files-poll-s 1.0 run --minutes 30
```

### 本机已装的开机自启

任务计划 `PreStage M0`：当前用户登录 30 秒后，以隐藏窗口启动采集器；普通权限，
`IgnoreNew` 防重复。采集器崩溃时启动器自己重试（最多 3 次，60s 间隔；
Task Scheduler 的 `RestartOnFailure` 在本机实测不生效，所以不依赖它）。链路：
`任务计划 → wscript.exe → tools\start_prestage.vbs → tools\start_prestage.cmd → python -m prestage --data-dir "<项目根>\data" --recent-files-poll-s 1.0 run`。

```powershell
# 立即跑 / 移除（安装命令见 README 或 install_autostart.ps1）
powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1 -Start
powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1 -Remove
Stop-ScheduledTask -TaskName 'PreStage M0'      # 只停当前实例
```

日志：`<项目根>\data\collector.log`。
**手动 `run` 前先停任务**，否则会有两个采集器同时写库（BUSY 能兜住，但事件会重复）。

本机另外一件事：**Ollama 的开机自启已关闭**（Startup 里的 `Ollama.lnk` 改名成
`Ollama.lnk.disabled`，备份在 `<项目根>\backup\ollama-autostart-2026-11-20\Ollama.lnk`）。
它当前仍在运行，只是下次登录不会再自动起来。

数据在 `<项目根>\data\prestage.db`：单文件、DPAPI 加密、DACL 只给当前用户、7 天 TTL。
`data\`（库 + 日志）和 `.prestage-state\`（失败标记）都在项目里，都不进 git。
跑测试：`.\run_tests.ps1`（或 `python -m unittest discover -s tests -t .`）。

---

## 5. 这一版修掉的两处缺陷（原 §5）

两处都在交接时列过，现在有测试守着。

### 缺陷 A：`store.add_events` 提交之后还能抛 —— 已修

事件提交成功后写 "throttled" 账本；`ledger()` 一旦因 BUSY 抛异常，一次**成功的写入**
会被 `_flush` 判成失败（`stats.events` 少记整批、`_fail_streak += 1`，可能把健康采集器
推到停机）。现在账本走 `ledger_quietly()`：失败只记 debug、回滚残留事务，不影响返回值。
证据：`test_ledger_failure_does_not_fail_committed_write`、
`test_throttle_ledger_failure_is_not_a_store_failure`。

### 缺陷 B：`_flush` 没按错误码分流 —— 已修

现在按 `sqlite_errorcode & 0xFF` 分三类：

| 错误码 | 含义 | 处置 |
|---|---|---|
| `5 / 6` | BUSY / LOCKED（别的连接持锁） | **不算故障**：不计停机 streak，批次留在 `_pending`（上限 4096），`2s → 4s → … → 30s` 退避后补写；`stats.busy_errors` 单列 |
| `8 / 13` | READONLY / FULL | **第一次就停机**，标记文件记 `failures=1`，不再空刷 4 条日志 |
| 其它 | IO 错误 / 未知 | 原策略：`1s → 60s` 退避，连续 5 次停机 |

证据：`test_busy_is_not_counted_as_failure_and_keeps_batch`、
`test_busy_batch_is_written_after_lock_released`、`test_locked_is_treated_like_busy`、
`test_readonly_halts_immediately`、`test_disk_full_halts_immediately`、
`test_real_sqlite_busy_is_recovered`（真拿一把写锁，不是 mock）。

### 剩下的风险（不是缺陷，是边界）

1. **BUSY 永久持锁**：采集器不会停机，也不会丢批次，但 `_pending` 有 4096 条上限；
   真锁死很久时会开始丢新事件（计入 `dropped`）。日志是 debug 级，正常看不到。
2. **主指标口径窄**：只覆盖"时长 ≥ 30s 且有 file_open"的会话。深度专注、继续工作、
   纯浏览都被单列，不能外推（`analysis-spec.md` §4）。
3. **coverage 依赖账本配对**：清账本 / 强杀会让覆盖率偏低。强杀时按"本轮最后一次
   事件"截断，最多低估 10 分钟，不会把关机过夜算成运行。
4. **只读注入 / cap 投影还没在真机验**：kill 重启已经验过（强杀后 60s 自动拉起）；
   只读目录注入和 24h 事件量投影还没做。
5. **`file_open` 信号在这台机器上几乎是空的**：7 天 TTL 内 85 条，且多是 zip /
   截图 / 文件夹；11 个 episode 进主指标，中位数 421s，但 67.6% 的长会话没有
   `file_open`，覆盖率只有 44.6%——这个 7 分钟不能直接外推。coldstart 的 21 个
   窗口反而更干净：30s 中位 2.0s，60s 7.0s，方向是"没有分钟级摩擦"。
6. **启动预测的第一版刷爆过日上限**：11-29 单日 4,117 条 `process_start`，只有
   108 条可见/前台、94 条用户 shell 启动，99% 是后台子进程；已改为只落候选，
   并清掉 11,671 条噪声。11-29 可能有一部分前台事件被截断（`throttled` 账本），
   那天的 coldstart / 前台切换只能当残缺样本。新的启动样本从 19:03 重新开始。
7. **数据现在在仓库目录内**：`data/` 不进 git，但整目录备份 / 同步会带走加密库；
   同用户代码仍能解密（NONGOAL-01）。这是"自包含"的代价。

---

## 6. 分析口径（定稿在 `analysis-spec.md`）

这里只留摘要，细节以 `analysis-spec.md` 为准。

### 主指标

```
time_to_first_file_open = min(first_touch of file 资源) − episode.started_at
```

**不用 pre-focus。** `ForegroundSensor` 只在切换时发事件：一个人专注写 40 分钟，
事件表里只有一条记录 → 被 15 分钟 gap 切成空 episode → 记成"未收敛"。
**人越专注，越会被统计成"一直没收敛"，方向是反的。** 这条留给 M1。

### 三个必须写死的偏差

1. **分辨率 = `recent_files_poll_s`**：事件时间戳是轮询时刻。实验期设 1.0
   （默认 5.0 → 中位数抬高约 2.5s，在 10s 阈值上是 25%）。
2. **"没有 file_open" 不是随机缺失**：包含"继续已有工作"（L1 的目标人群）和
   "纯浏览/聊天"。结论只能写成"冷启动 / 需要重新打开文档的会话"，不能外推到全体。
3. **它是"到第一次打开文档的时间"，不是"搜索时间"**。方向保守：小 → 确实没价值；
   大 → 只能说"存在 X 秒的文档获取延迟"，**不能说"可省 X 秒"**。

### 分母与排除（全部单列，不许静默跳过）

```
分母 = 时长 ≥ 30s 且 有 file_open 且 非右删失 的 episode
单列：时长 < 30s
单列：时长 ≥ 30s 但无 file_open（并报 no_file / (measured + no_file)）
单列：右删失（最后一个 episode 没有 lock）
单列：coverage（运行 − 锁屏 / 窗口）
```

**coverage 不要减 idle**——idle 既可能是离开也可能是在读。

### 决策门

| 中位数 | 结论 |
|---|---|
| < 10s | 不做执行层，recall 再高也不做 |
| 10–30s | 只做候选提示，不做自动执行 |
| > 30s | 值得进 M1 |

**报 95% bootstrap CI（2000 次，种子 20261120）。CI 跨过阈值 → 写"数据不足"，
不写"接近不做"。** 有效样本 < 10 也写"数据不足"。

---

## 7. 下一步的正确顺序

```
1. 30 分钟 pilot（在目标机器上，用 --recent-files-poll-s 1.0）：
   ├─ 正常跑，确认 event_count 在涨、doctor 干净、退出码 0
   ├─ 只读注入：data_dir 指向拒绝写的位置 → 退出码 5、`.prestage-state/` 标记出现
   ├─ BUSY 注入：另开连接持写锁 30 秒 → 不误停（这一条验的就是缺陷 B）
   ├─ kill 重启：两段 collector_started/stopped、计数继承、metrics 的 coverage 能算出两段
   └─ cap 投影：24h 事件量 > 80% 上限就先调 max_events_per_day
2. 跑三天（任务计划，用户级，不要管理员）：
   & $py -m prestage --recent-files-poll-s 1.0 run --minutes 0
3. analyze → metrics + replay，两个检查点一起看
4. 两个都过 → 进 M1；任一不过 → 先分析"特征不够"还是"行为不可预测"（看新颖率）
```

**三天只够粗判**：15–24 个 episode，中位数贴边就是贴边。要分层（工作日/周末、
冷启动/继续工作）至少两周。

---

## 8. 不要做的事

- **不要再做一轮安全自审。** 安全层的终止条件是"漏洞不在承诺范围内"，
  不是"找不到漏洞了"。见 `promises.md`。第四轮只会增加复杂度和误报。
- **不要在跑数据前改 schema。** 改了之后所有现有库都打不开（提示语还教你删库）。
- **不要用 pre-focus。** 见 §6 和 `analysis-spec.md` §2。
- **不要先写执行层。** L0/L1 的前提是 §6 的那个数字。
- **不要在看到数字之后改口径。** 要改就改 `analysis-spec.md` 的版本号，并说明为什么。

---

## 9. 几个关键决策，别推翻重来

| 决策 | 理由 |
|---|---|
| 预测用检索（kNN），不用生成模型 | 可解释 > 准确 5 个点；且伪造的系统没法跟用户解释 |
| 冷启动靠 `open_loops` 而不是统计 | 它不依赖历史频率，第 0 天就能工作 |
| "准备 = 期权"框架 | 它推出来的"L0/L1 不需要效用模型"省掉了 80% 决策层代码 |
| 分级 L0–L3 是权利金定价，不是功能划分 | 决定"能多激进"的是猜错的代价，不是能力 |
| 触发靠情境，不靠时钟 | 开机时间方差 ±40 分钟，且决定行为的是日历和未闭合循环 |
| 图省事不做 COM，手写 MS-SHLLINK | 常驻进程里 COM 是引用计数和线程套间的噩梦；实测 393 个快捷方式解析出 122 个真路径 |
| 安全只做到"不防同用户恶意代码" | 同权限下 Python 层防不住；要做到就得换架构（AppContainer / 低权限账户 / IPC） |
| 存储按 SQLite 错误码分流，而不是一视同仁 | BUSY 是"别人在写"，磁盘满是"写不进去"，两种事不该走同一条停机策略 |

---

## 10. 一句话交给下一位

M0 的价值不是它做了什么，是它**能多便宜地告诉你这条路通不通**。

代码、口径、决策门都齐了；7 天 TTL 内约 4,000 条事件、21 个冷启动窗口。
数据指向的方向是：**app 级没有分钟级摩擦**——30s 定义下中位 2 秒就稳定，
60s 定义下 7 秒；稳定率 100% / 95%。主指标有 11 个样本、中位 7 分钟，但
67.6% 的长会话根本没有 `file_open`，这个数不能当作"人找东西要 7 分钟"。

启动预测的第一版刷爆过日上限（11-29 单日 4,117 条 process_start），已经修成
只落候选 GUI 启动，并清掉 1.16 万条噪声；从 19:03 重新采。先等 3–5 天，看用户
主动占比、解锁后 top-3、启动→前台延迟这三个数。现在缺的不是第 167 个测试，
是启动预测的干净样本——赢不过"最常启动"基线，就收。
