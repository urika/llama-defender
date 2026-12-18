<!-- AGENTS.md — Local LLM Inference Stack -->

> 本文件面向 AI 编程助手。首次接触本仓库时，请先阅读本节以建立全局认知；细节请参阅 [`CLAUDE.md`](CLAUDE.md) 与 [`docs/README.md`](docs/README.md)。

---

## 1. 项目概述

**这不是 llama.cpp 的 C++ 源码仓库。** 它是一个运行在 Python 与 Bash 之上的本地 LLM 推理编排层，核心职责是把下游的 `llama-server` 或 `rapid-mlx` 包装成一个 Anthropic 兼容的 API，供 Claude Code 等客户端使用。消费方 agent_go 项目把本服务称为 **llama-defender**（集成契约见 [`docs/01-requirements-product/llama-defender-integration-requirements.md`](docs/01-requirements-product/llama-defender-integration-requirements.md)：R1-R12 已全部交付）。

运行模式：

```
Local:  Client (Anthropic SDK) → anthropic_proxy.py:4000 → llama-server | rapid-mlx :8081 → GGUF/MLX 模型
Cloud:  Client (Anthropic SDK) → anthropic_proxy.py:4000 → DeepSeek / OpenAI API → cloud 模型
```

**核心原则**：Claude Code 永远只连接 `http://127.0.0.1:4000`。后端切换、模型切换、本地/云端切换全部在代理层完成，**不要修改 Claude Code 自身的配置**（不要改 `~/.claude/settings.local.json`，不要设 `ANTHROPIC_BASE_URL` 等环境变量）。

目标硬件环境：Apple Silicon（M 系列，48 GB 统一内存），主要运行 Qwen 家族模型，也支持 Gemma 4 等 MLX 模型。

---

## 2. 技术栈与构建方式

### 2.1 技术栈

| 层级 | 技术 | 说明 |
|------|------|------|
| 服务管理 | Bash (`manage.sh`) | 启动/停止/热重载/配置切换 |
| 代理核心 | Python 3.9.6 | 代理主程序、管线、工具解析、状态管理 |
| 代理依赖 | Python 标准库 **only** | `anthropic_proxy.py`、`proxy_state.py`、`proxy_config.py`、`pipeline.py` 等均不依赖第三方包 |
| 回归测试 | Node.js / npm (`promptfoo`) | `package.json` 仅用于安装 `promptfoo` 与 `@libsql/darwin-arm64` |
| 外部后端 | `llama-server`、`rapid-mlx`、`vllm-mlx`、`dflash-mlx` | 本地模型服务二进制，不在仓库内；`dflash-mlx`（`.venv-dflash`）提供 DFlash 投机解码，35B 实测 ~117 tok/s |
| 监控/分析 | 额外 Python 脚本 | `tools/` 下的 benchmark 与分析工具（部分依赖 `numpy`、`requests` 等，见各脚本头部） |

### 2.2 构建与打包

本仓库**没有** `pyproject.toml`、`setup.py`、`setup.cfg`、`requirements.txt`、`Makefile`、`Dockerfile` 或 `docker-compose.yml`（`langfuse/docker-compose.yml` 仅用于可选的 Langfuse 监控）。

- 直接运行：`python3 anthropic_proxy.py`
- 服务管理：`./manage.sh start`
- Python 依赖：代理核心零依赖；`tools/` 与测试脚本各自按需 import，不强制统一安装。
- Node 依赖：进入仓库根目录执行 `npm install` 即可安装 `promptfoo`。

---

## 3. 代码组织与模块划分

仓库根目录下的核心 Python 模块约 46 个 + `manage.sh`。所有业务逻辑均围绕 `anthropic_proxy.py` → `pipeline.py` 的请求管线展开。

> **明细已拆分** → [`docs/02-architecture-design/codebase-reference-20261017.md`](docs/02-architecture-design/codebase-reference-20261017.md)
> （核心文件清单 / 管线 34 stage 全序与旁路系统 / 配置文件明细 / 工具清单 / Admin API 端点表；注：2026-10-17 原稿为 25 stage 基线，实际 `anthropic_proxy.py:1569-1607` 已扩至 34 stage）。

**入口三件套**（改代码前必知）：
- [`anthropic_proxy.py`](anthropic_proxy.py)：HTTP 入口（ThreadingHTTPServer + Handler，双协议端点）
- [`pipeline.py`](pipeline.py)：**34 个**可独立测试的 `PipelineStage`（与 `anthropic_proxy.py` 装配清单对齐），请求处理全部在此；**架构边界（2026-12-13 BC-2）**：仅承载 D2/D3 协议适配、缓存对齐、上下文机制与通用安全护栏，**严禁继续新增 D4 任务规划/工作流编排/外部 IDE 策略类 stage**（此类能力归 `agent_go`）
- [`proxy_state.py`](proxy_state.py)：单一真相源——所有 `PROXY_*` 常量、共享状态、热重载规范

**会话身份（2026-12-05 新增，DEF-334）**：会话 key 的唯一解析入口是
[`session_identity.py`](session_identity.py) 的 `resolve_session_key()`，
优先级 `X-Claude-Code-Session-Id` → `x-opencode-session-id` → `x-session-id`
→ `md5(ip:ua:date)` 无头回退。**不要在别处自己解析会话头**：无头回退会按
`(ip, UA, 日期)` 合并当天所有会话，OpenCode 这类自带会话头的客户端若不识别，
主 agent 与全部子代理会塌缩成同一个 key（prefix 判定 / req_count / 循环状态 /
路由状态全部跨会话互串）。新增客户端适配时只改 `session_identity.py`。

**并发闸门（2026-12-05 新增口径，DEF-336/339）**：本地后端的并发闸门是
`proxy_state._llama_lock`，**重建必须走 `proxy_state.rebuild_llama_lock()`**
（它会换新对象 + 刷新所有已登记消费副本 + 同步 `PROXY_MAX_CONCURRENT` 上限值）。
不要直接 `proxy_state._llama_lock = Semaphore(n)`——`_llama_lock` 经
`from proxy_state import *` 被复制到消费模块命名空间，直接赋值对真实闸门
**不生效**，且会让 metrics 与实际不一致。闸门等待时长单独计量为
`queue_wait_ms`（`BackendDispatcher._gate()`），与 `dispatch_latency_ms`
（真实后端耗时）互补——TTFT 高但 `dispatch_latency_ms` 低 ⇒ 排队而非推理。

