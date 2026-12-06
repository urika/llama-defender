# Qwen4-35B-A3B 本地部署可行性调研（2026-12-05）

> 调研目标：本仓库（M5 Pro / 48GB 统一内存的 llama.cpp 编排层）能否部署 Qwen4-35B-A3B，
> 走哪条引擎路线、内存是否够、有哪些阻塞项。
> 结论：**可以部署**，但需换引擎版本 + 严守 48GB 内存红线下有 PLE 表这块硬骨头。

---

## 一、模型事实（官方 checkpoint 实测，非二手报道）

权重发布：2026-12-04（HF / ModelScope / 官方 API `qwen4-35b-a3b`），许可证 **Apache-2.0**。
官方仓库 `Qwen/Qwen4-35B-A3B`，另有 `Qwen/Qwen4-35B-A3B-FP8`。

从 `config.json` 实读（`text_config`）：

| 项 | 值 |
|---|---|
| `model_type` | `qwen4_moe`（外层）/ `qwen4_moe_text`（文本子配置） |
| 架构 | `Qwen4MoeForConditionalGeneration`（**多模态**） |
| 层数 | 40 = 30 × `linear_attention`（Gated DeltaNet）+ 10 × `full_attention`（Qwen Sparse Attention, QSA） |
| hidden / heads | hidden 2048；16 头 / 2 KV 头 / head_dim 256 |
| MoE | 256 专家（8 routed + 1 shared）/ token；`moe_intermediate_size` 512；shared 512 |
| HyperConnections | `hc_count=4`、`hc_lowrank=256`（四残差流 + 门控混合） |
| PLE n-gram 表 | `ngram_size=3`、`ngram_vocab_size_base=10,000,000`、`ple_embed_dim=2048`、`ple_layer_ids=[2]` → **≈20.5B 参数** |
| QSA indexer | 4 heads / 1 KV head / head_dim 128 / `indexer_budget=2048` / `compress_ratio=4`（4 token 一组，query 最多看 2048 token） |
| MTP | 1 层 hybrid（`mtp_num_hidden_layers=1`），官方权重内含 MTP head |
| 原生上下文 | **1,048,576** |
| 视觉塔 | `qwen4_moe_vision`（27 层，hidden 1152） |

**关键会计**：标称 35B 是主干；加上 PLE 20.5B + MTP 2B ≈ **56B 总参数 / 3B 激活**。
PLE 表是内存账的主项——它比主干还大一半，且**不参与每 token 计算**（只在 embedding 阶段查表）。

## 二、可用量化版本全清单（hf-mirror 实测，2026-12-05）

HF 全库检索 `Qwen4-35B*` 命中 **235 个仓库**（官方 2 + 量化 / 微调 / 消融 / 第三方）。下表按"本仓库可部署性"筛选。

### 2.1 MLX（Apple Silicon 原生，对应 rapid-mlx 1.1.4）

