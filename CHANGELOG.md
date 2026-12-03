# 变更记录

## v0.3.12 — 2026-12-03

**停采，M0 收口。** 任务计划 `PreStage M0` 置为 Disabled，采集器进程结束。
代码 / 数据 / 文档保留；恢复方式写在 `HANDOVER.md` §4 末尾。无代码变更，测试仍 177 绿。

为什么停：四条路（补文件级信号、换主指标、换粒度、链式编排）全部量到底，收益上限
都在"省几十秒"一档；而最后一次"日规律"分析还被用户当场纠正——那九天里第一个前台
应用总是 `cmd.exe`，不是因为人习惯先开终端，而是**开机自启的脚本**拉起的。
把自启程序当成用户行为，是这次分析里最硬的一个读数错误，也说明"日规律"这条证据
本身不成立（真正像人的证据只剩"9–11 点开机、23 点附近收工"）。

## v0.3.11 — 2026-12-03

用户观察："有些应用是开机之后就不会关掉了，直到要玩 3A 之类的或者关机。"
用数据验证了这句话，它直接改写了 `recall@10 = 78.7%` 的解释。

### 实测（11-25 → 12-03，2374 条前台事件）

| app | 前台次数 | 出现天数 | 窗口内启动 | 判定 |
|---|---|---|---|---|
| 哔哩哔哩.exe | 498 | 9 | 3 | 常驻 |
| explorer.exe | 401 | 9 | **0** | 常驻 |
| deepseek harness.exe | 366 | 9 | 7 | 半常驻 |
| msedge.exe | 188 | 5 | 3 | 常驻 |
| qq.exe | 134 | 8 | 3 | 常驻 |
| powershell.exe | 124 | 8 | **0** | 常驻 |
| windowsterminal.exe | 124 | 7 | **0** | 常驻 |
| steamwebhelper.exe | 59 | 4 | **0** | 常驻 |

前 18 个应用里 **12 个在采集窗口内从未启动过**，覆盖 44% 的前台事件
（998/2256）。`explorer` / `powershell` / `windowsterminal` 都是开机就在、
从没被重新拉起过。

### 结论修正（重要）

`recall@10 = 78.7%` 的真实含义是"猜中了哪个**常驻窗口**会被切到前台"，
不是"猜中了要打开哪个程序"。既然进程一直在跑，预置它没有任何可省的时间——
**不是"只值 3 秒"，是"动作根本不存在"**。`coldstart` 的 3 秒稳定时间同理：
那是切窗口的延迟，不是启动延迟。

### 顺带发现的采集缺陷（未修，记录在案）

`forzahorizon6.exe` 跨 5 天出现 39 次前台，但 `process_start` 里**一次都没有**。
原因：Steam 拉起游戏时父进程是 `steam.exe`（不在 `USER_SHELLS` 白名单），
且启动瞬间 `visible` / `foreground` 都没捕捉到（1Hz 轮询错过窗口创建），
于是被候选过滤器丢掉。37 条 `process_start` 里 `visible=True` 的只有 2 条，
说明"可见窗口"这个判据在 1Hz 下几乎从不触发，全靠"父进程 = explorer"。

影响面：`launches` 的"用户主动启动占比"分母会少掉整类（游戏 / 启动器拉起）。
不影响文件级结论，也不改本版口径。

## v0.3.10 — 2026-12-03

`ComDlg32` 探针实测 **14.5 小时 0 条事件**，上游注册表条目数一条没变（165 → 165）。
查同一天的事件流找到原因：用户打开文档的主路径是 **资源管理器双击 → OpenWith →
WPS**，这条路径不经过"打开/保存"对话框，所以 ComDlg32 天然不记录它。
信号源是活的，但**不覆盖这台机器的真实行为**。

### 实测证据

- 12-03 11:47:40 `file_open 物联网智能计算实验-实验报告-物联网24级-<姓名>.docx`
  （Recent 记到了），11:47:41 前台切到 `OpenWith.exe`，11:47:50 切到 `wps.exe`。
  全程没有任何文件对话框。
- 同一时段 `OpenSavePidlMRU` 条目数 165 → 165，不再增长。

### 决定

- **启动器移除 `--enable-comdlg-files`**：实测无效，不再常驻采集。探针代码保留
  （默认关），换机器或换用法时可以一行参数打开。当前进程带到下次重启为止。
- 文件级重复度细分（12-03 数据）：60 个 file 资源里出现 ≥2 次的 11 个，其中
  **真文档只有 2 个**（两份 docx 各 2 次），其余是文件夹（`作业` 3 次、
  `文件 (E) (3)` 2 次）和系统垃圾（`ms-gamingoverlay` 7 次、`ms-screenclip` 2 次）。
  对照：58 个 app 资源里 35 个重复（60%）。

