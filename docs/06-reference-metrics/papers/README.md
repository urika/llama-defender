# 参考论文（Apple Silicon 推理 / 循环解码）

本目录存放与本仓本地推理栈相关的**公开论文 PDF**（arXiv 官方源下载，2026-12-08）。
论文属外部资料、非本仓产出；结论引用时以原文为准。

| 文件 | 标题 / 作者 | 日期 | 与本仓关系 |
|---|---|---|---|
| `arxiv-2610.02185.pdf` | **Decoding Looped Transformers Better for (Almost) Free** — Weihao Liu 等（Apple） | 2026-10 | **直接相关**：LoopCD 算法论文；sushi 的 `--loopcd-omega/--loopcd-ref` 即实现此方法。见 `docs/04-analysis-diagnostics/looped-qwen4-loopcd-impact-analysis-20261208.md` |
| `arxiv-2607.00501.pdf` | **BaseRT: Best-in-Class LLM Inference on Apple Silicon via Native Metal** — Prabod Rathnayaka 等（Base Compute） | 2026-07 | 生态相关：Apple Silicon 原生 Metal 推理运行时性能对比，与本仓 Splash/sushi 的 Metal 路径同类 |
| `arxiv-2601.19139.pdf` | **Native LLM and MLLM Inference at Scale on Apple Silicon** — Wayner Barrios 等（Wiqonn） | 2026-01 | 生态相关：vllm-mlx 框架（MLX 原生），与早期 rapid-mlx 路线同类 |
| `arxiv-2510.18921.pdf` | **Benchmarking On-Device Machine Learning on Apple Silicon with MLX** — Oluwaseun A. Ajayi 等 | 2025-10 | 生态相关：MLX 推理延迟基准评测 |

## 注意
- **sushi 引擎本身无独立论文**——它是工程实现（MIT，`beamivalice/sushi`，`mlx-serve` 的 detached fork），技术说明在其仓库 `docs/`（usage-loop / usage-stq / bench 等），不在本目录。
- 本目录只放论文原文；对本仓的实际意义与批判性解读见 `docs/04-analysis-diagnostics/` 下相应分析文档。