**新增管线阶段**：继承 `PipelineStage` 保持薄封装（deferred import 规避循环依赖），并在 `test/unit/test_pipeline_stages.py` 补测试。

## 4. 运行命令

### 4.1 日常服务命令

```bash
./manage.sh start              # 按 active.conf 启动本地后端 + 代理
./manage.sh start --profile aggressive  # 压缩策略：balanced（默认）/ aggressive / conservative
./manage.sh start-cloud        # 仅启动代理，转发到云端 API
./manage.sh start-backend / stop-backend # 单独启停本地后端（优先用 stop-backend 优雅停止，避免 Metal 死锁）
./manage.sh start-aux <name> / stop-aux <name> # 独立辅助引擎启停（configs/<name>.conf，独立端口/进程，与主后端共存；如 start-aux embedgemma2）
./manage.sh stop               # 优雅停止后端和代理
./manage.sh restart            # stop + start
./manage.sh reload             # SIGHUP 热重载代理配置（不重启 proxy 进程，约 0.5s）
./manage.sh status             # PID、内存、API 健康、当前模型
./manage.sh logs [N]           # 查看后端日志（默认 50 行）
./manage.sh proxy-logs [N]     # 查看代理日志（默认 50 行）
./manage.sh rotate-logs         # 轮转后端日志（copytruncate 50MB×3；watchdog 运行时自动轮转）
./manage.sh cleanup-logs        # 按保留期清理诊断日志（--keep-days N --keep-ctx-runs K --include-evidence --dry-run）
./manage.sh list               # 列出所有可用配置
./manage.sh switch <name>      # 切换 active.conf 软链（非交互）
./manage.sh current            # 显示当前配置详情
./manage.sh wizard             # 交互式快速启动向导
./manage.sh watchdog [--daemon] # 后端健康监控，性能衰减时自动重启
./manage.sh watchdog-status    # watchdog 结构化 JSON 状态
./manage.sh route-force-local <session_id>   # 强制会话走本地
./manage.sh route-force-cloud <session_id>   # 强制会话走云端
./manage.sh monitor [N]        # Metal 内存实时监控（每 N 秒刷新，默认 5）
./manage.sh models             # 模型目录总览（providers/models/routes、key 就绪状态、hash）
./manage.sh models-validate [conf] # 校验 configs/models.json＋现役 MODEL_NAME 目录覆盖守卫（DEF-340，缺条目非零退出）
./manage.sh config-lint [file] # 校验配置文件与 CONFIG_REGISTRY 一致性（默认 active.conf）
./manage.sh autotune help      # BVR 自调优闭环 CLI（generate/list/apply/rollback/status，设计文档 bvr-autotune-loop-design-20260916）
./manage.sh fix-template <dir> # 修复 Qwen chat_template
```

#### 辅助引擎：`tools/engines.sh`

`manage.sh` 只管理 `active.conf`（主后端）；**其余引擎用 `tools/engines.sh` 独立管理**，
各自端口/进程，与主后端共存：

```bash
tools/engines.sh list                  # 列出 configs/*.conf 中的辅助引擎
tools/engines.sh start   <name>        # 启动（读 configs/<name>.conf）
tools/engines.sh stop    <name>        # 优雅停止（SIGTERM → 20s → SIGKILL）
tools/engines.sh restart <name>
tools/engines.sh status  [name]
tools/engines.sh supervise <name> --daemon   # 常驻守护（被误杀自动重启）
```

> **默认启动（CONFIG_AUTOSTART_AUX，2026-10-21）**：激活 conf 声明
> `CONFIG_AUTOSTART_AUX="embedgemma2"` → `manage.sh start / start-backend`
> 就绪后自动拉起列出的辅助引擎（缺省 embedgemma2；置空关闭；单引擎失败仅告警）。
> 当前缺省即 embedgemma2（8083，CPU 引擎可常驻）；qwen25-coder 补全档已迁 **8085** 让位。

> ⚠️ **参数对齐约束（DEF-211）**：`engines.sh` 与 `manage.sh` 各自拼装 `rapid-mlx serve`
> 命令行。**任何一侧新增启动参数都必须同步另一侧**，否则会出现静默降级——典型症状是
> `--tool-call-parser` 已设但漏了 `--enable-auto-tool-choice`，`/v1/models` 的
> `capabilities` 少掉 `tools`，tool calling 永久失效且不报错。
> 验收辅助引擎时务必检查 `capabilities`，不要只看 `HTTP 200`。
> 详见 [`docs/05-operations-changelog/engines-sh-param-alignment-20261020.md`](docs/05-operations-changelog/engines-sh-param-alignment-20261020.md)。

> ⚠️ **rapid-mlx 版本（2026-11-07 统一）**：主档与 aux **同走仓库 venv `.venv-rapidmlx-1002`（1.0.2，需 Python ≥3.12）**；
> 解析器 `_resolve_rapid_mlx_bin()` 在 `manage.sh` 与 `tools/engines.sh` 同语义（`RAPID_MLX_BIN_OVERRIDE` 覆盖 > 无版本 venv >
> `.venv-rapidmlx-*` 取最大 > PATH）。此前主档跑 homebrew 0.12.12、aux 跑 0.14.3 的漂移已消除。
> **1.0.2 的关键收益**：hybrid 前缀缓存真正命中（同前缀 19.6K tok 复用、TTFT 10s→**0.7s**）；decode 未见回归（102.5 tok/s）。
> 详见 [`docs/05-operations-changelog/rapid-mlx-1.0.2-upgrade-20261107.md`](docs/05-operations-changelog/rapid-mlx-1.0.2-upgrade-20261107.md)。

