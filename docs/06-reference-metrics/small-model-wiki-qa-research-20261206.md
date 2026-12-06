# 9B 级小模型调研：wiki 查询 / 问答替代候选（2026-12-06）

> 起因：`configs/ornith-9b.conf` 用的 `Ornith-1.5-9B-MLX-4bit`（4.7GB 权重、hybrid GDN、8084 端口），
> 当前作 haiku 档分流 + wiki QA/RAG 重排。调研网上是否有同尺寸、更适合 wiki 查询/问答的替代。
> 证据：VDF AI《Best Local LLM for RAG》(2026-10-06，引用 Vectara HHEM 榜 09-22)、各 HF 卡、
> Artificial Analysis AA-LCR、r/LocalLLaMA、mlx-community/IBM 官方 MLX 仓（均为 2026-12-06 查）。

## 一、当前基线（ornith-9b）

| 项 | 值 |
|---|---|
| 模型 | Ornith-1.5-9B-MLX-4bit（Qwen3.5 系 hybrid GDN，32 层） |
| 权重 | 4.7 GB，gpu-mem cap ~15.4GB（0.32×48G） |
| ctx | 262144（原生上限） |
| 用途 | haiku force-local 分流（数据保密）+ wiki QA/RAG 重排（语义层） |
| 引擎 | rapid-mlx 1.0.2，独立 8084，与 35B 共存 |
| 质量金标 | knowledge_gate.json：62 条 7 类，通过线 overall≥0.75 且 unanswerable=1.0 |

## 二、权威结论（RAG 生成器，2026-10 口径）

VDF AI 指南（Oct 2026）在 8–16GB 显存 / 16GB Mac 档位给出两个推荐：
- **IBM Granite 4.2 8B**（128K 原生窗口，5.4GB 4-bit，Apache 2.0，RULER@128K 71.41，IBM 明列 RAG 能力）
- **Qwen3.5-9B**（262K 原生窗口，5.6GB 4-bit，Apache 2.0；长文档推理强，但 Vectara 接地摘要幻觉率偏高）

关键警示（对 wiki QA 直接相关）：
1. **Qwen3.5 系在接地摘要里添加无依据内容约为 Qwen3 的 2×**（Vectara HHEM：Qwen3-8B 4.8% vs Qwen3.5-35B 10.5%）——wiki QA 要"只从检索段落答、无依据要拒答"，这点 Granite/Qwen3 更稳。
2. **thinking 默认开**（Qwen3.5+）：抽取式短答要测 `enable_thinking:false`（本仓 conf 已是 qwen3 reasoning parser，代理支持关思考）。
3. **4-bit 会漂移接地分数**：要在实际部署的量化文件上跑金标，不能只看 bf16 卡。
4. **拒答（abstention）和引用准确率公开榜不覆盖**，必须自建 100–200 条真实问题集测。

## 三、候选清单（按与 ornith-9b 的契合度排序）

### 档位 A：直接同尺寸替代（4–6GB，MLX 原生，即插即用）

| 候选 | 权重(4bit) | ctx | 许可证 | 优势 | 风险 |
|------|-----------|-----|--------|------|------|
| **IBM Granite 4.2 8B**（`ibm-granite/granite-4.2-8b-q4-mlx` / `lmstudio-community/granite-4.2-8b-MLX-4bit`） | ~5.4GB | 128K | Apache 2.0 | RAG 专优、幻觉率低、企业知识库定位、IBM 官方 MLX 构建 | 需确认 rapid-mlx 支持 granite 架构/tool parser |
| **Qwen3.5-9B**（`mlx-community/Qwen3.5-9B-OptiQ-4bit` / `nace-ai/Qwen3.5-9B-MLX-4bit` / `mlx-community/Qwen3.5-9B-MLX-4bit`） | 4.7–5.6GB | 262K | Apache 2.0 | 与 Ornith 同族（同 parser/工具调用），MMLU 69.1/GSM8K 81.7/IFEval 71.2、BFCL simple 91%、Nace KQuant 版 KL 0.037、next-token 一致 92.4% | 接地幻觉率偏高；需关 thinking 做抽取 |
| **SenseNova-Loop-9B-MLX-4bit**（Qwen3.5 系 + 循环执行，28 层跑两遍） | ~5GB | — | 待查 | 同 Qwen3.5 底座，循环层强化推理 | 实验性，延迟更高，无明显 RAG 证据 |
| **Whittle 9B**（`literal-labs/whittle-9b-mlx`） | **2.1GB**（三值 -1/0/1） | 待查 | Apache 2.0（base） | 19 项基准保留 Qwen3.5-9B 的 97%（78.4 vs 80.8），体积仅 1/9；iPhone 18 Pro 46.6 tok/s | 需专用 whittle-engine（非 rapid-mlx/llama.cpp）；三值量化对接地影响未测 |