| 仓库 | 体积 | 内存形态 | 备注 |
|---|---|---|---|
| **VisualInference/Qwen4-35B-A3B-MLX-4bit-36GB** | 36.47 GB（含 `ple-q4.rows` 12.80 GB） | **RAM 22.0 GiB + PLE 11.9 GiB 落 SSD** | ★ 48GB 首选。`ple-store.json`：version 2 / layout `interleaved_q4` / quant (4,32,affine) → **与本机 pin 的 mlx-vlm 0.7.2 兼容**（0.7.2 `_QUANTIZATION_LAYOUTS` 支持 (4,32,affine) 与 (4,16,nvfp4)） |
| VisualInference/…-2bit-24GB | 24.80 GB（含 `ple-q3.rows` 10.24 GB） | RAM 13.6 GiB + PLE 9.5 GiB SSD | decode 50–56 tok/s，但 PLE 清单是 **3-bit** → 0.7.2 **不认**，需 mlx-vlm ≥0.8 |
| VisualInference/…-3bit-32GB | 22.40 GB | PLE 内联，常驻 | 最简：无 manifest 机制，48GB 余量大；无 MTP |
| **rapid-mlx/Qwen4-35B-A3B-4bit-MTP** | **31.77 GB** | ≈32 GB 常驻 | 1.1.4 的 `qwen4-35b` 别名目标，原生 MTP 默认开（draft depth 1）；官方门槛"≥48GB" |
| mlx-community/…-4bit | 32.18 GB | 常驻 | 4-bit affine g64，router / 视觉塔 bf16 |
| mlx-community/…-4bit-text | 31.30 GB | 常驻（去视觉塔） | 纯文本 |
| mlx-community/…-3bit / -3bit-text | 25.20 / 24.30 GB | 常驻 | |
| mlx-community/…-oQ3e-mtp / -oQ4e-mtp / -oQ5e-mtp | 30.90 / 35.22 / 41.90 GB | 常驻 | 带 MTP head |
| mlx-community/…-6bit / -6bit-text / -oQ6e-mtp | 46.10 / 45.20 / 48.70 GB | 常驻 | 48GB 机器过于吃紧 |
| mlx-community/…-8bit / -oQ8e-mtp / -affine8-mtp | 59.90 / 62.10 / 60.80 GB | 常驻 | 不可行 |
| unsloth/Qwen4-35B-A3B-MLX-4bit | 34.90 GB | 常驻 | 1.1.4 明确支持加载（#6021 修了 per-module 量化形状报错） |
| Youssofal/…-MTPLX-Optimized-Speed / -Bare-Speed | 37.40 / 35.40 GB | 常驻 | **与本仓库 kapitsa 现役 MTP 侧车同系**（Qwen3.6 用 MTPLX），可复用经验 |
| Chungulus/…-MXFP4 / -5bit / -5bit-Group32 / -oQ4e-MTP | 32.20 / 40.80 / 44.30 / 35.20 GB | 常驻 | 带 `mtp-drafter/` 子目录；含 `tokenizer-compat/` |
| ddalcu/…-MLX-Serve-8bit | 60.80 GB | 常驻 | 8bit，48GB 不可行 |
| Tech2wild/…-W4A16-FP8PLE | 45.80 GB | 主干 W4A16 + **PLE 保 FP8** | 质量优先但体积大 |
| RadixArk/…-NVFP4；primitive-ai NVFP4 / mixed-NVFP4-FP8-PLE-NVFP4；intel-ai MXFP8 | 46.90 / 45.10 / 61.90 GB | 常驻 | NVFP4 面向 CUDA / Blackwell，Apple Silicon 收益有限 |
| litert-community/…（`.litertlm` 29.40 GB）、igorls/…-ninfer（`.ninfer` 85.8 GB） | — | — | 私有格式，本栈不支持 |
| OpenUncensored / AtomicChat / synthetic0x-Heretic / Kujira-CHiPS / IsValorum-VAL / Orcarouter 等消融系 | — | — | 本仓库不部署消融模型，仅登记 |

### 2.2 GGUF（llama.cpp b13004 路线）

