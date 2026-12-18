# 文档目录说明

本文档库采用软件工程标准文档分类体系，按文档性质和用途分为 **7 大类**。所有文档按编号前缀排序，便于快速定位。

---

## 目录结构

```
docs/
├── 01-requirements-product/          # 需求与产品文档
├── 02-architecture-design/           # 架构与设计文档
├── 03-experiments-testing/           # 实验与测试文档
├── 04-analysis-diagnostics/          # 问题分析与诊断报告
├── 05-operations-changelog/          # 运维与变更记录
├── 06-reference-metrics/             # 技术参考与指标文档
├── 07-project-board/                 # 项目看板与版本规划
├── research-context-optimization/    # 上下文压缩策略研究系列（早期探索）
└── README.md                         # 本文件
```

---

## 分类说明

### 01-requirements-product — 需求与产品文档

定义系统"做什么"，面向产品经理、项目经理和开发者。

| 文档 | 说明 |
|------|------|
| `PRD-anthropic-proxy.md` | 产品需求文档 (PRD v3.1，2026-08-29 修订)，需求体系 R1-R10（v3.1 新增 R9 信息保真控制 IFC / R10 渐进披露上下文服务 PDC，其中 R9.0 统一词汇表已落地）、8 层处理管线、关键配置参数和信息面分批次迭代路线图 |
| `llama-defender-integration-requirements.md` | llama-defender 集成需求（agent_go → 服务方）：R1-R12 已交付，R13-R16 上下文工程诊断数据面，R17-R19 数据契约 |
| `context-engineering-enhancement-requirements-20261008.md` | 上下文工程增强需求（R-CM-1~R-CM-7）：**P0 已交付** R-CM-1 跨会话持久记忆 + R-CM-2 自动交接；P1/P2 门控折叠/符号检索/预取/输出预算/召回度量待排期 |
| `system-requirements-analysis.md` | 系统需求分析与验证，基于实测数据（Qwen3.6-35B-A3B + Claude Code + M5 Pro 48GB）提炼性能基线与优化目标 |
| `business-cases-validation-20260830.md` | 业务案例与系统解决方案推演（**产品验证**）：五个业务案例（防死循环/wiki 综述更新/会话健康监控/多文件代码修复/压缩成本评估）逐一推演三层架构+五协议的端到端方案 |
| `prd-cognitive-orchestrator-v4.md` | PRD v4.0：认知编排器（**开发输入**）——R11-R15 五大需求；核心指标；三期架构图+五协议调用流+数据流；五批次交付计划 |
| `PM-ANALYSIS-FUTURE-ROADMAP.md` | 产品经理视角分析：核心功能取舍与未来路线图 |
| `OSS-REPLACEMENT-EVALUATION.md` | OSS 替代可能性深度评估（LiteLLM / Langfuse / Promptfoo / GEPA / DSPy / LangChain 等） |
| `PRD-intelligent-model-routing.md` | 智能模型路由 PRD |
| `PRD-intelligent-model-routing-review-2026-06-21.md` | 智能路由 PRD Review |
| `PRD-litellm-borrow-2026-07-05.md` | LiteLLM 借鉴增量包 PRD |
| `PRD-opencode-proxy-compatibility-2026-06-25.md` | OpenCode 代理兼容性 PRD |
| `pm-pain-points-and-solution-prospect-2026-06-21.md` | PM 痛点与解决方案前景 |
| `requirement-matrix.md` | 需求追踪矩阵（由 `tools/trace_requirements.py` 自动生成） |

**入口文档**：新成员请先阅读 `PRD-anthropic-proxy.md` 了解系统全貌。

---

### 02-architecture-design — 架构与设计文档

定义系统"怎么做"，面向架构师和核心开发者。