### 档位 B：邻近尺寸（10–12GB，若内存允许）

- Gemma 4 12B / Ministral 3 8B / Phi-4：VDF/turingpost 列为小模型档，但 4bit ~7–11GB，超出现有 9B cap。
- Granite 4.0 H Small（32B 总 / 9B 激活）：Vectara 5.2% 幻觉率、128K，但 32B MoE 权重远大于 4.7GB，不适用。

## 四、对本仓的建议

1. **首选试 Qwen3.5-9B 4bit MLX**：与当前 Ornith 同为 Qwen3.5 系，`RAPID_MLX_TOOL_PARSER=qwen3_coder_xml` / `REASONING_PARSER=qwen3` 可直接复用，迁移成本最低。选 `mlx-community/Qwen3.5-9B-OptiQ-4bit`（混合精度，MMLU 69.1）或 `nace-ai/Qwen3.5-9B-MLX-4bit-KQuant`（KL 0.037、与 bf16 一致度最高）。
2. **若 wiki QA 以"忠实于检索段落、不编造"为第一优先，试 Granite 4.2 8B**：幻觉率低、IBM 明确定位 RAG、RULER@128K 71.41。代价：需验证 rapid-mlx 是否支持 granite 架构与 tool parser，且窗口只有 128K（仍远大于典型 wiki 片段）。
3. **保持现有 `knowledge_gate.py`（62 条 / 7 类）作统一金标，但补一组"接地/拒答"用例**：公开榜不覆盖 abstention，wiki 场景最怕"自信地编"。测试口径：固定检索段落 → 同一 system prompt → 4bit 实际部署文件 → 评四项（有据、正确、引用对、无据时拒答）。
4. **Whittle 9B 作观察项**：2.1GB + 97% 质量 retention 很诱人，但要专用运行时；若将来 wiki 引擎要降本到手机/边缘端再评估。
5. **不急着换**：当前 Ornith-9B 已通过金标且在役稳定。任何替换先在新端口（如 8086）起影子引擎，用 `tools/haiku_tier_compare.py` 同口径双臂对比后再切。

## 五、参考链接

- VDF AI, Best Local LLM for RAG (2026-10-06): https://vdf.ai/blog/best-local-llm-for-rag
- Vectara hallucination leaderboard (2026-09-22): https://github.com/vectara/hallucination-leaderboard
- IBM Granite 4.2 8B: https://huggingface.co/ibm-granite/granite-4.2-8b ；MLX: https://huggingface.co/ibm-granite/granite-4.2-8b-q4-mlx
- Qwen3.5-9B OptiQ MLX: https://huggingface.co/mlx-community/Qwen3.5-9B-OptiQ-4bit ；Nace KQuant: https://huggingface.co/nace-ai/Qwen3.5-9B-MLX-4bit-KQuant
- Whittle 9B: https://huggingface.co/literal-labs/whittle-9b-mlx ；benchmarks: https://literal-labs.ai/benchmarks/whittle-9b-ternary-llm.html
- SenseNova-Loop-9B: https://huggingface.co/netprojects/SenseNova-Loop-9B-MLX-4bit
- MLX benchmark (ai-on-mac, 28 models): https://ai-on-mac.com/hardware/en/mlx-benchmarks