| 仓库 / 文件 | 体积 | 备注 |
|---|---|---|
| **ggml-org/Qwen4-35B-A3B-GGUF**（官方）Q2_K / Q4_K / Q4_K_M / Q8_0 | 27.86 / 32.90 / 32.90 / 49.00 GB | 实测元数据 `general.architecture = "qwen4exp"`、`expert_count=256`、`expert_used_count=8` |
| 同上 `mtp-Qwen4-35B-A3B-Q4_0 / Q8_0 / BF16.gguf` | 1.07 / 2.01 / 3.76 GB | `--spec-type draft-mtp` 草稿器 |
| 同上 `mmproj-Qwen4-35B-A3B-Q8_0.gguf` | 0.61 GB | 视觉投影（可选） |
| **unsloth/Qwen4-35B-A3B-GGUF**（下载 357 万，最高）**分 2 片，第 2 片即 engram(PLE) 表** | UD-IQ1_S 21.27 / UD-IQ2_XS 24.47 / UD-IQ2_M 26.61 / UD-Q2_K_XL 27.68 / UD-IQ3_S 29.81 / UD-Q3_K_XL 30.88 / UD-IQ4_XS 32.04 / UD-IQ4_NL 33.10 / **UD-Q4_K_M 35.18** / UD-Q4_K_XL 36.24 / UD-Q5_K_M 42.38 / UD-Q6_K_XL 52.21 / UD-Q8_K_XL 62.29 GB | ⚠️ 更正：先前「UD 比 ggml-org 同名小 9.2GB」是**分片口径错误**。真实总量 UD-Q4_K_M **35.18GB** > ggml-org Q4_K_M **32.90GB**（大 2.3GB）。UD 的真正优势：全档位 ladder + **MTP head 内嵌**（无需 `-md`）+ `engram/` 可换表 + 全档 `mmproj`。另含 `MTP/mtp-…-Q8_0.gguf` 2.01 GB、`mmproj-F32.gguf` 1.79 GB |
| bartowski：Q4_K_M / Q6_K / IQ4_XS / Q2_K / IQ1_M | 37.31 / 53.34 / 32.23 / 26.32 / 21.80 GB | 固定比特，体积显著更大；`imatrix.gguf` 0.39 GB |
| mradermacher：Q4_K_M / Q3_K_M / Q2_K | 36.08 / 28.93 / 24.99 GB | |
| lmstudio-community：Q4_K_M / Q6_K | 36.08 / 51.31 GB | LM Studio 向 |
| **Chungulus IMATRIX 系（PLE 独立分片）** Target-Q4_K_M / IQ3_M / IQ3_XS / IQ2_XS + `ple-Qwen4-35B-A3B-Q4_0.gguf`（或 IQ4_NL） | 主干 35.52 / ≈16.4 / ≈15.4 / ≈11.2 GB **+ PLE 11.52 GB** | **唯一把 PLE 拆成独立 GGUF 文件的**；另含 `importance.gguf` 0.39 GB、`mtp-Q8_0` 2.01 GB |
| Chungulus Q2_K-GGUF | 主干 13.16 GB + PLE 11.52 GB | |
| huawei-csl MACaQ-R：Q4_K_M / 3bit / 2.75bit | 35.18 / 24.98 / 23.85 GB | 新量化法（MACaQ-R） |
| Me-Daniel 15GB：IQ2_M 15.33 + 11.52；anik-jha 16GB：REAP50-UD-Q4_K_XL 13.39 GB；10GB：REAP25 8.19 GB + recovery-adapter 0.65 GB | 13–27 GB | 极限压缩（REAP 恢复适配器），质量风险最高 |
| OpenVINO int4-ov 40.40 / palmfuture GPTQ-Int4 66.20 / OpenTensorLab GPTQ 65.80 | — | 非 Apple Silicon 首选 |
| kindlingai exlr8-k2-k3-k4（expert 按 k2/k3/k4 分片）/ ProCreations EXL3-4.5bpw（`ngram_embedding.safetensors` 15.68 GB 独立）/ turboderp exl3 | 39–86 GB | exllamav3 生态，Apple Silicon 不适用 |
| RadixArk/Qwen4-35B-A3B-NVFP4 / Dflash2 | 46.90 / 0.79 GB | DFlash2 草稿器（splash / DFlash 路线） |

### 2.3 选型结论（48 GB M5 Pro）

| 优先 | 资产 | 常驻 RAM | PLE 去向 | 说明 |
|---|---|---|---|---|
| 1 | VisualInference/…-MLX-4bit-36GB | 22.0 GiB | SSD 11.9 GiB | 内存余量最大；PLE 清单与本机 mlx-vlm 0.7.2 兼容；需 qwen4_moe→qwen4_exp 别名（1.1.4 提供） |
| 2 | rapid-mlx 1.1.4 别名包 `Qwen4-35B-A3B-4bit-MTP` + 自建 PLE sidecar | ≈20 GB | SSD（q4/g32，≈11.5 GB） | 原生 MTP；`rapid_mlx.models.qwen4_ple_build --model <ckpt> --output <sidecar>` 产 `qwen4-ple-rows` v1 清单 |
| 3 | mlx-community/…-3bit-32GB | 22.4 GB | 内联 | 最省事，无 manifest 机制；无 MTP，3-bit 质量待验 |
| 4 | unsloth UD-Q4_K_M / UD-IQ4_XS（GGUF） | **23.7 / 20.5 GB**（engram 走 SSD） | SSD 11.5 GB（IQ4_NL） | llama.cpp 路线；`--load-mode mmap --lazy-mode on` 让 engram 按需读行 → 内存账最优。详见 §八 |

