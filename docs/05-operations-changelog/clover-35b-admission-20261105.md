# Clover-35B-A3B 接入准备（队列项 clover-eval-1101，2026-11-05）

> 状态：**①已完（引擎升级 + 35B 基线复测）②已完（conf + 评估脚本）③进行中（权重下载受网络带宽限制）**。

## 一、结论速览

| 项 | 状态 | 证据 |
|---|------|------|
| Kapitsa 升级 | ✅ 0.2.24 → **0.2.28**（brew；比计划的 0.2.25/0.2.26 更新） | `kapitsa --version` = 0.2.28 (bcfc692) |
| 35B 基线复测（不回归） | ✅ **145.3–153.8 tok/s**，文档基线 148–150 | kapitsa 自计时行：`2,912 tokens in 20,037 ms (145.3 tok/s), KFlash (DFlash2)`；`3,000 tokens in 19,502 ms (153.8 tok/s)` |
| Clover conf | ✅ 新增 `configs/kapitsa-clover-35b-a3b.conf` | `manage.sh list` 可见；`config-lint` 通过 |
| 四门评估脚本 | ✅ 新增 `tools/clover_eval_gates.sh`（bash-script-validator 全绿） | 门①冒烟 / 门②质量门 v3 / 门③思考分布 / 门④decode |
| 权重下载 | ✅ **完成**（19.53GB / 18.19GiB，17 分钟 @ ~20.7 MB/s） | 用新增的 `tools/dl_parallel_hf.py`（分片并行；单连接被限 2.2MB/s，12 并发叠加到 ~20MB/s）。见 §六 |
| 四门评估 | ✅ **全过**：①冒烟非空 ②质量门 **PASS 57/62 = 91.9%**（7 类全部过线、unanswerable 2/2）③思考分布 content 484 + reasoning 256 chars（非空）④decode **133.5 tok/s**（2.1 tok/cycle） | 见 §七 |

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

## 七、四门实测结果（2026-11-06 20:36，M5 Pro 48GB，kapitsa 0.2.28）

引擎：`kapitsa serve --model clover`（`NI_CLOVER_DECODE=auto` → 35B 的 DFlash2 草稿 + KFlash 树验证），
`--context 131072 --slots 1`。四门由 `tools/clover_eval_gates.sh` 一键跑完（直连 :8081，不经过代理路由）。

### 门① 加载冒烟 ✅
186 completion tokens，输出 61 字中文（关于扩散解码的解释）——**非空且语义正常**。
（对照：ThinkingCap 3.8 DWQ 在 Kapitsa 上"烧掉 4096 token、content/reasoning 均 0 字符"，本模型没有这个症状。）

### 门② 质量门 v3（62 金标 / 7 类）✅ **PASS 57/62 = 91.9%**

| 类别 | 得分 | 通过线 | |
|------|------|--------|---|
| coding | 9/10 = 90.0% | 62.5% | ✓ |
| extraction | 12/13 = 92.3% | 75.0% | ✓ |
| grounding | 8/9 = 88.9% | 66.7% | ✓ |
| refine | 6/6 = 100.0% | 50.0% | ✓ |
| summary | 6/7 = 85.7% | 66.7% | ✓ |
| tagging | 10/10 = 100.0% | 87.5% | ✓ |
| tool_call | 6/7 = 85.7% | 80.0% | ✓ |
| unanswerable（防幻觉红线） | 2/2 = 100% | 100% | ✓ |

**5 个失败用例**（值得记的短板）：
- `TOOL02_create_ticket`：**该发 tool_call 却直接回文本**（"已创建工单…"）⇒ 扩散模型在**工具调用纪律**上偏弱；
- `C07_en_summary`：要点全覆盖（4/4）但 182 字 > 上限 120 ⇒ **长度控制**；
- `D09_numeric`：答 82（应为 83）⇒ 偶发算术；
- `A01_product_announce`（extraction 个别字段）、`COD04_extract_versions`（coding exec 断言）。

### 门③ 思考分布 ✅
4096 预算下：`finish=stop`、438 completion tokens、**content 484 字符 + reasoning 256 字符** ⇒ 内容与思考通道都正常落地。