| 文档 | 说明 |
|------|------|
| `proxy-pipeline-reference.md` | 代理层请求处理管线参考文档，逐层说明 8 层处理逻辑、Phase 0 模块架构、dual-setattr 热重载 |
| `codebase-reference-20261017.md` | **代码库参考**（自 AGENTS.md §3/§4.3 拆出）：核心文件清单、管线 25 stage 全序、旁路系统详述、配置文件明细、工具清单、Admin API 端点表、源码构建 llama-server |
| `proxy-context-window-design.md` | 代理层上下文窗口替换设计文档（v9），Phase 1-3 已实施 + Phase 0 模块拆分 |
| `proxy-prefix-cache-design.md` | 代理层 Prefix Cache 稳定化设计文档 v1 |
| `llama-defender-context-engineering-design.md` | llama-defender 上下文工程改造设计（append-only + epoch 压缩 + 动作台账） |
| `system-architecture-analysis.md` | 系统架构分析 |
| `architecture-review-2026-06-21.md` | 系统架构审查报告（2026-06-21） |
| `pipeline-abstraction-plan.md` | Pipeline 抽象设计文档 |
| `use-cases.md` | 目标场景使用案例（7 个场景 A-G） |
| `design-review-20260608.md` | 设计审阅意见 |
| `proxy-context-window-design-review.md` | 上下文窗口设计审阅意见 |
| `proxy-context-window-design-review-merged.md` | 审阅意见合并记录 |
| `multi-cloud-model-catalog-design-20260815.md` | 多云端模型目录设计与整体架构 Review |
| `config-unification-and-request-queue-design-20260815.md` | 配置统一与请求队列设计方案 |
| `diagnostics-dataplane-design-20260819.md` | 诊断数据面设计（R13-R16，已实施） |
| `logging-trajectory-improvement-design-20260820.md` | 日志体系评估与改进设计 |
| `information-fidelity-control-design-20260829.md` | 信息保真控制（IFC）设计提案（未实施） |
| `progressive-disclosure-context-serving-design-20260829.md` | 渐进披露上下文服务（PDC）设计提案（未实施） |
| `memory-storage-requirements-selection-20260829.md` | 记忆存储需求与技术选型（IFC+PDC 支撑层，未实施） |
| `information-metrics-applications-survey-20260830.md` | 信息面度量的推广与应用（未实施） |
| `local-stack-and-training-feasibility-20260830.md` | 本地执行栈与训练可行性（未实施） |
| `cognitive-strategies-orchestrator-design-20260830.md` | 认知策略编排器（概念框架，未实施） |
| `layered-theory-framework-20260830.md` | 分层理论框架（认识论收口） |
| `three-layer-architecture-spec-20260830.md` | 三层架构正式规范（落地蓝图 v1.0） |
| `context-architecture-evolution-20260829.md` | 上下文架构演进总览（系列收口·架构评审入口） |
| `cognitive-gap-closure-design-20260901.md` | 认知空白点收口设计（未实施） |
| `skill-progressive-disclosure-insights-20260901.md` | Skill 渐进式信息披露机制分析与压缩借鉴（调研提案） |
| `protocol-layer-ownership-review-20260902.md` | Protocol Layer 归属与边界设计 Review（v1.2 定版） |
| `rag-kv-storage-fit-survey-20260901.md` | RAG 组件与 KV 存储匹配度调研 |
| `bm25-scoring-design-2026-07-05.md` | BM25 相关性评分设计 |
| `compression-result-design-2026-07-05.md` | 压缩结果类型设计 |
| `tool-pair-atomicity-design-2026-07-05.md` | 工具对原子性设计 |
| `loop-threshold-dynamic-tuning-design-2026-06-22.md` | 循环阈值动态调优设计 |
| `agent-output-budget-design-20260827.md` | Agent 输出预算设计 |
| `intelligent-model-routing-design.md` | 智能模型路由设计 |
| `intelligent-model-routing-design-review-2026-06-21.md` | 智能路由设计 Review |
| `intelligent-model-routing-design-review-2026-06-22.md` | 智能路由设计 Review（续） |
| `intelligent-model-routing-design-review-2026-06-22-model-id.md` | 智能路由 model-id Review |
| `intelligent-model-routing-force-prefer-design.md` | 路由强制偏好设计 |
| `intelligent-model-routing-force-prefer-design-review.md` | 路由强制偏好设计 Review |
| `opencode-anthropic-routing-decision-20260829.md` | OpenCode Anthropic 路由决策 |
| `proxy-truncation-agent-scenario.md` | 代理截断 Agent 场景设计 |
| `context-tier-profiles-design-20260901.md` | 上下文分层 Profile 设计 |
| `reading-list-systems-knowledge-20260830.md` | 系统知识阅读清单 |
| `proxy_solutions_mapping.md` | 代理层可解痛点与 Kompact/TokenSieve 改进方案映射 |

---

### 03-experiments-testing — 实验与测试文档

定义"如何验证"，面向测试工程师、实验设计者和维护者。

