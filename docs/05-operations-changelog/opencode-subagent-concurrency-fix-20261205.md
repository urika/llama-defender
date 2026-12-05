# OpenCode 多 subagent 并发：会话隔离与代理并发闸门修复

> **日期**: 2026-12-05
> **范围**: 代理会话身份、并发闸门、dedup、指标、RESCUE 分类
> **关联缺陷**: DEF-334 / DEF-335 / DEF-336 / DEF-337 / DEF-338 / DEF-339
> **触发场景**: OpenCode 客户端启动多个 subagent 后，主 agent 响应严重劣化

---

## 一、问题现象（修复前实测）

OpenCode 主 agent + 多个 subagent 并发跑时，**模型服务本身正常**（质量探针
`17×23 → 391` ✓、后端 `/health` ok、0 ERROR），但代理层出现三类劣化：

1. **9 个逻辑会话塌缩成 1 个代理会话 key**（DEF-334）
2. **所有会话在容量 1 的全局闸门上串行**，队首阻塞（DEF-339）
3. **跨会话同 body 互杀 429**（DEF-335）

### 1.1 会话身份塌缩（根因）

代理只读 `X-Claude-Code-Session-Id`，而 OpenCode 发的是自己的头：

```
x-opencode-session-id: ses_dbc6f2e60ffe…   ← 本请求归属的会话（主/子代理各自独立）
x-session-id:          ses_dbc72e3f6ffe…   ← 父/亲和会话
x-parent-session-id:   ses_dbc72e3f6ffe…
x-session-affinity:    ses_dbc72e3f6ffe…
```

代理一个都不读 ⇒ 落到无头回退 `md5(ip:ua:date)` ⇒ **当天同 UA 的所有会话合并**。

实测 317 个 opencode POST → 9 个不同 `x-opencode-session-id`、4 个 `x-session-id`、
2 个 parent，**全部记在 `cli_027485a6` 一个 key 下**（`/api/sessions` 显示
`key_source: fallback`, `turns: 40`）。

塌缩导致以下状态跨会话互串：

| 状态 | 污染实证 |
|------|---------|
| `_SESSION_LAST_MESSAGES` | `Common prefix ratio: 0.00% (current=21 msgs, previous=23 msgs)` —— previous 来自别的子代理 |
| `_SESSION_REQUEST_COUNT` | req_count 60→62→63→64 是 9 个会话的合并计数 |
| `_LOOP_SESSION_STATE` | `Loop scan: max_run=4` 跑在合并历史上 |
| `_effective_session_tier` | 一个子代理的 189K chars 把整个 key 顶成 `very_long`，抬高所有人的 loop/blocker 阈值 |
| `_SESSION_ROUTE_MAP` | route-force 对主 agent 生效 ⇒ 作用到所有子代理 |

### 1.2 并发闸门：容量 1 的全局串行

```
proxy_state.py:100   _llama_lock = threading.Semaphore(PROXY_MAX_CONCURRENT)   # 运行值 = 1
pipeline.py           with _ll:  self._do_dispatch(...)   # 包住整个后端调用（含流式中继全程）
```

`PROXY_QUEUE_ENABLED=false` ⇒ 超容量请求直接阻塞在信号量上，无排队、无优先级、无超时。

### 1.3 探针实测（修复前）

| 场景 | 客户端 TTFT | 真实后端耗时 | 闸门等待 |
|------|------------|------------|---------|
| 单请求（与主 agent 竞争） | 14.81s | 1.49s | **14.5s** |
| 单请求（竞争加剧） | 31.01s | 1.26s | **30.7s** |
| 2 并发·不同 body | 1.61s / **2.57s** | 1.00s / 1.10s | 1.35s / 2.36s |
| **直连后端 2 并发** | 0.38s / 0.09s | — | —（wall 1.03s，parallelism **1.95**） |

- 直连后端 2 路真并行 ⇒ **Kapitsa `slots=2` 有效**，瓶颈在代理
- 过代理：req1 的 TTFT(2.57s) ≈ req0 的 total(2.37s) ⇒ **严格串行、队首阻塞**
- 生产 120 条 opencode 记录：TTFT p50=5.08s / p95=53.7s / max=165s，而后端耗时仅 1.0–1.5s
  ⇒ **85–97% 的 TTFT 是排队，不是推理**

