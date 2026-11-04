# 会话缓存 TTL + 日志轮转/清理 + 批间重置（2026-11-04）

> 状态：**已落地并实机验收**。涉及新增 `session_cache.py`、`manage.sh` 两个新命令
> （`rotate-logs` / `cleanup-logs`）、三个新旋钮（`PROXY_SESSION_CACHE_*`），
> 以及批间重置脚本 `tools/reset-backend-cache.sh` 的首次批界实跑。

## 1. 起因：缓存的"退出机制"盘点

2026-11-04 体检把整个栈的缓存层逐层过了一遍，发现**四层里只有两层真的会退出**：

| 层 | 原退出机制 | 体检结论 |
|----|-----------|----------|
| 引擎 Metal KV 池 | `kv_extent_releases` 6 次 / `kv_pages_moved` 510 次 | **事实上无退出**：`kv_reclaimable_bytes=0`、`kv_free_allocated_pages=35` ⇒ 池饱和且无回收候选 |
| 引擎 recurrent state | `state_evictions_total` 190（30s 内 +8） | ✅ 唯一健康的自愈路径 |
| 引擎 SSD 层（16GiB 配额） | `cache_resource_suspensions=0`（**不挂起**） | ⚠️ 配额满**不报错不挂起**，只是"新 prefix 进不来" ⇒ 命中冻结（43,168 卡死）→ 每轮冷 prefill 50–95s |
| `--idle-release 120m` | 只 unwire 权重 | ❌ **不释放 KV/state** ⇒ 进程内占用单调增长 |
| 代理 `_SESSION_LAST_MESSAGES` | 条数上限 1000（FIFO，内联在 pipeline） | ❌ 只封**条数**不封**体量**（单条快照随上下文线性增长，MB 级）；且**无时间维度** |
| 代理 `_LOOP_SESSION_STATE` / `_SESSION_REQUEST_COUNT` | 无 | ❌ **既无 TTL 也无条数上限** ⇒ 每个新 session_id 永久占一条 |
| 磁盘日志 | 代理日志有轮转（50MB×3） | ❌ splash 的 `logs/llama-server.log` **无轮转**（曾涨到 272MB）；`logs/diag` 2.1GB、`logs/ctx_case` 每次门跑一个目录、`cloud_errors_*.jsonl` 每日不删 ⇒ **仓库 logs/ 共 2.9GB，且无任何清理入口** |

## 2. 本轮落地（三项）

### 2.1 批间重置（脚本已就位，本轮完成首次批界实跑）

`tools/reset-backend-cache.sh --yes --drain-wait 30`：优雅停后端 → 清 `~/Library/Caches/Splash/prefix-cache`
→ 重启 → 4 项验收。本轮实跑结果：

```
重置前：memory_current 27.19GB / KV 4096 页 / denied 累计 34,948
重置后：memory_current 23.76GB / KV 256 页 / denied_reservations=0 / disk_used=0
        4 项验收全过 ✅（ready / Metal≤预算 / denied=0 / KV 已清零）
```

### 2.2 代理会话表 TTL + 容量退出（新增 `session_cache.py`）

| 旋钮 | 默认 | 作用 |
|------|------|------|
| `PROXY_SESSION_CACHE_TTL_S` | `3600` | 会话闲置超时 → 三张表的条目一并淘汰 |
| `PROXY_SESSION_CACHE_MAX_ENTRIES` | `1000` | 每表条数上限（最旧先走） |
| `PROXY_SESSION_CACHE_MAX_CHARS` | `32000000` | `_SESSION_LAST_MESSAGES` **总字符**上限（补上体量维度） |

设计要点：

- **调用方零改动**：三张表仍是普通 dict、值结构不变（快照仍是 `list[dict]`，计数仍是 int）；
  `_SESSION_LAST_MESSAGES` 的写入收敛到 `session_cache.store_last_messages()`（取代原先内联的
  "条数>1000 就 pop 最旧"），`_LOOP_SESSION_STATE` 收敛到 `session_cache.set_loop_state()`；