> ⚠️ **内存约束**：48 GB 机器上主后端（Splash 27B 约 15–19 GB）与辅助引擎（9B 约 5.7 GB）
> **不可同时常驻**——会触发全局换页，把两者一起拖慢（实测 900-token 生成从 55.8 掉到 10.6 tok/s）。
> 详见 [`docs/04-analysis-diagnostics/ornith-9b-memory-pressure-20261020.md`](docs/04-analysis-diagnostics/ornith-9b-memory-pressure-20261020.md)。
>
> ⚠️ **内存账本互斥（2026-10-29 起，两天 4 次耗尽后成文）**：48 GB 装不下「本地 35B 引擎（约 22 GB）
> + 第二个模型服务器（如 kapitsa `serve --model flint-iq3` 13.1 GB）+ 多 IDE/agent 会话（3–4 GB）」。
> **本地引擎与 kapitsa 二选一**（起第二个前先 `./manage.sh stop-backend`）；**批期禁起第二模型服务器**。
> 撞上时症状是代理 **`backend_oom`（used>90% 全拒）**——先看 `vm_stat` 空闲页与 `sysctl vm.swapusage`，
> 别误判为引擎故障。完整纪律/恢复流程/4 例事故索引见
> [`docs/06-reference-metrics/memory-ledger-arbitration-20261029.md`](docs/06-reference-metrics/memory-ledger-arbitration-20261029.md)。

### 4.2 本地/云端热切换示例

```bash
# 本地 → 云端（不重启代理）
./manage.sh switch deepseek-chat && ./manage.sh reload
./manage.sh stop-backend          # 释放本地模型内存

# 云端 → 本地
./manage.sh switch gemma4-26b && ./manage.sh reload
./manage.sh start-backend
```

> **换模必跑（ADR-017 §2，2026-10-26）**：`switch` 重建 conf 后必须跑 `python3 ../swe-eval/scripts/capability_audit.py`——能力旗标清单（`capability-flags.yaml`）是跨 conf 世代的不变式，换模手工重建 conf 曾丢 `PROXY_REQUEST_ARCHIVE_ENABLED` 致 confirmatory P0 批录制失明（首扫 ABSENT 实锤）。must-have ABSENT 时审计器响亮退出（exit 3），**不得开批**；验收=复扫 PRESENT＋exit 0。

### 4.3 直接运行代理

```bash
python3 anthropic_proxy.py                              # 监听 127.0.0.1:4000
LLAMA_BASE_URL=http://127.0.0.1:8081/v1 PORT=4000 python3 anthropic_proxy.py
```

**双协议端点**：`POST /v1/messages`（Anthropic 格式，主端点，流式 + 非流式）**和** `POST /v1/chat/completions`（OpenAI 格式，经 `convert_openai_request_to_anthropic` 转换入管线，`_openai_mode` 下原样返回 OpenAI 格式响应）。另有 `GET /v1/models`、`OPTIONS`。

**结构化 Admin API**（供 agent_go / 外部编排器使用，部分在 `admin_server.py` 实现）：

> **Admin API 全表**（`/api/status`、`/api/route/policies`、`/api/session/*`、`/admin/inject` 等 18 端点）
> → [`docs/02-architecture-design/codebase-reference-20261017.md`](docs/02-architecture-design/codebase-reference-20261017.md) §五。
### 4.4 后端类型自动检测

`BACKEND_TYPE` 从 `LLAMA_BASE_URL` 自动推断：

- URL 包含 `deepseek`、`openai`、`api.` → `cloud`
- 否则 → `local`（含 rapid-mlx / dflash-mlx / llama-server，均走 `http://127.0.0.1:8081/v1`）

`MODEL_NAME` 也会自动设置（local 默认 `mlx-community/Qwen3.6-35B-A3B-4bit`，cloud 默认 `deepseek-v4-pro`；`deepseek-chat.conf` 显式设为 `deepseek-v4-flash`）。这些默认值由 `backend_strategy.py` 的 `LocalStrategy` / `CloudStrategy` 提供。

> **本地模型必须有目录条目（DEF-340，2026-12-10）**：conf 的 `MODEL_NAME` 若不在 `configs/models.json`，
> 目录 `request_quirks`（含模型级 `min_max_tokens`）与 `reasoning_effort_levels` 对本地路径**整体静默失效**，
> F4-b E2 也不可达，全程不报错。claude CLI 每轮带 `output_config.effort`——**只补目录档位＝生产从引擎缺省
> low 翻到 high**，所以补档位必须与本地 effort 面三旋钮
> （`PROXY_LOCAL_REASONING_EFFORT` / `PROXY_REASONING_EFFORT_OVERRIDE_ENABLED` /
> `PROXY_FNF_ESCALATION_LOCAL_ENABLED`，缺省＝补档位前行为）同窗，且顺序固定：
> **先重启代理载入新代码，再改目录并 reload**（目录只在启动/SIGHUP 重载）。换模后跑
> `./manage.sh models-validate`（缺条目即红）与 `tools/effort_channel_probe.sh`（活体验收）。
> 参数见[配置参数指南](docs/06-reference-metrics/config-parameters-guide-20261017.md) §11.12。

### 4.5 Splash 引擎（2026-09-23 接入，runbook §29）

`LLAMA_BACKEND=splash`（`configs/splash-qwen36-35b-mlx.conf` / `splash-qwen38-27b-mlx.conf`）：Inco AI 开源引擎，**DFlash 2 投机解码内置于 decode 路径**，`splash serve` 启动。

> **1.3.1 breaking change**：Splash 包（`incoai/*-Splash`）**不再加载**，改为指向标准 MLX/GGUF 权重 + `incoai/*-DFlash2` 草稿。旧 `splash-qwen36-35b.conf` / `splash-qwen38-27b.conf` 已标 DEPRECATED。

> **当前激活配置以 `configs/active.conf` 软链与 `./manage.sh status` 实测为准**（遵守 `CLAUDE.md` 单一真相源约束，不在本文档硬编码活跃 conf 名称或模型参数）。历史参照（2026-10/11 曾用 `splash-qwen36-35b-optiq.conf`，2026-12 起主力已迁至 Splash + Qwen4-35B-A3B，最新四档 `reasoning_effort` 与基准数据见 [`docs/06-reference-metrics/BENCHMARK.md`](docs/06-reference-metrics/BENCHMARK.md)；2026-12-11 上下文阈值收紧＋`--idle-release` 缩短＋PLE/verify-rows 定案见 [`docs/05-operations-changelog/qwen4-35b-ctx-idle-tuning-20261211.md`](docs/05-operations-changelog/qwen4-35b-ctx-idle-tuning-20261211.md)）。
>
> **2026-10-27 复测**（长会话混合负载口径，非 README SPEED-Bench）：prefill **1101–1154 tok/s** / decode **116–117 tok/s** / draft 接受率 **0.534–0.578** / TTFT p50 0.87s p95 8.68s。与上条 2026-10-21 标称口径不同不可直接对比。epoch 阈值 `PROXY_CTX_EPOCH_TRIGGER_TOKENS=150000` 按复测口径复核仍成立（冷 prefill ≈130s vs 466s 客户端死线 → 3.5× 余量，epoch 折叠实测 0 次、rerun gate PASS）→ **不要改 0（auto 会落到 29250，摧毁原决策目标）**。证据链见 [`docs/05-operations-changelog/epoch-trigger-threshold-drift-20261027.md`](docs/05-operations-changelog/epoch-trigger-threshold-drift-20261027.md)。