| 文档 | 说明 |
|------|------|
| `DEEPSEEK-AB-EXPERIMENT-GUIDE.md` | DeepSeek 代理中转与 A/B 实验完整指南 |
| `ab-experiment-design.md` | A/B 对比实验设计：Context Management 配置对比 |
| `ab-test-task-log-system.md` | A/B 测试任务：为代理添加结构化日志系统 |
| `test-strategy.md` | 测试策略与覆盖矩阵 |
| `refactor-test-strategy.md` | 重构测试策略与回归保障方案 |
| `diag-dataplane-verification-20260819.md` | R13-R16 诊断数据面验证方案与实测记录 |
| `swe-bench-pro-eval.md` | SWE-bench Pro 测评接口层说明 |
| `long-context-verification-tests.md` | 长上下文验证测试 |
| `local-model-hard-tasks-prompts-20260812.md` | 本地模型困难任务 prompts |
| `local-model-hard-tasks-test-20260812.md` | 本地模型困难任务测试 |
| `promptfoo-migration.md` | promptfoo 迁移文档 |
| `amnesia-experiment-protocol-20260830.md` | Amnesia 实验协议 |
| `ctx-single-step-case-debug-design-20260905.md` | ctx-case 单步报文调试框架设计（影子环境/mock 后端/四出口断言） |
| `ctx-single-step-case-set-20260905.md` | ctx-case 案例集规格 TC01-TC21（六字段/案例 + 日志问题追溯附录 + 首轮实测红绿表） |
| `ctx-case-behavioral-extension-design-20260905.md` | ctx-case 行为层扩展（B-suite：模型在环测试 + 闭环问答探针 + 定量评估设计） |
| `system-behavior-testing-methodology-20260905.md` | 系统行为类测试与评估方法论（分层金字塔/断环矩阵/金标准探针/小样本统计） |

---

### 04-analysis-diagnostics — 问题分析与诊断报告

记录"发现了什么"，面向问题排查、性能优化和研究者。

| 文档 | 说明 |
|------|------|
| `DEFECT-LIST.md` | 功能缺陷清单（DEF-001…，30 项缺陷含根因、修复、遗留问题） |
| `looped-qwen4-loopcd-impact-analysis-20261208.md` | Looped Qwen4 + LoopCD 性能/效果调研：初始 +18.3pp 被作者更正为 +0.8pp；整体质量持平、结构化任务省思考 token、decode 降 1/3；与 150 tok/s 目标冲突 |
| `dead-loop-analysis-report.md` | Claude Code 死循环分析与代理层优化报告 |
| `message-analysis-20260602.md` | 报文深度分析报告（197K chars / 56K tokens 膨胀晚期诊断） |
| `swe-empty-patch-rootcause-20260903.md` | swe 实例空 patch 根因调查与窗口深度验证（fifo 24→80 判定实验） |
| `ctx-swe-correlation-analysis-20260905.md` | 上下文管理条件与 swe 测试结果相关性分析（单实例 24 run 纵向 + 定性结论） |
| `message-analysis-20260604.md` | 报文情况与处理性能分析报告 |
| `claude-behavior-semantic-analysis-v2.md` | Claude Code 语义行为深度分析（v2） |
| `rapid-mlx-cache-analysis.md` | Rapid-MLX Prefix Cache 命中问题分析报告 |
| `rapid-mlx-cache-analysis-supplement.md` | 补充分析：源码级验证 4 种匹配策略 |
| `rapidmlx-kvcache-mechanism-20260903.md` | rapid-mlx KV Cache 机制分析（**§10 增补 2026-09-20：LCP snap-down 检查点打通 ④ 路径**——机制/三处调试修复/Gate A 29.7×/生产 0.1189） |
| `ornith-oq4e-performance-bottleneck-analysis-20260920.md` | Ornith-oQ4e 长上下文性能瓶颈分析（Metal 压力驱逐/KV dequant）+ 优化方案与预期指标 + Ornith vs Qwen3.8-27B 选型对比 + Qwen3.8/Ornith 上游优化进展（rapid-mlx 0.13/0.14、MTP 头、oMLX） |
| `ornith-9b-memory-pressure-20261020.md` | **Ornith-1.5-9B 速度劣化诊断**：系统内存耗尽导致权重换出（`swapped_out=4.8G`），900-token 生成 10.6→55.8 tok/s（5.3×）；含测量方法学教训与 `~100 tok/s` 口径更正 |
| `rapid-mlx-0.11.5-gemma4-chat-template-regression.md` | rapid-mlx 0.11.5 Gemma4 chat template 回归分析 |
| `prefix-cache-analysis-20260605.md` | Prefix Cache 深度分析与 TurboQuant 测试记录 |
| `prompt-instability-mechanism-analysis.md` | Agentic 截断策略导致 Prompt 不稳定的机制分析 |
| `proxy-truncation-as-forgetting-mechanism.md` | 代理截断作为遗忘机制 |
| `model-tool-issues.md` | 本地模型 Tool Calling 质量问题记录 |
| `session-analysis-and-tool-issues-2026-06-22.md` | 会话分析与工具问题 |
| `test-coverage-analysis-2026-06-22.md` | 测试覆盖分析 |
| `test-review-checklist.md` | 测试审阅检查清单 |
| `dcp-strategy-analysis-20260618.md` | DCP 策略分析 |
| `dcp-vs-proxy-context-compression.md` | DCP vs 代理上下文压缩 |
| `code-review-2026-06-22.md` | 代码审阅（2026-06-22） |
| `code-review-anthropic-proxy-20250607.md` | anthropic_proxy 代码审阅（2025-06-07） |
| `amnesia-experiment-report-20260830.md` | Amnesia 实验报告 |
| `exp2-v2-wrapup-20260901.md` | exp2 v2 收尾报告 |
| `proxy_pain_points_analysis.md` | 代理层痛点分析（产品经理视角） |

