# Qwen4-35B-A3B（GGUF）+ llama.cpp 部署记录（2026-12-05）

> 配置：`configs/qwen4-35b-a3b-llamacpp.conf`（active），引擎 `tools/bin/llama-b13004/llama-server`
> 权重：`models/Qwen4-35B-A3B-GGUF/UD-Q4_K_M/`（unsloth UD-Q4_K_M，两分片 35.18 GB）
> 调研与账本：`docs/06-reference-metrics/qwen4-35b-deployment-feasibility-20261205.md`

---

## 一、为什么必须换引擎

| 候选 | 结论 | 依据 |
|---|---|---|
| brew `llama-server` 0.3.0（2026-05-31 构建） | ❌ | `strings`/`libllama` 无 `qwen4exp` |
| brew stable `llama.cpp` 1.1.0 | ❌ | formula 指向上游 2026-11-26 提交，早于 PR #33626（12-03 合并） |
| **上游 b13004 官方 macOS 二进制** | ✅ | `1.1.1-dev (build 13004, commit a105b1924)`；`libllama` 含 8 处 `qwen4exp` |
| kapitsa 0.2.28 / splash 1.5.0 / dflash-mlx 0.1.8 | ❌ | 均不识别 `qwen4_moe`（kapitsa 仅预览架构 `qwen4_exp`） |

`tools/bin/` 与 `models/` 均被 `.gitignore` 覆盖，二进制与权重不入库。

## 二、关键旗标（每条都有源码或实测依据）

```bash
--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU
--spec-type draft-mtp --spec-draft-n-max 2
--reasoning-format deepseek --no-reasoning-preserve
-np 1 -ngl 99
-c 131072 --cache-type-k q8_0 --cache-type-v q8_0
```

| 旗标 | 依据 | 实测效果 |
|---|---|---|
| `--lazy-mode on` + `-ot per_layer_token_embd=CPU` | engram 张量名见 `src/llama-arch.cpp` `LLM_TENSOR_PER_LAYER_TOKEN_EMBD`；`llama-model-loader.cpp:648` 识别单张量 engram 分片 | **RSS 28.7 GB < 权重总和 35.2 GB** → 11.5GB engram 确实未常驻 |
| `--spec-type draft-mtp --spec-draft-n-max 2` | Qwen4 GGUF 的 `block_count = 41`（40 + 1 MTP 层），head 内嵌，无需 `-md` | 启动日志 `creating MTP draft context`；**draft 接受率 0.661、mean len 2.31**（与 unsloth 的 0.68@depth2 吻合） |
| `--reasoning-format deepseek` | 代理 `anthropic_proxy.py` 消费 `reasoning_content` 转 thinking 块 | 端到端 thinking 块正常 |
| `--no-reasoning-preserve` | 模板支持"保留思考"→ llama-server **默认开启**（日志明示） | 关闭后历史思考不再回灌，省 token |
| `-np 1` | 与 `PROXY_MAX_CONCURRENT=1` 配对（AGENTS.md §8.1） | 日志 `n_slots = 1, n_ctx_slot = 131072` |
| `-c 131072` + q8_0 KV | 10 个 full-attn 层 × 2 KV 头 × (256+256)；indexer 仅 1 KV 头 × 128 | KV ≈ 1.53 GiB |

## 三、实测性能（M5 Pro / 48GB / Metal）

| 指标 | 数值 |
|---|---|
| 冷启动到就绪 | **11 s**（mmap + 懒加载） |
| decode（200 tok，temp 0） | **67.16 tok/s**（14.89 ms/tok） |
| MTP draft 接受率 | **0.661**（113/171），mean len 2.31 |
| prompt eval（27 tok） | 124 tok/s（短 batch） |
| 流式 TTFT（热） | 0.16 s |
| llama-server RSS | **28.7 GB**（权重 23.66 + KV 1.53 + Metal/slot 缓冲） |
| 权重总和 | 35.18 GB → RSS 少 6.5 GB，即 engram 未全量常驻 |

对照：kapitsa + Qwen3.6-35B-A3B 单流 148–150 tok/s（不同模型，不可直接比）；上游 rapid-mlx 在 M3 Ultra 4-bit 为 48–60 tok/s。

## 四、代理侧参数（与 48GB 内存账配对）

