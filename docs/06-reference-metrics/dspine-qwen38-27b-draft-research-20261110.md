# DSpine（Qwen3.8-27B-DSpine-b16）草稿模型调研

> **调研日期**: 2026-11-10
> **调研对象**: `tencent/Qwen3.8-27B-DSpine-b16`（Apache 2.0，2026-11-07 上传）
> **结论一句话**: 腾讯混元的**并行草稿器**（5 层 / 4GB / block=16），把 Qwen3.8-27B 解码加速 **2.7–3.8×**，且在同等条件下**全面优于 DFlash2**；但本仓现有 Splash / rapid-mlx 栈**无接入接口**，今天只能用第三方 MLX 移植做离线验证。
> **来源**: HuggingFace 模型卡、GitHub `tencent/dspine`、arXiv 2609.36173、`dspine-hybrid-mlx` 0.2.0 实测、modelfit 运行时核查（检索工具：Serper）。

---

## 一、身份澄清（避免误读）

| | 说明 |
|---|---|
| ✅ 是 | **draft model（草稿模型）**，必须搭配 `Qwen/Qwen3.8-27B` 目标模型使用 |
| ❌ 不是 | 新的 27B 聊天/编码模型——名字里的「27B」指**它服务的目标模型**，不是自身参数量 |
| ❌ 不是 | 独立可运行模型；离开目标模型没有意义 |
| 命名 | `DSpine` = 方法名（Draft in Parallel, Condition Through Depth）；`b16` = block size 16 |

**这是 DSpine 家族第二个 checkpoint**：第一个是 `tencent/Qwen3-8B-DSpine-b16`（2026-10-16），27B 版是第二个。

---

## 二、核心规格

| 项 | 值 |
|---|---|
| 目标模型 | `Qwen/Qwen3.8-27B`（dense hybrid GDN，27B） |
| 草稿结构 | **5 层** draft，block size **16**，**8,192 token 滑动窗口** |
| 权重体积 | safetensors **4.05 GB**（BF16）；社区 GGUF：Q4_K_M **1.26 GB** / Q8_0 2.20 GB / BF16 4.06 GB |
| 许可 | **Apache 2.0** |
| 官方运行时 | **SGLang 0.5.22 + BF16 + FlashAttention 3 + CUDA**（concurrency 8） |
| 动态验证 | 参考 **DSpark**，启用 **ReplaySSM** |
| 训练代码 | SpecForge（2026-10） |

---

## 三、方法要点

DSpine 的核心是 **Adjacent Causal Injection**：并行起草时，每个位置在每一草稿层接收**前一位置的预测特征**，从而在「一次并行产出 16 个 token」的同时保留因果依赖。

> 直觉：DFlash 系列是「并行但弱因果」，DSpine 用「深度方向传递特征」补回因果性 ⇒ 同样 5 层、同样预算，接受长度更高。

---

## 四、官方成绩（SGLang，concurrency=8）

### 4.1 接受长度（acceptance length，越高越好）

| 任务 | DFlash2 (T=0) | **DSpine (T=0)** | DFlash2 (T=1) | **DSpine (T=1)** |
|---|---|---|---|---|
| GSM8K | 5.69 | **7.20** | 5.45 | **6.31** |
| MATH-500 | 5.49 | **6.49** | 5.27 | **5.66** |
| HumanEval | 4.87 | **5.71** | 4.34 | **4.71** |
| MBPP | 5.04 | **6.14** | 4.79 | **5.41** |
| MT-Bench | 4.11 | **4.48** | 3.89 | **4.03** |

### 4.2 Agent 场景接受长度

| 基准 | DFlash2 (low) | **DSpine (low)** | DFlash2 (xhigh) | **DSpine (xhigh)** |
|---|---|---|---|---|
| WorkBuddy Code | 4.19 | **5.08** | 4.06 | **4.92** |
| WorkBuddy Web | 3.95 | **4.91** | 3.95 | **5.01** |
| WorkBuddy Office | 4.24 | **5.63** | 4.20 | **5.49** |
| SWE-bench Pro | 4.19 | **4.99** | 4.00 | **4.77** |
| τ²-bench | 4.70 | **5.53** | 4.29 | **4.95** |

### 4.3 端到端吞吐（output tok/s，括号为相对自回归 AR 的加速倍数）