---

### 05-operations-changelog — 运维与变更记录

记录"做了什么变更"，面向运维工程师和值班人员。

| 文档 | 说明 |
|------|------|
| `qwen4-35b-ctx-idle-tuning-20261211.md` | **Qwen4-35B 上下文阈值收紧 + idle-release 缩短（Splash 1.7.8 活体探针）**：高熵随机文本三档探针钉出干净区止于 ~214K tok（214K→0 denied/pressure normal；230K→请求仍完成但 denied 131 + pressure warning）⇒ 三项代理阈值下调（SATURATION 380K→340K chars ≈206K 真实 tok、OOM_SAFE_CHARS 390K→346K、OOM_SAFE_TOKENS 195K→173K，SIGHUP 热生效）；`--idle-release` 120m→30m（空闲释放 18.91 GiB 提前 4×，代价仅 +2.95s 一次性重载）；附带定案 `--ple-memory` 512M 零收益（SSD 权重读不降，不采纳）、`--verify-rows` all/auto 无差异（保持 all）、KV spill 三档全 0（16G 配额非约束）；`manage.sh` 两处 KV 显示按后端区分（splash/kapitsa/dflash 不消费 LLAMA_KV_K/V，标注「未生效」防误读） |
| `qwen4-35b-llamacpp-deployment-20261205.md` | **Qwen4-35B-A3B GGUF + llama.cpp 部署**：引擎硬要求 ≥v1.1.1（`qwen4exp` arch）、UD-Q4_K_M 两分片（engram 表走 SSD：`-ot per_layer_token_embd=CPU` + mmap/lazy ⇒ RSS 28.7GB 而非 35.2GB）、MTP head 内嵌 GGUF（`--spec-type draft-mtp`，勿加 `-md`）、`--reasoning-format deepseek`、`-np 1`；实测冷启 11s / decode 67 tok/s / MTP accept 0.661 / KV q8_0@128K ≈1.53GiB；1M ctx 不可用，现实档 128K（可行性评估见 `docs/06-reference-metrics/qwen4-35b-deployment-feasibility-20261205.md`） |
| `current-config-stress-test-20261208.md` | 当前 qwen4-35b 配置（weights=auto+state=bf16）压测：并发1/2/4 单请求 decode 106/83/52（总吞吐不变），64K 上下文 21s wall（前缀命中95%），内存全程 normal |
| `opencode-subagent-concurrency-fix-20261205.md` | **OpenCode 多 subagent 并发：会话隔离 + 代理并发闸门修复（DEF-334~339）**：9 个逻辑会话塌缩成 1 个 key（代理不认 `x-opencode-session-id` ⇒ 走 `md5(ip:ua:date)` 无头回退）→ prefix 判定/req_count/循环状态/路由状态全跨会话互串；容量 1 的全局闸门把全部会话串行化（闸门等待占总时延 85–97%，TTFT p95=53.7s 而真实后端耗时仅 1.0–1.5s）；dedup 无 session 维度 ⇒ 跨会话同 body 互杀 429。修法＝新增 `session_identity.py` + `PROXY_MAX_CONCURRENT=2` 对齐 `KAPITSA_SLOTS=2` + dedup 带 session + 闸门重建单一入口 + 新增 `queue_wait_ms` 指标 + RESCUE 感知 thinking；附修复前后实测对照与运维要点 |
| `session-cache-ttl-and-log-hygiene-20261104.md` | **缓存退出机制盘点 + 会话表 TTL + 日志轮转/清理 + 批间重置首跑**：四层缓存里只有 recurrent state 与 SSD 层之外的两层真会退出（Metal KV 池 `reclaimable=0` 无回收候选、`--idle-release` 只卸权重、代理会话表只封条数不封体量且无 TTL）；新增 `session_cache.py`（TTL 3600s / 条数 1000 / 总字符 32M，三旋钮可热生效，调用方零改动）+ `manage.sh rotate-logs`（copytruncate，.1 只留尾部 50MB）+ `manage.sh cleanup-logs`（分层保护 rerun gate 输入与历史证据子树）；含批界重置实跑数据与 4 条遗留 |
| `unit-test-live-backend-leak-20261104.md` | **单测层真连生产后端 ⇒ 后端刷 5,895 条 model_not_found（DEF-331）**：根因＝truncation 的 LLM 压缩助手未 mock 时按 proxy_state 默认值真连 :8081 且带生产后端不服务的默认模型码（用例只断言压缩是否触发 ⇒ 泄漏隐形）；修复＝`test/lib/config_sentinel.py` 新增 live-backend 硬门（回环 urlopen 就地拦截并让整层失败）+ 5 个单测文件补 mock；附每轮 25 真请求 + ~30 探活对批期的污染面与「单测可能触发付费云回退」的隐患 |
| `rapid-mlx-1.0.2-upgrade-20261107.md` | **rapid-mlx 0.14.3 → 1.0.2 升级**：统一主/辅引擎版本（manage.sh 新增 `_resolve_rapid_mlx_bin()`，与 engines.sh 同语义；1.0.1 起要求 Python ≥3.12）；实测 hybrid 前缀缓存终于命中（同前缀 19,605/19,622 tok 复用、TTFT 10s→**0.7s**）、decode 持平 102.5；含 0.15→1.0.2 对本地栈有价值的特性清单（/v1/cache/prefill、idle-unload、tensorfold-lanes、空回复修复）与回滚方式 |
| `ab-optiq-vs-ornith35-20261107.md` | **10 实例 A/B：OptiQ(Splash) vs Ornith-1.5-35B-A3B(rapid-mlx)**：补丁产出 10/10 持平，但每轮延迟 **5.4s vs 103.8s（中位 44.3s，7.7×）**、前缀命中 92.3% vs 76.9%；判定瓶颈在 prefill/prefix cache 而非 decode，并指出该靶历史用的是 oQ4e-fixed-mtp（MTP 投机解码）包 |
| `ornith-15-35b-a3b-admission-20261106.md` | **Ornith-1.5-35B-A3B 接入评估**：18.19GiB 用分片并行下载器 22 分钟到手；62 题知识门 **87.1% FAIL（仅 summary 28.6%）**、tool_call 7/7 满分、decode 105.9 tok/s；与 9B 同族的"硬字数摘要"短板跨规模复现；含六模型同口径对照（本地门 vs 官方 SWE-V/TB2.1 排序相反的判读）与 rapid-mlx KV 量化静默崩的坑 |
| `clover-35b-admission-20261105.md` | **Clover-35B-A3B（块扩散）接入准备**：模型=DiffuSpace 把 Qwen3.6-35B-A3B 改造成的块扩散 LM（35B/3B 激活、128K ctx）；引擎面调研＝仅 kapitsa ≥0.2.25 官方支持（上游 SGLang 仅 CUDA、llama.cpp 实现只到自投机且未进仓、本仓无 diffusion 支持）；含 kapitsa 0.2.24→0.2.28 升级与 **35B 基线 145.3–153.8 tok/s 不回归复测**、新增 clover conf 与四门评估脚本、以及权重下载网络瓶颈实测（HF 镜像→美西 CDN 1–6MB/s vs ModelScope 2MB/s 合计，判定为网络环境问题）|
| `splash-memory-budget-tuning-20261104.md` | **splash 内存预算调优 + 批间重置脚本**：退化根因三层拆解（Metal 预算被 auto 撑爆 → SSD 配额与 Metal cap 打架 → 累积不衰减）；`--max-memory 28G` / `--max-cache-disk 16G` / 去 `--persistent-cache` 三段调整与代价；新增 `tools/reset-backend-cache.sh`（优雅停 → 清 prefix-cache → 重启 → 验收）与首跑暴露的两个 bug（误杀辅助引擎、`$var（` 被 bash 吞字）；含 `model_not_found` 5,895 次待办与 epoch 阈值方案的否决依据 |
| `micro-turn-ctx-recall-fix-20261029.md` | **ctx_recall 死环修复 + micro-turn 代答启用**：根因＝注入门只看 PD_ENABLED 而代答门要 MICRO_TURN（且进程比 conf 旧 22 秒）；修法＝「不能应答就不广告」+ 重启代理载入；含端到端探针实证（[MICRO_TURN] self-answered）、治疗臂口径变化记录与回滚步骤 |
| `monitor-auto-restart-upgrade-20261027.md` | **监控自动重启能力升级**：「2026-10-26 残留劣化/swap 膨胀能否避免」的结论与落地——清场/劣化两判据拆分、冷却与退避防重启风暴、swap 根因判据（只告警不自动重启系统）、AUTO_RESTART 经 launchd 正式启用 |
| `system-reboot-20261027.md` | **系统重启（swap 10.4GB/11.3GB 触发）**：重启前体检留档、开机自启补齐（launchd RunAtLoad + startup_stack.sh）、重启后一键验收（post_reboot_check.sh 8 项）与开批前判定要点 |
| `flint-model-evaluation-20261029.md` | **Flint 系列模型评估（质量门 v3）**：flint-40b/iq3/4bit 三次跑数与判词（最好 flint-4bit 88.7% PASS，仍低于现役 optiq-35B 93.5%）；thinking 预算导致 FAIL→PASS 翻转的机制说明；逐类对照、失手条目、判读边界与换模准入清单 |
| `fnf-flags-activation-20261027.md` | **fnf 一期四旗标激活戳记**：F1/F2/F3'/F3 的「一次窗一次戳」落档（conf sha256 前后、代理 PID、窗前后 /metrics 快照）、空窗门（进程面＋静默面）、生产功能验证（`fnf_guided=2` 实测）与回滚步骤；供 swe-eval 按方案 §4 分段判读 |
| `splash-132-migration-20261020.md` | **Splash 1.0.2 → 1.3.2 迁移 Runbook**：1.3.0/1.3.1/1.3.2 三版新特性逐项对照（ANE prefill、Splash 包作废 breaking change、NVFP4/FP8、`--state-format bf16`、SSD 缓存默认开、thinking budget、延迟优化）、可复现迁移步骤、验收基线、回退与已知限制 |
| `engine-restart-coordination-20260906.md` | **引擎重启协调协议（硬规则）**：多会话共享单引擎的重启前三查/公告/冻结窗口；404 风暴归因（重启加载窗口客户端重试，`_wait_for_ready` 已改功能性探针） |
| `engines-sh-param-alignment-20261020.md` | **engines.sh 参数对齐修复（DEF-211）**：`engines.sh` 缺 `--enable-auto-tool-choice` 导致辅助引擎静默丢失 tool calling；补齐 4 项参数与 `manage.sh` 对齐 |
| `exp9-closeout-runbook-20260920.md` | EXP-9 收官日操作手册（D5 激活/取证/LCP ladder 序列） |
| `ornith-oq4e-optimization-runbook-post-exp9-20260920.md` | Ornith-oQ4e 优化验证 Runbook（EXP-9 收官后执行）：pin-system-prompt+gpu0.80 / HBE off+S=50K / 升 rapid-mlx 0.14.3 三步；含零影响隔离验证（T0-T3）与回退设计 |
| `cross-session-memory-handoff-p0-20261008.md` | 跨会话记忆 + 自动交接（R-CM-1/R-CM-2）P0 落地：模块/端点/配置/启用/测试/回退 |
| `dflash-mlx-integration-20260826.md` | dflash-mlx 新后端集成（35B ~117 tok/s） |
| `ornith-15-integration-20260826.md` | Ornith-1.5-35B 集成变更 |
| `model-catalog-multi-cloud-20260815.md` | 多云模型目录 Phase A-D 全量落地变更记录 |
| `optimization-log-20260603.md` | 代理层优化工作日志 |
| `config-change-20260604-max-num-seqs.md` | 配置修改：`--max-num-seqs` 从 1 提升到 2 |
| `config-change-20260604-rollback.md` | 配置修改：回滚并发上限 |
| `monitor-report-20260604-post-change.md` | 配置修改后监控报告 |
| `tool-call-token-budget-2026-06-23.md` | 工具调用 token 预算调整 |
| `cloud-cooldown-revision-2026-06-23.md` | 云端冷却时间修订 |
| `refactoring-completion-report-2026-06-21.md` | 重构完成报告（anthropic_proxy.py 模块化拆分） |
| `haiku-force-local-20260829.md` | Haiku 强制本地路由变更 |
| `deepseek-cost-trace-fix-20260831.md` | DeepSeek 成本追踪修复 |
| `qwen25-coder-7b-completion-20260827.md` | Qwen2.5-Coder-7B completion 测试 |
| `qwen3.8-dflash2-smoke-20260829.md` | Qwen3.8 DFlash2 冒烟测试 |
| `model-performance-snapshot-20260902.md` | 模型性能快照 |
| `spark-x2.5-llama-server-test-20260903.md` | Spark-X2.5 llama-server 测试 |

