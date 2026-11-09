# 预置层 · M0

> 一个只做准备、不做决定、不打扰的系统级中间层。
> **当前是 M0：只采集、只评估，不做任何准备动作。**

设计文档：[设计文档-v0.1.md](设计文档-v0.1.md)
本目录是它的第一版实现，目标是回答一个问题：

> **top-10 工作集命中率到底是多少？**

不到 30%，整个方向就该停。所以 M0 里没有执行层、没有 UI、没有"AI 助手"，
只有采集器 + 离线评估 + 一套安全测试。

---

## 快速开始

```powershell
$py = "<用户目录>\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
$env:PYTHONPATH = "<旧副本>"

# 1. 先自检（会告诉你加密、出网、权限、留存是否都就位）
& $py -m prestage doctor

# 2. 采集（分钟数；0 = 一直跑，Ctrl+C 停）
& $py -m prestage run --minutes 30

# 3. 切 episode / 建工作集 / 重建未闭合循环
& $py -m prestage analyze

# 4. 离线回放：算 recall@k / precision@k / 新颖率
& $py -m prestage replay

# 5. 人话报告（未闭合循环 + 账本）
& $py -m prestage report

# 6. 按 TTL 清除；或彻底清空
& $py -m prestage purge
& $py -m prestage wipe
```

数据默认在 `%LOCALAPPDATA%\PreStage\prestage.db`，单文件、加密、可删。

### 跑测试

```powershell
.\run_tests.ps1
```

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
  store.py       SQLite：加密载荷、TTL、secure_delete、体量上限
  win32api.py    ★ 所有 ctypes 调用只在这里
  sensors.py     六个探针：前台 / 会话 / 空闲 / 网络 / 最近文件 / 剪贴板类型
  collector.py   采集循环（哑管道）
  episode.py     episode 切分 + 情境指纹
  openloops.py   未闭合的循环（冷启动靠它）
  predict.py     检索式预测（kNN + 核加权投票）
  replay.py      离线评估
  doctor.py      自检
  netguard.py    出网守卫
  cli.py         命令行

tools/make_synthetic.py   合成数据（只验证链路，不证明结论）
tests/                    55 个用例（22 核心 + 29 安全 + 4 端到端）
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
| 6 | 不出网 | socket 出网入口全部替换为抛异常 | `test_connect_is_blocked` 等 4 条 |
| 7 | 整轮采集零出网 | 跑完采集器后 `attempts() == []` | `test_full_collector_run_makes_zero_attempts` |
| 8 | 采集路径不碰网络模块 | AST 扫描 import | `test_collection_path_does_not_import_socket` |
| 9 | TTL 到期真删 | `secure_delete=ON` + WAL checkpoint + VACUUM | `test_purge_physically_removes_blob` |
| 10 | 体量有上限 | 单日条数上限 + 单条载荷上限，超了直接丢并记账 | `test_daily_cap_enforced` |
| 11 | 拿不到加密就拒绝启动 | fail closed，绝不静默降级成明文 | `test_missing_dpapi_raises_instead_of_downgrading` |
| 12 | 明文模式必须自曝 | 库内写 `insecure=1`，doctor 报 critical | `test_insecure_mode_is_recorded_and_flagged` |
| 13 | 排除路径在产生事件前就拦住 | 探针层过滤，不是入库后过滤 | `test_excluded_app_produces_no_event` |
| 14 | 账本不出现完整路径 | `display_label` 只留最后一段 | `test_ledger_labels_have_no_directories` |
| 15 | 不要管理员权限 | 普通用户运行；doctor 检测提权并警告 | `test_not_running_as_admin` |
| 16 | 单个探针卡死不能拖垮进程 | 看门狗线程 + 超时丢弃 + 停用 | `test_guarded_call_times_out_and_disables` |
| 17 | 单个探针抛异常不能拖垮进程 | 每探针 try/except + 计数 | `test_sensor_exception_does_not_kill_collector` |
| 18 | 路径不能当 SQL | 全部走参数绑定 | `test_sql_injection_in_path_is_harmless` |
| 19 | 预测不能偷看未来 | `predict()` 内部跳过 `started_at >= now` | `test_leakage_guard` |

静态扫描（4、5、8）用 `ast` 解析，不匹配字符串——否则文档里写一句
"我们不做 BitBlt" 就会让测试翻车。

---

## 已知局限（M0 明确不做的）

| 局限 | 影响 | 打算什么时候解 |
|---|---|---|
| 最近文件只有文件名，没有完整路径 | 同名文件会合并 | M1（`IShellLink` / 文件句柄监视）|
| 没有文件关闭信号 | "未闭合循环"只能靠时间衰减近似 | M1（ETW FileIO 抽样）|
| 没有应用内文档识别 | 只知道你在 VS Code，不知道在哪个文件 | M1（UI Automation，谨慎）|
| 没有跨设备 | 手机上的未读消息接不进来 | v2 |
| 没有执行层 | 这是特性，不是缺陷 | 等 recall@10 ≥ 30% |

---

## 下一步

1. **跑两周真数据**，然后看 `replay`。
2. `recall@10 ≥ 30%` → 进 M1：接上完整路径 + 文件关闭信号，然后写 L0 预取。
3. `< 30%` → 先分析是"特征不够"还是"行为本来就不可预测"（看 `新颖率`）。
   新颖率 > 50% 的话，不是模型的问题，是这条路本身不成立。

---

## 一句话

M0 的价值不是它做了什么，是它**能多便宜地告诉你这条路不通**。
两周、零执行层代码、一个退出码。