- **sweep 自带 60s 节流**，由写路径（touch）触发，不在读路径上做功；
- 淘汰顺序：先 TTL 过期，再容量（总字符 → 条数），最旧的先走；
- 三个旋钮在 `proxy_config.CONFIG_REGISTRY` 注册（可 SIGHUP 热生效），默认值见
  `docs/06-reference-metrics/config-parameters-guide-20261017.md` §11.6b。

**测试**：新增 `test/unit/test_session_cache.py`（8 例：TTL 过期/新鲜会话存活/TTL=0 关闭/
节流/体量上限逐出最旧/条数上限/值结构不变/统计接口）—— unit **2230 passed**（原 2222 + 8）。

### 2.3 日志轮转 + 清理命令（`manage.sh`）

**轮转**（`manage.sh rotate-logs`，并已挂到 `_start_splash` 启动前与 watchdog 每轮）：

- **copytruncate**（不是 mv）：后端子进程的 stdout 是 shell 重定向打开的 fd，mv 换名后子进程仍写旧
  inode ⇒ 空间不释放；copytruncate 保留 inode，只清内容 ⇒ 正在写的进程不丢 fd；
- `.1` 备份**只保留尾部 50MB**（`tail -c`），否则备份会跟原始文件一起膨胀、磁盘不封顶；
- 口径与代理一致（50MB × 3 份），受 `LOG_ROTATE_MB` / `LOG_ROTATE_KEEP` 覆盖。

**清理**（`manage.sh cleanup-logs [--keep-days N] [--keep-ctx-runs K] [--include-evidence] [--dry-run]`）：

- 分层保护，避免误删有引用价值的数据：
  - **永久保护**：`logs/diag/{sessions,experiments,hbe}.jsonl` —— `sessions.jsonl` 是 rerun gate 的
    `epoch_count` 口径来源（删了门禁就失真）；
  - **默认保护**：`logs/diag/{evidence-exp9,archive,archive-req}/` —— 5 份设计文档引用了这些路径；
    需要清理时显式加 `--include-evidence`；
  - **默认清理**：`logs/diag/{manifest,orig,ledger,index,chunks,lcp_trace}/`（高频增长、可再生）+
    `logs/ctx_case/run-*`（只留最近 N 次）+ `logs/cloud_errors_*.jsonl`（超保留期）；
- 本轮实跑：`--keep-ctx-runs 20` → 清理 21 项、释放 59MB（`logs/ctx_case` 113MB → 60MB）。

## 2.4 施工中踩到的死锁（已修 + 已加回归测试，务必留档）

首版把 `session_cache` 的取锁写成**阻塞式** `lock.acquire()`，并在 `lifecycle` 的计数自增处
（`with _ps._state_lock:` **块内**）调用 `touch_session_cache()` → 内部 sweep 再次 acquire
**同一把锁**。而 `proxy_state._state_lock` 是 **`threading.Lock()`（非可重入）**
⇒ 同线程自死锁 ⇒ 持锁不放 ⇒ 后续请求全部阻塞在 `_state_lock`（并发信号量 max=1 也被占住）
⇒ **整条代理管线挂死**：实测真实请求 20s 全超时（http=000）、引擎完全收不到请求、
`/v1/models` 仍 200（不经过管线，故"看起来还活着"）。

**发现途径**：pre-commit 的 ctx-case 门（影子代理 + mock）报 `socket.timeout` —— 门禁先于生产发现。

**修复**：
1. `session_cache` 全部改为**非阻塞**取锁（`_try_lock()`）：拿不到锁就"跳过本次清理/直接写"，
   **绝不等待**；调用方是否持锁由它自己决定，本模块不假设。
2. `lifecycle` 的 `touch_session_cache` 移出锁块。
3. 回归测试 `test_no_deadlock_when_caller_holds_state_lock`（用 daemon 线程 + 2s 超时，
   回归时**失败**而不是挂住整套单测）。

代价：事故窗口内生产代理不可用（约 5 分钟），批期请求被中断，客户端重试后恢复。

## 2.5 批界自动重置闸（新增 `tools/batch-boundary-reset.sh` + 批跑侧接入）

上一版只做了"人工记得跑"。本轮把重置**接进批跑流程**，且**由闸脚本自己判断该不该重置**。