| 基准 | AR | DFlash2 | **DSpine** |
|---|---|---|---|
| WorkBuddy Code (low) | 253.35 | 590.27 (2.33×) | **686.23 (2.71×)** |
| WorkBuddy Web (low) | 247.40 | 639.74 (2.59×) | **773.19 (3.13×)** |
| WorkBuddy Office (low) | 210.03 | 664.77 (3.17×) | **805.53 (3.84×)** |
| SWE-bench Pro (low) | 241.86 | 657.71 (2.72×) | **713.41 (2.95×)** |
| τ²-bench (low) | 301.39 | 891.37 (2.96×) | **964.30 (3.20×)** |

> **关键判读**：DSpine 在**每一项**上都优于 DFlash2（同目标模型、同评测框架、同数据/同预算训练）。这不是「多一个加速器」，而是**在同一位置上做得更好**。

---

## 五、与 DFlash2 的同类对比（Qwen3-8B，同数据同预算）

T=0 平均接受长度：

| 方法 | 平均接受长度 |
|---|---|
| DFlash | 5.92 |
| Domino | 7.05 |
| DSpark | 7.44 |
| DFlash2 | 7.55 |
| **DSpine** | **7.83** |

**结论：收益来自方法（并行 + 深度条件注入），不是「更大的草稿模型」。** 这也解释了 5 层 4GB 为何能打过 DFlash2。

---

## 六、运行时可用性矩阵（Mac 是本栈的关键约束）

| 运行时 | Qwen3.8-27B DSpine 状态 | 证据 |
|---|---|---|
| **SGLang 0.5.22 CUDA**（官方） | ✅ 支持，BF16 + FA3 | 模型卡 |
| **llama.cpp 上游** | ❌ **未合并**；PR #31941 仍为 draft（2026-11-09 创建） | GitHub |
| llama.cpp 社区 fork | ⚠️ 能加载 GGUF，但构建命令是 `-DGGML_CUDA=ON`，**Metal 未验证** | fork README |
| **mlx-lm 官方** | ❌ 无 DSpine 支持（issue/PR 搜索 0 结果） | GitHub |
| **腾讯 `dspine_mlx`** | ⚠️ **仅 Qwen3-8B / 纯全注意力目标**；27B 是 hybrid（48 GDN + 16 全注意力），**不支持** | dspine_mlx guide |
| Ollama / LM Studio | ❌ 未验证 | — |
| **第三方 `dspine-hybrid-mlx`** | ✅ 补上 hybrid 精确回滚，可跑 27B（batch=1） | 见 §七 |

**为什么 hybrid 难**：Gated DeltaNet 线性注意力层的运行状态在被拒绝时**不能简单截断**；第三方为这些层 + 草稿器 8192 滑动窗口实现了精确回滚。

---

## 七、社区 MLX 实测（`dspine-hybrid-mlx` 0.2.0，2026-11-09）

环境：MacBook Pro **M5 Max 128GB**，mlx-lm 0.32.2，greedy，512 new tokens，10 prompts（GSM8K/MATH-500/HumanEval/MBPP/MT-Bench），thinking on。

| Qwen3.8-27B 量化 | 原生 mlx-lm | **+ DSpine** | 加速 |
|---|---|---|---|
| **4-bit** | 31.9 tok/s | **64.7 tok/s** | **2.0×** |
| 8-bit | 17.9 | **52.1** | **2.9×** |
| bf16 | 9.1 | **39.1** | **4.3×** |

补充数据：

- thinking off，4-bit：32.0 → **68.8**（自适应选项 71.0，2.2×）；
- 长 prompt（thinking off，256 new tokens）：4-bit 在 ~9K 处 2.1×、~33K 处 2.0×；8-bit 两处均 2.9×；
- **显存峰值 @33K**：4-bit **29 GB**、8-bit **42 GB**；
- 接受长度：**7.25 tokens/round**（4-bit），与官方 7.20 一致；8-bit 7.32 / bf16 7.33；
- 输出一致性：4-bit 上所有差异点均为 ≤0.25 logit 的近似平局（舍入内相同），全精度测试模型上 token 级一致。

**已知限制（作者自述）**：

- **batch size = 1**；
- 仅测 mlx-lm **0.32.2**；
- 全部数据来自**单台机器**；
- 自适应选项**仅对 greedy 有效**。

---

## 八、与本仓栈的兼容性分析

| 本栈组件 | 是否支持 DSpine | 说明 |
|---|---|---|
| Splash 1.5.0 | ❌ | 内置 **DFlash2**（`incoai/Qwen3.8-27B-DFlash2`），无 DSpine 插件接口 |
| rapid-mlx | ❌ | 无 DSpine 插件；且对 hybrid 骨干门控关闭投机解码（issue #1941） |
| llama.cpp 后端 | ❌（暂时） | 上游 PR 未合并；Metal 未验证 |
| 代理层（anthropic_proxy） | 无关 | 加速器在引擎侧，代理无需改动 |