### 门④ decode ✅ **133.5 tok/s**（kapitsa 自计时：1,385 tokens / 10,364 ms，2.1 tok/cycle；端点侧折算 146.8）

### 横向对照

| 模型 | 质量门 | decode | 说明 |
|---|---|---|---|
| **Clover-35B-A3B**（本次） | **91.9%** | **133.5 tok/s** | 块扩散；128K ctx；权重 18.19GiB |
| Qwen3.6-35B-A3B OptiQ（现役, Splash 1.5.0） | 93.5% | 131–170 tok/s | 生产主力 |
| Qwen3.6-35B-A3B-4bit（kapitsa MTP+KFlash） | 91.9% | 145.3–153.8 tok/s | 速度档 |
| 官方 Qwen3.8-27B（Splash 1.5.0） | 95.2% | 36.1 tok/s | 质量档 |

⇒ **Clover 的质量（91.9%）与 35B-4bit 档持平，decode（133.5）接近 35B 现役档**，且是 128K 上下文的
扩散模型；短板集中在**工具调用纪律**与**长度/算术精度**。是否采纳取决于批跑对 tool_call 的依赖程度
—— 若主力用于 agentic 编码（强依赖 tool_call），当前证据**不足以替换现役 35B**；若用于长文本生成/
摘要类任务，值得一测。

### 现场

- 生产栈已由脚本 trap **自动切回**：`splash-qwen36-35b-optiq` + `Qwen3.6-35B-A3B-OptiQ-4bit`，proxy 200；
- 权重：`~/.cache/kapitsa/models/clover-35b-a3b-4bit`（APFS clone，不额外占空间）+ 下载缓存
  `~/models/.partial/clover-35b-a3b-4bit`（18GB，可删）；
- 报告：`logs/knowledge_gate/gate-20261106-203723.json`；KFlash 预算标定
  `~/.cache/kapitsa/kflash/clover-35b-a3b-4bit-dflash2-b4-Apple_M5_Pro.json`。

---

## 八、队列口径终判（2026-11-12，clover-eval-1101 收口）

> §七 四门用的是门工具内部线（overall≥0.75＋分类线）；本节按**队列生产候选线**终判。
> 执行=s-20261112-clover-eval；引擎 kapitsa 0.2.28＋clover 4bit 包（盘上 19GB 未动）。

| 队列门 | 判据 | 读数 | 判定 |
|---|---|---|---|
| ① 代理 tool_calls＋真实 round-trip | 7/7＋双跳 | **当日新测 PASS**：proxy :4000→:8081(clover) 第一跳合法 `tool_use`（create_ticket，参数正确，stop_reason=tool_use）；第二跳正确消费 `tool_result`→end_turn 汇总 | ✓（优于 §七 内部直连 tool_call 6/7——代理纪律化提示下工具纪律成立） |
| ② 质量门 v3 ≥ 现产 93.5% | 62 条 | **91.9%（57/62）**——当日复跑与 §七（11-06）逐位一致（确定性复现零漂移）；内部线 PASS，**队列线差 1.6pp** | ✗ |
| ③ 32-token 块粒度 TTFT/流式 | — | 未测（②已判死即 moot；注记：11-06 的 decode 133.5 tok/s 系 KFlash 模式，diffusion 模式从未实测） | moot |
| ④ 40K+ 会话缓存/墙钟 | — | 未测（同上 moot） | moot |

**终判：AND 门控下门② FAIL ⇒ Clover 不作生产候选、亦不进批跑吞吐档（队列语义「全过仅作批跑吞吐档」）；现产保持 splash-optiq 不变。**
门①的通过是正面资产：**代理接入面已验证通畅**（含 thinking 块形态），未来模型质量达标即可低成本接入。

运维注记：`manage.sh switch` 只换 conf，**在跑引擎不换**——`start-backend` 幂等跳过在跑进程（本次实证：conf 已是 splash 而进程仍 kapitsa），真切换必须 `stop-backend`→`start-backend`。
