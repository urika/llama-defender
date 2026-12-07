# Looped Qwen4 + LoopCD 性能与效果影响调研（2026-12-08）

> 问题：把 Qwen4-35B-A3B 加上循环深度（Looped）+ LoopCD-Hidden（ω=0.15, ref=first）后，
> 对**效果（质量）**和**性能（decode 速度/内存）**到底有什么影响？是否值得在本仓生产档部署？
>
> 状态：**已完成本机实测**（2026-12-08）：sushi 1.9.2 + t3 sidecar + 4bpw pack，LoopCD 开/关对照完成；
> 生产已恢复为 Splash 单遍 Qwen4（healthy/ready）。

## 一、最重要的更正：最初的"+18.3pp"是假象

Jason Titus 博客 **2026-12-07 UPDATE** 自己推翻了 12-04 初版的结论：

- 初版声称 Looped Qwen4 T=3 在 LiveCodeBench v6 **+18.3pp（48.3→66.7）**、AIME 2024 +6.7pp、8-suite 宏平均 +5.7pp
- 独立复现（@chenjiel 全 454 题）：**looped 71.7% vs stock 70.9%（仅 +0.8pp）**
- 根因：初版是**单次运行运气** + **上下文截断惩罚了 stock Qwen4**（stock 未在 token 上限前完成 thinking）
- 修正后重测（每模型公平 wrap-up prompt + 3 随机种子）：结论见下节

> 本仓 AGENTS.md "实测与运维记录"原则：以更正后的双源交叉数据为准，初版数字仅作历史注记。

## 二、效果（质量）影响：整体持平，收益集中在结构化任务

### 2.1 修正后 8 基准（3 seeds，来源：Titus 博客 2026-12-07）

| 结论 | 数据 |
|---|---|
| **整体不更聪明** | 8 基准宏平均：T=3 looped **82.6% vs stock 82.0%**；LCB v6 **66.7% vs 65.0%** |
| **结构化规划 / bug 修复：同准确率、思考 token 减半** | scratchpad −46%~−49%，KV cache 约减半，wall-clock **净快约 9%**（每 token 3 passes 的成本被更短思考链抵消）；对比：stock 直接降 effort 到 low 会掉 6–9 准确率点 |
| **难题不缩短** | AIME / LCB 难题仍想到 token 上限，平均 token 不降，3 passes **慢 ~1.8×** 且同分 |

### 2.2 LoopCD 的实际贡献（同批对照）

| 场景 | 无 LoopCD | + LoopCD (ω≈0.15) | 备注 |
|---|---|---|---|
| Agentic State Planner | 98.75% | **100%** | T=3 |
| LCB Hard（33 题） | 30.3% | **33.3%** | T=3 |
| LCB v6 | 66.7% | 65.0%（−14.5% token） | 略降但更省 token |
| 8-suite 宏平均 | 81.08% | 80.88% | **整体略降** |

> 结论：**LoopCD 不是万能增益**——它是"专挑模型犹豫时出手"的引导（ARC 最没把握 1/5 题 +6.4~13.3pp，最有把握 1/5 仅 +0.4pp，整体仅 5.8~14.9% 答案翻转）。

### 2.3 Apple 原论文（arXiv 2610.02185，4 个外部模型家族）

- LoopCD-Logits：Ouro-2.6B-Thinking AIME 2024 pass@1 **61.88%→73.33%**
- LoopCD-Hidden：Huginn HumanEval pass@1 **22.56%→31.71%**（零输出开销）
- **真正的卖点是推理预算旋钮**：循环砍半仍追平/超过满深度 unguided 基线，前向 FLOPs 省 **22.5%~48.2%**

## 三、性能（速度 / 内存）影响

| 维度 | 影响 | 依据 |
|---|---|---|
| **decode tok/s** | 每 token 过 3 遍中间层 → 显著变慢；结构化任务因思考链减半可"净快 9%"（wall-clock），难题 **慢 ~1.8×**；纯 decode 预计降到单遍的 ~1/3（40–60 tok/s 量级） | Titus 修正博客；架构推断 |
| **KV cache 内存** | 结构化任务思考链缩短 → **约减半**（唯一省内存场景）；难题无收益 | 同上 |
| **LoopCD-Hidden 开销** | 近乎零（隐藏状态相减缩放，不再过输出头）；LoopCD-Logits 多一次输出层 | Apple 论文 |
| **权重 / 适配器** | 底座权重零改动；sidecar 仅 **22.8MB**（sushi/default_t3 = 23.9MB，实测下载）；pack 56.8GB（4bpw，`sushi pull qwen4-35b-a3b:4bpw`） | HF API + manifest 实测 |
| **sushi 实现正确性** | `loop_cd_rms_mode: per_stream`、`loop_cd_ref: first`、RMS-matched 状态插值均 **100% bit-exact**（zig test 验证）；`sushi/default_t{2,3}` 已折叠 v4 的 tanh 键，兼容 sushi v1.9.1+ | loopedqwen-next/docs/SUSHI_QWEN4_35B.md |

### 对本仓 48GB M5 Pro 的具体影响
- 当前生产：Splash 单遍 Qwen4，decode ~135–163 tok/s，Metal ~22–26GB，swap 94%
- 循环档：3 passes + 56.8GB pack → decode 预计 **40–90 tok/s**，与"decode ≥150 tok/s"目标**结构性冲突**
- 唯一有利场景：agentic 结构化任务（本仓 swe 批跑性质）可能"wall-clock 净快、KV 减半"，但单 token 速率仍低

## 四、与本仓的关系与建议