---

## 二、修复清单

| 编号 | 级别 | 改动 | 位置 |
|------|------|------|------|
| DEF-334 | P0 | 新增 `session_identity.py`：会话 key 解析增加 OpenCode 头适配 | 新文件 + `anthropic_proxy.py` do_GET/do_POST |
| DEF-339 | P1 | `PROXY_MAX_CONCURRENT=2` 与 `KAPITSA_SLOTS=2` 对齐；`PROXY_DYNAMIC_CONCURRENT_MAX=2` 锁上限 | `configs/kapitsa-qwen36-35b-4bit.conf` |
| DEF-335 | P1 | dedup key 加 session 维度 | `loop_detection.py` / `anthropic_proxy.py` |
| DEF-336 | P1 | 闸门重建收敛为单一入口 `proxy_state.rebuild_llama_lock()` | `proxy_state.py` / `reload_config.py` / `admin_server.py` |
| DEF-337 | P2 | 新增 `queue_wait_ms` 指标（闸门等待与后端耗时分离） | `pipeline.py` |
| DEF-338 | P2 | RESCUE 分类感知 thinking（截断型空正文不再重派） | `anthropic_proxy.py` |

### 2.1 会话身份（DEF-334）

`session_identity.resolve_session_key(headers, client_addr, now)` 优先级：

```
X-Claude-Code-Session-Id  →  x-opencode-session-id  →  x-session-id  →  md5(ip:ua:date)
```

**契约不变**：第 1 级与第 4 级的**字面值**与历史完全一致 ——
批跑 harness 依赖 `X-Claude-Code-Session-Id`；无头回退仍是 `cli_<md5[:8]>`。
只有 2/3 级是新增的客户端适配。`key_source` 新增 `opencode_header` /
`generic_header` 两个取值并写入诊断台账（`/api/sessions`）。

### 2.2 并发对齐（DEF-339）

```bash
export PROXY_MAX_CONCURRENT=2
export PROXY_DYNAMIC_CONCURRENT_MAX=2
```

后者的理由：Kapitsa 的并行度硬上限是 **slot 数（2）**。动态调节器若把代理闸门
抬到 4，超出的请求不会获得更多并行度 —— 排队只是从代理层挪进后端：吞吐不变，
而排队耗时对代理不可见（`queue_wait_ms` 失真），且突破 AGENTS.md §8.1 的
48GB 红线（并发 >2 不建议）。

### 2.3 闸门重建单一入口（DEF-336）

`_llama_lock` 经 `from proxy_state import *` 被**复制**到消费模块命名空间。
原先 `admin_server._adjust_concurrency` 只换 `proxy_state._llama_lock` ⇒
**真实闸门不变**、metrics 却显示新值（谎报）；`reload_config.py` 更是 new 了
**两个不同**的 Semaphore。

现在统一走：

```python
proxy_state.rebuild_llama_lock(new_max, extra_targets=())
# 换新闸门对象 + 刷新所有登记副本 + 同步 PROXY_MAX_CONCURRENT 上限值
```

`anthropic_proxy` 的 dispatcher 改用动态引用 `_ps._llama_lock`。

### 2.4 指标（DEF-337）

`BackendDispatcher._gate(lock)` 取代裸 `with lock:`，记录 `queue_wait_ms`
（与 `dispatch_latency_ms` 互补，两者之和 ≈ 客户端感知的后端阶段时延）。
等待 ≥500ms 打 `[queue_wait]` 日志行。

---

## 三、验收（修复后，生产实测）

### 3.1 并行性恢复

| 场景 | 修复前 | 修复后 |
|------|--------|--------|
| 代理 2 并发（不同 body） | req1 TTFT ≈ req0 total（串行） | parallel=**1.86–1.90**（真并行） |
| 代理 2 并发（相同 body，不同会话） | 一个吃 **429** | 两个**均成功** |
| 直连后端 2 并发（对照） | parallel=1.95 | parallel=1.69–1.95 |

### 3.2 会话身份分离

`/api/sessions` 实测：

```json
{"key": "ses_dbc4ed223ffeqsVRscgfe1WkPV", "key_source": "opencode_header", "turns": 6}
{"key": "ses_verify_main",  "key_source": "opencode_header"}
{"key": "ses_verify_sub",   "key_source": "opencode_header"}
```

