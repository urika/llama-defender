# 9B 级小模型效果对比（wiki 问答 / RAG 场景，2026-12-06）

> 承接 `small-model-wiki-qa-research-20261206.md` 的候选调研，本文件做**效果对比深挖**。
> 核心问题：换掉当前 `ornith-9b`（Ornith-1.5-9B-4bit）能否提升 wiki 查询/问答质量？
> 证据口径：KGP Talkie 同机同量化受控对比（RTX 5090 / llama-server b10448 / Q4_K_M / f16 KV，
> 含本仓在役 Ornith 1.5 9B）、Gate.AI SLM 榜（2026-11-15）、Vectara HHEM-2.3 幻觉榜（2026-09-22）、
> VDF AI RAG 指南（2026-10-06）。所有数据为公开来源，非本仓实测。

## 一、最关键的受控对比（KGP Talkie，同机同法）

这是唯一把**当前在役的 Ornith 1.5 9B**与候选放在同一台机器、同一量化、同一 server flags 下的对比，参考价值最高。

| 模型 | 权重显存 | KV/token | 可用 ctx | decode(关draft) | 数学 13 题 | 陷阱题(无答案) | 格式 | 代码 9 题(99 隐藏测试) | 工具调用 | 中位输出 token |
|------|---------|----------|----------|-----------------|-----------|---------------|------|----------------------|---------|---------------|
| **Ornith 1.5 9B（当前）** | 5.4GB | **32KB** | 262K | 192 tok/s | 9/13 | **7/7** | 7/8 | 6/9 (78%) | **6/6, 2/2 traps, 5/5 恢复** | **1,618** |
| **Granite 4.2 8B** | 5.0GB | **160KB** ⚠️ | 131K | **214 tok/s** | 9/13 | 6/7 | 8/8 | **9/9 (100%)** | 5/6, 2/2, 3/4 恢复 | 6,533 |
| Gemma 4 12B | 6.9GB | 16KB | 262K | 144 | 7/13 | 6/7 | 8/8 | 8/9 (91%) | 6/6, 1/2, 3/4 | 11,036 |

（Qwen3.8 27B / Gemma4 31B / Granite30B 为大档，不列入 9B 替代比较，但作参照：Qwen3.8 27B 中位输出仅 450 token、可用 ctx 245K。）

### 读法（对 wiki QA 的含义）

1. **Ornith 当前在"短答 + 拒答 + 纠错"上其实很强**：陷阱题 7/7（wiki 里"资料里没有答案"必须拒答）、工具调用零坏调用、错误恢复 5/5、中位输出 1,618 token——非常符合 wiki 问答"短、忠实、能拒答"的需求。
2. **Granite 4.2 8B 的强项是代码（9/9 vs Ornith 6/9）和纯 decode 速度**，但：
   - **KV 缓存 160KB/token，是 Ornith 的 5×** → 128K 满上下文要 20GB cache，48GB 机器上与 21GB 主引擎共存会爆；可用 ctx 实测只到 131K。
   - 致命缺陷：**"思考很久"**——难题单题烧 21K–33K token，中位输出 6,533（Ornith 的 4×），3/20 题在 32K 预算内没答完。wiki QA 要的是快速短答，这个特性**负面**。
   - 推理档位开关是假的：`medium/high/max` 与不设完全相同，只有 `low` 生效——调档位优化 latency 不可行。
3. **Ornith 的弱项只有代码**（6/9）。若 wiki 场景不写代码，这项无关。

**结论：在受控对比下，当前 Ornith 1.5 9B 对 wiki QA 已经是同档最优之一，Granite 换来的是代码能力 + 速度，代价是 KV 暴涨 + 思考冗长，对 wiki 场景是净负。**

## 二、通用基准（Gate.AI SLM 榜，2026-11-15，各家自报不可直接横比）

| 模型 | MMLU-Pro | GPQA Diamond | SWE-bench Verified | 定位 |
|------|---------|--------------|--------------------|------|
| **Qwen3.5-9B** | **82.5%** | 81.7% | 53.2% | 通用推理/知识库/RAG（最强通用） |
| **Ornith 1.5 9B（当前）** | — | **86.4%** | **70.6%** | 软件工程/编码 agent |
| **Granite 4.2 8B** | 74.0% | 64.1% | 47.7% | 企业自动化/工具调用 |