---

### 06-reference-metrics — 技术参考与指标文档

提供"如何度量"的标准和参考，面向数据分析师、优化工程师和外部集成方。

| 文档 | 说明 |
|------|
| `orca-ade-research-20261210.md` | 外部工具调研：Orca（开源 ADE）——并行 worktree 编排多 agent、Orca Bots（Slack/Linear/GitHub 派活）、Coordinator/Worker 模式；与本仓代理栈的互补关系 |------|
| `papers/` | **参考论文 PDF**（arXiv 原文 4 篇）：Apple LoopCD（2610.02185，sushi `--loopcd-*` 的算法来源）、BaseRT、vllm-mlx、MLX benchmark；含 README 索引 |
| `api-and-operations-guide.md` | **对外操作与 API 手册**：面向 `agent_go` / 运维人员的命令、结构化 API、配置文件、生命周期事件速查 |
| `agent-client-credentials-20261020.md` | **本机 Agent 客户端凭证与 OpenCode 配置**：凭证映射表、`~/.zshenv` vs `~/.zshrc` 放置约定、`{env:VAR}` 用法与 GUI 启动陷阱、provider/MCP 清单（含 volcengine 下线）、Claude Code 权限文件脱敏与验收清单 |
| `speed-200tps-conditions-20261029.md` | **「200+ tok/s」条件定量结论**：本机 12 样本复测（上限 215.4 tok/s）＋核心定量关系 `tok/s ≈ 36 × tok/cycle`（步频恒定、唯一可调量是草稿接受率）；五条件清单、与官方 210／unsloth 220／llmcheck 68–96 逐条对齐；两个反直觉实测（关思考更慢、`reasoning_effort:none` 不透传）与生产逼近 200 的杠杆 |
| `memory-ledger-arbitration-20261029.md` | **内存账本仲裁（48GB 多模型共存纪律）**：常驻项实测占用表（35B 引擎 22GB / kapitsa 13.1GB / IDE 3–4GB）、互斥硬规则（引擎与 kapitsa 二选一、批期禁起第二模型服务器）、三层防线症状（代理 90% 全拒 → backend_oom／路由降级走云端／监控 swap 告警）、恢复流程与 4 例事故索引 |
| `config-parameters-guide-20261017.md` | **配置参数指南**（自 AGENTS.md §11 拆出）：压缩 Profile / 本地云端 / 路由 / 队列 / 诊断 / 注入 / 自调优 / 跨会话记忆 九张推荐组合表（权威默认值仍= CONFIG_REGISTRY） |
| `flint-kapitsa-evaluation-20261029.md` | **Flint 与 Kapitsa 引擎评估**：四形态同口径对比（质量门 62 条 + tok/s）、Flint 无草稿器的天花板判定、KFlash 本机仅 +11.5%、HF 端点/pull 卡死/量化格式兼容等踩坑清单与后续可选动作 |
| `thinking-tune-27b-evaluation-20261105.md` | **27B 降思考微调评估**：ThinkingCap DWQ（Splash GDN 非有限 / Kapitsa 空输出，导出缺陷）与 Swift 1.5 INT4（compressed-tensors g128 不支持）双不采纳；附带官方 27B 在 Splash 1.5.0 基线（质量 95.2% / 36 tok/s）与模型准入清单（量化格式先验） |
| `BENCHMARK.md` | 本地 LLM 性能测试报告与基线 |
| `splash-model-capability-research-20261020.md` | **Splash 引擎与模型能力调研**：澄清「Inco 是否训练了更强模型」——`incoai` 12 仓库全量构成、DFlash2 是唯一训练产物、官方只有速度基准无能力基准、质量证据（perplexity 高于 llama.cpp 0.1–0.9%）、本机 27B vs 35B-A3B 双档实测、48GB「能力 vs 速度」两难选型表 |
| `dspine-qwen38-27b-draft-research-20261110.md` | **DSpine 草稿模型调研**（`tencent/Qwen3.8-27B-DSpine-b16`）：身份澄清（4GB/5层草稿器，非新 27B 模型）、Adjacent Causal Injection 方法、官方接受长度与端到端吞吐（2.7–3.8×，全面优于 DFlash2）、Mac 运行时可用性矩阵（官方 SGLang-CUDA only / llama.cpp PR #31941 未合并 / 第三方 `dspine-hybrid-mlx` 实测 4-bit 2.0×、8-bit 2.9×、bf16 4.3×）、与本仓 Splash/rapid-mlx 的兼容性缺口与三条落地路径 |
| `ane-ecosystem-survey-20261022.md` | **ANE 目标场景与应用生态调研**：设计哲学（固定 shape+高频+低功耗协处理器）、能力边界（decode/concat 不可行）、四层开源生态（Apple 官方 → WhisperKit 12M 下载级生产栈 → 逆向训练/驱动 → 社区 runtime）、社区三方共识（decode 上 ANE 是死路）、对本栈七条借鉴点（含 embedgemma2 迁 ANE 的可行性评估） |
| `file-not-found-loop-mitigation-research-20261025.md` | **file_not_found 重复探测问题调研**：批跑单日 6,179 次 file_not_found、单会话同路径重试 22 次的实证；现有错误转译与 Blocker 注入失效的三机制；业界参照（SWE-agent ACI / OpenAI "给地图" / aider repo-map / 确定性循环检测）；A-F 六方案矩阵与推荐组合（一期提示升级+最近邻建议，二期确定性短路），预期日省数千 turn |
| `TROUBLESHOOTING.md` | 故障排查记录（chat template、tool calling、OOM 等） |
| `proxy-semantic-metrics.md` | 代理层语义优化：量化指标体系（v3） |
| `structured-summary-impl-evaluation.md` | 结构化摘要替代占位符：代码实现评估 |
| `ornith-9b-capability-research-20261015.md` | Ornith-1.5-9B 能力调研：官方定位/benchmark、质量门 v2（45 条含 coding/tool_call）、haiku 档分流三臂实测与路由裁决（§五/§5.1）；**2026-10-20 更正稳态为 ~55.8 tok/s（原 ~100 不可达）** |
| `jev-mcp-tool.md` | Jev MCP 工具：`jev_decide`/`jev_usage` 用法、密钥与注册、**§证据契约与判读语义（v1.1：`requires_evidence` 缺证弃权/`answer_class`/`provenance`，2026-10-30）**、使用策略；**§部署形态与本地服务解耦**（纯云端、不依赖 `:8022`）+ `rsi-jev` launchd 生命周期与持久禁用方法 |

