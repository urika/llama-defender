# Qwen4-35B 上下文阈值收紧 + idle-release 缩短（2026-12-11）

> 触发：用户问「当前配置是否最优」→ 逐项验证四项存疑旋钮 → 按证据改 conf。
> 涉及：`configs/splash-qwen4-35b.conf`（生产档）、`manage.sh`（`cmd_current` 显示）。
> 环境：Splash 1.7.8 + `unsloth/Qwen4-35B-A3B-GGUF:UD-IQ4_XS` + RadixArk DFlash2，M5 Pro 48GB。

---

## 一、验证证据

所有探针为**高熵随机文本**（汉字/谚文/假名/西里尔/希腊/拉丁/数字/符号随机混排），
目的：最大化 distinct n-gram，从而最大化 PLE row staging。不同臂用**不同随机种子**，
避免跨臂前缀缓存复用。探针直连引擎 `:8081`（绕开代理上下文治理），`/tokenize` 精确计 token。

### 1. PLE 查找表 row cache（`--ple-memory`）—— 零收益，不采纳

先厘清事实：**查找表本来就在 SSD 上**，这是 Splash 默认行为，无需任何参数：

```
Table per_layer_token_embd.weight streams from its file: 10986 MiB stay on the SSD;
  row cache of 2097152 rows in 198 MiB, the most --ple-memory auto takes; 32 readers.
```

GGUF 头实测（`per_layer_token_embd.weight` 单张量独占 shard 2）：160,003,584 行 × 128 元素
IQ4_NL = **72 B/行** → 11,520,258,048 B（与张量大小逐字节吻合）。引擎含开销按 **99 B/行**
计（198 MiB ÷ 2,097,152 行）。

| 指标 | Arm A（auto，198 MiB） | Arm B（`--ple-memory 512M`） | Δ |
|---|---:|---:|---:|
| row cache | 2,097,152 行 / 198 MiB | 5,411,401 行 / 511 MiB | +3.31M 行 |
| prompt tokens | 150,362 | 150,366 | ≈ |
| prefill 吞吐 | 1966.8 tok/s | 1929.6 tok/s | **−1.9%** |
| **SSD 权重读** | **126.8 MB** | **128.4 MB** | **+1.3%（没降）** |
| `fixed` 账户 | 21.22 GiB | 21.53 GiB | **+313.5 MiB** |
| denied / pressure | 0 / normal | 0 / normal | — |

**判读**：SSD 读没降 ⇒ auto 的 198 MiB 对 150K prompt **根本没溢出**。反推实际行数
126.8 MB ÷ 72 B ≈ 176 万行 ≈ **11.7 行/token**，低于 auto 的 209.7 万行上限。
外推到实用上限 213K：需 ~249 万行，溢出 ~39 万行 = 28 MB 额外读盘 ≈ 6–9 ms，
摊在 ~110 s prefill 上 **<0.01%** ⇒ 即便在上限场景也无可测收益。**+313.5 MiB 纯浪费。**

附带量化了「查找表在 SSD」的代价：150K prefill 读盘 126.8 MB（0.84 MB/1K token）
≈ 25–40 ms，占 76 s prefill 的 **~0.05%** ⇒ PLE-on-SSD 不是瓶颈。

### 2. `--verify-rows all` vs `auto` —— 无可测差异，保持 `all`

| | prefill | SSD 读 | denied |
|---|---:|---:|---:|
| `all`（生产） | 1958.5 tok/s | 128.0 MB | 0 |
| `auto` | 1928.3 tok/s | 127.6 MB | 0 |

1.5% 差异**不是 verify-rows 造成的**，与「引擎启动路径」完全相关：idle-release 重载后跑的两次
（1966.8 / 1958.5）vs 全新重启后跑的两次（1929.6 / 1928.3）——组内 0.4%、组间 1.5%。
**完整性校验零可测代价 ⇒ 保持 `all`。**

### 3. 213K–236K 区间 —— 干净区止于 ~214K，代理上限偏松

| prompt tokens | prefill | wall | denied | pressure | kv |
|---:|---:|---:|---:|---|---:|
| 149,889 | 1958.5 tok/s | 78.2 s | 0 | normal | 1.61 GiB |
| **214,375** | 1860.6 tok/s | 117.2 s | **0** | **normal** | 2.28 GiB |
| **230,102** | 1850.8 tok/s | 126.6 s | **131** | **warning** | 3.21 GiB |

三档全部 **0 failed / 0 timeout**（请求都能完成），但 230K 进入劣化区（denied churn + pressure 翻 warning）。
旧代理阈值放行到 ~230K（`PROXY_CHARS_SATURATION` 380000 ÷ 1.65）和 ~236K
（`PROXY_OOM_SAFE_TOKENS` 195000 → 390K chars ÷ 1.65），**已越出干净区**。

顺带更正 conf 旧注：「213K 约 2.6 分钟 / 26.2GB」→ 实测 214K 是 **117 s / 23.5 GiB**。

### 4. `--idle-release` 机制与代价 —— 缩短划算

用 `--idle-release 120`（秒）验证，避免等 30 分钟：

| 步骤 | 结果 |
|---|---|
| 权重已载 → 热请求 | **0.10 s**（fixed 21.22 GiB） |
| 空闲 150 s | fixed **21.22 → 2.31 GiB（释放 18.91 GiB）** ✅ |
| 释放后首请求 | **3.05 s**（含权重重载） |
| 紧接着第二请求 | 0.09 s（已热） |

