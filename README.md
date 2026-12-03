# 预置层 · M0

> 一个只做准备、不做决定、不打扰的系统级中间层。
> **当前是 M0：只采集、只评估，不做任何准备动作。**（实现版本 v0.3.11）

设计文档：[设计文档-v0.1.md](设计文档-v0.1.md)
分析口径：[analysis-spec.md](analysis-spec.md)
本目录是它的第一版实现，目标是回答两个问题：

> **top-10 工作集命中率到底是多少？**（`replay`）
> **人坐下来之后，找东西的时间到底有多长？**（`metrics`）

如果主指标因为 `file_open` 采不到而无法计算，用 `stability`（episode 单位）和
`coldstart`（每次 unlock 后 10 分钟，A 方案）回答更粗的代理问题：
**app 级有没有明显的上下文抖动？**

启动预测单独看 `launches`：`process_start` 采到的是"启动了哪个程序"，
不是"切到了哪个窗口"。采集层只落**候选 GUI 启动**（用户 shell / 可见窗口 /
启动时前台），后台子进程不落库。

任何一个不到线，整个方向就该停。所以 M0 里没有执行层、没有 UI、没有"AI 助手"，
只有采集器 + 离线评估 + 一套安全测试。

---

## 快速开始

```powershell
# 不写死某一台机器的路径：优先用 PATH 里的 python，找不到再显式指定
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = "C:\Path\To\python.exe" }
$env:PYTHONPATH = (Get-Location).Path

# 1. 先自检（加密、ACL、出网护栏、权限、留存是否都就位）
& $py -m prestage doctor

# 2. 采集（分钟数；0 = 一直跑，Ctrl+C 停）
& $py -m prestage run --minutes 30

# 3. 切 episode / 建工作集 / 重建未闭合循环
& $py -m prestage analyze

# 4. 离线回放：算 recall@k / precision@k / 新颖率
& $py -m prestage replay

# 5. 主指标：time_to_first_file_open + 95% CI + 决策门（M0 的真正产出）
& $py -m prestage metrics
#    机器可读：& $py -m prestage metrics --json
#    敏感性：  & $py -m prestage sensitivity（换切分参数，结论稳不稳）

# 6. 代理指标：上下文稳定时间（不依赖 file_open）
& $py -m prestage stability
#    换阈值：& $py -m prestage stability --stable-s 30

# 7. 冷启动窗口：每次 unlock 后 10 分钟（A 方案）
& $py -m prestage coldstart
#    默认同时报 30s / 60s 两个阈值

# 8. 启动预测：process_start 占比 + 解锁后 top-k
& $py -m prestage launches

# 9. 人话报告（未闭合循环 + 账本）
& $py -m prestage report

# 10. 长跑验证：用合成时钟把 2 万 tick 压进半分钟
& $py -m prestage soak --ticks 20000

# 11. 按 TTL 清除；或彻底清空
& $py -m prestage purge
& $py -m prestage wipe
```

数据默认在 `<项目根>\data\prestage.db`，单文件、可删。
`data/` 放库和日志，`.prestage-state/` 放失败标记；两者都在项目里，都不进 git。
载荷用 DPAPI 加密：**跨用户、跨机器拿到的只是密文；以你身份运行的进程可以解密**。
目录与文件的 ACL 只给当前用户——它防的是其他用户，不防同用户代码。

> **跑实验数据时**：加 `--recent-files-poll-s 1.0`（默认 5.0 会把主指标中位数
> 抬高约 2.5s，在 10s 决策门上是 25% 的偏差）。口径见 [analysis-spec.md](analysis-spec.md)。

### 开机自启（用户级任务计划）

本机已装任务计划 `PreStage M0`：当前用户登录 30 秒后，以隐藏窗口启动采集器。
普通权限、不需要管理员；`IgnoreNew` 防止重复启动。采集器崩溃时由启动器自己重试
（最多 3 次，60s 间隔）；正常结束、存储停机（exit 5）、Ctrl+C（130）不重试。

```powershell
# 安装 / 重装（换机器、或 Python 路径变了之后跑一次）
powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1
# 立即启动一次（不等下次登录）
powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1 -Start
# 移除
powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1 -Remove
```