- Ornith 在 GPQA（科学推理）86.4% 反而高于 Qwen3.5-9B 的 81.7%；MMLU-Pro 无数据。
- Qwen3.5-9B 知识广度（MMLU-Pro 82.5）领先 Granite 8.5 分——若 wiki 覆盖多领域知识，Qwen3.5 更强。
- 注意：这些是厂商自报，评测环境/推理预算不同，只作方向性参考。

## 三、幻觉/接地（Vectara HHEM-2.3，2026-09-22）——wiki QA 核心指标

Vectara 榜衡量"只给文档做摘要时模型添加无依据内容的比例"（越低越好）：

| 模型 | 幻觉率 | 回答率 | 备注 |
|------|--------|--------|------|
| Phi-4 (3.7B) | **3.7%** | — | 小模型最低 |
| **Qwen3-8B** | **4.8%** | 99.9% | Qwen3 系，接地好 |
| Granite 4.0 H Small (9B 激活) | 5.2% | — | IBM 企业向 |
| Qwen3.5-27B | 12.1% | — | ⚠️ Qwen3.5 系约 2× |
| Qwen3.5-35B-A3B | 10.5% | — | ⚠️ 同上 |

**关键推论**：Qwen3.5 系（含 Ornith 1.5 9B 的底座）在接地摘要上约为 Qwen3 系的 2× 幻觉率。当前 Ornith 在受控陷阱题上 7/7 说明它经过专门训练抑制了这点，但**换成原生 Qwen3.5-9B 要警惕这个退化**——Qwen3.5-9B 虽知识广，但"忠实于检索段落"未必优于当前 Ornith。

## 四、结论矩阵：换还是不换？

| 目标 | 最优候选 | 理由 |
|------|---------|------|
| **维持/提升 wiki QA 质量（短答、拒答、忠实）** | **保持 Ornith 1.5 9B** | 受控对比陷阱题 7/7、中位 1618 token、工具零坏调用；换 Qwen3.5 有 2× 幻觉风险，换 Granite 有冗长思考 |
| 知识广度优先（多领域 wiki） | Qwen3.5-9B 4bit | MMLU-Pro 82.5 领先，但必须实测接地/拒答，不可只看通用分 |
| 代码/工具优先（非 wiki） | Granite 4.2 8B | 代码 9/9、工具强，但 KV 5× + 思考冗长，不适合长上下文 wiki |
| 极致轻/边缘部署 | Whittle 9B (2.1GB) | 97% 质量 retention，但需专用运行时 |

**最终建议**：**不建议为 wiki QA 换掉当前 Ornith 9B**。现有模型在同档受控对比里恰好在 wiki 最需要的维度（短答、拒答、纠错、低 KV）领先，通用榜的高分模型（Qwen3.5、Granite）各有与 wiki 场景冲突的短板。若确实想试，优先影子部署 Qwen3.5-9B，用本仓 `tools/haiku_tier_compare.py` + `knowledge_gate.py` + 补充的接地/拒答用例做同口径对比，达标再切。

## 五、参考

- KGP Talkie 受控对比（含 Ornith/Granite/Gemma，RTX 5090）: https://kgptalkie.com/tutorials/llm-benchmarking/granite-4-2-vs-gemma-4-vs-qwen-3-8-benchmark
- Gate.AI Best SLMs 2026 (2026-11-15): https://gate.ai/blog/best-small-language-models-in-2026-top-5-slms-compared
- Vectara hallucination leaderboard (2026-09-22): https://github.com/vectara/hallucination-leaderboard
- VDF AI Best Local LLM for RAG (2026-10-06): https://vdf.ai/blog/best-local-llm-for-rag
- Shunya Labs 小模型幻觉对比: https://www.shunyalabs.ai/blog/which-small-language-models-hallucinate-least-why-small-isnt-automatically-accurate
- 候选调研（前序）: `small-model-wiki-qa-research-20261206.md`