- **进程模型（与 rapid-mlx 关键差异）**：splash CLI spawn `server.py`（前端，持 :8081 LISTEN）+ `serve-native`（引擎子进程）后**自身退出** → manage.sh 按端口感知前端 PID；杀前端→native 连带退出，stop 兜底 `pkill serve-native`
- **互斥单引擎**：与 Ornith（rapid-mlx）不可同跑，切换 = `switch <name> && restart`
- **诊断面（2026-10-17 实测更正）**：Splash 自带完整 Prometheus 指标面 `GET /metrics`（`splash_*` 族：TTFT/ITL 分位、state 命中/未中、KV 页水位、draft 接受率、内存压力等），**可观测性不弱于 rapid-mlx**；仍无对应物的是 rapid-mlx 特有计数（snapdown/驱逐计数、响应 timings 字段、KV dtype gauge）与 `/props`。`/api/status` 的 backend 进程匹配已加 `splash`
- **性能参照（1.3.2 实测，M5 Pro 48GB，均 `--state-format bf16 --language-only --persistent-cache`）**：27B 稠密 冷 prefill 450–488 tok/s / decode 65–71 / 热 TTFT 30K 0.53–0.56s；35B-A3B MoE 冷 prefill **2122** tok/s / decode **123–140**（短 prompt 335）/ 热 TTFT 30K **0.27s**。DFlash2 接受率 27B 65.7% / 35B 55.9%（短 prompt 99%）。详尽对照见 [`docs/06-reference-metrics/splash-model-capability-research-20261020.md`](docs/06-reference-metrics/splash-model-capability-research-20261020.md)
- **模型格式（1.3.1 起变更）**：Splash 包不再加载（#335）；改为直接服务 MLX/GGUF 上游权重，draft 由 `install/families.py` 的 `FAMILIES` 映射决定——**当前仅注册 Qwen3.8-27B 与 Qwen3.6-35B-A3B 两族**（Flash-Next / GLM-5.3 / Muse-Glimmer 的 DFlash2 草稿已发布但未接入）
- **重启后预热**：`python3 tools/splash_warmup.py --prompt-file <真实前缀>`——引擎重启后首个请求要付权重装载+KV 池+冷 prefill（批期实测冷 TTFT 30-40s），预热把这份一次性成本放在放批之前吸收；同前缀二次运行实测 TTFT 47ms（缓存命中）。exit 0/1 可作重启流程门。
- **切换纪律**：批跑期禁切（红线 1）；admin_server.py 的 splash 匹配需代理重启生效

> **hybrid 前缀缓存必知**：Qwen3.8-27B / Qwen3.6-35B-A3B / Ornith-1.5-35B-A3B（均 Qwen3.5/3.6/3.8 系 hybrid GatedDeltaNet）在 rapid-mlx 中对 prefix cache 条目标 `non_trimmable`（只整条精确匹配）。必须 `--hybrid-cache-entries 8`（启用 trim-free 前缀复用；0=禁用→每轮全量冷 prefill）；关 `PROXY_CTX_ENGINE_ENABLED` 配合稳定前缀可保命中。**0.14.3 起上游内置 hybrid recurrent-state checkpoint**（`RAPID_MLX_HYBRID_CHECKPOINT_MAX`=4/`_STRIDE`=2048，prefill chunk 级快照 + fetch 侧 LCP/supersequence snap），使部分前缀复用成为可能（实测冷 prefill 2.3–3.6×）；**cache 上限勿盲目调大**：`--cache-memory-mb` 12GB→16GB 实测反引入 Metal pressure（cache 上限与 Metal cap 打架），已回退；**降 `--hybrid-cache-entries` 反而三赢**（见 §11.2 表）。另：hybrid 骨干被 rapid-mlx 门控关闭投机解码（MTP/DFlash/DSpark 均不可用，见 issue #1941）。详见 `docs/05-operations-changelog/dflash-mlx-integration-20260826.md` 与 `docs/05-operations-changelog/ornith-15-integration-20260826.md`。

---

### 4.6 Qwen4-35B-A3B（GGUF + llama.cpp，2026-12-05 接入）

- **引擎硬要求 ≥ v1.1.1**（PR #33626 `model: qwen4`，2026-12-03 合并，arch 名 `qwen4exp`）。
  brew 版 0.3.0（2026-05-31 构建）与 brew stable 1.1.0（指向 11-26 提交）**都不支持**，
  会报 `unknown model architecture: 'qwen4exp'`。仓库用上游官方二进制放在
  `tools/bin/llama-b13004/`（binaries 与 `models/` 均被 .gitignore 覆盖）。
- **配置**：`configs/qwen4-35b-a3b-llamacpp.conf`（`LLAMA_BACKEND=llama-server`），
  权重 `unsloth/Qwen4-35B-A3B-GGUF` UD-Q4_K_M 两分片 35.18GB（分片 2 = engram 表）。
- **四条关键旗标**（缺一即静默降级）：`--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`
  （engram 11.5GB 走 SSD，RSS 28.7GB 而非 35.2GB）；`--spec-type draft-mtp --spec-draft-n-max 2`
  （MTP head **内嵌** GGUF，`block_count=41`，**不要加 `-md`**）；`--reasoning-format deepseek`
  （代理消费 `reasoning_content`）；`-np 1`（与 `PROXY_MAX_CONCURRENT=1` 配对）。
- **实测**（M5 Pro/48GB）：冷启动 11s、decode **67 tok/s**、MTP accept **0.661**、KV q8_0@128K ≈1.53GiB。
  1M 上下文不可用（KV 11.9GiB + prefill 超线性），现实档 128K。
- **账本**：RSS 28.7GB → 与 kapitsa 二选一（AGENTS.md §8.1），并发恒 1。
- 明细：[`docs/05-operations-changelog/qwen4-35b-llamacpp-deployment-20261205.md`](docs/05-operations-changelog/qwen4-35b-llamacpp-deployment-20261205.md)、
  [`docs/06-reference-metrics/qwen4-35b-deployment-feasibility-20261205.md`](docs/06-reference-metrics/qwen4-35b-deployment-feasibility-20261205.md)