日志：`<项目根>\data\collector.log`。
链路：`任务计划 → wscript.exe → start_prestage.vbs → start_prestage.cmd → python -m prestage --recent-files-poll-s 1.0 run`。

**同一时间只跑一个采集器**：任务已经用 `IgnoreNew` 防重复；要手动 `run` 之前先停任务
（`Stop-ScheduledTask -TaskName 'PreStage M0'`）。

### 跑测试

```powershell
.\run_tests.ps1
```

当前 177 个用例全部通过（v0.3.11）。`soak` 只验证链路与资源曲线，不证明预测结论；
`metrics` / `stability` / `coldstart` 的测试用合成数据，只验证口径，不证明任何现实数字。

---

## 为什么 M0 没有"准备"功能

因为准备动作一旦写出来，人就会开始为它找理由。
而这个项目最可能的死法不是"做不出来"，是**做了半年才发现命中率不够**。

所以第一版故意只做最便宜的那两步：

```
采集 → 切分 → 检索 → recall@10        （猜得到吗）
                 └→ 主指标 + 决策门     （值得猜吗）
```

`replay` 的退出码就是第一个结论：`0` 通过，`3` 未通过，可以接进 CI。
`metrics` 的第二个结论在 `verdict.code` 里：`stop` / `candidates` / `m1` / `insufficient`；
它不返回非零，因为"数据不足"不是失败，是"还没到能下结论的时候"。
两扇门都过，才允许写执行层。

---

## 目录结构

```
prestage/
  config.py      配置 + 硬上限（超限直接拒绝，不是警告）
  sanitize.py    归一化 / 脱敏 / 排除判断
  crypto.py      DPAPI 加密，fail closed
  acl.py         DACL 收紧：数据目录只给当前用户
  logsafe.py     日志/异常脱敏（路径、URL、长哈希）
  store.py       SQLite：加密载荷、ACL、TTL、secure_delete、体量上限
  win32api.py    ★ 所有 ctypes 调用只在这里
  lnk.py         手写 MS-SHLLINK 解析（拿完整路径）
  sensors.py     八个探针：前台 / 会话 / 空闲 / 网络 / 最近文件 / 对话框历史 / 剪贴板类型 / 进程启动
  collector.py   采集循环（哑管道，带自动 purge）
  soak.py        长跑验证（句柄 / 内存 / 线程 / 库体积）
  episode.py     episode 切分 + 情境指纹
  openloops.py   未闭合的循环（冷启动靠它）
  predict.py     检索式预测（kNN + 核加权投票）
  replay.py      离线评估（recall@k / 新颖率）
  metrics.py     主指标 time_to_first_file_open（CI + 覆盖率 + 决策门）
  stability.py   代理指标：上下文稳定时间（episode 单位，不依赖 file_open）
  coldstart.py   冷启动窗口：每次 unlock 后 10 分钟（A 方案）
  launches.py    启动预测：process_start 占比 + 解锁后 top-k
  doctor.py      自检
  netguard.py    出网守卫
  cli.py         命令行

tools/make_synthetic.py   合成数据（只验证链路，不证明结论）
tools/smoke_netguard.py   出网守卫冒烟
tools/install_autostart.ps1  登录自启（用户级任务计划，无管理员）
tools/start_prestage.vbs     隐藏窗口启动器（任务计划调用它）
tools/start_prestage.cmd     设 PYTHONPATH / 日志 / 实验轮询参数
analysis-spec.md          分析口径定稿（先看它，再碰真实数据）
tests/                    177 个用例（40 核心 / 67 安全 / 10 lnk / 5 端到端 / 4 长跑 / 14 主指标 / 6 稳定性 / 8 冷启动 / 8 进程 / 9 启动 / 6 对话框历史）
```

---

## 安全设计：三类边界

这个系统会读你的行为，所以先写清楚"防什么、不防什么"。
只有两种东西进承诺表：**不变量**（有测试，破了就红）和**非目标**（明写不防，附代价）。
其余是**护栏**：尽力而为，明确不构成保证。逐行证据见 [promises.md](promises.md)。

判据：任何以"防 / 保证 / 阻断 / 无法"开头的句子，必须能指到一条测试；
指不到的，改成"尽力而为"，或者删掉。