---

### 07-project-board — 项目看板与版本规划

记录版本目标、里程碑和任务拆分，面向项目管理者和开发者。

| 文档 | 说明 |
|------|------|
| `v0.6.0.md` | v0.6.0 Project Board — P0 修复 + Langfuse 集成 |
| `v0.6.1.md` | v0.6.1 Project Board — litellm 借鉴增量包 |
| `v0.7.0-information-plane.md` | v0.7.0 Project Board — 信息面（IFC/PDC）+ 认知编排器 MVP |

---

### research-context-optimization — 上下文压缩策略研究系列

早期上下文优化研究系列（2026-06），是后续 `02-architecture-design/` 中压缩/截断设计的先导探索。保留为历史参考，新增设计请优先查阅 `02-architecture-design/`。

| 文档 | 说明 |
|------|------|
| `README.md` | 系列说明 |
| `01-requirements.md` | 上下文优化需求 |
| `02-problems.md` | 问题定义 |
| `03-analysis.md` | 分析 |
| `04-solutions.md` | 解决方案 |
| `05-plan.md` | 实施计划 |
| `06-context-compression-strategy.md` | 上下文压缩策略总览（Phase 1-3 整合版） |
| `06-feasibility.md` | 可行性分析 |
| `07-tokensieve-implementation-plan.md` | TokenSieve 实现计划 |
| `research_kompact_tokensieve.md` | Kompact + TokenSieve 源码研究笔记 |
| `research_kompact_tokensieve_pm.md` | Kompact / TokenSieve 集成评估：产品经理视角 |