## 5. 测试策略

测试使用统一的 Bash 入口 `test/run_tests.sh`。

### 5.1 测试层级

| 层级 | 命令 | 依赖 | 说明 |
|------|------|------|------|
| 单元 | `bash test/run_tests.sh --unit` | 无 | `test/unit/test_*.py`，纯函数逻辑（2026-12-13 实测 109 个文件 ~2,343 用例；含 `LiveBackendGuard`），<20s |
| 集成 | `bash test/run_tests.sh --integration` | 启动 mock backend | `test/integration/*.sh` + `mock_backend.py`，约 60s |
| Promptfoo | `bash test/run_tests.sh --promptfoo` | 真实后端（:8081） | 固定 prompt 回归测试（9 个用例）；**影子代理环境**——从工作树启动独立代理（:4021，引擎关、状态隔离，测的是待提交代码），不打生产代理（2026-09-06，此前直打生产有三重缺陷：代码滞后/engine canonical 污染/生产状态扰动，见 `test/lib/promptfoo_env.sh` 头注） |
| E2E | `bash test/run_tests.sh --e2e` | 运行中的代理 + 后端 | `test/e2e/*` |
| 签名 | `bash test/run_tests.sh --signature` | 无 | 校验函数签名快照是否漂移（`tools/gen_func_signatures.py`） |
| 行为快照 | `bash test/run_tests.sh --snapshot` | 无 | 校验行为快照是否漂移（`tools/gen_behavior_snapshots.py`） |
| 需求追踪 | `bash test/run_tests.sh --trace` | 无 | 解析 `docs/requirements.yaml`，检查实现与测试锚点 |
| 全部 | `bash test/run_tests.sh --all` | 以上全部 | 按顺序执行 unit → integration → promptfoo → e2e → signature → snapshot → trace |

快捷方式：`--fast` 是 `--unit` 的别名。

环境变量：

- `PROXY_BASE`：覆盖代理地址（默认 `http://127.0.0.1:4000`）
- `BACKEND_URL`：覆盖后端地址（默认 `http://127.0.0.1:8081`）
- `SKIP_E2E=1` / `SKIP_PROMPTFOO=1`：使用 `--all` 时跳过对应层级

### 5.2 预提交钩子

`.githooks/pre-commit` 默认运行：

1. `--unit`（含 `LiveBackendGuard`）
2. `--signature`
3. `--snapshot`
4. `python3 tools/lint_shell_cjk_vars.py`（Shell 变量 CJK 粘连静态检查）
5. `CTX_CASE_QUICK=1 bash test/run_tests.sh --ctx-case`（17 例快速档，批期安全）
6. 如果真实后端正在运行且无在跑批次，额外运行 `--promptfoo` 快速模式（只跑 5 个核心用例；影子代理环境）
7. `archmeta` 跨仓契约适应度检查（批期跳过 Promptfoo 时的早退与 `cf2`/`cf3` 范围校准见 `archmeta` `D-6`）

安装：

```bash
git config core.hooksPath .githooks
```

跳过：

```bash
SKIP_TESTS=1 git commit -m "..."    # 跳过测试门
# 或
git commit --no-verify               # 绕过所有钩子
```

### 5.3 何时运行什么测试

- 修改 `anthropic_proxy.py` / `pipeline.py`：必须跑 `bash test/run_tests.sh --all`（特别容易破坏流式/非流式工具调用、阻塞检测、云端模式、双协议端点）。
- 修改 `manage.sh`：必须测试 `start`、`stop`、`restart`、`reload`、`switch <name> && reload`、本地/云端两种模式。
- 修改 `proxy_state.py` / `proxy_config.py`：跑 `--unit` + `--trace`。
- 修改任何模块的函数签名或行为契约：跑 `--signature` + `--snapshot`。
- 日常提交：预提交钩子跑 `--unit` 即可。

---

## 6. 代码风格与开发约定

### 6.1 `manage.sh`

- 开头必须 `set -euo pipefail`。
- 私有辅助函数前缀 `_`，对外命令前缀 `cmd_`。
- 面向用户的字符串与注释使用 **中文**。
- 颜色输出函数：`info()`、`warn()`、`error()`。

### 6.2 Python 代理核心

- **标准库 only**：`anthropic_proxy.py`、`proxy_state.py`、`proxy_config.py` 不得引入第三方包。
- `proxy_state.py` 是单一真相源：所有 `PROXY_*` 配置常量、共享状态、`__all__`、热重载规范都在这里定义。
- `proxy_config.py` 的 `CONFIG_REGISTRY` 是配置元数据的权威来源，CLAUDE.md / AGENTS.md / docs 应引用它而不是重复写死默认值。
- `anthropic_proxy.py` 顶部使用 `from proxy_state import *` 导入所有常量。
- 辅助函数多为模块级函数；只有一个 `Handler` 类处理 HTTP。
- 新增管线阶段：继承 `PipelineStage`，保持为已抽取模块之上的薄封装（deferred import 规避 `proxy_state` 循环依赖），并在 `test/unit/test_pipeline_stages.py` 补测试。
- 日志同时输出到 stdout 和 `/tmp/anthropic_proxy.log`（manage.sh 启动时为 `logs/anthropic_proxy.log`）。主日志按大小 copytruncate 轮转（`PROXY_LOG_ROTATE_MB`，默认 50MB × `PROXY_LOG_ROTATE_KEEP`=3 份备份，A2 2026-08-20）；manage.sh wrapper 将 stdout 指向 /dev/null、仅 stderr 落文件——`log()` 是唯一按路径写入方，无双写。

### 6.3 配置文件

- Bash-sourcable 语法：`KEY="value"`。
- 注释与章节标题使用 **中文**。
- 自包含，不 include 其他文件。
- 必须包含 `CONFIG_NAME`、`CONFIG_DESC`、`CONFIG_MEMORY`。
- API Key 只放在 `configs/secret.local.conf`（已被 `.gitignore` 排除）。

### 6.4 文档

- `docs/` 下 7 类目录结构固定；新增文档按命名规范放入对应目录（见 `docs/README.md`）。
- 日期后缀使用 `YYYYMMDD`。
- 修改架构约定后，必须同步更新 `CLAUDE.md` 与本文件。