**未验证项（Phase 0 必须实测）**

- VisualInference 2bit-24GB 的 PLE 清单是 **3-bit** → mlx-vlm 0.7.2 不支持，而 rapid-mlx 1.1.4 硬 pin `mlx-vlm==0.7.2` → 版本冲突。
- Chungulus 的 **PLE 独立 GGUF** 能否被 llama.cpp 直接加载（需确认加载方式与是否需第二文件参数）。
- `qwen4_moe` → `qwen4_exp` 别名在 rapid-mlx 1.1.4 中的落点（BYOM 模型类型清单在 1.0.2 里只有 `qwen4_exp` / `qwen4_exp_mtp`）。
- 3-bit / IQ2 / Q2_K / REAP 等低比特档对 35B MoE 的质量损失——必须按本仓库口径验收（`capability_audit.py` + promptfoo），不得采信社区分数。

## 三、引擎支持矩阵（本机实测 + 上游源码核对）

| 引擎 | 本机版本 | 是否支持 Qwen4-35B-A3B | 依据 |
|---|---|---|---|
| **llama.cpp** | 0.3.0（2026-05-31 构建） | ❌ | `strings` 无 `qwen4*`；无 `LLM_ARCH_QWEN4EXP` |
| llama.cpp **v1.1.1**（2026-12-04）/ b13004（12-05） | — | ✅ | 发布说明："Qwen4-35B-A3B: chat template, vocabulary and parser on the Qwen4-Exp graph (#33626)"；`src/models/qwen4exp.cpp` 含 MTP 图（`LLM_GRAPH_TYPE_DECODER_MTP`、`NEXTN_EH_PROJ/ENORM/HNORM/HC_HEAD_*`） |
| **rapid-mlx** | **1.0.2（本机统一档）** | ❌ | vendored 实现只认 `model_type=qwen4_exp`；全仓库 `grep qwen4_moe` = 0 命中 |
| **rapid-mlx 1.1.4**（2026-12-04） | — | ✅（实验性） | `rapid-mlx serve qwen4-35b`，原生 MTP 默认开（draft depth 固定 1）；第三方 MLX 转换亦可加载（#6021） |
| **kapitsa** | 0.2.28 | ⚠️ 仅 `qwen4_exp` 预览架构 | 二进制自述："runs Qwen 4's preview architecture, qwen4_exp (Qwen3.8-Flash-Next), and a new one once its differences are read"；`model_type qwen4_moe` 不识别 |
| **splash** | 1.5.0 | ❌ | `install/families.py` 的 FAMILIES 仅 Qwen3.8-27B / Qwen3.6-35B-A3B / Qwen3.5-122B-A10B / Qwen3.8-Flash-Next / Flint |
| **dflash-mlx** | 0.1.8 | ❌ | 其 `mlx_lm` 0.31.3 的 models 目录无 qwen4 模块 |

**关键机制（决定了"能不能部署"）**：`qwen4_moe` 与预览架构 `qwen4_exp` **同图同张量名**——
transformers #51678 中每个 `qwen4_moe` 类直接继承 `qwen4_exp`（config key 与 tensor name 不变）；
llama.cpp #33626 把 `Qwen4Moe*` 映射到既有 qwen4exp graph；MLX 侧只需别名 shim
（`mlx-lm#2128` / unsloth#21281：`model_type` 别名、`indexed_attention→full_attention` 映射、
per-expert 张量堆叠成 fused `gate_up_proj`/`down_proj`、`tokenizer-compat/` 加载、flat config 的 EOS 语义）。
GGUF 侧的 arch 名就是 `qwen4exp`——已从 ggml-org 的 Q4_K_M 元数据分片实测确认。

## 四、48GB 内存账（本机 = MacBook Pro, Apple M5 Pro, 48GB）

| 方案 | 权重常驻 | 备注 |
|---|---|---|
| rapid-mlx 1.1.4 + `qwen4-35b`（4bit+MTP） | ~32 GB | 上游明确：**"both aliases require at least 48 GB of memory"** → 本机正卡在下限 |
| MLX 4bit text-only | ~30 GB | 去视觉塔省 ~1-2GB |
| llama.cpp + GGUF Q4_K_M | 32.9 GB | Metal mmap；KV 只在 10 个 QSA 层 + GDN state，增量小 |
| llama.cpp + GGUF Q2_K | 27.9 GB | **留白最充裕的一档**（质量下降需评估） |