主代理与子代理拿到不同 key；生产会话 key 由 `cli_0274` 变为 `ses_dbc4…`。

### 3.3 闸门等待可见

```
ts            session_id    client      ttft     dur  backend  queue_wait
08:54:30   cli_7d644909   verify-conc    726   4945     727       4205
08:54:30   cli_5a061b9c   verify-conc    792   5737     793       4931
08:54:36   cli_87089458   verify-dedup  5870   5881    5872          0
```

`queue_wait_ms` 与 `dispatch_latency_ms` 正交，排队成本首次可见。

### 3.4 动态并发锁到 2

```
[RELOAD] Semaphore rebuilt: 4 -> 2          ← 真实生效（修复前该重建对闸门无效）
metrics: {"dynamic_concurrent": {"enabled": true, "current": 2, "min": 1, "max": 2}}
```

---

## 四、运维要点

### 4.1 生效方式

会话身份 / dedup / 闸门重建 / 指标 / RESCUE 分类都是**代码**改动 ⇒ 需要**重启代理**
（`./manage.sh stop` 代理进程 + `./manage.sh start`；后端可保持运行以免重载权重）。
`PROXY_MAX_CONCURRENT` / `PROXY_DYNAMIC_CONCURRENT_MAX` 是 conf 项 ⇒ SIGHUP 热生效
（`./manage.sh reload`）。

### 4.3 顺带修复的两个既有测试基建缺陷（非 P0-P2，但阻塞 `--all` 门）

跑 `bash test/run_tests.sh --all` 时暴露的 3 个失败，经核查**与本次改动无关**
（改动前后均可复现），但会让 `--all` 门常红 ⇒ 一并修掉：

| 失败 | 根因 | 修法 |
|------|------|------|
| `integration: test_memory_reject_integration.sh` / `test_ifc_manifest_integration.sh` | 两个用例默认 `MOCK_PORT=8091`，而 8091 被**外部常驻服务**占用（`com.finwiki.wiki-qa` launchd 托管，kill 后立即被拉起）⇒ mock backend `Address already in use` | `run_tests.sh` 的 `run_integration` 在 kill 循环后复检 8091，仍被占用则改用空闲端口（8096–8099）并经 `MOCK_PORT` 传给用例 |
| `snapshot: behavior drift detected`（`clear_old_tool_results` 2 例） | `test/lib/promptfoo_env.sh` 用 `set -a; source configs/active.conf` 复刻启动语义 ⇒ conf 的**全部**变量被导出并泄漏到父 shell ⇒ 后续 tier（e2e/signature/snapshot）继承 `PROXY_CLEAR_ENABLED=false`，使 `clear_stats.reason` 从 fixture 的 `below_threshold` 变成 `disabled` | `promptfoo_env.sh` 增加 `_pf_env_capture` / `_pf_env_restore`：source 前存快照、影子代理启动后立即还原（含"快照为空"这一合法状态的判定） |

> 判定「与本次改动无关」的依据：`PROXY_CLEAR_ENABLED=false` 出现在**改动前**的
> 未提交 conf 变更里；8091 的占用者是另一个项目的 launchd 服务；两者都在
> 本次 diff 之外。

### 4.4 回归测试

```bash
bash test/run_tests.sh --unit        # 2266 通过（新增 24 例）
bash test/run_tests.sh --signature   # 需重新生成 func_signatures.json（两个签名有意变更）
bash test/run_tests.sh --snapshot
bash test/run_tests.sh --trace
```

新增单测：`test/unit/test_subagent_concurrency.py`（24 例，覆盖会话身份优先级 /
回退逐字节兼容 / dedup 跨会话 / 闸门重建 / queue_wait / RESCUE thinking 判定）。

### 4.3 后续观察项

- 48GB 内存账本：2 路并发后 KV 池占用需持续观察（当前 swap 曾达 14.7/16GB）。
  批跑期如需单流最快，可把 `PROXY_MAX_CONCURRENT` 调回 1 并 reload。
- 其他客户端若也用自有的会话头，需要按同样模式接入 `session_identity`；
  否则仍会走无头回退（当天按 UA 合并）。
