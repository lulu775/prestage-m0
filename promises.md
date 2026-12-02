# 承诺表（promises.md）

审计的终止条件不是"没有发现漏洞"，而是**表里没有未分类的行**。
判据：任何以"防 / 保证 / 阻断 / 无法"开头的句子，必须能指到一条测试；
指不到的，改成"尽力而为"，或者删掉。

只有两类进承诺表：**不变量**（测试破了就红）和**非目标**（明写不防什么、代价是什么）。
其余是**护栏**：尽力而为的黑名单 / 检测 / 告警，明确不构成保证。
可靠性、可用性、卫生项不是安全承诺，单列在最后，不参与这张表。

## 不变量（INV）

| ID | 断言 | 证据（测试名） |
|---|---|---|
| INV-01 | 事件 payload 与资源 key 只以 DPAPI 密文落盘，库里没有路径/文件名明文 | `test_path_and_name_hidden`、`test_encryption_is_what_hides_it` |
| INV-02 | 窗口标题从不落盘；`foreground_title_digest` 是唯一出口且无人调用 | `test_title_never_reaches_store`、`test_default_config_stores_no_title` |
| INV-03 | 剪贴板只读格式，从不读内容 | `test_clipboard_reads_format_only`、`test_clipboard_kind_is_a_label_not_content`、`test_clipboard_sensor_emits_only_kind` |
| INV-04 | 代码里不出现屏幕捕获 API | `test_no_screen_capture_in_code` |
| INV-05 | 采集路径不 import socket | `test_collection_path_does_not_import_socket` |
| INV-06 | TTL 到期后数据真的被删除（secure_delete + VACUUM / wipe） | `test_ttl_deletes_old_events`、`test_purge_physically_removes_blob`、`test_secure_delete_is_on`、`test_wipe_removes_everything` |
| INV-07 | 拿不到 DPAPI 时拒绝启动，绝不静默降级成明文 | `test_missing_dpapi_raises_instead_of_downgrading` |
| INV-08 | 明文模式必须在库内留 `insecure=1`，doctor 报 critical | `test_insecure_mode_is_recorded_and_flagged` |
| INV-09 | 排除路径在产生事件之前就被拦住（前缀边界安全） | `test_excluded_app_produces_no_event`、`test_is_excluded_prefix_boundary` |
| INV-10 | 账本标签不出现完整路径 | `test_ledger_labels_have_no_directories` |
| INV-11 | 路径不能当 SQL（全部参数绑定） | `test_sql_injection_in_path_is_harmless` |
| INV-12 | 预测不偷看未来事件 | `test_leakage_guard` |
| INV-13 | 数据目录与库文件的 DACL 只含当前用户（跨用户边界） | `test_data_dir_is_protected_and_owner_only`、`test_db_file_inherits_owner_only` |
| INV-14 | ACL 加固失败就拒绝启动 | `test_hardening_failure_refuses_to_start` |
| INV-15 | 日志里的路径/URL/长哈希被替换（msg / exc_info / stack_info / 正反斜杠） | `test_logger_filter_redacts_at_the_handler`、`test_exc_info_is_redacted`、`test_stack_info_is_redacted`、`test_forward_slash_path_is_redacted` |
| INV-16 | 探针异常只记类型名，不记异常消息 | `test_sensor_exception_message_never_enters_logs` |
| INV-17 | 库打不开时 doctor 不能报"全部正常" | `test_doctor_reports_store_open_failure` |
| INV-18 | ACL 校验 fail closed（拿不到 SID / 读不出唯一 SID 都算失败） | `test_verify_fails_closed_without_sid` |

## 护栏（GUARD，不进承诺表）

| ID | 尽力而为的边界 | 证据 | 明确不保证 |
|---|---|---|---|
| GUARD-01 | 替换常用 socket 出网入口（TCP/UDP/DNS/反查） | `test_connect_is_blocked`、`test_create_connection_blocked`、`test_dns_is_blocked`、`test_udp_sendto_is_blocked`、`test_reverse_dns_is_blocked`、`test_uninstall_restores` | 不是防火墙；ctypes 直调 `ws2_32`、复制底层 fd、内核驱动都可绕过 |
| GUARD-02 | 检测是否以管理员身份运行并告警 | `test_not_running_as_admin` | 拦不住用户自己提权；提权后爆炸半径变大 |

## 非目标（NONGOAL，明写不防）

| ID | 不防什么 | 代价 / 边界说明 |
|---|---|---|
| NONGOAL-01 | 同用户、同权限的恶意代码（木马、DLL 注入、调试器、读进程内存、替换依赖） | DPAPI 绑定当前用户，ACL 也只区分用户：以你身份跑的代码两样都能绕过。这是本机非沙箱架构的直接后果。 |
| NONGOAL-02 | 管理员 / SYSTEM / 内核 / 物理接触 / 内存取证 | 这些主体可以冒充当前用户或直接读文件，任何用户态加密都挡不住。 |
| NONGOAL-03 | 网络层强制隔离（防火墙、出站白名单、流量审计） | netguard 是进程内护栏，只防依赖库手滑；不防刻意绕过。 |
| NONGOAL-04 | 防篡改、防删除、可否认性 | 当前用户可以删库或改库；需要外部备份/签名才有完整性。 |
| NONGOAL-05 | 导出文件的保密性 | `export` 输出的是解密后的明文标签，只适合受控环境；CLI 已在 stderr 警告。 |
| NONGOAL-06 | 供应链完整性（依赖被替换、构建被改） | 没有签名/可复现构建校验；默认信任安装环境。 |

