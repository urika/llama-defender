# Clover-35B-A3B 接入准备（队列项 clover-eval-1101，2026-11-05）

> 状态：**①已完（引擎升级 + 35B 基线复测）②已完（conf + 评估脚本）③进行中（权重下载受网络带宽限制）**。

## 一、结论速览

| 项 | 状态 | 证据 |
|---|------|------|
| Kapitsa 升级 | ✅ 0.2.24 → **0.2.28**（brew；比计划的 0.2.25/0.2.26 更新） | `kapitsa --version` = 0.2.28 (bcfc692) |
| 35B 基线复测（不回归） | ✅ **145.3–153.8 tok/s**，文档基线 148–150 | kapitsa 自计时行：`2,912 tokens in 20,037 ms (145.3 tok/s), KFlash (DFlash2)`；`3,000 tokens in 19,502 ms (153.8 tok/s)` |
| Clover conf | ✅ 新增 `configs/kapitsa-clover-35b-a3b.conf` | `manage.sh list` 可见；`config-lint` 通过 |
| 四门评估脚本 | ✅ 新增 `tools/clover_eval_gates.sh`（bash-script-validator 全绿） | 门①冒烟 / 门②质量门 v3 / 门③思考分布 / 门④decode |
| 权重下载 | ⏸️ **已暂停**（网络不达标）：HF 镜像 → 美西 CDN 仅 1–6 MB/s（8 workers 一度 0），19.53GB 需数小时 | 部分下载 **3.0GB** 已迁到持久路径 `~/models/.partial/clover-35b-a3b-4bit`（含 4 个 `.incomplete` 分片，**可续传**）；恢复网络后重跑同一条命令即可续传，见下 §六 |

## 二、35B 基线复测（kapitsa 0.2.28，回归门）

`kapitsa-qwen36-35b-4bit.conf`（35B MTP+KFlash 档）在 0.2.28 上：

| 口径 | 实测 | 文档基线 | 判定 |
|---|---|---|---|
| decode（引擎自计时） | **145.3 / 153.8 tok/s** | 148–150 tok/s | ✅ 不回归 |
| decode（端点侧折算） | 152.4 / 161.9 tok/s | — | ✅ |
| draft | KFlash (DFlash2) 生效，2.32–2.42 tok/cycle | — | ✅ |
| 0.2.28 新特性可见 | `NI_QMT`（dense prefill GEMM）、`NI_PF_GROUPED`（grouped encoder prefill） | — | ✅ |

> ⚠️ 后续若 35B 档有任何数字回退，先查是否与 kapitsa 升级有关（本笔已复测通过）。

## 三、Clover 接入要点（调研结论）

- **Clover-35B-A3B-Preview** = DiffuSpace 的**块扩散** LM，由 Qwen3.6-35B-A3B 改造：35B/3B 激活、40 层、256 路由专家 top-8 + 1 shared、纯文本、**128K ctx**。
- **能适配的引擎**：**kapitsa ≥ 0.2.25 官方支持**（`kapitsa serve --model clover`；0.2.25 release note 首现 Clover 条目）。上游另有 SGLang（块扩散+自投机，仅 CUDA）与 llama.cpp 实现（**仅自投机，后端代码尚未进上游仓**）。**本仓无 diffusion 支持** ⇒ Apple Silicon 上只有 kapitsa 一条路。
- **权重来源**：目录包 `kapitsaprime/Clover-35B-A3B-Preview-MLX-4bit`（19.53GB，自带 35B 的 `dflash2/` 草稿器）；本地自转则需 69GB bf16 源仓 + kapitsa 的 `tools/convert_clover.py`。
- **解码模式**（环境变量）：`NI_CLOVER_DECODE` = `auto`(默认, 用 35B 草稿+KFlash 树验证) / `dflash` / `spec`(自投机) / `diffusion`(32 位置/块)；`NI_CLOVER_ACCEPT` = 阈值规则（默认 `min(1.0, 0.6×exp(-entropy))`）或 `exact`。
- **官方基线**（M5 Max）：prefill 4,688@1K→1,894@128K；decode 294@1K→181@128K（headline 319 tok/s）。
- **本机约束**：48GB 机器装得下（权重 19.5–20.6 + 草稿 1.0 + KV ≈ 24GB），但**与 splash 35B 互斥**（同端口 8081）。