| 变量 | 值 | 理由 |
|---|---|---|
| `PROXY_MAX_CONCURRENT` / `PROXY_DYNAMIC_CONCURRENT_MAX` | 1 / 1 | 单流优先；日志 `Semaphore rebuilt: 2 -> 1` |
| `PROXY_BACKEND_TIMEOUT` | 900 | 128K 冷 prefill 可能 4–6 分钟（默认 600 偏紧） |
| `PROXY_THINKING_BUDGET_TOKENS` / `_ANSWER_RESERVE` | 2048 / 1024 | ⚠️ `FormatConverter` 会把 max_tokens 抬到 budget+reserve；曾设 8192+4096 导致客户端 1024 的请求被抬到 12288 |
| `PROXY_CLEAR_ENABLED` | false | 避免 "Wasted call" 死循环（AGENTS.md §8.4） |
| `PROXY_PD_MICRO_TURN_*` | true | 与 kapitsa 档同口径 |
| 能力旗标 | `REQUEST_ARCHIVE` / `FNF_*` 等 6 个 L4 全部在位 | 防止 10-26 换模丢录制面的重演 |

## 五、验收结果（全部通过）

| 门 | 结果 |
|---|---|
| `capability_audit.py` | **exit 0**，"全部 conf 面能力在位"，6 个 L4 旗标 PRESENT |
| `test/run_tests.sh --unit` | 2266 passed（config sentinel 零漂移） |
| `--signature` / `--snapshot` | passed |
| `--promptfoo` | **9/9 passed**（1m18s） |
| `--e2e` | **全部通过**（proxy integration 19/19 + tool-call fallback 3/3） |
| 冒烟（自建） | 对话/工具调用/tool_result 回灌/流式/内存 全绿 |

## 六、为接入本模型修的三处测试/工具缺口（均为通用性缺陷）

1. **`test/run_tests.sh` 与 `test/lib/promptfoo_env.sh` 的 backend 探测不带鉴权头**
   → llama-server 强制 `LLAMA_API_KEY` 时 401 被误判"后端不可达"，整个 promptfoo tier 静默 skip。
   已按 `manage.sh` 的 `_curl_engine` 语义补 `Authorization` 头。
2. **`test/lib/promptfoo_env.sh` 影子环境未限制思考预算**
   → 思考链挤进 output，撞上 ≤4096 字符的防跑飞闸。已在影子环境注入
   `PROXY_THINKING_BUDGET_TOKENS=256 / ANSWER_RESERVE=0`（仅测试面）。
3. **`test/e2e/test_proxy_integration.py` 假定 `content[0]` 是 text**
   → thinking 模型的 `content[0]` 是 thinking 块，直接取 `["text"]` 得空串/KeyError。
   已加 `_first_text()` 取第一个 text 块（6 处）。

附带修好 `manage.sh status` 的模型字段：原先无鉴权 + 解析 `data[0].id`，
对 llama-server 的 `{"models":[{name,model}]}` 恒显示 `?`。

## 七、已知限制

- **48GB 处于下限**：RSS 28.7GB + 系统/IDE/agent 会话，空闲页常低于 1GB（inactive 可回收），
  swap 已用 ~13GB。并发保持 1；批跑期不要同时起第二个模型服务器。
- **1M 上下文不可用**：KV 需 11.9GB（q8_0），加权重后超出 48GB；且 QSA prefill 超线性（48k≈39s 量级）。
  现实档位 128K（本配置）/256K（激进）。
- **长 prompt prefill 慢**：128K 冷 prefill 预计数分钟，SSE 心跳（≥100KB 请求）已覆盖客户端空闲断连。
- rapid-mlx 路线（1.1.4）同样支持 Qwen4，但常驻 ~32GB 且无 engram 外置机制，本机内存账不如 GGUF 路线。

## 八、上下文扩至 256K（2026-12-05）

- 配置：`qwen4-35b-a3b-llamacpp-iq4xs-dflash2.conf` 的 `LLAMA_CTX` 131072 → **262144**。
- 前提：引擎已换 IQ4_XS（RSS 21.7GB，比 Q4_K_M 的 30.9GB 省 9GB），为扩 KV 腾出空间。
- KV 账：q8_0 @128K ≈1.53GiB → @256K ≈3.06GiB（+1.5GB），RSS 21.7→23.4GB。
- 实测：13 万 token prompt（520K 字符）被接受，165s 完成（超旧 128K 上限，证明扩展生效）；
  引擎 `n_ctx_slot=262144`、`-c 262144` 确认。短任务 decode 无回归。
- 内存：扩后 swap 13.2/14GB、系统 free 32–43%，仍在边界但可用。
- 限制：256K 冷 prefill 约 128K 的 2×（QSA 超线性）；1M 仍需 ~11.9GB KV，48GB 装不下，勿碰。