### 闸脚本 `tools/batch-boundary-reset.sh`

| 环节 | 行为 |
|------|------|
| 总开关 | `BATCH_RESET_ENABLED=0` 可关（默认开） |
| 适用性 | 只有后端暴露 `splash_*` 指标才动作；非 splash 后端 → 直接跳过（不重启） |
| 判据 | `splash_disk_used_bytes / disk_limit ≥ 阈值`（默认 90%）**或** `memory_current / memory_limit ≥ 阈值` **或** `denied_reservations > 0` ⇒ dirty |
| 节流 | 距上次重置 < `BATCH_RESET_MIN_INTERVAL_S`（默认 2h）→ 跳过 |
| 动作 | `tools/reset-backend-cache.sh --yes --drain-wait N` |
| **fail-open** | 任何失败只告警、退出码恒 0 —— **绝不因重置失败而打断批跑** |
| 演练 | `BATCH_RESET_DRY_RUN=1` 只报判据不动手 |

> 关键设计：**不该重置就什么都不做**。一次重置 = 一次冷 prefill（30–50s）+ 模型重载，
> 无谓触发会拖慢批跑；所以判据由引擎真实水位驱动，而不是定时。

### 批跑侧接入（swe-eval）

`scripts/run_agent.py` 新增 `_llama_stack_batch_reset(reason)`（fail-open，栈路径可用
`LLAMA_STACK_DIR` 覆盖，默认 `/Users/jinsongwang/APP/llama.cpp`），两个调用点：

- **批界**：批跑互斥锁拿到之后、任务循环之前 —— 清掉**上一批**的累积；
- **任务界**：每个任务开始前 —— 上一任务可能把引擎推到上限附近（实测 8–16h 顶满，
  而单批可能跑十几小时 ⇒ 只在批界重置不够）。

任务界调用同样走"闸脚本自判"：水位没到就零成本跳过。

## 3. 验收

```
bash test/run_tests.sh --unit        → 2231 passed（config sentinel 零漂移 ✓，含死锁回归 1 例）
bash test/run_tests.sh --signature   → all 185 function signatures preserved ✓
bash test/run_tests.sh --snapshot    → all behavior snapshots match ✓
bash test/run_tests.sh --ctx-case    → PASS 41（整套；修复前 socket 超时）✓
manage.sh rotate-logs                → 272MB → live 0B + .1 50MB（引擎后续仍正常写同一 inode ✓）
manage.sh cleanup-logs --dry-run     → 分层保护生效（证据子树与 rerun gate 输入未纳入）
tools/reset-backend-cache.sh --yes   → 批界重置 4 项验收全过（denied=0 / KV 256 页）
tools/batch-boundary-reset.sh        → 干净态跳过（未达阈值）/ 阈值强制 1% 时判 dirty（dry-run 不动手）
```

服务现状：proxy 200 / backend 200 / `splash_ready=1` / `memory_pressure=normal` / `denied_reservations=0`。

## 4. 遗留（未做，需另行决策）

1. **引擎侧 KV/state 仍无自愈**：`--idle-release` 只释放权重，Metal 池饱和后只能靠批间重启
   （脚本已就位，但需人工/批跑脚本在批界调用）。
2. **SSD 配额 16GiB 仍会被填满**：净增速 ≈0.45GiB/h ⇒ 约 36h；批间重置是唯一的清零手段。
3. **轮转的周期性触发依赖 watchdog**（当前 watchdog 未运行）；无 watchdog 时需外部定时调用
   `manage.sh rotate-logs`（可挂 launchd）。
4. **epoch 折叠阈值保持 150000 不动**（rerun gate `--max-epoch-collapse` 默认 0，一次折叠即判批次失败）。

## 5. 参考

- `docs/06-reference-metrics/config-parameters-guide-20261017.md` §11.6b（新旋钮）
- `docs/05-operations-changelog/splash-memory-budget-tuning-20261104.md`（引擎侧三段调优 + 批间重置脚本）
- `docs/05-operations-changelog/unit-test-live-backend-leak-20261104.md`（单测不得触达真实后端）
- `tools/reset-backend-cache.sh`（批间重置脚本）