**红线**：48GB 是官方下限而非宽裕值。本机还要跑 macOS + IDE + OpenCode/Claude Code 多 agent 会话
（本仓库 AGENTS.md §8.1 内存账本纪律）。四条腾挪手段：

1. **PLE 表落 SSD**（最优）：rapid-mlx 有 `rapid_mlx.models.qwen4_ple_build`（构建 sidecar）+
   `qwen4_ple_nvme`（NVMe offload）；kapitsa 对 Qwen3.8-Flash-Next 已宣称"32 GB n-gram table read from the SSD"。
   把 ≈10GB（4-bit）PLE 移出内存 → 48GB 从"勉强"变"宽裕"。
2. 选 text-only 包（去视觉塔）——本仓库代理链路无需多模态。
3. GGUF 走 Q2_K（27.9GB）或 `-ot` 部分张量落 CPU。
4. 批跑/并发期维持 `PROXY_MAX_CONCURRENT=1`，且**本地引擎与 kapitsa 二选一**（AGENTS.md §8.1 既有纪律）。

## 五、参考性能（上游实测，M3 Ultra / 4-bit / server 口径）

| 提示长度 | 无 MTP | 带 MTP |
|---|---|---|
| short | 48 tok/s | 59.9 tok/s |
| 4k | 41.5 tok/s | 47.7 tok/s |
| 48k | 37.8 tok/s | 46.2 tok/s |

- rapid-mlx 1.1.4 解码优化：无 MTP 41.0 → 48.0 tok/s（#6017）；服务端 fast path 再 59.8 → 66.6 tok/s（#6027）。
- llama.cpp 侧 HF 实测 `--spec-type draft-mtp`、3 draft token → 约 +22%。
- **已知短板**：长提示 prefill 慢（48k 提示 TTFT ≈ 39s，M3 Ultra）。
- 本机是 M5 Pro（内存带宽显著低于 M3 Ultra），上述数值**只能作上界参考**，
  本机 decode 需实测（MoE decode 只读激活专家，带宽压力小于稠密模型，但 QSA/MTP verify 仍有开销）。

## 六、阻塞项与风险

1. **本机 llama-server 太旧**：0.3.0（2026-05-31）无 Qwen4；**homebrew stable 1.1.0 也救不了**
   ——其 formula 指向 2026-11-26 的上游提交，早于 #33626（12-03 合并）。
   可行替代：直接取上游 release 资产 `llama-b13004-bin-macos-arm64.tar.gz`（17.1MB），
   或从源码构建（v1.1.1 / b13004）。
2. **rapid-mlx 需升版**：1.0.2 → 1.1.4。本仓库把 1.0.2 作为主档/aux 统一版本（AGENTS.md §4.1），
   升版要同步 `manage.sh` 与 `tools/engines.sh` 的 `_resolve_rapid_mlx_bin()`（DEF-211 参数对齐纪律）。
   好消息：1.1.4 的依赖约束与本机现装一致（`mlx-lm>=0.31.3,<0.32`、`mlx-vlm==0.7.2`、`mlx>=0.32.1,<0.33`、py≥3.12），
   无需连带升级 MLX 栈。
3. **48GB 处于下限**：官方措辞是"at least 48 GB"。必须先量内存高水位再定档位。
4. **PLE 是真正的成本项**：20.5B n-gram 表占 4-bit 权重的近 1/3，且不参与计算——降位宽收益有限，**落 SSD 才是正解**。
5. **长上下文 prefill 慢**：与本仓库 ctx_recall / epoch 触发策略的交互需实测（48k TTFT 39s 量级）。
6. **换模必跑验收**（AGENTS.md §4.2）：`capability_audit.py` + promptfoo + `--unit/--signature/--snapshot`；
   tool calling 与 reasoning 分离要按本仓库口径复验，不能直接采信上游声明。
7. **rapid-mlx 侧当前仅文本**（上游：image input 不支持），本仓库代理链路不依赖视觉，暂不构成阻塞。