## 可靠性 / 可用性（不属于安全承诺表）

| ID | 断言 | 证据 |
|---|---|---|
| REL-01 | 单探针异常不会杀死采集器 | `test_sensor_exception_does_not_kill_collector` |
| REL-02 | 普通存储故障按 1s→60s 退避；连续 5 次失败停机；`.prestage-state/` 留标记；doctor 可报 | `test_store_failure_backs_off_then_halts`、`test_doctor_reports_previous_storage_failure`、`test_cmd_run_returns_nonzero_when_halted` |
| REL-03 | 干净结束的采集清除上一次失败标记（只有 BUSY 重试也算干净） | `test_clean_run_clears_stale_failure_mark`、`test_busy_only_run_clears_stale_failure_mark` |
| REL-04 | 单拍事件总量硬上限 4096；单日条数 / 单条载荷上限 | `test_single_tick_batch_is_bounded`、`test_daily_cap_enforced`、`test_oversized_payload_dropped`、`test_cap_survives_reopen`、`test_cap_survives_purge`、`test_cap_resets_after_wipe` |
| REL-05 | 单探针看门狗：超时丢弃、连续超时停用 | `test_guarded_call_times_out_and_disables` |
| REL-06 | 长跑资源曲线（句柄 / 工作集 / 线程 / 库体积） | `test_no_structural_leak_over_1500_ticks`、`test_purge_keeps_db_bounded` |
| REL-07 | 锁屏判定双信号 + 2 次迟滞 | `test_session_hysteresis_ignores_single_blip`、`test_desktop_state_signals` |
| REL-08 | 默认 logger 不向宿主 stderr 输出（NullHandler） | `test_default_logger_has_null_handler` |
| REL-09 | schema 版本不匹配时拒绝启动（临时策略；M1 改为归档旧库） | `test_future_schema_is_refused` |
| REL-10 | BUSY / LOCKED 不计入停机、批次保留补写；READONLY / FULL 首次即停 | `test_busy_is_not_counted_as_failure_and_keeps_batch`、`test_busy_batch_is_written_after_lock_released`、`test_locked_is_treated_like_busy`、`test_readonly_halts_immediately`、`test_disk_full_halts_immediately`、`test_real_sqlite_busy_is_recovered` |
| REL-11 | 数据提交成功后账本写失败不影响返回值与统计（缺陷 A） | `test_ledger_failure_does_not_fail_committed_write`、`test_throttle_ledger_failure_is_not_a_store_failure` |

## 采集面（读什么，v0.3.9 起）

审计先看这张表：系统能"看见"的东西只有这些。

| 探针 | 读什么 | 不读什么 | 默认 |
|---|---|---|---|
| `session` | 桌面状态（是否锁屏） | — | 开 |
| `foreground` | 前台进程的 exe 路径 | **窗口标题**（`foreground_title_digest` 存在但无人调用） | 开 |
| `idle` | 最后一次输入距今多少秒 | 输入了什么 | 开 |
| `network` | 网卡 IPv4 前缀 / 接口索引 | 流量、目标地址、内容 | 开 |
| `recent_files` | `%APPDATA%\...\Recent\*.lnk` 的目标路径 | 文件内容 | 开 |
| `comdlg` | `HKCU\...\ComDlg32\OpenSavePidlMRU` 的 PIDL → 路径 | 文件内容；不写注册表 | **关**，需 `--enable-comdlg-files` |
| `clipboard` | 剪贴板里有哪些格式 | **内容**（从不 `GetClipboardData`） | 开 |
| `processes` | 进程名 / 父进程名 / 是否有可见窗口 | **命令行参数** | 开 |

`comdlg` 是 v0.3.9 新增的**新采集面**：数据类别与 `recent_files` 相同（用户自己
选过的本地文件路径），只是覆盖面更大（走标准打开/保存对话框的都会被记下）。
它受同一套不变量约束：payload 走 DPAPI 密文（INV-01）、排除前缀在产生事件之前
拦截（INV-09）、TTL 到期物理删除（INV-06）。**默认关闭**，要显式开。

## 审计备注

- 给审计者：代码 + 本表 + README 的威胁模型，不要给 CHANGELOG。CHANGELOG 是说服材料，不是证据。
- 时间盒：半天。动作只有一句："这一行的证据在哪？"找不到就标记，不展开新审计。
- 版本：v0.3.2。本轮只实现 REL-10/11（交接文档的缺陷 A/B）；schema 归档（REL-09 的替代方案）仍 parked。
  下一轮审计如果还要做，只审 REL-10 的错误码分流：BUSY 不计数、FATAL 立即停、批次补写这三条各有测试。