### 不变量（每条都有测试）

| ID | 断言 | 证据 |
|---|---|---|
| INV-01 | 事件 payload 与资源 key 只以 DPAPI 密文落盘 | `test_path_and_name_hidden`、`test_encryption_is_what_hides_it` |
| INV-02 | 窗口标题从不落盘 | `test_title_never_reaches_store`、`test_default_config_stores_no_title` |
| INV-03 | 剪贴板只读格式，从不读内容 | `test_clipboard_reads_format_only`、`test_clipboard_sensor_emits_only_kind` |
| INV-04 | 代码里不出现屏幕捕获 API | `test_no_screen_capture_in_code` |
| INV-05 | 采集路径不 import socket | `test_collection_path_does_not_import_socket` |
| INV-06 | TTL 到期后数据真的被删除 | `test_ttl_deletes_old_events`、`test_purge_physically_removes_blob`、`test_wipe_removes_everything` |
| INV-07 | 拿不到 DPAPI 时拒绝启动 | `test_missing_dpapi_raises_instead_of_downgrading` |
| INV-08 | 明文模式在库内自曝，doctor 报 critical | `test_insecure_mode_is_recorded_and_flagged` |
| INV-09 | 排除路径在产生事件前被拦住 | `test_excluded_app_produces_no_event`、`test_is_excluded_prefix_boundary` |
| INV-10 | 账本标签不出现完整路径 | `test_ledger_labels_have_no_directories` |
| INV-11 | 路径不能当 SQL | `test_sql_injection_in_path_is_harmless` |
| INV-12 | 预测不偷看未来 | `test_leakage_guard` |
| INV-13 | 目录与库文件 DACL 只含当前用户 | `test_data_dir_is_protected_and_owner_only`、`test_db_file_inherits_owner_only` |
| INV-14 | ACL 加固失败就拒绝启动 | `test_hardening_failure_refuses_to_start` |
| INV-15 | 日志路径/URL/长哈希被脱敏（含 exc_info） | `test_logger_filter_redacts_at_the_handler`、`test_exc_info_is_redacted`、`test_stack_info_is_redacted` |
| INV-16 | 探针异常只记类型名，不记消息 | `test_sensor_exception_message_never_enters_logs` |
| INV-17 | 库打不开时 doctor 不能报"全部正常" | `test_doctor_reports_store_open_failure` |
| INV-18 | ACL 校验 fail closed | `test_verify_fails_closed_without_sid` |

### 护栏（不进承诺表）

| ID | 尽力而为的边界 | 明确不保证 |
|---|---|---|
| GUARD-01 | 替换常用 socket 出网入口（TCP/UDP/DNS/反查），挡依赖库手滑 | 不是防火墙；ctypes 直调 `ws2_32`、复制底层 fd、内核驱动都可绕过 |
| GUARD-02 | 检测管理员身份并告警 | 拦不住你自己用管理员跑；提权后爆炸半径变大 |

### 非目标（明写不防）

| ID | 不防什么 | 代价 |
|---|---|---|
| NONGOAL-01 | 同用户、同权限的恶意代码（木马/注入/调试器/读内存/替换依赖） | DPAPI 与 ACL 都以"进程身份"为前提；以你身份跑的代码两样都能绕过 |
| NONGOAL-02 | 管理员 / SYSTEM / 内核 / 物理接触 / 内存取证 | 这些主体可冒充当前用户或直接读文件 |
| NONGOAL-03 | 网络层强制隔离 | netguard 只是进程内护栏，不是防火墙 |
| NONGOAL-04 | 防篡改、防删除、可否认性 | 当前用户可删库/改库；完整性需要外部备份或签名 |
| NONGOAL-05 | 导出文件保密性 | `export` 输出解密后的明文标签，只适合受控环境（CLI 已警告） |
| NONGOAL-06 | 供应链完整性 | 没有签名/可复现构建校验，默认信任安装环境 |

### 可靠性（不是安全承诺）