## 七、建议路径（分阶段，每阶段有可判定的门）

**Phase 0 — 冒烟（不动生产栈）**
1. 新建独立 venv `.venv-rapidmlx-1140`（保留 1002 便于回滚），装 rapid-mlx 1.1.4。
2. `rapid-mlx serve qwen4-35b`（8K ctx，文本）→ 判据：能出字、tool call 正常、reasoning 与正文分离、
   内存高水位 < 40GB、decode 吞吐记录在案。

**Phase 1 — 内存腾挪**
3. 构建 PLE sidecar 并启用 SSD offload → 复测内存高水位与 prefill（SSD 随机读对 prefill 的影响需实测）。
4. 若高水位仍 > 42GB：降级到 text-only 包，或切 GGUF Q2_K / llama.cpp b13004 路线。

**Phase 2 — 接入本仓库**
5. 新增 `configs/qwen4-35b-a3b-rapidmlx.conf`（`LLAMA_BACKEND=rapid-mlx`）+ `proxy_config.py` 的
   `CONFIG_REGISTRY` 登记 + `manage.sh`/`tools/engines.sh` 版本解析同步。
6. 跑 `capability_audit.py`（必须 exit 0 才准开批）、`test/run_tests.sh --all`（unit + signature + snapshot + promptfoo）。
7. 同步 `AGENTS.md` / `CLAUDE.md` / `docs/06-reference-metrics/config-parameters-guide-20261017.md`
   （rapid-mlx 版本口径 1.0.2 → 1.1.4）。

**Phase 3 — 备选/并行考察**
8. llama.cpp b13004 + GGUF Q4_K_M + `--spec-type draft-mtp`（mtp-Qwen4-35B-A3B-Q4_0.gguf）作为对照基线，
   量化 Metal 路径与 MLX 路径的 decode 差异与工具调用一致性。
9. 关注 Qwen4 27B 稠密版（上游 PR iamwavecut#400 提到 dense Qwen4）：若发布，16GB 级权重对 48GB 机器友好得多。

---

### 附：本次调研的证据获取方式

- HF 官方：`hf-mirror.com`（`HF_ENDPOINT` 已配置）读 `config.json` / `model.safetensors.index.json` / API blob 体积。
- GGUF 元数据：下载 `Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf`（10MB 元数据分片）直接解析 KV，
  实测 `general.architecture = qwen4exp`。
- llama.cpp：`v1.1.1` 源码 tarball 本地 grep（`src/models/qwen4exp.cpp` 存在 MTP 图）+
  GitHub Releases API 取发布说明与 macOS 资产清单。
- rapid-mlx：PyPI 版本时间线 + GitHub Releases v1.1.4 正文；本机 `.venv-rapidmlx-1002` 源码核对
  （`models/qwen4_exp.py`、`qwen4_exp_cache.py`、`kernels/qwen4_fused_gdn_decode.py`、
  `spec_decode/mtp/qwen4_exp_inject.py`、`models/qwen4_ple_build.py` / `qwen4_ple_nvme.py`）。
- 本机引擎：`strings`/`--version`/`--help` 逐个核对（llama-server、splash、kapitsa、dflash-mlx）。

## 八、部署方案 A：unsloth UD-Q4_K_M + llama.cpp（Metal）

> 引擎唯一解 = **llama.cpp `llama-server`**，版本必须 **≥ v1.1.1**（含 PR #33626 `model: qwen4`，
> 2026-12-03 合并）。本机 `llama-server` 是 0.3.0（2026-05-31 构建）→ **不支持**；
> homebrew stable 1.1.0 指向 2026-11-26 的上游提交 → **也不支持**。
> 排除项：kapitsa 0.2.28 / splash 1.5.0 / dflash-mlx 0.1.8 均不识别 `qwen4_moe`（已实测）；
> MLX 路线是另一套 safetensors 格式，与 GGUF 不通用；Ollama / LM Studio 自带 llama.cpp 版本不可控，
> 且本仓库要接 :8081 的 OpenAI 协议 + 并发闸门 + Admin API。

### 8.1 三步

**① 拿二进制**（二选一）

