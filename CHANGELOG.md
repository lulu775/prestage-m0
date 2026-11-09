# 变更记录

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