### 重算（12-03 12:05，101 个 episode）

| | v0.3.9（12-02） | v0.3.10（12-03） |
|---|---|---|
| episode | 95 | 101 |
| 主指标分母 | 14 | 16 |
| 中位数 | 778.5s [270–1566] | 907.5s [335–2875] |
| no_file 比例 | 72.5% | 71.4% |
| `file_recall@10` | 0.0% | **5.9%**（17 个含 file 的 episode，2 次命中） |
| 估算可省 | 3.13s（file 0.00） | 4.04s（file 0.00） |

`file_recall` 从 0 涨到 5.9% 不是信号变好了：那 2 次命中是**同一份 docx 被打开
两次**。仍未过 10% 阈值。

### 口径

不改（`analysis-spec.md` 0.3.9 继续有效）。样本量 17 < 30，按 §7 判据还不能写终局
结论，但信号源这一侧已经没有可补的了（见 HANDOVER §7）。

## v0.3.9 — 2026-12-02

补第二个 `file_open` 信号源：`ComDlg32\OpenSavePidlMRU`（"打开/保存"对话框历史）。
起因是 v0.3.8 查出的 `file_recall@10 = 0%`——那个 0 只建立在 Recent 的 88 条记录上，
其中 62 条连扩展名都没有。要判死这条路，得先把"信号太弱"这个借口堵死。
测试 171 → 177。

### 新增

- **`ComDlgSensor`**（`prestage/sensors.py`）— 轮询
  `HKCU\...\ComDlg32\OpenSavePidlMRU` 下的扩展名子键，槽位**内容**变化时发
  `file_open`，payload 带 `source: "comdlg"`。首次 poll 只建基线；同内容不重复；
  解析失败 / 排除前缀静默跳过；单轮最多 20 条。
- **`win32api.comdlg_mru_blobs()` / `win32api.shell_path_from_pidl()`** —
  PIDL → 完整路径用 `shell32!SHGetPathFromIDListW`，**不引入 COM**：
  不需要 CoInitialize、没有引用计数、不启动 shell 宿主。
- **CLI `--enable-comdlg-files`** — 新采集面默认关闭，需显式打开；
  启动器 `start_prestage.cmd` 已带上这个参数。
- **测试** — `tests/test_comdlg.py`（6 条）：基线、新槽位、槽位覆盖、轮询间隔、
  解析失败 / 排除前缀、单轮上限、默认关。171 → 177。

### 实测（本机，2026-12-02）

- `OpenSavePidlMRU` 有 **165 条**记录（41 个扩展名子键），
  `SHGetPathFromIDListW` **165/165 全部解析成完整路径**——信号源是活的。
- 去重后 153 条，**重复率 7.3%**；分布在 70 个目录、长尾（top1 目录只出现 9 次）。
- 含义：补上信号之后文件级召回**大概率还是接近 0**。补它的价值在于把结论
  从"信号缺失"升级成"行为不重复"——后者才是能判死的证据。

### 口径变更

`analysis-spec.md` 0.3.8 → 0.3.9：新增 §3 偏差 1b（两个 `file_open` 源与各自分辨率）。
`promises.md` 新增"采集面（读什么）"一节，把 8 个探针的读取边界列全。

### 代价 / 边界

- `comdlg` 没有时间戳，只有"最近用过的顺序"，所以事件时间 = 发现变化的轮询时刻
  （5s 分辨率，比 `recent_files` 粗 5 倍）。
- 它**不是**穷尽的文件打开事件：资源管理器双击、终端命令打开、应用内部最近列表
  都不在里。要全覆盖得上 ETW FileIO，那是 M1 的事。
- 打开它会让采集面多读一个 HKCU 子键；数据类别与 `recent_files` 相同
  （用户自己选的本地路径），密文落盘 / 排除前缀 / TTL 三套约束不变。

## v0.3.8 — 2026-12-02

诊断出两处"实现没有按口径工作"的缺陷：`heartbeat` 让 episode 切分规则从未生效；
`replay` 的检查点把 app 命中和 file 命中算在一起。两处都修了，重算全量真机数据。
测试 166 → 171。

### 修复

- **`heartbeat` 不参与 episode 切分** — 它是采集器每 10 分钟一条的存活信号，
  v0.3.7 及之前会被当成普通事件刷新 gap。10 分钟 < 15 分钟的 `idle_gap_min`，
  所以"事件间隔 > 15 分钟"这条规则**一次都没触发过**：39 个 episode 完全由
  26 次 unlock / 16 次 lock 切出，最长一段 12.6 小时。"一次坐下来"退化成
  "从解锁到锁屏"。现在 `heartbeat` 只用于 coverage 观测，不进 episode、不刷新 gap。