**当前 27B 基线**（`splash-qwen38-27b-mlx`）：质量门 **95.2%**、decode **33.7–41.3 tok/s**。这正是「27B 慢」的根源。

---

## 九、三条落地路径与取舍

| 路径 | 可行性 | 预期收益 | 代价/风险 |
|---|---|---|---|
| **A. 等 llama.cpp PR #31941 合并** | 中（draft 未合并） | 合并后可用 GGUF 草稿器（1.26 GB Q4），走 llama.cpp 后端 | 时间不确定；Metal 需自行验证 |
| **B. 独立 mlx-lm 引擎跑 `dspine-hybrid-mlx`** | 高（今天可跑） | 4-bit **~2×**（33→~65 tok/s） | **batch=1**、脱离现有代理架构、33K 时占 29 GB |
| **C. 等腾讯官方把 27B 纳入 `dspine_mlx`** | 低-中 | 原生支持 | 官方目前只写「Qwen3-8B / 全注意力」 |

**判断**：B 是唯一「今天可验证」的路径，且恰好命中本栈最痛的「27B 太慢」；但它**单请求、单机、第三方**，只适合做离线 A/B，不适合直接进生产代理。

---

## 十、风险与限制清单

1. **非严格无损**：4-bit 上「舍入内相同」，不是 bit-exact（对比：DFlash2 线宣称 bit-exact）。严肃评测须固定 greedy + 抽检一致性。
2. **hybrid 回滚代码很新**：GDN 精确回滚由第三方在 0.2.0（2026-11-09）实现，未经大规模验证。
3. **显存代价真实**：33K 上下文 4-bit 需 29 GB ⇒ 48GB 机器上**不能与 35B 引擎共存**。
4. **batch=1**：不适合并发/批跑。
5. **生态早期**：llama.cpp 未合并、Ollama/LM Studio 未验证、腾讯官方 MLX 不支持 27B。
6. **命名误导**：搜索时易被当成「新的 27B 模型」，实为 4 GB 草稿器。

---

## 十一、建议与验证计划

**短期（零风险，不碰生产）**

1. 生产保持 Splash + DFlash2 不动；
2. 空闲窗口用 `dspine-hybrid-mlx` 跑一次 20 条真实编码题 A/B（原生 mlx-lm vs DSpine），记录：tok/s、接受长度、输出一致性、峰值内存。命令草稿：

```bash
pip install "git+https://github.com/internet-projects/dspine-hybrid-mlx.git"
dspine-hybrid-generate \
  --target mlx-community/Qwen3.8-27B-4bit \
  --draft netprojects/Qwen3.8-27B-DSpine-b16-MLX \
  --prompt "<真实编码题>" \
  --max-tokens 512 --baseline
```

**中期**

3. 盯两个信号：**llama.cpp PR #31941 合并** + **Metal 验证通过**；一旦成立，可做成 `configs/` 里的 llama.cpp 后端档并接入现有代理。

**不建议**

4. 现在把 DSpine 塞进 Splash / rapid-mlx——没有插件接口，等于自维护 fork。

---

## 十二、数据源

| 来源 | 用途 |
|---|---|
| `https://huggingface.co/tencent/Qwen3.8-27B-DSpine-b16` | 规格、官方接受长度与吞吐表、SGLang 启动命令 |
| `https://github.com/tencent/dspine` | 方法说明、8B 同预算对比、MLX 支持声明、Roadmap |
| arXiv **2609.36173** *Draft in Parallel, Condition Through Depth* | 方法论文（Zhang et al., 2026） |
| `https://netprojects.com/insights/dspine-speculative-decoding-qwen3-8-27b-mlx` | `dspine-hybrid-mlx` 0.2.0 Mac 实测（速度/一致性/内存） |
| `https://modelfit.io/blog/tencent-dspine-qwen38-27b-draft-model-mac/` | 运行时可用性核查（含 llama.cpp PR #31941 状态、GGUF 体积） |
| `incoai/Qwen3.8-27B-DFlash2` | 对照基线（Splash 现用草稿器） |

---

## 十三、变更记录

| 日期 | 变更 |
|---|---|
| 2026-11-10 | 初版：完成身份澄清、官方成绩、Mac 可用性、与本栈兼容性、三条落地路径 |