1. **不建议替换生产档**：整体质量持平、decode 大降，且当前内存已吃紧（swap 94%，见前次体检）；生产仍用 Splash 单遍 Qwen4 + 12-08 降内存参数。
2. **值得做一次实测**（已授权进行中）：sushi 1.9.2 + t3 sidecar + 4bpw pack，验证本仓 agentic 负载上"结构化任务省思考 token"是否成立；验收看 probe 的 wall-clock 与 completion_tokens，而非单纯 tok/s。
3. **LoopCD 参数取安全档**：`--loop-depth 3 --loopcd-omega 0.15 --loopcd-ref first`（作者验证档，落在生成任务安全区 ω≤0.3；>0.6 多曲线下滑）。
4. **若实测 decode 过低**：保留 Splash 生产档，把 sushi 循环档定位为"质量敏感/结构化任务的按需档"（两档互斥，参照 27B 能力档的切换纪律：批跑期禁切、优雅 stop/start）。

## 五、来源

- Titus 博客（初版 + 2026-12-07 更正）: https://blog.tiltastech.com/projects/looped-qwen4-35b-recurrent-depth/
- Apple 论文 LoopCD: https://arxiv.org/html/2610.02185v1（arXiv 2610.02185）
- sushi 循环实现与 bit-exact 验证: https://github.com/jasontitus/loopedqwen-next/blob/main/docs/SUSHI_QWEN4_35B.md
- sidecar HF: https://huggingface.co/sliderforthewin/Looped-Qwen4-35B-A3B
- 本地下载解读原文: `~/Downloads/Apple-LoopCD-论文解读-2026-12-07.md`
- 试跑工具: `tools/loopcd_trial_probe.py`（pack 下载后的验收探针）

## 六、本机实测结果（2026-12-08，M5 Pro 48GB）

### 环境
- sushi 1.9.2 + pack `beamster/Qwen4-35B-A3B-Sushi-STQ-4bpw`（57GB，4bpw，KLD 0.0499）
- sidecar `models/Looped-Qwen4-35B-A3B/sushi/default_t3`（22.8MB）
- 启动：`sushi serve --model <pack> --loop <t3> --loop-depth 3 --loopcd-omega 0.15 --loopcd-ref first --ctx-size 32768 --kv-quant 8 --qwen-gdn 16 --port 12345`
- 元数据确认：`loop.active=true, depth=3, cd_omega=0.15, cd_ref=first, source=flag` ✅；日志 `layers 12..27 run 3 passes ... cd=0.150/first/per_stream`

### 对照结果（同一探针 tools/loopcd_trial_probe.py，3 题温度 0）
| 指标 | LoopCD 开（T=3, ω=0.15） | 关闭（--no-loop 单遍） | 差异 |
|---|---:|---:|---|
| **有效 decode** | **95.8 tok/s** | **227.3 tok/s** | 循环慢 **2.4×** |
| 质量（首都/黑洞/1+1） | 3/3 正确 | 3/3 正确 | 持平 |
| 首题 wall | 0.83s | 0.40s | — |
| 黑洞题 wall / tokens | 3.17s / 161 | 2.32s / 183 | 循环慢 0.85s，但思考 token 少 12%（161 vs 183） |

### 结论
- **LoopCD 参数确实生效**（元数据 + 日志双重确认），质量无回归
- **decode 95.8 tok/s 远低于 150 目标**——即使单遍 227 tok/s，循环 3 遍仍只有 ~42%
- 与调研预测一致（循环慢 1.8–3×）；黑洞题循环 wall 3.17s vs 单遍 2.32s（**更慢**），但思考 token 少 12%（161 vs 183）——这对应调研中"结构化任务思考 token 减半"的趋势，只是 token  reductions 尚不足以抵消 3 passes 成本，**单 token 速率没救回来**
- **生产决策**：不替换生产档；恢复 Splash 单遍 Qwen4（12-08 降内存参数保留），state=healthy/ready

## 六·补、Splash 降内存参数 A/B（2026-12-08，与本主题相关的引擎调优）

生产档 `splash-qwen4-35b.conf` 的四参数试验与回退：

| 配置 | decode（3 请求均值） | TTFT p50 | Metal | 压力 |
|---|---:|---:|---:|---|
| 调优前（原参数） | ~135–163 | ~550ms | 26GB | warning |
| 四参数（+expert-memory 16G +ple-memory 2G） | ~105 | 97ms | 20.2GB | normal |
| **回退后（仅 weights=auto + state-format=bf16）** | **~120（+14%）** | **41ms** | **20.5GB** | normal |

**结论**：
- `--weights auto`（Q8_0）+ `--state-format bf16` 省内存（Metal 26→20.5GB）且不拖 decode
- `--expert-memory`/`--ple-memory` 流式是 decode 瓶颈（去掉后 +14%、TTFT 97→41ms），已回退（提交 85db40b）
- swap ~10.6GB 是宿主（IDE/agent/多 wiki 服务）问题，引擎侧降内存不解决；需系统 purge 或减负载

## 七、风险与未决

- 本机实测为 3 题轻量探针，非完整 8 基准；"结构化任务省思考 token"仅一个样本点（黑洞题）
- 完整 8 基准来自特定模型/参数/种子口径，跨任务保修单不存在
- 8 基准来自特定模型/参数/种子口径，跨任务保修单不存在
- "整体持平"结论依赖修正后的评测协议（公平 wrap-up + 3 seeds），若本仓场景不同需独立验证
- sushi 为实验性引擎（`--loop` 标记 experimental），生产化前需稳定性验证

---
> 本文为分析诊断文档，数据来自公开来源与本机实测量测；结论随试跑结果更新。