- **`replay` 分类型报命中与可省** — 原来 `recall@10` 78.9% 看起来"猜得准"，
  拆开看：top-10 命中 280 次**全是 app**，file 0 次。常用应用就那么几个，
  猜中是"任务栏已经解决的问题"，不能证明预置文件有价值。新增
  `file_recall@10`（只看 file 资源）与分类型 `est_saved`（app 的"可省"只是切窗口
  几秒，file 的才是预置层的收益主张）。
- **测试** — `heartbeat` 不撑开 episode / 不单独成 episode；分类型命中与
  文件级检查点；166 → 171。

### 新增

- **`prestage sensitivity`** — 同一份原始事件按多个 `idle_gap_min` 重切 episode，
  一行一个参数报出分母 / 中位 / CI / 判定。主指标的边界是估出来的，这张表就是
  "结论稳不稳"的证据，防止只报一个好看的单点。纯内存重切，不读不写库，
  可以在采集器运行时跑。默认 2/5/10/15/30/60/120 分钟，`--gaps` 可指定。
  实测：判定集合 = `{m1}`（7 个参数全部一致），中位数跨度 199–1046s。

### 重算（同一份数据：95 个 episode，2026-12-02）

| | v0.3.7 | v0.3.8 |
|---|---|---|
| episode 数 | 39 | 95 |
| 主指标分母 | 11 | 14 |
| 主指标中位数 | 421.5s [204 – 2985] | 778.5s [270 – 1566] |
| no_file 比例 | 68.6% | 72.5% |
| 时长 < 30s | 5 | 43 |
| `recall@10` | 78.9% | 78.9%（通过） |
| `file_recall@10` | —（没这个检查点） | **0.0%**（未通过） |
| 估算可省 | 3.13s/episode | 3.13s，其中 app 3.13s / file 0.00s |

### 口径变更

`analysis-spec.md` 0.3.7 → 0.3.8：episode 边界订正、`idle_gap_min` 敏感性表、
文件级检查点。原检查点与阈值一律不动，只加不减。

### 代价

- 主指标数字变差（421s → 778s，no_file 68.6% → 72.5%）。这是修对了，不是退步。
- `idle_gap_min` 敏感性实测：中位 199–1046s 随参数移动 5 倍。**具体值不许写单点**，
  只能写区间；方向（> 30s）在所有参数下都成立。

## v0.3.7 — 2026-12-01

`process_start` 第一版没有过滤：11-29 单日 4,117 条，顶满 5000 日上限，把前台事件
挤掉了。改为只落"候选 GUI 启动"，并清掉已采的噪声。测试 164 → 166。

### 修复

- **`process_start` 只落候选** — 父进程是用户 shell（explorer / 开始菜单 / 搜索）、
  或有可见窗口、或启动时前台，才写库；浏览器 / 代理 / 更新器的后台子进程在
  采集层丢弃。实测 11,621 条里只有 108 条可见/前台、94 条用户 shell 启动，
  其余 99% 是噪声。
- **清掉噪声** — 删除 11,671 条 `process_start`；库从 15,655 条 / 6.2MB 降到
  3,993 条 / 1.8MB；每日上限不再被背景进程占满（11-29 已经发生过截断）。
- **`launches` 口径** — "用户主动启动占比"的分母改为**候选 GUI 启动**，不再用
  "全部进程启动"（99% 是后台）。空报告也改成说明过滤规则。
- **测试** — 后台子进程被抑制、用户 shell 子进程被保留；164 → 166。

### 代价

- 第一版 `process_start` 数据全部丢弃；启动预测从 19:03 重新开始。
- 11-29 可能已经有一部分前台事件被日上限截断（`throttled` 账本有记录），
  那天的 coldstart / 前台切换数据只能当残缺样本。

## v0.3.6 — 2026-12-01

自包含：运行数据、日志、失败标记全部留在 `预置层` 里，不再写
`%LOCALAPPDATA%` / `%TEMP%`。测试 162 → 164。

### 变更

- **默认数据目录** — `Config.data_dir` 从 `%LOCALAPPDATA%\PreStage` 改为
  `<项目根>/data`；旧库已迁移到 `<项目根>\data\prestage.db`。
- **启动器** — `start_prestage.cmd` 显式传 `--data-dir <root>\data`，日志写到
  `<root>\data\collector.log`；`start_prestage.vbs` 的启动失败日志也落在
  `<root>\data`；`install_autostart.ps1` 提示新路径。