### 6.4.1 共享技能（`skills/`）

- Agent 可复用技能放**顶层 `skills/<name>/`**（`SKILL.md` + 可选 `references/`），
  不放 `docs/`（那里是固定 7 类的人类文档），也不放 `.agents/`（工具本地状态、已 ignore）。
- 各工具的技能搜索路径（`.agents/skills/`、`.claude/skills/`）用**符号链接**指向
  `skills/<name>`，保持单一真相源，禁止复制两份。
- 约定与检查清单见 [`skills/README.md`](skills/README.md)。

### 6.5 无统一 linter/format 配置

仓库没有 `pyproject.toml`、`.ruff.toml`、`.flake8` 或 `pytest.ini`。提交前以测试通过为准，不强制代码格式化工具。

---

## 7. 安全注意事项

### 7.1 API Key 管理

- 云端模式需要真实的 `LLAMA_API_KEY`。
- 必须存放在 `configs/secret.local.conf`，该文件已被 `.gitignore` 排除。
- 永远不要把 key 写入任何被 git 跟踪的文件（包括配置示例、测试文件、日志）。
- **Agent 客户端侧**（OpenCode / Claude Code / shell）遵循同一原则：密钥只存
  `~/.zshenv`，配置里用 `{env:VAR}` / `$VAR` 引用，绝不落盘明文。
  完整凭证映射与验收清单见
  [`docs/06-reference-metrics/agent-client-credentials-20261020.md`](docs/06-reference-metrics/agent-client-credentials-20261020.md)。
- `.claude/`、`.agents/`、`.commandcode/` 均为本地状态目录，已在 `.gitignore` 排除
  （其中 `.claude/settings.local.json` 可能残留历史密钥）。

### 7.2 日志脱敏

- `proxy_logging.py` 会对 `Authorization`、`X-Api-Key` 等敏感请求头进行掩码处理。
- 云 API 错误日志 `logs/cloud_errors_YYYYMMDD.jsonl` 在写入前会清理请求体中的 `api_key` 字段。

### 7.3 路由敏感内容

- `PROXY_ROUTE_SENSITIVE_PATTERNS` 用于智能路由：匹配到的请求会被强制留在本地后端。
- 配置值按字面量子串处理（已做 `re.escape`），避免正则注入。

### 7.4 请求体大小限制

- `PROXY_MAX_REQUEST_BYTES` 默认 500 KB，超大请求在管线前直接返回 `413 Payload Too Large`。

### 7.5 快照文件

- 请求失败时会写入 `logs/snapshots/<request_id>_{before,after}.json`，可能包含原始请求体；这些文件仅用于本地调试，不会被 git 跟踪（`logs/` 已忽略）。

---

## 8. 关键风险与重要警告

以下事项来自实测与运维记录，修改相关代码前务必回顾，避免复现 P0 问题。

### 8.1 本地后端并发

- **48 GB Mac 上 `PROXY_MAX_CONCURRENT=1`** 是多个本地配置（rapid-mlx / llama-server）的默认且推荐值。
- 两个大上下文请求并行极易触发 OOM，症状为 `[METAL] Command buffer execution failed: Insufficient Memory`。
- Rapid-MLX 的 `--gpu-memory-utilization` 是软限制，实际使用可能超出 20–40%。建议 ≤ 0.80。
- **例外（2026-10-29 实测）**：预分配 KV 池 + admission control 的后端（Splash 1.4.0 / Kapitsa）可开 2 路并发——
  `PROXY_MAX_CONCURRENT=2` 实测两路各 ~57-60 tok/s、聚合 113.7 tok/s（带宽共享，总吞吐不降）、内存无异常；
  Kapitsa 侧需同步 `KAPITSA_SLOTS=2`（slots 只加会话 ring，不按 slots×ctx 预留）。**不建议 >3**（48GB 还要装 IDE/agent + embedgemma2）；
  **swe 批跑期调回 1**（单流最快）。`PROXY_MAX_CONCURRENT` 支持 SIGHUP 热生效（reload 日志 `Semaphore rebuilt: 1 -> 2`）。
  > **2026-11-04 回退**：28G 硬顶（limit 30.06GB）下 current 长期贴顶 29.25GB + denied 准入 churn ~2k/分钟 → 生产已调回 `PROXY_MAX_CONCURRENT=1`（`splash-qwen36-35b-optiq.conf`，`Semaphore rebuilt: 2 -> 1`）；重负载期保持 1，空闲期再评估。
  > **2026-12-05 配对口径固化（DEF-336/339）**：代理并发上限**必须与后端 slot 数对齐**——
  > 后端并行度的硬上限是 slot 数，超出部分不会获得更多吞吐，排队只会从代理层挪进后端
  > （排队耗时对代理不可见 ⇒ `queue_wait_ms` 失真）。当前 `configs/kapitsa-qwen36-35b-4bit.conf`：
  > `KAPITSA_SLOTS=2` + `PROXY_MAX_CONCURRENT=2` + `PROXY_DYNAMIC_CONCURRENT_MAX=2`。
  > **动态并发上限也必须 ≤ slot 数**——否则调节器会把代理闸门抬到后端 slot 数之上
  > （修复前该调整对真实闸门根本不生效，见 DEF-336）。
  > **多 subagent 场景实测（2026-12-05）**：OpenCode 主 agent + N 个 subagent 共用同一后端时，
  > `PROXY_MAX_CONCURRENT=1` 会让所有会话在闸门上串行——实测闸门等待占总时延 85–97%
  > （TTFT p95=53.7s / max=165s，而真实后端耗时仅 1.0–1.5s）。排查「主 agent 响应慢」时，
  > 先看 metrics 的 `queue_wait_ms` 与 `dispatch_latency_ms` 的比值。

### 8.2 vllm-mlx 启动

- `vllm-mlx` v0.6.71 若无法连接 HuggingFace 会在启动时挂起（无报错输出的 `ConnectTimeout` 重试循环）。
- 相关配置中必须加 `export HF_HUB_OFFLINE=1`，见 `configs/archived/qwen3-8b.conf`。

### 8.3 KV-cache / prefix-cache turboquant