**代价 = +2.95 s，只在「空闲间隔 ≥ 阈值」时付一次。** 活跃会话（每几分钟一个请求）
30m 与 120m 都不触发；只有 30–120 min 的真闲置窗口有差别——而那正是宿主最缺内存时
（同日实测 `Pages free` 81 MB / swap 3,997 MB / 压缩器 10.4 GB）。故提前 4× 释放。

### 5. `--max-cache-disk 16G` —— 无证据表明是约束，不改

KV spill 计数器在 150K / 214K / 230K 三档**全为 0**
（`splash_kv_spill_converted_total=0`、`splash_disk_spilled_kv_read_bytes_total=0`）
—— SSD KV 缓存从未被触发。磁盘虽有 265 GiB 空闲，但**没有证据说 16G 不够**。

---

## 二、变更内容

### `configs/splash-qwen4-35b.conf`

| 项 | 旧 | 新 | 依据 |
|---|---:|---:|---|
| `PROXY_CHARS_SATURATION` | 380000 | **340000** | ~230K → ~206K 真实 token |
| `PROXY_OOM_SAFE_CHARS` | 390000 | **346000** | ~236K → ~210K 真实 token |
| `PROXY_OOM_SAFE_TOKENS` | 195000 | **173000** | est 硬线（=346K ÷ 2.0） |
| `--idle-release` | 120m | **30m** | 释放 18.91 GiB 提前 4× |
| `PROXY_MAX_REQUEST_BYTES` | 1048576 | 不变 | 1MB ≈ 349K 中文字符，与新 OOM_SAFE_CHARS 对齐 |
| `--verify-rows` / `--max-cache-disk` | all / 16G | **不变** | 见证据 2、5 |

注释同步：
- 新增「降内存试验（续）」段的**已被推翻**标注（原写「保留 `--weights auto`」，实为移除；
  勿据旧文重加，会重演 TTFT p95 0.023 s→10.4 s 的 ~450× 尾部回退）
- 更正 213K/26.2GB 旧数据为实测 214K/117 s/23.5 GiB
- 补记 `--ple-memory 512M` 零收益、`--verify-rows` 无差异
- 更正 `PROXY_MAX_REQUEST_BYTES` 注释（旧注「~600K 中文字符」按 3 字节/字算错，实为 ~349K）
- `CONFIG_DESC` 同步实测口径

### `manage.sh`（两处显示块，均不碰启动路径）

`LLAMA_KV_K` / `LLAMA_KV_V` **只在 `_start_llama_server()` 被消费**（`--cache-type-k/v`），
splash / kapitsa / dflash-mlx / mlx-vlm 都不消费，但原先两处显示都暗示它们已生效
（Splash 实际用引擎自带 `--kv-format`，默认 int8）：

| 位置 | 原 | 现 |
|---|---|---|
| `cmd_switch` 配置详情块 | `KV: K=q8_0, V=q8_0` | llama-server 显示实际值；其余显示 `KV: 由引擎自管（<backend> 不消费 LLAMA_KV_K/V）` |
| `cmd_current` 环境变量转储 | `LLAMA_KV_K=q8_0, LLAMA_KV_V=q8_0` | 值保留（原样转储属事实陈述）＋ 尾注 `# 未生效：<backend> 不消费（仅 llama-server 用 --cache-type-k/v）`；llama-server 不加注 |

`rapid-mlx` 分支（`RAPID_MLX_KV_*`）不变。

---

## 三、验收

- `bash -n manage.sh` 语法通过；`./manage.sh current` / `./manage.sh switch` 输出正确
- `cmd_current` 五个后端分支逐一验证（抽取真实函数体 + 注入变量，**不切生产 conf**）：
  `llama-server` 无标注 / `splash`·`kapitsa`·`dflash-mlx` 标注「未生效」/ `rapid-mlx` 走原分支
- `python3 ../swe-eval/scripts/capability_audit.py` → **exit 0**（全部 conf 面能力在位）
- 引擎日志确认 row cache 回到 auto `2,097,152 rows in 198 MiB`（无 `--ple-memory` 覆盖）
- 代理 `state=healthy / ready=true`，引擎 `splash_ready=1 / metal_healthy=1`，
  `requests_failed=0 / timed_out=0`
- 生产 conf 未被实验污染：实验臂 conf（`-ple512m` / `-vr` / `-idle`）用完即删

## 四、回滚

| 变更 | 回滚动作 |
|---|---|
| 三项代理阈值 | 改回 `380000 / 390000 / 195000` ＋ `./manage.sh reload`（SIGHUP 热生效，**无需重启后端**） |
| `--idle-release` | 改回 `120m` ＋ `./manage.sh restart` |
| `manage.sh` 显示 | 还原 `elif` 分支 |

## 五、合规记录

每轮引擎重启前均过**三查**（`docs/05-operations-changelog/engine-restart-coordination-20260906.md`）：
① 无 `run_agent`；② 引擎 20 s/60 s 请求增量 0；③ 代理 healthy。
批跑权威状态 `exp-20261210-confirmatory-k5` = **`state=done`**（105/105 analyzed、
`running=0`、`in_flight=[]`、`driver_alive=false`、末次运行 140 分钟前），
`session_registry list` 无活跃会话 ⇒ 冻结窗口未激活。

> 注：改 conf = **换世代**，swe-eval 世代门须对新世代重过；本次无在飞批跑受影响。
> 遗留：`results/probes/.../sampler-confirmatory-r2.jsonl` 的采样进程（PID 5281）在批跑结束后
> 仍在写，属残留，不影响本次结论。