- **失败标记** — `recovery.py` 从 `%TEMP%` 改为数据目录同级
  `.prestage-state/`；数据目录写不进去时仍能留证，但不会散到 TEMP。
- **doctor** — "数据目录位置"接受项目目录内，显示"自包含"。
- **测试** — 新增"默认数据目录在项目内"、"失败标记在数据目录同级"两条；
  162 → 164。
- **测试临时目录** — `run_tests.ps1` 跑完清掉 `%TEMP%\prestage-*`，不再把
  测试产生的加密库留在系统临时目录（这次手工清了 182 个历史目录）。
- **迁移** — 旧 `%LOCALAPPDATA%\PreStage` 已整体搬走并删除空目录；
  采集器已按新路径重启；`data/`、`.prestage-state/` 都进了 `.gitignore`。

### 代价

- 数据现在在仓库目录内。`data/` 不进 git，但会被整目录备份 / 同步工具带走；
  库仍是 DPAPI 加密 + ACL 只给当前用户，但"同用户代码可解密"这个非目标不变。

## v0.3.5 — 2026-11-28

启动预测的基础设施：`process_start` 探针 + `launches` 分析。测试 147 → 162。

### 新增

- **`process_start` 探针** — 1Hz 枚举进程、PID 差分；payload 只有 exe 名、
  父进程名、`visible`、`foreground` 四个字段。不打开进程、不读命令行。
  系统壳 / 服务 / 更新器在采集层过滤；第一次 poll 只建基线。
- **`parent` 字段** — 区分"从桌面 / 开始菜单 / 任务栏点的"和"代理 / shell
  拉起的"。没有它，3 天数据里会全是代理自己的 powershell / cmd / python。
- **`prestage launches`** — 用户主动启动占比、解锁后 5 分钟 top-1 / top-3
  （频率基线与"上次 app"基线）、启动→前台中位延迟（粗代理，不是预热收益）。
  "用户主动"只认 explorer / 开始菜单 / 搜索启动的 GUI 应用；终端里敲命令
  拉起的会漏，但不会被代理子进程污染。
- **首批数据**：62 个 `process_start`，其中 49 个是加 `parent` 之前的旧事件
  （单列 legacy，不计入）；8 个自动化子进程；用户主动 0 个——因为刚重启，
  目前全是代理 / 测试进程。真正采样从 10:17 开始，等 3–5 天。
- **15 个用例**（`test_processes.py` 6 + `test_launches.py` 9）。

### 明确没做

- 预测器没写：先收 3–5 天，看占比 / top-3 / 延迟三个数，再决定要不要模型。
- 预热收益没做 A/B；`启动→前台` 只是粗代理。

## v0.3.4 — 2026-11-23

A 方案：把冷启动的统计单位从 episode 换成"每次 unlock 后的 10 分钟窗口"。
旧 `metrics` / `stability` 原样保留；这是看到数据之后换的口径，按
`analysis-spec.md` §13 记录，不是说换就换。测试 139 → 147。

### 新增

- **`prestage coldstart`（A 方案）** — 一次 `unlock` = 一个样本，看之后
  `--window-min` 分钟（默认 10）。5 分钟内的重复 unlock 跳过；窗口被锁屏提前
  截断；窗口没观测完算右删失。默认同时报 30s / 60s 两个稳定阈值（不吃单阈值
  的红利），并报稳定前切换、窗口内切换、前 5 分钟切换。
- **首批真机数字**：9 次 unlock，跳过 3 次重复，6 个窗口；30s 阈值中位数
  29.7s / 稳定前 2.5 切，60s 阈值 1.4 分钟 / 10 切；窗口内切换 18.5，前 5 分钟
  15.5。样本 6 个（<10），仍然只能看方向。
- **8 个用例**（`tests/test_coldstart.py`），含去重、锁屏截断、右删失、
  窗口长度可配置四个边界。

### 明确没做

- 没有替换旧指标：`metrics` 和 `stability` 的结果都保留，A 只是新增一个单位。
- 没有补 `file_open` 信号——A 只回答"app 级有没有抖动"，救不了文件级。
- 没有改 schema、没有写执行层。

## v0.3.3 — 2026-11-22

主指标依赖的 `file_open` 在真机上几乎采不到（38.5 小时只有 1 条），所以先加
一个不依赖它的代理指标，回答"app 级有没有上下文抖动"。测试 132 → 139。

### 新增

