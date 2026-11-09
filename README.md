# 预置层 · M0

> 一个只做准备、不做决定、不打扰的系统级中间层。
> **当前是 M0：只采集、只评估，不做任何准备动作。**（实现版本 v0.3）

设计文档：[设计文档-v0.1.md](设计文档-v0.1.md)
本目录是它的第一版实现，目标是回答一个问题：

> **top-10 工作集命中率到底是多少？**

不到 30%，整个方向就该停。所以 M0 里没有执行层、没有 UI、没有"AI 助手"，
只有采集器 + 离线评估 + 一套安全测试。

---

## 快速开始

```powershell
# 不写死某一台机器的路径：优先用 PATH 里的 python，找不到再显式指定
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = "C:\Path\To\python.exe" }
$env:PYTHONPATH = (Get-Location).Path

# 1. 先自检（加密、ACL、出网、权限、留存是否都就位）
& $py -m prestage doctor

# 2. 采集（分钟数；0 = 一直跑，Ctrl+C 停）
& $py -m prestage run --minutes 30

# 3. 切 episode / 建工作集 / 重建未闭合循环
& $py -m prestage analyze

# 4. 离线回放：算 recall@k / precision@k / 新颖率
& $py -m prestage replay

# 5. 人话报告（未闭合循环 + 账本）
& $py -m prestage report

# 6. 长跑验证：用合成时钟把 2 万 tick 压进半分钟
& $py -m prestage soak --ticks 20000

# 7. 按 TTL 清除；或彻底清空
& $py -m prestage purge
& $py -m prestage wipe
```

数据默认在 `%LOCALAPPDATA%\PreStage\prestage.db`，单文件、加密、权限只给当前用户、可删。

### 跑测试

```powershell
.\run_tests.ps1
```

当前 106 个用例全部通过（v0.3）。`soak` 只验证链路与资源曲线，不证明预测结论。

---

## 为什么 M0 没有"准备"功能

因为准备动作一旦写出来，人就会开始为它找理由。
而这个项目最可能的死法不是"做不出来"，是**做了半年才发现命中率不够**。

所以第一版故意只做最便宜的那一步：

```
采集 → 切分 → 检索 → 算 recall@10 → 通过/不通过
```

`replay` 的退出码就是结论：`0` 通过，`3` 未通过。可以接进 CI。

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
  sensors.py     六个探针：前台 / 会话 / 空闲 / 网络 / 最近文件 / 剪贴板类型
  collector.py   采集循环（哑管道，带自动 purge）
  soak.py        长跑验证（句柄 / 内存 / 线程 / 库体积）
  episode.py     episode 切分 + 情境指纹
  openloops.py   未闭合的循环（冷启动靠它）
  predict.py     检索式预测（kNN + 核加权投票）
  replay.py      离线评估
  doctor.py      自检
  netguard.py    出网守卫
  cli.py         命令行