```bash
# A) 上游 release 资产（最快，17.1MB）
curl -L -o /tmp/llama-b13004.tar.gz \
  https://github.com/ggml-org/llama.cpp/releases/download/b13004/llama-b13004-bin-macos-arm64.tar.gz
tar xzf /tmp/llama-b13004.tar.gz -C tools/bin/   # 仓库已有 tools/bin/llama-server-eg2 先例

# B) 源码构建（可控）
git clone --depth 1 -b b13004 https://github.com/ggml-org/llama.cpp
cmake -S llama.cpp -B llama.cpp/build -DGGML_METAL=ON -DBUILD_SHARED_LIBS=OFF -DLLAMA_CURL=OFF
cmake --build llama.cpp/build -j --target llama-server
```

**② 拉权重**（35.18GB，两片；第 2 片即 engram 表）

```bash
hf download unsloth/Qwen4-35B-A3B-GGUF --include "UD-Q4_K_M/*" \
  --local-dir models/Qwen4-35B-A3B-GGUF
# 或让 llama-server 自己下：-hf unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M
```

**③ 启动**

```bash
tools/bin/llama-server-b13004 \
  -m models/Qwen4-35B-A3B-GGUF/UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf \
  --host 127.0.0.1 --port 8081 -ngl 99 \
  -c 131072 --cache-type-k q8_0 --cache-type-v q8_0 \
  --load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU \
  --spec-type draft-mtp --spec-draft-n-max 2 \
  --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0.0
```

### 8.2 旗标逐条依据（均已在 v1.1.1 源码核实）

| 旗标 | 作用 | 源码依据 |
|---|---|---|
| `--load-mode mmap --lazy-mode on` | **engram（11.5GB）按需从 SSD 读行**，RAM 常驻降至 ~23.7GB | `common/arg.cpp:2697`（lazy mode = on-demand reading of per-layer embeddings；`auto` 默认已对 >4GiB 张量开启） |
| `-ot per_layer_token_embd=CPU` | engram 张量强制 CPU 侧 | `src/llama-arch.cpp:776` `LLM_TENSOR_PER_LAYER_TOKEN_EMBD = "per_layer_token_embd"`；`src/llama-model-loader.cpp:648` 识别单张量 `per_layer_token_embd.weight` 为 engram 分片 |
| `--spec-type draft-mtp --spec-draft-n-max 2` | **MTP head 已内嵌在每个 Qwen4 GGUF**，不需要 `-md`、不需要单独 mtp 文件 | unsloth 官方文档；`src/models/qwen4exp.cpp` 含 MTP 图（`LLM_GRAPH_TYPE_DECODER_MTP`）；unsloth 实测 MTP 1.3x，accept@1=0.89 / @2=0.68 / @3=0.48，depth 3-4 反而更慢 |
| `-c 131072` + `--cache-type-k/v q8_0` | KV 换算：10 个 full-attn 层 × 2 KV 头 × (256+256) ≈ 20KB/token，加 indexer ~10KB/token → 128K 约 4GB f16 / 2GB q8_0；GDN state 30 层 ≈ 30MB/序列（与 ctx 无关） | GGUF 头实测 `qwen4exp.block_count=40` / `head_count_kv=2` / `key_length=value_length=256` / `indexer.top_k=2048` |
| `--temp 1.0 --top-p 0.95 --top-k 20` | thinking 模式官方采样 | Qwen 官方建议（non-thinking：temp 0.7 / top_p 0.8 / presence_penalty 1.5） |
| `--reasoning off` | 切非思考模式 | `common/arg.cpp:3773` |
| `--ple <file>` | **换 engram 精度**：`engram/` 目录有 IQ4_NL 11.52GB（默认）/ Q5_1 15.36GB / Q8_0 21.76GB / BF16 40.96GB；Q8_0 使 mean KLD 再降约 6%，BF16 相对 Q8_0 无增益 | `common/arg.cpp:3052`（`--ple` 是 `--shard` 的别名，可给多次、可跨盘） |

### 8.3 内存账（本机 M5 Pro 48GB）