- **`prestage stability`（B 方案）** — 会话开始后到第一次"稳定前台"的时间：
  连续停留 ≥ `--stable-s`（默认 60s）算稳定。有效停留用时间戳重算，最后一个
  前台事件算到会话结束（sensor 的 `dwell_ms` 对最后一个事件恒为 0，会把
  "最后停在哪个应用"整个丢掉）。同时报稳定前切换次数、按小时归一化的切换
  频率、前 5 分钟切换次数；单列无前台事件、阈值内未稳定、太短、右删失。
  `--stable-s` 可调，`--json` 可机读。
- **首批真实数字（4 个有效会话，不是结论）**：30s 阈值中位数 20.1s、稳定前
  切换 1.5 次；60s 阈值中位数 78s、12 次；切换频率 38.7 次/小时；前 5 分钟
  16.5 次。60s 和 30s 的差距说明"稳定"的定义本身很敏感；样本只有 4 个，且被
  代理窗口（DeepSeek Harness / powershell / cmd）污染，判读仍是"只能看方向"。
- **6 个稳定性用例 + 1 个 coverage 用例**（`tests/test_stability.py` 新文件）：
  含"最后一个前台事件用会话结束时间"、"阈值改变结论"、"强杀后不把关机过夜
  算成运行"三个边界。

### 修复

- **覆盖率把关机过夜算成运行** — 进程被关机 / 强制终止时只有 `collector_started`、
  没有 `collector_stopped`；旧 `_run_intervals` 把区间拉到下一次启动，38.5 小时窗口
  里实际只跑了 15.7 小时却报成 38.5 小时 / 73.1%。现在 orphan 区间算到本轮最后一次
  观测到的事件（heartbeat 每 10 分钟一条，最多低估 10 分钟），一条事件都没有就不算。
  修正后 15.7h / 40.8%。证据：`test_orphan_run_stops_at_last_event`。

### 明确没做

- 没有补 `file_open` 信号（VS Code/Chrome recent list、ETW FileIO）——先看 B
  的结果再决定值不值得上。
- 没有改 schema、没有写执行层。

## v0.3.2 — 2026-11-20

交接文档列出的两处已知缺陷（A/B）修掉，并把"主指标怎么算"从对话里落成文件。
这一步的性质是**上真实数据前的最后一段工程**：不碰 schema、不写执行层、不做第四轮安全自审。
测试 111 → 132，全绿。

### 修复

- **缺陷 A：提交之后还能抛** — `store.add_events` 在事件已提交后写
  "throttled" 账本；`ledger()` 一旦因 BUSY 抛异常，一次**成功的写入**会被
  `_flush` 判成失败：`stats.events` 少记一整批、`_fail_streak += 1`，可能把健康
  的采集器一路推到停机。现在账本走 `ledger_quietly()`：失败只记 debug 日志、
  回滚残留事务，返回值不受影响。`purge()` 的 `purged` 账本同样处理。
  证据：`test_ledger_failure_does_not_fail_committed_write`、
  `test_throttle_ledger_failure_is_not_a_store_failure`。
- **缺陷 B：`_flush` 没按错误码分流** — 过去所有异常一视同仁，BUSY 也算故障：
  连续约 35 秒拿不到写锁就停机，且每次 BUSY 的批次直接丢弃、不重试。
  现在按 `sqlite_errorcode & 0xFF` 分三类：
  - `5/6`（BUSY / LOCKED）：不是故障。不计入停机 streak，批次留在
    `_pending` 里（上限 `max_queue`），按 `2s → 4s → … → 30s` 退避后补写；
    新增 `stats.busy_errors` 单列，CLI 输出写明"持锁重试，批次已补写"。
  - `8/13`（READONLY / FULL）：重试不会好，**第一次就停机**，标记文件记
    `failures=1`，不再白刷 4 条日志。
  - 其它：维持原来的 `1s → 60s` 退避、连续 5 次停机。
  证据：`test_busy_is_not_counted_as_failure_and_keeps_batch`、
  `test_busy_batch_is_written_after_lock_released`、
  `test_locked_is_treated_like_busy`、`test_readonly_halts_immediately`、
  `test_disk_full_halts_immediately`、
  `test_real_sqlite_busy_is_recovered`（真拿一把写锁，不是 mock）。

### 新增

- **主指标 `time_to_first_file_open`** — `prestage/metrics.py` + `prestage metrics`
  命令。只读 episode / working_set / event / ledger，不写库、不改 schema。
  输出：分母、中位数、P25/P75、95% bootstrap CI、三类单列（<30s / 无 file_open /
  右删失）、`no_file_ratio`、覆盖率（运行 − 锁屏）、决策门判定。
  `--json` 给机器读；判定码 `stop / candidates / m1 / insufficient` 写进 JSON，
  防止事后口头改口径。