---

## 文档命名规范

- **产品/需求文档**：`PRD-*.md`、`system-requirements-*.md`
- **设计文档**：`*-design.md`、`*-pipeline-*.md`、`*-review*.md`
- **实验/测试文档**：`*-experiment-*.md`、`*-test-*.md`、`test-strategy.md`
- **分析报告**：`*-analysis-*.md`、`*-report-*.md`
- **运维记录**：`*-log-*.md`、`*-change-*.md`、`*-integration-*.md`
- **参考文档**：`*-metrics.md`、`*-evaluation.md`、`*-guide.md`
- **项目看板**：`v*.md`

日期后缀格式：`YYYYMMDD`，便于按时间排序和追溯。

---

## 使用建议

| 场景 | 推荐路径 |
|------|----------|
| 新成员 onboarding | `01-requirements-product/PRD-anthropic-proxy.md` → `02-architecture-design/proxy-pipeline-reference.md` → `02-architecture-design/use-cases.md` |
| 对外集成 / 运维操作 | `06-reference-metrics/api-and-operations-guide.md` |
| 了解使用场景 | `02-architecture-design/use-cases.md` |
| 排查线上问题 | `04-analysis-diagnostics/DEFECT-LIST.md` → `05-operations-changelog/` 查看近期变更 → `04-analysis-diagnostics/` 查找同类问题 |
| 设计新功能 | `01-requirements-product/` 确认需求边界 → `02-architecture-design/` 参考现有设计模式 |
| 运行 A/B 测试 | `03-experiments-testing/DEEPSEEK-AB-EXPERIMENT-GUIDE.md` |
| 补充测试用例 | `03-experiments-testing/test-strategy.md` 查看覆盖缺口 |
| 重构回归保障 | `03-experiments-testing/refactor-test-strategy.md` |
| 优化性能指标 | `06-reference-metrics/` 查看 KPI 定义 → `04-analysis-diagnostics/` 查看历史分析 |
| 查看版本规划 | `07-project-board/` |

## 跨仓协作

- **swe-eval ↔ llama.cpp 联合协调记录（唯一权威）**：
  `~/APP/swe-eval/docs/joint-coordination-llamacpp.md`——两线会话的共识/决议/待办对账
  （分工、EXP 排程、召回 A/B / LCP 方案、批期红线）。本仓库侧相关改动以此文档对账，
  改前先读最新版。