| 项 | 体积 |
|---|---|
| MoE + embedding + MTP head 常驻 | ≈23.7 GB（`UD-Q4_K_M` 第 1 片 23.66GB） |
| engram（第 2 片） | 11.5 GB **留 SSD**，不常驻 |
| KV cache（128K, q8_0） | ≈2 GB |
| **峰值** | **≈26 GB** → 余 ~16 GB 给 macOS + IDE + 多 agent 会话 |

对照 MLX 路线（rapid-mlx 1.1.4）常驻 ~32GB 且无 engram 外置机制 → **GGUF 路线是本机内存账最优**。

### 8.4 质量数据（unsloth 官方实测，可直接引用）

| 指标 | UD-Q4_K_M | UD-IQ4_XS | UD-Q8_K_XL（参考） |
|---|---|---|---|
| 综合准确率 | 94.4%（BF16 95.3%） | **95.2%** | 94.8% |
| Top-1 agreement | 93.20% | 91.83% | 95.49% |
| Mean KLD | **0.0387** | 0.0532 | 0.0171 |
| PPL vs BF16 | +3.59% | +3.83% | — |
| Tool calling（BFCL v3 AST） | — | 0.868 | 0.870 |
| 长上下文 RULER（128K） | 0.98–1.00 | 1.000 | 1.000 |

- 4bit 档 tool calling 与 8bit 参考基本无差；**唯一明显掉档是 UD-IQ1_S**（准确率 −5.8、tool calling −5.2、128K 0.983）→ 不要选。
- 官方基准：Terminal-Bench 4.1 **21.2** / DeepSWE v1.1 **61.8**（对比 Qwen3.8-Flash-Next 24.2 / 58.7）。

**档位建议**：48GB 机器首选 **UD-IQ4_XS**（32.0GB 下载 / 20.5GB RAM，准确率 95.2% 反而更高）；
若要最高保真度用 **UD-Q4_K_M**（35.2GB / 23.7GB，KLD 0.0387 最好）；想更宽松用 UD-Q2_K_XL（27.7GB / 16.2GB，94.8%）。

### 8.5 接入本仓库

1. 新增 `configs/qwen4-35b-a3b-llamacpp.conf`：`LLAMA_BACKEND=llama-server`、
   `LLAMA_SERVER_BIN=<repo>/tools/bin/llama-server-b13004`（参照 `configs/embedgemma2.conf` 的
   `LLAMA_SERVER_BIN` 覆盖先例，**不升级 brew 版**，避免冲掉现有 `llama-server-mtp`）、
   `LLAMA_HOST=127.0.0.1` / `LLAMA_PORT=8081`、模型路径、`PROXY_MAX_CONCURRENT=1`（48GB 单流优先）。
2. `proxy_config.py` 的 `CONFIG_REGISTRY` 登记该配置。
3. 换模必跑（AGENTS.md §4.2 / §9）：`capability_audit.py`（must-have ABSENT 时响亮退出，**不得开批**）
   → `test/run_tests.sh --all`（unit + signature + snapshot + promptfoo）。
4. 同步 `AGENTS.md` / `CLAUDE.md` / `config-parameters-guide-20261017.md` 的引擎版本口径。

### 8.6 三个必须实测的风险点

1. **chat template 可能裁掉 tool_result**：GGUF 内嵌 `tokenizer.chat_template`，模板注释明写
   "Qwen4 Jinja chat template for compatibility only. Deliberate omissions: - tool-res…" →
   **tool_result 渲染被裁剪**。本仓库代理要把 tool_result 回灌模型，这是 Claude Code 多轮工具调用的成败点。
   备选：从官方 `tokenizer-compat/` 取完整模板，用 `--chat-template` 覆盖；或改用 mmproj 之外的自定义模板。
2. **reasoning 解析**：Qwen4 是 hybrid thinking（effort 四档 xhigh/high/low/off），代理当前用 qwen3 reasoning
   解析器，需确认能正确分离 reasoning 与正文。
3. **长提示 prefill 慢**：上游 48k 提示 TTFT ≈39s（M3 Ultra）；`--flash-attn on` 与 QSA 的交互需实测。
   解码参考：unsloth 在 Mac M5 Max（128GB）无草稿 91.2 tok/s、MTP depth1 118.5 tok/s；
   本机 M5 Pro 带宽更低，**必须实测**（MoE decode 只读激活专家，带宽压力小于稠密模型）。