| 项 | 证据 |
|---|---|
| 单探针异常不杀采集器 | `test_sensor_exception_does_not_kill_collector` |
| 普通存储失败 1s→60s 退避，5 次停机，`.prestage-state/` 标记，doctor 可报 | `test_store_failure_backs_off_then_halts`、`test_doctor_reports_previous_storage_failure` |
| BUSY/LOCKED 不停机、批次补写；READONLY/FULL 首次即停 | `test_busy_is_not_counted_as_failure_and_keeps_batch`、`test_busy_batch_is_written_after_lock_released`、`test_readonly_halts_immediately`、`test_disk_full_halts_immediately`、`test_real_sqlite_busy_is_recovered` |
| 数据提交成功后账本写失败不影响返回值（缺陷 A） | `test_ledger_failure_does_not_fail_committed_write`、`test_throttle_ledger_failure_is_not_a_store_failure` |
| 干净运行清除旧失败标记 | `test_clean_run_clears_stale_failure_mark` |
| 单拍队列上限 4096；日上限/载荷上限 | `test_single_tick_batch_is_bounded`、`test_daily_cap_enforced` |
| 看门狗超时停用 | `test_guarded_call_times_out_and_disables` |
| 长跑资源曲线 | `test_no_structural_leak_over_1500_ticks` |
| 锁屏双信号 + 迟滞 | `test_session_hysteresis_ignores_single_blip` |
| 默认 logger 不污染宿主 stderr | `test_default_logger_has_null_handler` |

静态扫描（INV-03/04/05）用 `ast` 解析，不匹配字符串——否则文档里写一句
"我们不做 BitBlt" 就会让测试翻车。

### 实测

```
长跑 20000 tick（3.3s，~6100 tick/s；单日上限 5000 生效，实际入库 1 万条）
  句柄   158 → 166   (+8)
  工作集 23.9MB → 27.1MB  (+3.2MB)
  线程   1 → 1
  库体积 4.39MB（约 459 B/条，已 checkpoint，不含会被截断的 WAL）
```

上限判断被前移到加密之前：被限流的事件不再白做一次 DPAPI，
20k tick 从 35s 降到 3.3s。

---

## 已知局限（还没解决的）

| 局限 | 影响 | 打算什么时候解 |
|---|---|---|
| 没有文件关闭信号 | "未闭合循环"只能靠时间衰减近似 | M1（ETW FileIO 抽样）|
| 没有应用内文档识别 | 只知道你在 VS Code，不知道在哪个文件 | M1（UI Automation，谨慎）|
| 没有跨设备 | 手机上的未读消息接不进来 | v2 |
| 没有执行层 | 这是特性，不是缺陷 | 等 `metrics` 与 `recall@10` 两个检查点都过 |
| 库体积线性增长 | 5000 条/天 × 7 天 ≈ 16MB（实测 459 B/条） | 可接受；要优化就加 zstd |
| 非 NTFS 卷 | ACL 加固会失败，需要 `--no-acl` | 已知即可 |
| 同用户恶意代码 | DPAPI 与 ACL 都以进程身份为前提，木马/注入可绕过 | **非目标**（NONGOAL-01） |
| netguard 可被 ctypes 直调 `ws2_32` 绕过 | 只防依赖库手滑，不是防火墙 | **护栏**（GUARD-01），不修 |
| schema 不兼容时拒绝启动并提示删库 | 未来升 schema 会让旧库打不开，提示语会诱导删数据 | M1 前改为归档旧库 + 新建空库（②，parked） |
| 单拍截断无优先级 | 洪峰时低频关键事件（lock/network）可能先被挤掉 | M1（按类型保底） |
| lock 事件不进入 episode | 会话结束时间最多低估一个 `idle_gap` | M1（独立 session 边界表） |
| replay 的 pool 均值混入 0 | 空预测与"池子未命中"无法区分 | M1（改报"无候选 episode 占比"） |
| 主指标只覆盖有 `file_open` 的长会话 | 深度专注 / 继续工作会被单列，不能外推到全体 | 口径限制（`analysis-spec.md` §4/§10），M1 接文件关闭信号后再扩 |
| `file_open` 只来自 Windows Recent | 7 天 TTL 内只有几十条，且多是 zip / 截图 / 文件夹；IDE / 终端不进这个信号 | **当前最硬的问题**：先换信号或换问题（HANDOVER §5） |
| 代理指标是 app 级 | "稳定在 VS Code"不等于找到那个文件 | 只作方向判断（`analysis-spec.md` §12） |
| coldstart 的窗口/去重是先验 | 10 分钟窗口、5 分钟去重都会影响样本数 | 参数可调，报告写死；只回答抖动（`analysis-spec.md` §13） |
| 启动预测只认 shell 启动 | 终端 / 启动器拉起的 GUI 应用会漏；UWP 父进程不可靠；后台子进程不落库 | 保守定义，宁可漏（`analysis-spec.md` §15） |
| 数据在项目目录内 | 整目录备份 / 同步会带走加密库 | 自包含的代价；同用户代码仍可解密（NONGOAL-01） |
| coverage 依赖账本配对 | 强杀 / 清账本会让覆盖率偏低 | 强杀时算到本轮最后一次事件，最多低估 10 分钟，不虚高 |

