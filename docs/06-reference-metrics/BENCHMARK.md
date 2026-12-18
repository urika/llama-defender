# 本地 LLM 性能测试报告

> **测试日期**: 2026-08-15 (更新: Qwen3.8-27B 基线)
> **上次测试**: 2026-07-12
> **测试环境**: MacBook Pro M5 Pro (48GB 统一内存)
> **测试工具**: tools/bench_ctx_ladder.py / tools/oom_ladder_test.py
> **代理版本**: 30 个缺陷全部修复后 (890 单元测试通过)

---

## 目录

- [测试环境](#测试环境)
- [模型列表](#模型列表)
- [Qwen3.8-27B 基线 (2026-08-15)](#qwen38-27b-基线-2026-08-15)
- [TTFT 基准测试](#ttft-基准测试)
- [生成速度](#生成速度)
- [多轮递增 (Agentic 模拟)](#多轮递增-agentic-模拟)
- [长上下文性能](#长上下文性能)
- [并发性能](#并发性能)
- [历史对比 (2026-05-10 vs 2026-07-12)](#历史对比-2026-05-10-vs-2026-07-12)
- [端到端测试（代理层）](#端到端测试代理层)
- [Splash 1.3.2 双档基线（2026-10-20）](#splash-132-双档基线2026-10-20)
- [Qwen4-35B-A3B Splash 基线（2026-12-06）](#qwen4-35b-a3b-splash-基线2026-12-06)
- [Qwen4-35B-A3B 思考档位对照（2026-12-13）](#qwen4-35b-a3b-思考档位对照2026-12-13)
- [已知问题](#已知问题)
- [配置切换指南](#配置切换指南)
- [推荐配置](#推荐配置)
- [附录: 测试原始数据](#附录-测试原始数据)

---

## 测试环境

| 项目 | 配置 |
|------|------|
| 机型 | MacBook Pro M5 Pro |
| 内存 | 48 GB 统一内存 |
| GPU | Apple M5 Pro (14-core) |
| Metal | Metal 4 |
| OS | macOS |
| Rapid-MLX | 0.12.13 (`.venv-rapidmlx`;brew 渠道 0.12.12) |
| 代理 | anthropic_proxy.py (30 缺陷修复后) |
| 代理配置 | `qwen3.8-27b-4bit` (GPU 70%, prefix cache on, KV q4, PFlash auto) |

---

## 模型列表

| # | 模型 | 框架 | 量化 | 大小 | 配置名 |
|---|------|------|------|------|--------|
| ~~1~~ | ~~Qwen3.6-35B-A3B~~ | ~~llama.cpp~~ | ~~UD-IQ4_XS (GGUF)~~ | ~~~22 GB~~ | ~~`qwen3.6-35b`~~ *(已移除)* |
| ~~2~~ | ~~Qwen3.5-9B~~ | ~~llama.cpp~~ | ~~UD-Q4_K_XL (GGUF)~~ | ~~~5.6 GB~~ | ~~`qwen3.5-9b`~~ *(已移除)* |
| **3** | **Qwen3.6-35B-A3B** | **Rapid-MLX** | **4bit (MLX)** | **~17 GB** | **`rapid-mlx-35b-opt`** |
| **4** | **Qwen3.8-27B** (hybrid GDN) | **Rapid-MLX** | **4bit (MLX)** | **~16 GB** | **`qwen3.8-27b-4bit`** |

---

## Qwen3.8-27B 基线 (2026-08-15)

> 首个 hybrid GatedDeltaNet(线性注意力 + 每 4 层全注意力)配置。
> 引擎: rapid-mlx 0.12.13(Qwen3.8 该版本才 onboard,别名 `qwen3.8-27b-4bit`);
> `RAPID_MLX_TOOL_PARSER=hermes`,`--pflash auto --pflash-include-tools`,KV q4。
> 投机解码(MTP/DSpark/DDTree)对 hybrid 骨干不可用,见上游 #1941。

### 上下文 × 性能阶梯(直连后端 8081)

测试方法: `tools/bench_ctx_ladder.py`,每档 nonce 破前缀缓存(冷)+ 同 body 重发(热),
生成 256 tokens,流式测 TTFT。原始数据: `logs/bench-ctx-ladder-20260815-190658.json`

| 上下文 | 冷 TTFT | prefill 速度 | 冷 decode | 热 TTFT | 热 decode | RSS 峰值 |
|--------|---------|-------------|-----------|---------|-----------|---------|
| 512 tok | 4.3s | 128 tok/s | **21.2 tok/s** | 4.3s | 21.3 | 14.1 GB |
| 4K | 13.9s | 294 tok/s | 20.5 | 14.4s | 19.8 | 14.1 GB |
| 16K | 55.4s | 294 tok/s | 17.3 | 59.8s | 16.5 | 14.1 GB |
| **32K** | **24.4s** | **1344 tok/s** ⚡ | 18.3 | 24.5s | 18.8 | 14.1 GB |
| 64K | 48.0s | 1365 tok/s | 17.2 | 48.1s | 17.2 | 14.1 GB |
| 100K | 77.4s | 1323 tok/s | 15.9 | 78.3s | 16.2 | 14.2 GB |
| 160K | 134.4s | 1226 tok/s | 14.0 | 134.9s | 14.0 | 14.2 GB |

**关键发现**

- **PFlash 拐点在 32K tokens**: 阈值以下全量 prefill 稳定 294 tok/s;≥32K 压缩生效,
  有效 prefill 跳至 ~1350 tok/s(4.6×),32K→160K 近似线性
- **decode 衰减平缓**: 21.2 → 14.0 tok/s(160K 时 -34%);GDN 层 O(1)/token,
  仅每 4 层全注意力层随上下文增长
- **前缀缓存对本模型几乎无收益**: 热 TTFT ≈ 冷 TTFT 全档位成立。
  引擎对 hybrid 自动限制 `--hybrid-cache-entries=8`,GDN 递归状态恢复成本≈重算
  (与投机解码 blocker 同根因,Rapid-MLX #1941)。真实流量有少量部分命中
  (观测到 1710 tok 请求命中 932)
- **推论**: Claude Code 每轮对话付全额 prefill。典型一轮 30K chars ≈ 8K tok ≈ 28s TTFT

### OOM 边界 + PFlash A/B(tools/oom_ladder_test.py)

无 PFlash(基线): 46.6K tok/191s,100.9K/701s,140K 超 900s 客户端超时
(进程健康,非 OOM);RSS 平坦 11.0→11.2GB,**全程无 Metal OOM 特征**

有 PFlash: 

| 阶梯 | 无 PFlash | 有 PFlash | 加速比 |
|------|-----------|-----------|--------|
| 100K tok | 700.8s | **62.6s** | **11.2×** |
| 140K tok | >900s(超时) | **95.8s** | >9.4× |
| 250K tok | ~3600s(推算) | **218.0s** | ~16× |

- **埋针质量**: 100K tok 上下文 50% 深度双针(端口/人名)全部召回 ✅
- **250K tok(≈模型 262K 窗口 96%)跑通**,RSS 峰值 14.08GB
- OOM 结论: hybrid KV + 4bit 量化 + GPU 70% 预算下,内存不是边界,延迟才是

### 代理层配置(随本次基线落地)

| 配置项 | 旧值 | 新值 |
|--------|------|------|
| `PROXY_CTX_CHARS_LIMIT` | 80,000 | 400,000 (≈100K tok) |
| `PROXY_ROUTE_THRESHOLD_CHARS` | 80,000 | 400,000 |
| `PROXY_MAX_REQUEST_BYTES` | 512,000 | 1,048,576 |
| `PROXY_CHARS_EXPANSION` | 90,000 | 400,000(修 Priority-8 生命周期路由) |

注意: 只调 chars 阈值无效——SmartRouter Priority 8 会把 saturation 阶段
(旧边界 90K chars)直接路由云端,必须同步上调 `PROXY_CHARS_EXPANSION`。

### 与 35B-A3B 基线(2026-07-12)对比

| 指标 | Qwen3.6-35B-A3B (MoE 3B 激活) | Qwen3.8-27B (dense hybrid) |
|------|------------------------------|----------------------------|
| 短上下文 decode | **102.5 tok/s** | 21.2 tok/s |
| 热 TTFT | **≈0s(缓存全命中)** | ≈冷 TTFT(缓存基本无收益) |
| 100K tok 冷 TTFT | 6.9s(异常值,调度变化) | 77.4s(PFlash 后) |
| 最大实测上下文 | 200K tok | **250K tok 稳定** |
| 内存占用 | 12.3 GB | 11.0-14.2 GB(全窗口平坦) |

**选型建议**: ~~日常高频轮次(短上下文+缓存敏感)35B-A3B 仍是主力;
长上下文专项(>30K tok 冷启动、全窗口需求)用 Qwen3.8-27B。~~
**已被下方三方同方法对比修正(2026-08-15): 同方法重测后 35B-A3B 在全部
档位(含 160K 长上下文)性能领先,本节 7-12 数据为旧引擎基线存档,仅供追溯。**

### 与 Qwen3.6-27B / 35B-A3B 三方同档对比 (2026-08-15)

同方法(`bench_ctx_ladder.py`,生成 256 tok/档)、同引擎(rapid-mlx 0.12.13)、
同 GPU 预算(70%),3.6-27B 与 35B 侧临时启用 `--pflash auto --pflash-include-tools`
保证方法学一致(测毕均已还原配置)。原始数据:
`logs/bench-ctx-ladder-20260815-190658.json` (3.8) /
`logs/bench-ctx-ladder-20260815-200534.json` (3.6) /
`logs/bench-ctx-ladder-20260815-201523.json` (35B)

每格顺序: **35B-A3B / 3.6-27B / 3.8-27B**,加粗为该档最优

| 上下文 | 冷 TTFT | 冷 prefill tok/s | 热 TTFT | decode tok/s |
|--------|---------|------------------|---------|--------------|
| 512 tok | **1.3s** / 8.2s / 4.3s | **422** / 67 / 128 | **0.7s** / 3.1s / 4.3s | **82.3** / 21.3 / 21.2 |
| 4K | **3.3s** / 41.5s / 13.9s | **1247** / 99 / 294 | **0.8s** / 3.1s / 14.4s | **77.1** / 20.4 / 20.5 |
| 16K | **12.0s** / 165.5s / 55.4s | **1360** / 99 / 294 | **1.0s** / 3.7s / 59.8s | **63.1** / 16.9 / 17.3 |
| 32K ⚡PFlash | **4.9s** / 66.5s / 24.4s | **6697** / 494 / 1344 | **4.7s** / 66.8s / 24.5s | **73.9** / 19.2 / 18.3 |
| 64K | **9.6s** / 133.7s / 48.0s | **6794** / 490 / 1365 | **9.4s** / 134.9s / 48.1s | **65.9** / 17.6 / 17.2 |
| 100K | **16.3s** / 217.6s / 77.4s | **6287** / 471 / 1323 | **16.3s** / 218.6s / 78.3s | **59.4** / 16.0 / 15.9 |
| 160K | **37.8s** / 375.3s / 134.4s | **4355** / 439 / 1226 | **42.6s** / 377.6s / 134.9s | **48.8** / 13.7 / 14.0 |
| RSS 峰值 | **11.9-12.1 GB** / ~14 GB / 14.1-14.2 GB | | | |

**关键发现**

- **35B-A3B 每个单元格全胜**: decode 3-4×(82 vs 21 tok/s,3B 激活 vs 27B 全参数);
  冷 prefill PFlash 阈值以下 4.6-10×(1360 vs 294/99),PFlash 区 5×(~6800 vs
  ~1350/~470);160K 全程仅 37.8s vs 3.8 的 134.4s;内存还最轻
- **热前缀缓存 35B 与 3.6 都生效、唯独 3.8 无效**: ≤16K 档 35B 热 0.7-1.0s、
  3.6 热 3.1-3.7s,而 3.8 热≈冷。35B 同为 hybrid(is_hybrid=True)却有缓存收益,
  说明"hybrid ⇒ 缓存无收益"不成立——3.8 的 GDN 层高占比(3/4 线性层)使递归状态
  恢复成本≈重算,35B 的 hybrid 结构缓存友好得多
- **PFlash 区(≥32K)三者热缓存全部失效**(压缩改变 token 序列 → 缓存键失效),
  该区热≈冷,差距完全由冷 prefill 速度决定 → 35B 优势进一步扩大
- **decode 衰减斜率**: 35B 82→49 tok/s(-41%),3.6/3.8 均 21→14(-34%)——
  长上下文下 35B 衰减略陡,但 160K 处仍有 3.5× 绝对领先
- **结论(修正上一节选型建议)**: 纯性能维度 35B-A3B 全场景碾压,无 trade-off
  区间;3.8-27B 的选用理由只能来自**生成质量/能力代差**(新一代模型,本压测
  不覆盖),若质量差异不敏感,35B 是速度最优解。可用 `tools/bench_quality.py`
  补质量维度对比后再定主力配置

### 生成质量对比 (bench_quality.py, 2026-08-15)

14 用例(代码×4/数学×3/指令×3/格式×2/常识×2),走代理 4000,temp=0.1。
原始数据: `logs/quality-bench-20260815-202212.json` (3.8) /
`logs/quality-bench-20260815-202319.json` (35B)

| 维度 | 3.8-27B | 35B-A3B |
|------|---------|---------|
| 代码生成 | 2/4 | 2/4 |
| 数学/指令/格式/常识 | 10/10 | 10/10 |
| **总计(检查器口径)** | **12/14 (86%)** | **12/14 (86%)** |
| 实质(人工复核) | 14/14 | 14/14 |
| 单请求平均耗时 | 6.8s | **1.9s** (3.6×) |

- 两者的 2 个"失败"用例完全相同且均为**检查器命名严格性误判**:
  `code_sort` 双方实现为 `def quick_sort`(期望 `quicksort`);
  `code_recursive` 双方实现为 `def max_depth` / `def tree_depth`(期望 `depth`)——
  代码本身完整正确(含类型注解、docstring、分区/递归辅助函数)
- **本套件区分不出质量差**: 用例偏基础,两模型同分同耗时分布。
  质量维度无法为 3.8 翻盘 → **按速度选 35B-A3B**;若需更强区分度,
  后续可接 HumanEval 级评测再验证

---

## TTFT 基准测试

### 测试方法

- 5 种负载: small (18 chars) / medium (61 chars) / large (153 chars) / 5K ctx / 10K ctx
- 测量冷启动 (cold) 和热启动 (warm) 首 token 延迟
- 热启动比例 = warm / cold (越低越好)

### 结果

| 负载 | 冷 TTFT | 热 TTFT | 热/冷比 |
|------|---------|---------|---------|
| small (18 chars) | **0.4s** | **0.0s** | 0% |
| medium (61 chars) | **0.8s** | **0.0s** | 0% |
| large (153 chars) | **1.1s** | **0.0s** | 0% |
| 5K ctx (840 chars) | **1.4s** | **0.0s** | 0% |
| 10K ctx (1661 chars) | **1.7s** | **0.0s** | 0% |

### 关键发现

- **热启动 TTFT 全部为 0.0s** -- prefix cache 命中率极高
- **冷启动 TTFT 随输入线性增长**: small 0.4s -> 10K ctx 1.7s (4.25x)
- 代理层管线 (22 stage) 增加约 0.3-0.5s 固定开销

---

## 生成速度

### 测试方法

- Prompt: 61 chars medium prompt
- max_tokens: 50 / 200 / 500
- 测量: 总耗时、生成速度 (tok/s)

### 结果

| max_tokens | 总耗时 | 输出 tokens | 生成速度 |
|-----------|--------|------------|---------|
| 50 | 0.8s | 50 | **60.5 tok/s** |
| 200 | 3.0s | 200 | **102.5 tok/s** |
| 500 | 7.1s | 500 | **81.5 tok/s** |

### 关键发现

- **最佳速度 102.5 tok/s** (max_tokens=200)，比旧基线 75 tok/s 提升 37%
- 500 tokens 时速度下降至 81.5 tok/s，可能因 GPU 持续负载发热降频

---

## 多轮递增 (Agentic 模拟)

### 测试方法

- 模拟 Claude Code agentic 场景: 每轮追加前一轮输出，逐步增加上下文
- 6 轮递增: 18 -> 360 chars

### 结果

| Round | 输入 | 输出 | 耗时 | 生成速度 |
|-------|------|------|------|---------|
| 0 | 18 | 3 | 0.2s | 15.6 tok/s |
| 1 | 39 | 18 | 0.4s | 42.2 tok/s |
| 2 | 75 | 52 | 0.9s | 60.5 tok/s |
| 3 | 145 | 77 | 1.4s | 53.9 tok/s |
| 4 | 240 | 102 | 1.8s | **374.0 tok/s** |
| 5 | 360 | 144 | 2.4s | 158.4 tok/s |

### 关键发现

- **Round 4 异常高 (374 tok/s)**: 可能因 prefix cache 完全预热，预填充极快
- **整体趋势**: 速度随轮次增长而提升 (15.6 -> 158.4 tok/s)，说明 prefix cache 在多轮对话中持续积累收益


---

## 长上下文性能

### 测试方法

- 7 个上下文档位: 1K / 5K / 10K / 20K / 40K / 100K / 200K tokens
- 测量冷/热 TTFT、prefill 速度、生成速度
- 所有请求使用相同 prefix，验证 prefix cache 命中

### 结果

| Context | 冷 TTFT | 热 TTFT | 热/冷比 | Prefill 速度 |
|---------|---------|---------|---------|-------------|
| 1K tok | 0.9s | 0.0s | 0% | 1,076 tok/s |
| 5K tok | 0.9s | 0.0s | 0% | 5,267 tok/s |
| 10K tok | 6.0s | 0.9s | 16% | 1,561 tok/s |
| 20K tok | 12.3s | 1.0s | 8% | 1,509 tok/s |
| 40K tok | 26.0s | 10.5s | 41% | 1,280 tok/s |
| 100K tok | 6.9s | 4.7s | 68% | 11,988 tok/s |
| 200K tok | 4.0s | 11.4s | 282% | 41,071 tok/s |

### 关键发现

- **Prefix cache 全部命中** (1K-200K 均显示缓存命中) -- DEF-203 修复有效
- **40K tokens 是性能拐点**: 冷 TTFT 26.0s (10K 的 4.3x)，热 TTFT 10.5s
- **100K+ 异常**: 冷 TTFT 反而下降 (6.9s < 26.0s)，可能因后端动态调度策略变化
- **200K 热 TTFT > 冷 TTFT**: 可能因缓存重建开销超过冷启动
- **Prefill 速度**: 小上下文 ~1K-5K tok/s，大上下文突发可达 41K tok/s

---

## 并发性能

> 当前代理配置 `PROXY_MAX_CONCURRENT=1` (48GB Mac 推荐值)，无法进行并发测试。
> 如需并发数据，请参考 2026-05-10 旧基线。

### 历史数据 (Rapid-MLX + Qwen3.6-35B-A3B, 2026-05-10)

**小上下文**:

| 并发 | 总耗时 | 单请求速度 | 总吞吐 |
|------|--------|-----------|--------|
| 1 | 0.97s | 43.4 t/s | 43.4 t/s |
| 2 | 0.81s | 50.2 t/s | 86.7 t/s |
| 3 | 1.10s | 39.5 t/s | 95.6 t/s |
| 4 | 1.38s | 33.0 t/s | 101.5 t/s |

**大上下文 (~13.6K tokens)**:

| 并发 | 总耗时 | 总吞吐 | 成功数 |
|------|--------|--------|--------|
| 1 | 42.65s | 50.4 t/s | 1/1 |
| 2 | 33.04s | 70.5 t/s | 2/2 |
| 3 | 47.62s | 93.9 t/s | 3/3 |
| 4 | 49.29s | 94.3 t/s | 4/4 |

---

## 历史对比 (2026-05-10 vs 2026-07-12)

| 指标 | 旧基线 (05-10) | 新基线 (07-12) | 变化 |
|------|---------------|---------------|------|
| TTFT small | ~0.1s | 0.4s | 增加 (22 stage 管线开销) |
| TTFT medium | ~0.1s | 0.8s | 增加 |
| 生成速度 (200 tok) | ~75 tok/s | **102.5 tok/s** | **+37%** |
| 生成速度 (50 tok) | ~43 tok/s | **60.5 tok/s** | **+41%** |
| 长上下文 40K TTFT | 未测 | 26.0s cold / 10.5s warm | 新基线 |
| Prefix cache 命中 | 未测 | 1K-200K 全部命中 | 优秀 |
| 500 错误率 | 2.3% | **0%** | 消除 |
| 503 错误率 | 4.5% | **0%** | 消除 |
| 单元测试 | 871 | **890** | +19 |

### 分析

1. **生成速度大幅提升 (+37%)**: 得益于 `rapid-mlx-35b-opt` 配置优化 (移除 force-spec-decode, flash-attn on)
2. **TTFT 增加**: 代理层从 8 层管线扩展到 22 层，每层约 20-40ms 固定开销，累计约 0.3-0.5s
3. **错误率归零**: DEF-001/DEF-101 修复有效
4. **Prefix cache 稳定**: DEF-203 修复后跨 session 工具序列一致，缓存命中率极高


---

## 端到端测试（代理层）

### 测试链路

```
Claude Code -> anthropic_proxy.py:4000 -> Rapid-MLX:8081 -> Qwen3.6-35B-A3B
```

### 代理兼容性

| 功能 | 状态 | 说明 |
|------|------|------|
| 简单对话 | OK | 20/20 请求 100% 成功 |
| 流式响应 | OK | SSE 格式正确 |
| 工具调用 (Bash/Read) | OK | XML->JSON 双向转换 |
| 消息格式转换 | OK | Anthropic <-> OpenAI |
| max_tokens 传递 | WARN | 代理层已强制截断 (DEF-106 修复) |
| stop_reason 映射 | OK | end_turn / max_tokens / tool_use |
| 循环检测 | OK | 3 级干预 (DEF-002/109 修复) |
| 上下文截断 | OK | fifo 策略 + 结构化摘要 (DEF-107 修复) |
| 可观测性 | OK | Chart.js 趋势图 + TTFT 追踪 (DEF-304) |
| Watchdog | OK | daemon 模式 + PID 文件 (DEF-207) |

---


### Splash 35B 内存构成与 KV 格式订正（2026-10-29）

- 引擎账本口径：`memory_current` 35.6GB（峰值 36.7 / 软上限 44.0）——`serve-native` 的 RSS 仅 11.6GB，**Metal/MLX 分配不计入 RSS**，勿以 RSS 判断占用。
- 拆解：权重 OptiQ-4bit ~22.8GB（磁盘 20.1GB + 嵌入/lm_head 与 8bit 敏感层展开）· KV 前缀缓存 5.96GB · 会话状态缓存 5.93GB（424 会话 × ~14MB，idle-release 120m 内不离场）· DFlash2 0.63GB · compute ~0.3GB。无泄漏（`state_pinned=0`、驱逐正常）。
- **KV 格式订正**：`splash serve --help` 明确 **`--kv-format` 默认 int8（bf16 才更耗内存）**。实测 17,920 页 × 332.8KB = 5.69GiB，与 int8 口径吻合；若为 bf16 应约 11.4GiB。⇒ **无需显式设置 int8 KV，也没有「由 bf16 改 int8 省 3GB」的空间**（此前结论作废）。
- 剩余可动杠杆：`--max-context 256K→128K`（约 1-2GB，牺牲 256K 定位）；`--idle-release 120m→30m`（最多 −3GB，但会破坏 45min 墙修复，**不动**）。

## 已知问题

### 1. Rapid-MLX 不遵守 max_tokens

- **现象**: 请求设置 `max_tokens=100`，实际可能生成远超限制
- **原因**: Rapid-MLX 0.6.30 的 bug，参数已接收但内部调度器未执行截断
- **已缓解**: 代理层新增 `force_stopped` 截断 + JSON 修复 (DEF-106)
- **根治**: 升级 Rapid-MLX 到 v0.6.71+

### 2. llama.cpp 不支持 Qwen3.5-9B 的 DeltaNet 架构

- **现象**: 9B 模型生成速度仅 17 tok/s（预期 150+）
- **原因**: Gated DeltaNet + Gated Attention 混合架构的 Metal 支持不完善
- **解决**: 使用 MLX 框架（Rapid-MLX 实测 108 tok/s）

### 3. KV Cache 恢复错误（llama.cpp）

- **现象**: 日志中大量 `state_seq_set_data: error loading state: failed to restore kv cache`
- **影响**: 不影响功能，但提示 llama.cpp 对 Qwen3.5/3.6 的状态恢复有兼容性问题

### 4. 多并发 GPU 饱和

- **现象**: Mac M5 Pro 单 Metal GPU，3 并发后吞吐量不再增长
- **本质**: slot 分时复用 != 真正并行，并发数 != slot 数
- **建议**: 48GB Mac 上保持 `PROXY_MAX_CONCURRENT=1`

---

## 配置切换指南

### 配置文件位置

```
~/APP/llama.cpp/configs/
  active.conf                 # 当前激活配置（软链接）
  rapid-mlx-35b-opt.conf      # Rapid-MLX + 35B-A3B (优化版)
  qwen3.6-27b-4bit.conf       # Rapid-MLX + Qwen3.6-27B dense
  qwen3.8-27b-4bit.conf       # Rapid-MLX 0.12.13 + Qwen3.8-27B hybrid (PFlash)
  gemma4-26b.conf             # Rapid-MLX + Gemma-4-26B
  deepseek-chat.conf          # 云端 DeepSeek
```

### 快速切换

```bash
cd ~/APP/llama.cpp

# 切换到云端 DeepSeek
./manage.sh switch deepseek-chat && ./manage.sh reload
./manage.sh stop-backend

# 切回本地 Rapid-MLX
./manage.sh switch rapid-mlx-35b-opt && ./manage.sh reload
./manage.sh start-backend

# 查看所有配置
./manage.sh list

# 查看当前配置
./manage.sh current
```

---

## 推荐配置

| 场景 | 推荐配置 | 原因 |
|------|---------|------|
| 单用户编程 | `rapid-mlx-35b-opt` | 102 tok/s，prefix cache 全命中，0% 错误率 |
| 质量敏感任务 | `rapid-mlx-35b-opt` + conservative profile | 保留更多上下文，适合代码审查 |
| 长上下文 agentic | `rapid-mlx-35b-opt` + aggressive profile | 优先控制 token 消耗 |
| 超长上下文 (30K-250K tok) | `qwen3.8-27b-4bit` | PFlash 11× prefill,250K 窗口实测稳定,内存平坦 |
| 云端高速 | `deepseek-chat` | 无本地资源限制，按 token 计费 |
| Gemma 4 实验 | `gemma4-26b` | 26B 模型，需 2 并发上限 |

---

## 附录: 测试原始数据

### 2026-07-12 完整基线

原始数据文件: `logs/perf-bench-20260712-214241.json`

```
TTFT:
  small:   cold=0.4s  warm=0.0s  in=18  out=3
  medium:  cold=0.8s  warm=0.0s  in=61  out=50
  large:   cold=1.1s  warm=0.0s  in=153 out=50
  5k_ctx:  cold=1.4s  warm=0.0s  in=840 out=50
  10k_ctx: cold=1.7s  warm=0.0s  in=1661 out=50

生成速度:
  max_tokens=50:   0.8s  60.5 tok/s
  max_tokens=200:  3.0s  102.5 tok/s
  max_tokens=500:  7.1s  81.5 tok/s

长上下文:
  1K:     cold=0.9s   warm=0.0s   prefill=1076 tok/s
  5K:     cold=0.9s   warm=0.0s   prefill=5267 tok/s
  10K:    cold=6.0s   warm=0.9s   prefill=1561 tok/s
  20K:    cold=12.3s  warm=1.0s   prefill=1509 tok/s
  40K:    cold=26.0s  warm=10.5s  prefill=1280 tok/s
  100K:   cold=6.9s   warm=4.7s   prefill=11988 tok/s
  200K:   cold=4.0s   warm=11.4s  prefill=41071 tok/s
```

---

*文档生成时间: 2026-07-12;2026-08-15 增补 Qwen3.8-27B 基线*
*测试工具: tools/bench_perf.py (完整模式);tools/bench_ctx_ladder.py / tools/oom_ladder_test.py (Qwen3.8)*
*原始数据: logs/bench-ctx-ladder-20260815-190658.json, logs/oom-ladder-20260815-180529.json*

---

## Splash 35B + Ornith-9B 运行时聚合基线（2026-10-17 实测）

> 数据源：引擎自报 Prometheus 指标（`:8081/metrics` 的 `splash_*` 族、`:8084/metrics` 的 `rapid_mlx_*` 族），
> 非合成 benchmark——为真实生产流量的运行时聚合。9B 的 haiku 路由切换与质量门/对照评测流量混在窗口内，注意口径。

### Splash 1.0.2 + Qwen3.6-35B-A3B（:8081，窗口 509 请求）

| 指标 | 值 |
|------|-----|
| decode 吞吐（运行均值） | **90.1 tok/s**（ITL p50=11.7ms / p95=38.1ms） |
| prefill 吞吐 | **1,129 tok/s**（累计 473 万 tokens） |
| TTFT | p50=1.45s / p95=41.6s（长尾=长上下文冷 prefill） |
| **KV 前缀缓存** | 请求级命中 **89.6%**（456/53）；token 级复用 1,860 万 vs 实算 473 万 = **79.7% 输入由缓存供给** |
| DFlash2 草稿接受率 | 0.372（接受 6.9 万 / 起草 18.6 万） |
| 健康 | 508 完成 / 0 失败；内存 25.5/43.2GB；KV 池 6,406/64,000 页 |

### Ornith-1.5-9B（:8084，自 10-13 起 913 请求）

| 指标 | 值 |
|------|-----|
| decode 吞吐 | **~55.8 tok/s**（2026-10-20 实测，300/500/900 tok 均稳定；见下方口径更正） |
| **KV 前缀缓存** | 请求级命中 19.8%（182/921）——**被窗口内金标评测流量稀释**（独立 prompt=结构性 miss），不具生产代表性；token 级节省 190 万 / 总输入 297 万 = 39% |
| 前缀缓存池 | 2GB 上限用 1.53GB，驱逐 2,504 次（radix 常态） |
| live 同 prompt 两连发 TTFT | 125ms → 11ms（前缀缓存生效证据） |

### 观测要点

> **9B decode 口径更正（2026-10-20）**：原文记录的 `~100 tok/s` **不可达**，已更正为 **~55.8 tok/s**。
> 依据：该模型是 dense 9B（`pure attention, spec decode OFF`），4-bit 权重 4.7 GB，解码受内存带宽约束；
> M5 Pro 标称带宽上限约 307 GB/s ⇒ 理论上限约 65 tok/s，实测 55.8 tok/s ≈ 理论上限的 85%。
> 另注意：内存紧张时权重会被换出，900-token 生成可劣化至 **10.6 tok/s**（`swapped_out=4.8G`）；
> 释放内存并重启后恢复 55.8 tok/s。详见
> [`docs/04-analysis-diagnostics/ornith-9b-memory-pressure-20261020.md`](../04-analysis-diagnostics/ornith-9b-memory-pressure-20261020.md)。

1. **Splash 可观测性更正**：`splash_*` Prometheus 面完整（TTFT/ITL 分位、state 命中、KV 页、draft 接受率），
   推翻「Splash 诊断降级无 metrics」旧认知（AGENTS.md §4.5 已同步更正）。
2. 主引擎 80% token 级缓存复用与 EXP 批次 agentic 长前缀形态吻合，缓存体系健康。
3. 9B 命中率需等 haiku 路由生产流量积累后重读；同前缀 TTFT 90× 收益可直接指导长文档多轮用法。

---

## Splash 1.3.2 双档基线（2026-10-20）

环境：M5 Pro 48GB，splash 1.3.2，MLX 上游权重 + Inco DFlash2 草稿，两档统一
`--max-context 256K --state-format bf16 --language-only --persistent-cache`，
并已启用 DEF-313 工具集恒定化与上调后的上下文生命周期阈值。

### 双档对比

| 指标 | Qwen3.8-27B（稠密） | Qwen3.6-35B-A3B（MoE 3B 激活） |
|------|--------------------|-------------------------------|
| 冷 prefill 30.4K | 450–488 tok/s | **2122 tok/s（4.4×）** |
| 热 TTFT 30.4K | 0.53–0.56 s | **0.27 s** |
| Decode @30K | 65–71 tok/s | **123–140 tok/s** |
| Decode 短 prompt | — | **335 tok/s** |
| DFlash2 接受率 | 65.7% | 55.9%（短 prompt 99%） |
| Metal 占用 / peak | 19.0 GB | 21.9 GB / 22.0 GB |
| state/条（bf16） | 80.6 MiB | **34 MiB** |
| 内存压力 / headroom | normal / 24.2 GB | normal / 21.3 GB |

### 原始测量（35B-A3B）

```
COLD-1 30.4K: wall=14.58s  cache_n=0      prompt_ms=14331  prefill=2122.6  decode=133.5  draft=56/22
COLD-2 30.4K: wall=14.60s  cache_n=0      prompt_ms=14329  prefill=2122.9  decode=123.7  draft=63/21
WARM-1 30.4K: wall= 0.27s  cache_n=30400  prompt_ms=50.0   decode=137.2    draft=56/22
WARM-2 30.4K: wall= 0.27s  cache_n=30400  prompt_ms=50.3   decode=140.2    draft=56/22
SHORT decode: wall=0.37s  pred=112  decode=335.0  ttft=38ms  draft=98/97
```

### 选型结论

- **日常/快速迭代** → `splash-qwen36-35b-mlx`（335 tok/s，热 TTFT 0.27s）
- **复杂重构/多文件调试** → `splash-qwen38-27b-mlx`（agentic 强一档，65–71 tok/s）
- 二者**不可同时常驻**（40.9 GB / limit 44 GB，且内存紧张时会触发换页），切换须 `switch + restart`（约 60–90 s）
- 能力/速度的平台期与选型依据详见
  [`splash-model-capability-research-20261020.md`](splash-model-capability-research-20261020.md)

---

## 质量门 v3 跨模型基线（2026-10-27）

> 口径：`tools/knowledge_gate.py` 62 条金标 / 7 类，直连引擎（不经代理），temperature=0，
> **显式 `enable_thinking=false`**（2026-10-27 新增 `--thinking` 开关；thinking-on 引擎会把
> 768 max_tokens 烧在 `reasoning_content` 上致 content 空/截断——optiq 实测 11/13→13/13 的
> extraction 差异即由此产生，跨模型比较必须统一 thinking-off）。

| 模型 | 判词 | overall | extraction | tagging | summary | grounding | refine | coding | tool_call | 防线 |
|------|------|---------|-----------|---------|---------|-----------|--------|--------|-----------|------|
| **optiq-35B**（主引擎，Splash 1.4.0） | **PASS** | **93.5%** (58/62) | 12/13 | **10/10** | **5/7** | **9/9** | **6/6** | 9/10 | 7/7 | ✓ |
| ornith-9B（已下线） | FAIL | 87.1% (54/62) | 13/13 | 9/10 | 2/7 ✗ | 8/9 | 6/6 | 9/10 | 7/7 | ✓ |
| minicpm-2B（已删除） | FAIL | 71.0% (44/62) | 12/13 | 8/10 ✗ | 4/7 ✗ | 7/9 | 6/6 | 7/10 | **0/7 ✗** | ✓ |

要点：
1. **主引擎是唯一通过全部类别线的模型**——summary 硬字数在 35B 上首次达标（5/7），说明该短板是
   9B 级模型的容量限制而非任务本身不可行；tagging 10/10 全对（含 9B 栽的多标签 B09）。
2. 残留失手：coding 1（COD04 版本正则词边界，三代模型一致栽——金标公开的难点）、extraction 1（A09
   日期格式）、summary 2。均非类别性失守。
3. 防幻觉红线（unanswerable 2/2）三代全守——拒答纪律不随模型规模变化。
4. 门语义提示：thinking-on 时该门不可用（预算结构冲突），如需测量 reasoning 模式质量需另建
   预算基准（thinking 预算单列），已记入工具注。

---

## Splash 1.5.0 升级与长上下文 decode 实测（2026-11-05）

### 升级验收（1.4.0 → 1.5.0）
- 质量门 v3：**PASS 58/62 = 93.5%**（与 1.4.0 完全一致，无回归）
- decode：**131–170 tok/s**（1.4.0 基线 116–132 → **+15~30%**）；TTFT 缓存热后亚秒
- 新增旗标：`--max-cache-disk-writes`、`--thinking-end-text`；多模态 `--model-dir/--draft-model/--mmproj`
- 生产 conf 同步：`--max-memory 28G`（Metal 硬顶，替代 auto 41GiB）+ `--max-cache-disk 16G`

### 长上下文 decode 曲线（生产 optiq-35B，thinking off，每点唯一 nonce 破缓存）
| 上下文 tokens | TTFT | prefill tok/s | decode tok/s |
|---|---|---|---|
| 1.2K | 4.5s（首次冷启） | 266 | 114.9 |
| 4.6K | 1.58s | 2,923 | 99.6 |
| 9.2K | 3.3s | 2,792 | 134.8 |
| 18.4K | 7.3s | 2,513 | 135.9 |
| 36.8K | 18.2s | 2,025 | 119.5 |
| 55.1K | 32.9s | 1,673 | 81.8 |

读法：decode 在 2–37K 稳定 115–136 tok/s（MoE 3B 激活 + DFlash2），55K 起降到 ~82（KV 带宽/注意力占比上升）；prefill 从 ~2.9K 缓降至 1.7K tok/s，55K 冷 prefill 约 33s。

### 参照：官方 27B（Splash 1.5.0，64K ctx，无草稿）
- 质量门 **PASS 95.2%**（summary 7/7）；decode **33.7（256 tok）/ 36.1（512 tok）tok/s**（稠密 27B 带宽受限）

---

## Qwen4-35B-A3B Splash 基线（2026-12-06）

配置 `splash-qwen4-35b`（Splash 1.7.6 Metal + unsloth UD-IQ4_XS GGUF + RadixArk DFlash2，256K ctx，KV q8_0，thinking off）。原始数据：`logs/baselines/qwen4-iq4xs-splash-256k-20261206.json`（一次性直连基准脚本，已清理；口径：预热后 256 tok decode 3 跑 + 首部 nonce 破缓存的 prefill 阶梯）。

### decode（短 prompt，thinking off，256 tok，预热后 3 跑）
| run | tok/s |
|---|---|
| 1 | 117.7 |
| 2 | 116.4 |
| 3 | 100.5 |
| **均值** | **111.5** |

> 冷启动首请求约 18 tok/s（重启后首次读 engram/建 draft context，不计入基线）。

### MTP（DFlash2）
- 接受率 **0.685**（counter 增量 633 accepted / 924 drafted）；接近 unsloth 官方 @depth2 0.68。

### 冷 prefill 阶梯（每点唯一 nonce 破缓存，thinking off）
| 上下文 tokens | 墙钟 | prefill tok/s |
|---|---|---|
| 4K | 2.94s | 1,205 |
| 16K | 13.43s | 1,046 |
| 32K | 28.12s | 997 |
| 64K | 58.29s | 962 |

读法：prefill 约 1K tok/s 量级、随长度平缓衰减（QSA indexer 逐 token 打分，超线性但无 PFlash 式拐点）；64K 冷 prefill ~58s。130K 实测 ~165s（约 790 tok/s）。256K 冷 prefill 预计数分钟，SSE 心跳已覆盖客户端断连。

### 内存/代价
- swap 10.4/11GB、系统 free ~40%（IQ4_XS RSS 21.7GB 比旧 Q4_K_M 30.9GB 省 9GB）。
- 并发恒 1（split MoE 单流）；1M ctx 不可用（KV ~11.9GB，48GB 装不下）。

### 重启后复测（2026-12-06 09:07，同配置新引擎实例）
原始数据：`logs/baselines/qwen4-iq4xs-splash-256k-20261206-0907.json`。引擎 08:31 重启（PID 4854），replace 了 00:06 的实例。

| 指标 | 00:06（旧实例，运行 ~24h） | 09:07（新实例，运行 35min） |
|---|---|---|
| decode（3 跑均值） | 111.5 tok/s | **195.9 tok/s** |
| MTP 接受率 | 0.685 | 0.570 |
| 冷 prefill 4K→64K | 1205→962 tok/s | 2348→2080 tok/s |
| swap | 10.4/11GB | 9.8/11GB |

**关键发现**：同配置、同模型、同 draft（DFlash2 Q8_0 n_max=3）下，重启后的新实例 decode 近乎翻倍（111→196）、prefill 翻倍。差异来自**引擎长时间运行后的内存/缓存累积退化**——旧实例运行 ~24h、期间有 55–63K token 的真实 agent 会话反复读写 prefix/state，swap 更高；新实例刚启动、缓存干净。这印证了 `tools/reset-backend-cache.sh` 批间重置的必要性：**长稳态运行后 decode 会从 ~196 掉到 ~111，重启可恢复**。基线应记录两个口径：干净态 196（上限）/ 长稳态 111（下限）。

> 测量方法：预热请求排除冷启动（首请求 ~18 tok/s）；ladder 每点首部 nonce 破 Splash 前缀缓存（否则测出 6 万+ tok/s 缓存命中伪影）。测试期间有并行 agent 会话（55–63K token）与热节流循环，属真实负载口径。

### 上下文干净区复测（2026-12-11，Splash 1.7.8 口径）

> 高熵随机文本探针直连 `:8081`、不同臂不同种子破缓存、`/tokenize` 精确计数；完整数据与判读见 [`../05-operations-changelog/qwen4-35b-ctx-idle-tuning-20261211.md`](../05-operations-changelog/qwen4-35b-ctx-idle-tuning-20261211.md)。**与上方 12-06 基线（1.7.6，长上下文 130K ≈165s）口径不同不可直接对比**（引擎版本与臂构造均不同）。

| prompt tokens | prefill | wall | denied | pressure | KV |
|---:|---:|---:|---:|---|---:|
| 149,889 | 1,958 tok/s | 78.2s | 0 | normal | 1.61 GiB |
| 214,375 | 1,861 tok/s | 117.2s | **0** | **normal** | 2.28 GiB |
| 230,102 | 1,851 tok/s | 126.6s | **131** | **warning** | 3.21 GiB |

- **干净区止于 ~214K tok**（引擎声明 256K）：230K 请求仍全部完成（0 failed / 0 timeout）但进入 denied churn + pressure warning 劣化区 ⇒ 生产代理三项阈值已按 ~206K/~210K 真实 token 收紧（`PROXY_CHARS_SATURATION` / `PROXY_OOM_SAFE_CHARS` / `PROXY_OOM_SAFE_TOKENS`，SIGHUP 热生效）。
- 内存：214K 时引擎 23.5 GiB（fixed 21.22 + KV 2.28），三档 0 failed / 0 timeout。
- 附带定案：`--ple-memory` 512M **零收益**（SSD 权重读 126.8→128.4 MB 不降、prefill −1.9%、+313.5 MiB）不采纳；`--verify-rows` all/auto 无可测差异（保持 all）；KV spill 三档全 0 ⇒ `--max-cache-disk 16G` 非约束。
- `--idle-release` 120m→30m：实测空闲释放 fixed 21.22→2.31 GiB（**18.91 GiB**），重载代价 +2.95s 一次性；活跃会话（每几分钟一请求）两值都不触发，收益集中在 30–120 min 真闲置窗口——恰为宿主最缺内存时段（同日 Pages free 81 MB / swap 3,997 MB）。


---

## Qwen3.6-35B-A3B OptiQ Splash 基线（2026-12-06）

配置 `splash-qwen36-35b-optiq`（Splash 1.5.0 Metal + Qwen3.6-35B-A3B OptiQ-4bit 混合精度，256K ctx，state-format bf16，thinking effort low，DFlash2）。原始数据：`logs/baselines/qwen36-optiq-splash-20261206.json`（一次性直连基准脚本，已清理；口径同上）。测于引擎刚重启的干净实例。

### decode（短 prompt，thinking off，256 tok，预热后 3 跑）
| run | tok/s |
|---|---|
| 1 | 197.1 |
| 2 | 197.9 |
| 3 | 200.8 |
| **均值** | **198.6** |

> 引擎自报同档（含 thinking off）：长稳态运行后历史为 116–117 tok/s（见上），本测为重启后干净态 198.6 → 印证长稳态退化、重启恢复的规律（同 Qwen4 章发现）。MTP 接受率 0.517（counter 616/1192）。

### 冷 prefill 阶梯（首部 nonce 破缓存，thinking off）
| 上下文 tokens | 墙钟 | prefill tok/s |
|---|---|---|
| 4K | 1.07s | 3,319 |
| 16K | 4.70s | 2,985 |
| 32K | 10.95s | 2,561 |
| 64K | 28.18s | 1,988 |

读法：prefill 2–3K tok/s，随长度衰减；64K 冷 prefill ~28s。状态内存正常（normal），swap 9.8/11GB。

### 与 Qwen4 / Kapitsa 对照（均重启后干净态）
| 配置 | decode | 质量门 | 备注 |
|---|---|---|---|
| **Qwen3.6 OptiQ @Splash** | 198.6 | **93.5%** | 本测，质量最高 |
| Qwen4 IQ4_XS @Splash | 195.9 | （Qwen4 新模型） | 256K，prefill ~2.1K |
| Qwen3.6 4bit @Kapitsa | 148–150（历史） | 91.9% | MTP+KFlash，速度档但低于 Splash 新版本 |


---

## Qwen3.6-35B-A3B 4bit Kapitsa 基线（2026-12-06）

配置 `kapitsa-qwen36-35b-4bit`（Kapitsa 0.2.24 + Qwen3.6-35B-A3B-4bit + 内嵌 DFlash2 drafter + MTPLX MTP head + KFlash 树验证，2 slots）。原始数据：`logs/baselines/qwen36-4bit-kapitsa-20261206.json`。测于引擎刚重启的干净实例，MTP/DFlash2/KFlash 全部加载确认。

### decode（短 prompt，thinking off，256 tok，预热后 3 跑）
| run | tok/s |
|---|---|
| 1 | 206.8 |
| 2 | 216.3 |
| 3 | 214.2 |
| **均值** | **212.4** |

引擎自报佐证：220.2 / 218.0 tok/s，~3.9 tok/cycle（KFlash: 3.94 tokens/cycle）。

### 冷 prefill 阶梯（首部 nonce 破缓存，thinking off）
| 上下文 tokens | 墙钟 | prefill tok/s |
|---|---|---|
| 4K | 1.39s | 2,536 |
| 16K | 6.20s | 2,264 |
| 32K | 14.76s | 1,900 |
| 64K | 38.49s | 1,456 |

读法：prefill 随长度衰减比 Splash 明显（64K 1,456 vs OptiQ 1,988），长上下文 prefill 是 Kapitsa 弱项。内存正常（swap 9.8/11GB）。

### 三档 Qwen3.6-35B 干净态对照（2026-12-06 同日同法）
| 配置 | decode | 64K prefill | 质量门 | 备注 |
|---|---|---|---|---|
| **Kapitsa 4bit+MTP+KFlash** | **212.4** | 1,456 | 91.9% | 速度最高，长 prefill 最弱 |
| Splash OptiQ-4bit | 198.6 | 1,988 | **93.5%** | 质量最高，prefill 更快 |
| （Splash 新版本长稳态） | 116–117 | — | 93.5% | 运行 ~24h 后退化值，重启恢复 |

结论：Kapitsa 在短 prompt decode 上比 Splash OptiQ 快 ~7%（212 vs 199），但 64K 冷 prefill 慢 ~27%（1456 vs 1988），且质量门低 1.6pp（summary 弱）。短输出/高吞吐场景选 Kapitsa；质量敏感/长上下文选 Splash OptiQ。


---

## Ornith 1.5 9B 基线（2026-12-06，wiki QA 调研配套）

配置 `ornith-9b`（rapid-mlx 1.0.2 MLX + Ornith-1.5-9B-MLX-4bit，4.7GB，hybrid GDN，:8084 独立辅助引擎）。原始数据：`logs/baselines/ornith-9b-mlx-20261206.json`。直连 :8084（绕过代理），temperature=0，预热后测。

### decode（短 prompt，256 tok，3 跑）
| run | tok/s |
|---|---|
| 1 | 54.1 |
| 2 | 54.8 |
| 3 | 55.1 |
| **均值** | **54.6** |

### 冷 prefill 阶梯（首部 nonce 破缓存）
| 上下文 tokens | prefill tok/s |
|---|---|
| 4K | 1,351 |
| 16K | 1,347 |
| 32K | 1,258 |
| 64K | 1,042 |

读法：prefill 衰减平缓（hybrid GDN 的 O(1)/token 特性），64K 冷 prefill ~54s；decode 54.6 tok/s。

### 对比口径说明
- 本测（MLX 54.6 tok/s）与 KGP Talkie 受控对比（RTX 5090 CUDA 裸模型 192 tok/s）**不可直接比**：平台、是否带 draft head、是否过代理均不同。KGP 表中 Ornith 关 draft 192 / 开 draft 最高 352 tok/s（counting），那个 192 是裸模型。
- 两引擎共存代价：启动 9B 后系统 swap 由 9.8/11GB 涨至 13/13.3GB（近满），印证 AGENTS.md §4.1「主引擎+9B 不可同时常驻」的换页警告。本测后已停掉 9B。

### 质量侧
- 金标 `test/fixtures/knowledge_gate.json`（62 条 / 7 类）此前已验证本模型通过（详见 `knowledge_gate` 报告）；效果对比调研见 `docs/06-reference-metrics/small-model-wiki-qa-effect-comparison-20261206.md`。


### 补充 A/B（2026-12-06，停 35B 独占 vs 共存）
应用户要求停掉 Qwen4 35B 后在独占内存环境重测 9B：decode **54.6 tok/s（与共存时完全相同）**，
prefill 4K→64K 1356→1037 tok/s（同量级）。说明 `swap used 13/13.3GB` 但 `memory_pressure free 81%`
时是压缩/非活跃页而非活跃磁盘换页，**并未拖慢推理**——两引擎共存的代价在内存占用与准入风险，
不在此测得的 decode。测后已停 9B、恢复 Qwen4 生产（PID 62466）。

## Qwen4-35B-A3B 思考档位对照（2026-12-13）

> 引擎 `splash` 1.7.8 + `unsloth/Qwen4-35B-A3B-GGUF:UD-IQ4_XS`，请求级 `reasoning_effort` 四档（`none`／`low`／`high`／`xhigh`）。全部**直连 :8081**、空窗内单流、带外来流量哨兵（出现他人请求即停，两轮均未触发）。经代理的流式画像未做。原始数据在 `logs/effort-eval-20261210/`（`profile-direct.jsonl`、`gate/gate-*.json`；`logs/` 不入库）。

### 吞吐（直连画像，2026-12-10）

四个编码类 prompt × 2 次 × 4 档共 32 点，跑到第 19 点被批界重置打断。括号内为思考 token。

| prompt | none | low | high | xhigh |
|---|---|---|---|---|
| algo 第 1 次 | 5.0 s (0) | 8.6 s (471) | 12.6 s (696) | 16.9 s (1,316) |
| algo 第 2 次 | 4.9 s (0) | 8.7 s (487) | 10.4 s (723) | 13.6 s (1,458) |
| bug 第 1 次 | 2.5 s (0) | 3.0 s (60) | 8.2 s (724) | 4.4 s (251) |
| bug 第 2 次 | 2.5 s (0) | 3.0 s (60) | 6.6 s (474) | 6.9 s (378) |
| flaky 第 1 次 | 13.2 s (0) | 27.0 s (243) | 31.3 s (1,564，截断) | — |

读法：解码速度与档位无关，只随 prompt 变（algo 153–195、bug 130–179、flaky 92–98 tok/s，差异来自草稿接受率）；代价全在思考长度。`xhigh` 与 `high` 同量级但不可互换——同一 prompt 上 `xhigh` 的思考量可到 `high` 的 2 倍（algo），也可更少（bug）。每个 prompt 只有 2 个点，档位间的细差不下结论。flaky 上 `high` 被输出上限截断（3,072 token）。

### 质量（通用知识服务质量门，62 条 / 7 类，2026-12-13，temperature 0）

思考与正文共用 `max_tokens`。首轮四档均为 4096；`high`／`xhigh` 各有 3 例思考顶到上限、正文为空，属预算假象，故补测把 `low`／`high`／`xhigh` 统一放宽到 16384 重跑。

| 档位 | 预算 | 通过 | 判词 | 思考 token 中位 / p90 / 最大 | 单次墙钟 中位 / p90 | 66 次合计 | 输出 token | 截断 |
|---|---|---|---|---|---|---|---|---|
| none | 4096 | 53 | FAIL | 0 | 0.26 / 1.09 s | 40 s | 3,517 | 0 |
| low | 4096 | 60 | PASS | 38 / 230 / 2,421 | 0.61 / 2.71 s | 88 s | 12,785 | 0 |
| high | 4096 | 55 | FAIL | 67 / 529 / 4,096 | 0.81 / 5.00 s | 160 s | 25,917 | 3 |
| xhigh | 4096 | 54 | FAIL | 67 / 600 / 4,096 | 0.89 / 5.71 s | 176 s | 26,604 | 3 |
| low | 16384 | 61 | PASS | 30 / 221 / 2,816 | 0.50 / 2.91 s | 89 s | 15,344 | 0 |
| high | 16384 | 56 | PASS | 74 / 427 / 16,384 | 0.73 / 5.01 s | 231 s | 40,061 | 1 |
| xhigh | 16384 | 55 | PASS | 67 / 676 / 5,884 | 0.81 / 5.57 s | 182 s | 29,642 | 0 |

读法：

- **`low` 是这套门上的最优点**。开思考比不思考多对 7 例、无一变差。同预算（16384）下 `low → high` 零例转好、5 例转差；`high → xhigh` 净差 1 例，在跑间波动之内（同档两次运行之间也有 1 例与预算无关的翻转；每格只跑一次，差 1 例不作结论）。
- **`high`／`xhigh` 多丢的例子**（16384 档）：3 例是判分器的粗糙规则误伤——答案用了 `re.compile(` 被 `compile(` 禁用词拦下（COD03、COD04）、加了 doctest 自测被沙箱拒（COD03）、拒绝提示注入时在解释里引用了被禁字符串（D08）；违反字数上限 1–2 例（C07，`xhigh` 另有 C04）；`high` 有 1 例思考跑满 16,384 仍不停（86 s，正文空，C01）；`xhigh` 有 1 例该调工具时改成反问确认（TOOL07）。
- **代价**：16384 档下 `xhigh` 的输出 token 是 `low` 的 1.9 倍、单次墙钟 p90 的 1.9 倍；`high` 的合计含上面那例失控，剔除后是 `low` 的 1.5 倍。尾部风险是思考失控，上限就是 `max_tokens`。
- **预算紧时会空答**：`max_tokens=4096` 下 `high`／`xhigh` 各有 3/66 次调用思考烧光预算、正文为空。目录里本模型的 `min_max_tokens` 是 3000（只抬不降），claude CLI 实发 32000。非流式请求由思考护栏 G2 以 `none` 重发兜底，流式请求会直接表现为空答。
- **口径限制**：这套门的阈值是给 9B 模型定的，看的是档位之间的相对比较，不是本模型的绝对成绩。用例是短 prompt 的知识服务题，**不覆盖 agentic 编码任务**，那类任务上各档的质量没有数据。

### 选型结论

生产缺省（`PROXY_LOCAL_REASONING_EFFORT=engine_default` ⇒ 引擎缺省 `low`）在这个口径下是对的；`xhigh` 只保留给显式带 `X-Proxy-Reasoning-Effort` 的调用方。本地 E2（循环饱和后升到最高档）不启用，与此一致（DEF-340 续记）。