tools/make_synthetic.py   合成数据（只验证链路，不证明结论）
tools/smoke_netguard.py   出网守卫冒烟
tests/                    106 个用例（35 核心 / 53 安全 / 10 lnk / 4 端到端 / 4 长跑）
```

---

## 安全设计：承诺 → 用例对照

这个系统会读你的行为，所以每一条承诺都必须有一条测试守着。
**没有用例的承诺不算承诺。**

| # | 承诺 | 怎么实现的 | 守它的用例 |
|---|---|---|---|
| 1 | 明文不出库 | 事件 payload 与资源 key 整体走 DPAPI，库里只有密文 | `test_path_and_name_hidden` |
| 2 | 加密真的在干活 | 用明文 vault 做反向对照，canary 必须出现 | `test_encryption_is_what_hides_it` |
| 3 | 窗口标题不落盘 | `foreground_title_digest()` 是唯一出口，且**没人调用它** | `test_title_never_reaches_store` |
| 4 | 剪贴板只读格式 | 只调 `IsClipboardFormatAvailable`，`GetClipboardData` 全库禁止 | `test_clipboard_reads_format_only` |
| 5 | 不截屏 | 屏幕捕获 API 在 AST 层面禁止出现 | `test_no_screen_capture_in_code` |
| 6 | 不出网 | socket 出网入口全部替换为抛异常（TCP / UDP / DNS / 反查） | `test_connect_is_blocked` 等 6 条 |
| 7 | 整轮采集零出网 | 跑完采集器后 `attempts() == []` | `test_full_collector_run_makes_zero_attempts` |
| 8 | 采集路径不碰网络模块 | AST 扫描 import | `test_collection_path_does_not_import_socket` |
| 9 | TTL 到期真删 | `secure_delete=ON` + WAL checkpoint + VACUUM | `test_purge_physically_removes_blob` |
| 10 | 体量有上限 | 单日条数上限（以库内计数为准）+ 单条载荷上限，超了直接丢并记账 | `test_daily_cap_enforced`、`test_cap_survives_reopen` |
| 11 | 拿不到加密就拒绝启动 | fail closed，绝不静默降级成明文 | `test_missing_dpapi_raises_instead_of_downgrading` |
| 12 | 明文模式必须自曝 | 库内写 `insecure=1`，doctor 报 critical | `test_insecure_mode_is_recorded_and_flagged` |
| 13 | 排除路径在产生事件前就拦住 | 探针层过滤，不是入库后过滤 | `test_excluded_app_produces_no_event` |
| 14 | 账本不出现完整路径 | `display_label` 只留最后一段 | `test_ledger_labels_have_no_directories` |
| 15 | 不要管理员权限 | 普通用户运行；doctor 检测提权并警告 | `test_not_running_as_admin` |
| 16 | 单个探针卡死不能拖垮进程 | 看门狗线程 + 超时丢弃 + 停用 | `test_guarded_call_times_out_and_disables` |
| 17 | 探针 / 存储异常都不能拖垮进程 | 每探针 try/except；写库失败只丢本批并计数 | `test_sensor_exception_does_not_kill_collector`、`test_storage_error_does_not_kill_collector` |
| 18 | 路径不能当 SQL | 全部走参数绑定 | `test_sql_injection_in_path_is_harmless` |
| 19 | 预测不能偷看未来 | `predict()` 内部跳过 `started_at >= now` | `test_leakage_guard` |
| 20 | **同机其他用户读不到库** | 目录 DACL 切断继承，只留当前用户，子文件自动继承 | `test_data_dir_is_protected_and_owner_only`、`test_db_file_inherits_owner_only` |
| 21 | **ACL 加固失败就拒绝启动** | 设置后立刻读回校验，不对就抛 | `test_hardening_failure_refuses_to_start` |
| 22 | **日志里不出现路径** | handler 级 RedactingFilter：msg / exc_info / stack_info / 正反斜杠路径 / URL / 长哈希 | `test_logger_filter_redacts_at_the_handler`、`test_exc_info_is_redacted` |
| 23 | **异常消息不进日志** | 采集器只记异常类型名，不记消息 | `test_sensor_exception_message_never_enters_logs` |
| 24 | **锁屏判定不靠单一信号** | 前台进程 + 输入桌面 两路，加 2 次迟滞 | `test_session_hysteresis_ignores_single_blip` |
| 25 | **长跑不长资源** | 2 万 tick 后句柄/内存/线程都在阈值内 | `test_no_structural_leak_over_1500_ticks` |
| 26 | **schema 不兼容就拒绝启动** | 打开时校验 `schema_version`，不匹配直接抛，不做静默迁移 | `test_future_schema_is_refused` |
| 27 | **每日上限跨进程仍然成立** | 计数以 SQLite 为准，内存字典只是缓存 | `test_cap_survives_reopen`、`test_cap_survives_purge`、`test_cap_resets_after_wipe` |
| 28 | **UDP / 反查也出不去** | `sendto` / `sendmsg` / `gethostbyaddr` / `getnameinfo` 一并替换 | `test_udp_sendto_is_blocked`、`test_reverse_dns_is_blocked` |
| 29 | **异常栈里的路径也脱敏** | filter 先渲染 `exc_info` / `stack_info` 再替换，最后清空 `exc_info` | `test_exc_info_is_redacted`、`test_stack_info_is_redacted` |
| 30 | **库文件本身也收紧 ACL** | 打开时显式 harden db 并 verify，漏了就拒绝启动 | `test_db_file_inherits_owner_only` |
| 31 | **库打不开时 doctor 不能报"正常"** | 打开失败插入 critical 检查，继续跑其余自检并返回 2 | `test_doctor_reports_store_open_failure` |
| 32 | **ACL 校验失败必须 fail closed** | 拿不到当前 SID / 读不出唯一 SID 时返回失败，不跳过比较 | `test_verify_fails_closed_without_sid` |

静态扫描（4、5、8）用 `ast` 解析，不匹配字符串——否则文档里写一句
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
| 没有执行层 | 这是特性，不是缺陷 | 等 recall@10 ≥ 30% |
| 库体积线性增长 | 5000 条/天 × 7 天 ≈ 16MB（实测 459 B/条） | 可接受；要优化就加 zstd |
| 非 NTFS 卷 | ACL 加固会失败，需要 `--no-acl` | 已知即可 |

**已解决**：完整路径（`lnk.py` 手写 MS-SHLLINK 解析，本机 393 个快捷方式里
解析出 122 个真实路径）、长跑泄漏（`soak`）、ACL（`acl.py`）、
日志明文（`logsafe.py`，含异常栈）、锁屏误判（`desktop_state()` 多信号 + 迟滞）、
每日上限跨重启失效、UDP 出网旁路、存储故障拖垮采集器、schema 静默混用。

---

## 下一步

1. **跑两周真数据**，然后看 `replay`。
2. `recall@10 ≥ 30%` → 进 M1：接上文件关闭信号，然后写 L0 预取。
3. `< 30%` → 先分析是"特征不够"还是"行为本来就不可预测"（看 `新颖率`）。
   新颖率 > 50% 的话，不是模型的问题，是这条路本身不成立。

---

## 一句话

M0 的价值不是它做了什么，是它**能多便宜地告诉你这条路不通**。
两周、零执行层代码、一个退出码。