- **`analysis-spec.md`** — 把 HANDOVER §6 的口径定稿：主指标定义、为什么不用
  pre-focus、三个偏差、分母与互斥排除、coverage 公式、决策门与 CI 规则、
  bootstrap 参数与种子、合成数据验收用例。实现与文档冲突时以文档为准。
- **`Store.ledger_all()`** — 按写入顺序返回全部账本，覆盖率要靠它拼运行区间。
- **`--recent-files-poll-s`** — 把实验口径变成可执行参数。默认 5.0s 会把主指标
  中位数抬高约 2.5s（10s 阈值上的 25% 偏差），实验期必须显式设 1.0；
  越界值仍由 `Config` 硬拒绝，不能从 CLI 绕过。
- **9 个存储故障用例 + 11 个主指标用例 + 1 个 CLI 口径用例**
  （`tests/test_metrics.py` 新文件），含"40 分钟单应用零切换"回归用例：
  它落进 `<30s` 单列，不会被误算成 40 分钟，也不会被并进分母；
  以及"两段采集"用例：kill 重启后 coverage 按两段分别计入。

### 运维 / 部署

- **开机自启** — `tools/install_autostart.ps1` 注册用户级任务计划 `PreStage M0`：
  登录后 30s 以隐藏窗口启动 `tools/start_prestage.vbs` → `start_prestage.cmd` →
  `python -m prestage --recent-files-poll-s 1.0 run`。普通权限（Limited）、
  `IgnoreNew` 防重复、无执行时限；采集器崩溃时启动器自己重试（最多 3 次，
  间隔 60s；exit 0/5/130 不重试）。**不依赖 Task Scheduler 的 `RestartOnFailure`**：
  在本机实测，无论手动启动还是触发器启动，它都没有生效（`LastTaskResult=1`
  也不会重启），所以重试放在启动器里，并已用"强杀采集器 → 60s 后自动拉起"验证。
  日志写 `%LOCALAPPDATA%\PreStage\collector.log`。卸载用同一脚本 `-Remove`。
  启动器 `start_prestage.cmd` 用 ASCII + CRLF：`cmd.exe` 会把 LF 换行的
  UTF-8 中文注释当命令执行，这一点在真机上踩过。

### 明确没做（按交接文档 §8）

- 不改 schema：跑数据前改 schema 会让所有现有库打不开。
- 不写执行层（L0/L1）：前提是主指标先出数。
- 不做第四轮安全自审：安全层的终止条件是"漏洞不在承诺范围内"，不是"找不到漏洞了"。
- 单拍截断优先级、lock 不进 episode、replay pool 混 0：仍 parked，留给 M1。

## v0.3.1 — 2026-11-09

第三轮不做"再找十个洞"，只做三件事：让存储失败可见、让威胁模型可审计、让宿主不被日志污染。
测试 106 → 111，全绿。

### 修复

- **存储失败不再静默** — `_flush` 过去每个 tick 都重试并刷一条 warning；磁盘满时
  24h 约 8.5 万条警告、0 条数据。现在按 `1s → 2s → 4s → 8s → 16s` 退避
  （上限 60s），窗口内的事件计 `dropped` 但不碰存储；连续 5 次失败后停机。
  停机时在 `%TEMP%` 写 `prestage-storage-failure-<data_dir_hash>.json`
  （不写路径明文），`run` 返回退出码 5，`doctor` 报"上次运行 N 次写入失败"。
  干净结束的一次采集会清除旧标记。新增 `prestage/recovery.py`。
- **NullHandler** — 宿主只 `import prestage`、从不调 `logsafe.setup()` 时，
  WARNING 会经 `logging.lastResort` 直接打到 stderr。包级 logger 现在默认挂
  `NullHandler`；要看日志必须显式 `setup()`。
- **README 的加密措辞** — DPAPI 绑定当前用户：跨用户/跨机器是密文，同用户进程
  可以解密。原文"即使拿到 db 文件也看不到文件名"过强，已改成准确表述，并把
  "同用户恶意代码"写进非目标。

### 文档

- 新增 `promises.md`：逐条列 不变量 / 护栏 / 非目标 / 可靠性，每条能指到测试。
- README 安全表重写为三类边界；netguard 从"硬阻断"降为"护栏"，明确
  ctypes 直调 `ws2_32` 可绕过；可靠性项移出安全表。
- 审计终止条件改为"表里没有未分类的行"，不再以"没找到洞"为终点。

### 明确没做（按顺序 parked）

- **schema 归档**（②）：仍拒绝启动、提示删库；M1 动 schema 前改为归档
  `prestage.v<old>.<YYYYMMDD>.db` + 新建空库。