- Rapid-MLX 如果需要跨重启保留 prefix cache，**不要**使用 `--kv-cache-turboquant`。
- Prefix cache 现状：rapid-mlx **0.11.5** 起重新启用跨请求 prefix cache（active 配置 `RAPID_MLX_ENABLE_PREFIX_CACHE=true`）；旧的 0.6.71 BatchedEngine 不支持（PagedCache 仅提供请求内 KV 管理）。KV 量化用 `RAPID_MLX_KV_QUANTIZATION=true` + 4 bits。

### 8.4 工具结果清除死亡循环

- 本地后端建议 `PROXY_CLEAR_ENABLED=false`。
- Rapid-MLX 对未变化的文件重读会返回 `Wasted call`，与清除叠加后容易导致模型反复读取文件的死亡循环。
- 上下文增长由截断（truncation）和压缩（compression）控制，而不是靠清除。

### 8.5 云端模式真实计费

- Cloud 模式会转发真实 `LLAMA_API_KEY` 到 DeepSeek / OpenAI。
- DeepSeek `deepseek-v4-pro` 约 ¥2–8 / 百万 token；典型 agentic coding 任务（56K token × 20 请求）约 ¥1–3。
- 可通过 `/status` 与 `REQ_SUMMARY` 日志行监控云成本。

### 8.6 Metal 死锁/内核恐慌

- 反复 `kill -9` 后端可能让 Metal 陷入挂起状态，需要重启系统才能恢复。
- 优先使用 `./manage.sh stop-backend` 进行优雅停止。
- 保持 `--gpu-memory-utilization` ≤ 0.80 可降低内核恐慌风险。

### 8.7 Rapid-MLX 忽略 max_tokens

- Rapid-MLX v0.6.30 接受 `max_tokens` 但会忽略它，生成长度可能远超限制。
- 如需严格控制输出长度，使用 `llama-server` 后端。

### 8.8 聊天模板兼容性

- Claude Code 的 `mid-conversation-system` beta 会在对话中间插入 `system` 消息，Qwen 官方 chat template 要求所有 `system` 消息必须在最开头，否则会触发 `TemplateError: System message must be at the beginning`。
- 修复方式：替换模型目录中的 `chat_template.jinja`（rapid-mlx）或使用 `--chat-template` 参数（llama-server）。详情见 `docs/06-reference-metrics/TROUBLESHOOTING.md`。

---

## 9. 修改检查清单

在提交前，根据改动范围执行对应检查：

- [ ] **如果修改 `manage.sh`**：手动测试 `start`、`stop`、`restart`、`reload`、`start-backend`、`stop-backend`、`status`、`switch <name> && reload` 在本地与云端模式下是否都正常。
- [ ] **如果修改 `anthropic_proxy.py` / `pipeline.py`**：运行 `bash test/run_tests.sh --all`；重点检查流式/非流式工具调用、阻塞检测、云端模式、双协议端点（`/v1/chat/completions`）。
- [ ] **如果新增配置变量**：在 `manage.sh` 加默认值，在 `proxy_config.py` 的 `CONFIG_REGISTRY` 注册，并同步更新 `CLAUDE.md` 与本文件。
- [ ] **如果新增后端/云服务商**：更新 `anthropic_proxy.py` 中的 `BACKEND_TYPE` 自动检测逻辑与 URL 模式文档。
- [ ] **如果修改截断、循环检测、阻塞逻辑**：对照 `docs/04-analysis-diagnostics/DEFECT-LIST.md` 检查是否重新引入已知 P0 问题。
- [ ] **如果修改架构约定**：同步更新 `CLAUDE.md` 与 `AGENTS.md`。
- [ ] **所有提交**：确保 `.githooks/pre-commit` 的 `--unit` 测试通过。

---

## 10. 参考入口

| 主题 | 文档 |
|------|------|
| 完整代理管线 | [`docs/02-architecture-design/proxy-pipeline-reference.md`](docs/02-architecture-design/proxy-pipeline-reference.md) |
| 上下文压缩策略 | [`docs/research-context-optimization/06-context-compression-strategy.md`](docs/research-context-optimization/06-context-compression-strategy.md) |
| 上下文窗口/截断设计 | [`docs/02-architecture-design/proxy-context-window-design.md`](docs/02-architecture-design/proxy-context-window-design.md) |
| 智能模型路由 | [`docs/02-architecture-design/intelligent-model-routing-design.md`](docs/02-architecture-design/intelligent-model-routing-design.md) |
| agent_go 集成契约（R1-R12） | [`docs/01-requirements-product/llama-defender-integration-requirements.md`](docs/01-requirements-product/llama-defender-integration-requirements.md) |
| 已知缺陷列表 | [`docs/04-analysis-diagnostics/DEFECT-LIST.md`](docs/04-analysis-diagnostics/DEFECT-LIST.md) |
| 故障记录与 workaround | [`docs/06-reference-metrics/TROUBLESHOOTING.md`](docs/06-reference-metrics/TROUBLESHOOTING.md) |
| 性能基线 | [`docs/06-reference-metrics/BENCHMARK.md`](docs/06-reference-metrics/BENCHMARK.md) |
| 测试布局 | [`test/README.md`](test/README.md) |
| 需求追踪 | [`docs/requirements.yaml`](docs/requirements.yaml) + [`tools/trace_requirements.py`](tools/trace_requirements.py) |
| Claude Code 专用指南 | [`CLAUDE.md`](CLAUDE.md) |
| swe-eval ↔ llama.cpp 联合协调（跨仓） | `~/APP/swe-eval/docs/joint-coordination-llamacpp.md`（共识/决议 J-系/待办对账唯一权威，改前先读最新版） |
| 代码库参考（模块/管线/工具/Admin API） | [`docs/02-architecture-design/codebase-reference-20261017.md`](docs/02-architecture-design/codebase-reference-20261017.md) |
| 配置参数指南（推荐组合全表） | [`docs/06-reference-metrics/config-parameters-guide-20261017.md`](docs/06-reference-metrics/config-parameters-guide-20261017.md) |
| 9B 能力调研/质量门/haiku 路由裁决 | [`docs/06-reference-metrics/ornith-9b-capability-research-20261015.md`](docs/06-reference-metrics/ornith-9b-capability-research-20261015.md) |
| 引擎重启协调协议（硬规则） | [`docs/05-operations-changelog/engine-restart-coordination-20260906.md`](docs/05-operations-changelog/engine-restart-coordination-20260906.md) |

---

## 11. 关键配置参数与推荐组合