## 四、下载瓶颈与对策（2026-11-05 实测）

| 路径 | 实测速率 | 结论 |
|---|---|---|
| HF 镜像 → 美西 CDN（`us.aws.cdn.hf.co`，直连 302 后超时） | 1–6 MB/s（8 workers 也一度 0） | 19.53GB ≈ 1–5 小时 |
| ModelScope 原仓（64.6GB bf16） | 单连接 6.4 MB/s / 4 并发合计 ~2 MB/s | 不划算（还要 69GB + 转换） |
| ModelScope GGUF（`AtomicChat/...-GGUF`，13–26GB） | 同上 | **不可行**：kapitsa 的 import 不支持扩散架构 |
| `hf_transfer`（Rust 分块下载器） | 装上了但该仓走 Xet，**反而卡死 0 MB/s** | 已弃用 |

⇒ 结论：这是**网络环境问题，非配置问题**。权重落地后：
```bash
tools/clover_eval_gates.sh --wait-pack    # 自动：pull --from → 切引擎 → 四门 → 切回生产
```

## 五、遗留

- 权重下载完成后跑四门，判据沿用 11-05 文档：①可加载且非空输出 ②质量门 overall≥0.75 且 unanswerable=1.0 ③4096 预算下 content/reasoning 分布 ④decode 对标 35B。
- `~/models/thinkingcap-27b-dwq`(22G) + `swift-27b-int4`(19G) 仍占 41GB（已否决臂），可清理腾空间。
- `configs/splash-qwen36-35b-optiq.conf` 头部仍写 "Splash 1.4.0"，实际已 1.5.0 —— 待订正。

## 六、暂停与恢复（2026-11-05 18:5x 暂停）

**当前状态**：下载与四门 runner **均已停止**（`huggingface-cli download` + `clover_eval_gates.sh --wait-pack` 都已 kill）。
生产栈未受影响：引擎 = `mlx-community/Qwen3.6-35B-A3B-OptiQ-4bit`（Splash 1.5.0）、proxy 200、`memory_pressure=normal`、
`denied_reservations=0`。

**已保住的东西**：

| 项 | 位置 | 说明 |
|---|---|---|
| 部分权重 3.0GB | `~/models/.partial/clover-35b-a3b-4bit` | 4 个 `.incomplete` 分片在 `.cache/huggingface/download/` ⇒ **可续传**，不重下 |
| 草稿器 1.0GB（已完整） | `~/.cache/kapitsa/models/clover-35b-a3b-4bit/dflash2/` | 35B 的 DFlash2 草稿（config.json + LICENSE + model.safetensors），与 35B 包内那份字节一致 |
| conf + 评估脚本 | `configs/kapitsa-clover-35b-a3b.conf`、`tools/clover_eval_gates.sh` | 已提交（`80c9e99` / `b79c00e`） |

**恢复步骤（网络合适时）**：

```bash
cd /Users/jinsongwang/APP/llama.cpp
# ① 续传（断了可重复执行；已下分片不重下）
HF_ENDPOINT=https://hf-mirror.com huggingface-cli download \
  kapitsaprime/Clover-35B-A3B-Preview-MLX-4bit \
  --local-dir ~/models/.partial/clover-35b-a3b-4bit
# ② 等齐后一键跑四门（pull --from → 切引擎 → 门①~④ → 自动切回生产栈）
tools/clover_eval_gates.sh --wait-pack
```

**若网络仍不达标的可选路径**（均已实测）：
- ModelScope 原仓 `Diffuspace/Clover-35B-A3B-Preview`（64.6GB bf16）：单连接 6.4 MB/s、4 并发合计 ~2 MB/s
  ⇒ 不划算（还要 69GB 磁盘 + kapitsa `tools/convert_clover.py` 转换）；
- ModelScope GGUF（`AtomicChat/...-GGUF`，13–26GB）：**不可行** —— kapitsa `import` 不支持扩散架构；
- `hf_transfer`（Rust 分块）：该仓走 Xet ⇒ 反而卡死 0 MB/s。