- **单拍截断优先级**（⑤）、**lock 不进 episode**（⑥）、**replay pool 混 0**（⑦）：
  只记录在 README 已知局限，不改行为。

## v0.3 — 2026-11-09

第二轮自审：把"承诺"逐条拿去问代码，修掉 19 处真实缺陷（12 处行为 + 7 处安全/可用性）。测试 84 → 106，全绿。

### 修复（会改变行为）

- **每日上限跨进程失效** — `add_events` 把内存缓存 `_day_counts` 当基数，
  进程重启后从 0 开始，5000/天 实际退化成"每进程 5000"。现在基数永远来自
  SQLite 的当日计数，缓存只做加速；`purge()` 清缓存后也不会放宽上限，
  `wipe()` 换库后会重新加载（旧代码里这两种情况分别导致上限失效/当天写不进）。
- **`exc_info` 泄漏** — `RedactingFilter` 只脱敏 `msg`，`logger.exception()` 的
  异常消息和 traceback 会原样输出。现在先渲染 `exc_info`/`stack_info` 再脱敏，
  并清空 `exc_info` 防止下游重新渲染；`C:/...` 正斜杠路径也纳入正则。
- **UDP 出网旁路** — 守卫只拦 `connect`，`sendto` 不 connect 也能发包，实测
  `sendto(("1.1.1.1", 53))` 直接成功且 `attempts()==[]`。补 `sendto` /
  `sendmsg` / `gethostbyaddr` / `getnameinfo`。
- **只含 lock 的 episode** — gap 触发 flush 后仍把 lock 塞进新段，产出一个
  只有锁屏事件的 episode，下一段的 `prev_app` 指向它导致特征丢失。现在锁屏
  先于 gap 判断：空档早就结束时只收尾旧段，不把 1 小时空白并进 episode。
- **存储异常杀死采集器** — `_flush` 没捕获 `store.add_events` 的异常，磁盘满
  时 `step()`/`run()` 直接抛出。现在只丢本批、`errors += 1`、继续跑；
  `run()` 的收尾账本也单独保护，避免掩盖原始异常。
- **`run()` 不重置 `_stop`** — `stop()` 后再次 `run()` 会立刻退出，看起来像
  "什么都没发生"。现在 `run()` 开头 `_stop.clear()`。
- **`max_queue` 是死配置** — docstring 宣称"有界队列"，实际单拍事件无上限。
  现在 `_tick` 按 `HARD_CAPS["max_queue"]` 截断，超出计入 `dropped`。
- **配置校验漏 NaN/0** — `nan < 0.25` 为 False，`clipboard_poll_s=0`、
  `recent_files_poll_s=0` 都能通过。现在统一检查"有限且 ≥ 0.25"。
- **Recent 重复 emit** — `_seen` 只在首轮建基线，之后完全不用；同一个 `.lnk`
  在连续轮询里反复产生 `file_open`。现在按 `(name, mtime)` 记账，同一 mtime
  只发一次，被更新的快捷方式仍会发。
- **`soak` 的 purges 恒 0** — 循环里直接调 `store.purge()`，却汇报
  `col.stats.purges`；库体积还把 WAL 算进去，close 时又被截断。现在自己计数，
  量体积前先 checkpoint。
- **`replay` 的 pool 用错** — `min(pool_k, i)` 用的是历史条数，不是实际打分池；
  改为 `preds[0].pool`。
- **`doctor` 的 `under_user` 前缀误判** — `...LocalEvil` 会被当成
  `...Local` 的子目录。改成按路径分隔符判断边界。

### 修复（安全 / 可用性）

- **库文件 ACL 只验不改** — 打开时只对目录 harden，db 文件仅 verify 且失败只
  记 `fail:`。现在显式 harden 文件并 verify，真的漏了拒绝启动。
- **DACL 校验 fail open** — `verify()` 在拿不到当前用户 SID 时直接跳过比较，
  `describe()` 读不出 SID 时也会因为列表为空而放行。现在两种情况都返回失败。
- **schema 静默混用** — `schema_version` 只写不校验。现在打开时比对，
  不匹配直接拒绝，并提示备份/删库。
- **`doctor` 在库打不开时先崩 / 假阴性** — `cmd_doctor` 先 `_open()`，DPAPI
  不可用时自己的"静态加密"检查永远跑不到；修掉崩溃后，又因为跳过库内检查而
  报"全部正常"。现在捕获打开错误、插入 critical 的"存储可打开"结论，继续跑
  其余自检并返回 2。