> **全表已拆分** → [`docs/06-reference-metrics/config-parameters-guide-20261017.md`](docs/06-reference-metrics/config-parameters-guide-20261017.md)
> （压缩 Profile / 本地模式 / 云端模式 / 路由 / 队列 / 诊断数据面 / 循环干预与 fnf 缓解 / admin 注入 / BVR 自调优 / 跨会话记忆 / 思考预算护栏 十一张参数表）。
> 权威默认值 = [`proxy_config.py`](proxy_config.py) 的 `CONFIG_REGISTRY`；新增参数必须同时登记 CONFIG_REGISTRY + manage.sh + 该指南。

最常用速查：压缩档 `PROXY_COMPRESSION_PROFILE=balanced`（默认）| `aggressive`（长上下文）| `conservative`（质量敏感）；
本地并发恒 `PROXY_MAX_CONCURRENT=1`（48GB OOM 红线）；批期红线见 §8 与 `docs/05-operations-changelog/` runbook。

> **27B 档（`splash-qwen38-27b-mlx`）使用定位（2026-11-07 A/B 实测）**：适合**质量优先的中短输出/代码**
> （质量门 95.2%，全模型最高）。**不要用"中文长文 1024-tok"这类负载判断它的好坏** —— 那种文本草稿接受率只有
> ~2.1 tok/cycle，天花板 ~29 tok/s（28G+有界 persistent-cache 实测 27.2，历史中位 28.3/28.9）；而真实 agentic
> 编码流量（35K 缓存上下文、3.7–5.8 tok/cycle）可到 **40–64 tok/s**。长文/大批量走 35B-A3B（日志中位 107.9 tok/s）。
> 参数取舍：`--persistent-cache` 保留（有界 16G + writes 512M，比关掉快 ~10%，11-04 事故根因是无界缓存）；
> `--max-memory 28G`（30G 实测无收益，且 256K ctx 下是 11-07 OOM 配置）。

> **本地模型上下文上限（2026-11-07 核对；2026-12-11 增补 Qwen4-35B 行。原生 / 配置 / 实测可用 三者分开看）**
>
> | 模型 | 原生 `max_position_embeddings` | conf 配置 | 本机实测可用（28G 档） |
> |---|---|---|---|
> | Qwen4-35B-A3B UD-IQ4_XS（Splash） | 1M（conf 注） | `--max-context 256K` | **~214K tok 干净区**（214K→0 denied/normal；230K→请求仍完成但 `denied 131`＋pressure warning；代理阈值已按 ~206K/~210K 真实 token 收紧；证据见 `qwen4-35b-ctx-idle-tuning-20261211.md`） |
> | Qwen3.8-27B（Splash） | 262,144 | `--max-context 256K` | **~105–130K tok**（13/53/106K 干净；211K → `denied 37`、Metal 25.2/28G） |
> | Qwen3.6-35B-A3B-OptiQ（Splash） | 262,144 | `--max-context 256K` | 55K 已验证，更长待测 |
> | Qwen3.6-35B-A3B-4bit（kapitsa） | 262,144 | `KAPITSA_CTX=262144` | 未测 |
> | Clover-35B-A3B（kapitsa，块扩散） | **131,072** | `KAPITSA_CTX=131072` | 原生 128K |
> | Ornith-1.5-9B（rapid-mlx） | 262,144 | `--context-length 262144` | 未测 |
> | Ornith-1.5-35B-A3B / oQ4e-mtp（rapid-mlx） | 262,144 | `--context-length 262144` | 未测 |
>
> **三个口径别混用**：① 原生 = 模型训练上限；② conf 配置 = 引擎上限声明（Splash `--max-context` /
> kapitsa `KAPITSA_CTX` / rapid-mlx `--context-length`）；③ **实测可用 = 受 KV/内存约束的真实上限**，
> 27B 在 28G 下只有 ~105–130K tok、Qwen4-35B ~214K tok，256K 只是声明值。rapid-mlx 系此前未写 `--context-length`，会按内存
> fitted 出不同窗口 ⇒ 2026-11-07 三个 ornith conf 已补齐为 262144（行为确定化）。
> 长上下文成本集中在**首次 prefill**（27B：551→387→252→189 tok/s 随长度衰减；Qwen4-35B 1.7.8：150K/214K/230K → 1958/1861/1851 tok/s）；命中前缀后热 TTFT 仅 0.1–0.3s。

> **代理侧会话缓存的退出机制**（2026-11-04，`session_cache.py`）：`_SESSION_LAST_MESSAGES`（每会话一份整份消息快照）
> / `_LOOP_SESSION_STATE` / `_SESSION_REQUEST_COUNT` 三表由 `PROXY_SESSION_CACHE_TTL_S`（默认 3600s）、
> `PROXY_SESSION_CACHE_MAX_ENTRIES`（1000）、`PROXY_SESSION_CACHE_MAX_CHARS`（32M，只限总字符不只限条数）三重约束，
> 消费方 `session_cache.py`（写路径收敛入口 + 60s 节流 sweep），旋钮在 `proxy_config.CONFIG_REGISTRY` 注册可热生效。
> **批间重置**用 `tools/reset-backend-cache.sh --yes`（优雅停 → 清 Splash prefix-cache → 重启 → 4 项验收）；
> **批跑自动接入**用 `tools/batch-boundary-reset.sh`（闸脚本自判阈值：SSD 配额/Metal 占用 ≥90% 或已有分配拒绝
> 才重置，否则零成本跳过；fail-open，失败不打断批跑）—— swe-eval 的 `scripts/run_agent.py` 已在批界与任务界调用；
> 引擎侧 KV/state 无自愈路径（`--idle-release` 只卸权重），扩配额只延后不治本。详见
> `docs/05-operations-changelog/session-cache-ttl-and-log-hygiene-20261104.md`。

---

## 12. 缺陷修复状态

> 缺陷唯一权威 = [`docs/04-analysis-diagnostics/DEFECT-LIST.md`](docs/04-analysis-diagnostics/DEFECT-LIST.md)（DEF-001…，含状态与修复要点）。
> 历史 2026-07 快照统计已随拆分移出（git 历史可查）；新缺陷一律登记 DEFECT-LIST，不在本文件维护。

---

> 历史版本：git 历史即存档（`git log -- AGENTS.md`）。大拆分前全量版本见 2026-10-17 之前提交。