**已解决**：完整路径（`lnk.py` 手写 MS-SHLLINK 解析，本机 393 个快捷方式里
解析出 122 个真实路径）、长跑泄漏（`soak`）、ACL（`acl.py`）、
日志明文（`logsafe.py`，含异常栈）、锁屏误判（`desktop_state()` 多信号 + 迟滞）、
每日上限跨重启失效、UDP 出网旁路。
**存储故障不再静默**：连续失败按 1s→60s 退避，5 次后停机、在 `.prestage-state/`
留标记，`run` 返回非零，`doctor` 报"上次运行 N 次写入失败"。
**BUSY 不再误杀采集器**：按 SQLite 错误码分流——BUSY/LOCKED 只退避、批次留在
内存里补写，READONLY/FULL 第一次就停；提交后的账本失败不再往回污染统计。
**coverage 不再虚高**：关机/强杀没有 `collector_stopped` 时，按本轮最后一次事件
截断，38.5 小时窗口从"报 38.5h"修正为"实际 15.7h"。

---

## 下一步

数据已经跑出来了，完整结论在 `HANDOVER.md` §7 与 §10。摘要：

1. **主指标**：中位 **908s**，95% CI 335–2875s，分母 16；71.4% 的长会话没有
   `file_open`，覆盖率 43.3%。这个数**对切分参数不稳健**（gap 取 2 分钟是 196s，
   取 120 分钟是 1375s），对外只能说区间（3–23 分钟），不能说单点。
2. **两个检查点**：`recall@10` = 78.7%（通过），但 303 次命中里 301 次是 app；
   `file_recall@10` = **5.9%**（未通过，17 个含 file 的 episode）。那 2 次 file 命中
   还是同一份 docx 被打开两次。**猜得到应用，猜不到文件**——而且猜得到的应用
   **本来就一直开着**（前 18 个里 12 个在 9 天内从未启动过），不预置也一样。
3. **`coldstart` 24 个窗口**：30s 中位 3.0s，60s 中位 9.0s，稳定率 100% / 95%。
   app 级没有分钟级摩擦，和"只值 4 秒"的可省时间互相印证。
4. **`launches` 样本还少**（32 小时 37 条启动、用户主动 8 条）：先看用户主动占比、
   解锁后 top-3、启动→前台延迟；赢不过"最常启动 / 上次 app"基线就不写预测器。
5. **信号源已试到尽头**：`ComDlg32` 探针接上 14.5 小时**零事件**——这台机器打开
   文档是"双击 → 打开方式 → WPS"，不走文件对话框，所以 v0.3.10 已把它关掉。
   剩下只有"读命令行"（要改 `promises.md` 的安全边界）和"换粒度"两条，
   **在那之前不写执行层**。详见 `HANDOVER.md` §7。

---

## 一句话

M0 做完了它的活：用不到 200 小时、零执行层代码，说明这条路在这台机器上走不通——
**人会花十几分钟才打开第一个文档，但会打开哪个文档猜不到；猜得到的应用本来就一直开着。**
缺的不是"再准一点"，是"文件不重复 + 打开路径不经过任何可采集的入口"
（Recent 一天只记几条真文档，对话框历史 14.5 小时零事件）。
仓库留下的价值是一个可复算的证据集：口径、敏感性表、两个检查点、177 个测试。