- **`export` 无明文警告** — 导出的是解密后的资源标签，现在先向 stderr 警告。
- **`--title-hash` 是死开关** — 配置字段、CLI 参数、doctor 检查都在，但没有
  任何代码消费它；删掉开关/字段/假检查，保留 `foreground_title_digest()` 作为
  唯一出口与"没人调用它"的 AST 测试。
- **README / run_tests 硬编码他人机器路径** — 改为 `PRESTAGE_PYTHON` / PATH
  检测，README 用 `(Get-Location).Path`。

### 新增

- `Store.checkpoint()`：显式 checkpoint，供长跑统计与 `close()` 复用。
- `tools/smoke_netguard.py` 覆盖 6 条出网路径（含 UDP / 反查）。
- 22 条回归用例：上限跨重启/purge/wipe、异常栈脱敏、UDP、schema、采集器韧性、
  Recent 去重、lock+gap、配置 NaN、pool 统计、doctor 打开失败、ACL fail closed。

### 破坏性变更

- `Config` 不再接受 `store_title_hash`；`--title-hash` 已删除。
- `Store.open()` 在 schema 不匹配或库文件 ACL 泄露时抛 `SecurityViolation`。
- 所有 `*_poll_s` 必须 ≥ 0.25 且有限；`purge_interval_h=nan` 被拒。
- `soak` 的 `db_bytes` 现在只算主库（checkpoint 后），不再含 WAL。

### 实测

```
长跑 20000 tick（3.3s，~6100 tick/s；单日上限 5000 生效，实际入库 1 万条）
  句柄   158 → 166   (+8)
  工作集 23.9MB → 27.1MB  (+3.2MB)
  线程   1 → 1
  库体积 4.39MB（约 459 B/条）

---

## v0.2 — 2026-11-09

修掉 v0.1 交付时自己列出的五个短板。测试 55 → 84，全绿。

### 新增

- **`prestage/acl.py`** — 数据目录 DACL 收紧。改成受保护的 DACL（切断继承），
  只留一个 ACE（当前用户 + `GENERIC_ALL` + OI/CI），之后新建的 `db` / `wal`
  自动继承。设置后立刻 `GetFileSecurity` 读回校验，不对就抛 `SecurityViolation`。
- **`prestage/logsafe.py`** — 日志脱敏。`RedactingFilter` 挂在 handler 上，
  盘符路径 / UNC / URL / 32 位以上十六进制一律替换成占位符。
  这条路是"打不出来"，而不是"记得别打印"。
- **`prestage/lnk.py`** — 手写 MS-SHLLINK `LinkInfo` 解析，拿到快捷方式的
  完整目标路径。不引入 COM 依赖。本机 393 个快捷方式解析出 122 个真实路径。
- **`prestage/soak.py`** — 长跑验证。用合成时钟把 2 万 tick 压进半分钟，
  盯句柄数 / 工作集 / 线程数 / 库体积。
- **采集器自动 purge**（`purge_interval_h`，默认 6 小时）+ `step()` 接口。
- **`soak` 子命令** + `--no-acl` 逃生口 + `--version`。

### 修复

- **锁屏误判** — `OpenInputDesktop` 单信号换成三信号合并
  （前台进程 / 输入桌面 / UAC 中性），并加 2 次迟滞。
  `unknown` 一律保持原状态，不再因为 UAC 弹窗闪一下就劈开一个 episode。
- **异常消息进日志** — 采集器只记异常**类型名**，不记消息。
- **`SetFileSecurityW` 忽略 `PROTECTED_DACL_SECURITY_INFORMATION`** —
  必须在安全描述符上显式 `SetSecurityDescriptorControl(SE_DACL_PROTECTED)`，
  否则继承根本没断（加固完 `describe()` 会告诉你 `protected=False`）。

### 破坏性变更

- `Store.open()` 在 ACL 加固失败时**抛异常**，不再继续。非 NTFS 卷需 `--no-acl`。
- `Collector.run()` 内部结构改成 `_tick()` / `_flush()`，外部接口不变。

### 实测

```
长跑 20000 tick（35s，~571 tick/s）
  句柄   188 → 198    (+10)
  工作集 26.4MB → 29.4MB  (+3.0MB)
  线程   1 → 1
  库体积 13.32MB（2 万条事件，约 666 B/条）
```

---

## v0.1 — 2026-11-09

首个可运行版本：只采集、只评估，不做任何准备动作。

- DPAPI 逐字段加密，库里只有密文
- 出网守卫：socket 出网入口全部替换为抛异常（含 DNS）
- TTL + `secure_delete` + WAL checkpoint + VACUUM
- 6 个探针，单探针看门狗与异常隔离
- episode 切分 / 检索式预测 / `recall@k` 离线评估
- 55 个用例：22 核心 + 29 安全 + 4 端到端
