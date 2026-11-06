# A/B：OptiQ(Splash) vs Ornith-1.5-35B-A3B(rapid-mlx) — 10 实例实测（2026-11-06/07）

> 目的：用户要求"把 ornith-35b-a3b 改成可当主力(8081) + 跑 10 实例 A/B"。
> 结论先行：**Ornith-35B-A3B（官方 MLX-4bit + rapid-mlx）不适合当 agentic 主力** ——
> 每轮延迟是现役 35B 的 **~8 倍**，补丁产出都正常，但批跑经济性崩了。原因不在 decode
> （105.9 tok/s 够快），而在 **prefill + prefix cache 效率**；且历史上该靶用的是
> **oQ4e-fixed-mtp（带 MTP 投机解码）** 而非本仓这套 MLX-4bit。

## 一、做了什么

| 项 | 内容 |
|---|---|
| conf 改造 | `configs/ornith-35b-a3b.conf`：8084(aux) → **8081(主力)**；加 `--served-model-name ornith-ai/Ornith-1.5-35B-A3B-MLX-4bit`（引擎默认报路径做 id，靶/代理按规范 id 断言，不设会 identity 不匹配） |
| 新靶 | swe-eval `config/targets.yaml` 加 `llama-defender-ornith35`（expected_model=ornith-ai/…，`X-Proxy-Route-To: local`） |
| 编排 | `tools/ab_local_engines.sh`：单臂串行（48GB 只容一个 35B 级引擎）→ switch conf → stop/start → reload → 校验 `/v1/models` 身份 → 跑 10 实例；跑完自动切回生产 |
| 实例 | `tasks.json` 前 10 条（全 ansible；`tasks_public.json` 无 test_patch，harness 直接拒跑） |
| 轮次 | A 臂 max-turns **25**；B 臂 max-turns **10**（首轮 25 轮跑 17 分钟未完，缩到 10 轮以求可完成） |

踩坑（都已修）：macOS bash 3.2 **无 mapfile**；**无 timeout/gtimeout**（改用 harness 的
`SWE_RUN_TIMEOUT_MIN`）；`tasks_public.json` 缺 test_patch；`--served-model-name` 缺失导致身份不符。

## 二、结果（同一台 M5 Pro，经代理 :4000，`X-Proxy-Route-To: local`）

| 指标 | OptiQ（Splash） | Ornith-35B-A3B（rapid-mlx） | 倍差 |
|---|---|---|---|
| 实例/补丁 | 10 / **10** | 10 / **10** | 持平 |
| 平均轮次 | 22.0 | 6.4 | — |
| 平均 api 时间 | 115s（中位 120s） | **325s**（中位 252s） | 2.8× |
| **每轮 api 时间** | **5.4s**（中位 5.7s） | **103.8s**（中位 44.3s） | **7.7×（中位）** |
| 输出 token | 8,495 | 1,153 | — |
| 前缀缓存命中 | **92.3%** | 76.9% | −15pp |

单实例极端值：Ornith 有两条 **684s / 691s**（≈11 分钟）——都是 60–90K 字符 prompt 的冷 prefill；
OptiQ 最长 173s。同轮次下 Ornith 的 token 产出也低（1,153 vs 8,495，但轮次预算不同，
不宜直接比；**每轮延迟是可比的**）。

## 三、判读

1. **瓶颈是 prefill 与 prefix cache，不是 decode**：decode 实测 105.9 tok/s 只比现役
   131–170 低 ~20%；但 agentic 循环每轮都要重读 60–90K 字符上下文 ⇒ 命中率（77% vs 92%）
   与 prefill 吞吐（Splash ~1100–2100 tok/s vs rapid-mlx hybrid 路径）决定了 8 倍差距。
2. **官方 SWE-V 79.0 / TB2.1 68.5 的分数不假，但那是 SGLang/高端 GPU + 可能带 MTP 的口径**；
   本机 rapid-mlx 的 hybrid GDN 路径**被门控关闭投机解码**（AGENTS.md 已记），
   等于放弃了它最快的部分。
3. **真正该试的变体**：`pyros-vault/Ornith-1.5-35B-A3B-oQ4e-fixed-mtp`（20.15 GiB，18 文件）
   —— 这正是 2026-08-26 时 A/B 靶 `llama-defender-38` 的 `expected_model`，
   **oQ4e 混合精度 + MTP 投机解码**。若要以它当主力，应换这个包而不是官方 MLX-4bit。
4. **质量（resolved）本轮未测**：需要 `scripts/evaluate.py` 跑测试补丁。但吞吐差距已达
   7.7×，对批跑经济性已足够判定；若要定论质量，建议在 oQ4e-mtp 包上补一轮 evaluate。

## 四、产物

- 汇总：`logs/ab/20261106-234706/summary.txt`、`arm-optiq.log`、`arm-ornith.log`
- run 记录：`~/APP/swe-eval/results/runs.jsonl`（arm 字段 optiq / null；target 区分两臂）
- 脚本：`tools/ab_local_engines.sh`（可复用：`tools/ab_local_engines.sh [both|optiq|ornith]`，
  环境变量 `AB_MAX_TURNS` / `AB_INSTANCES` / `AB_PER_INSTANCE_MIN` 调节预算）
- 提交：`c9f245a`

---

## 五、V2 复测：oQ4e-fixed-mtp 包（`pyros-vault/Ornith-1.5-35B-A3B-oQ4e-fixed-mtp`）

按上文第 3 条建议下载了该包（**20.15 GiB / 19.9 分钟 / 17.2 MB/s**）并验证 MTP 能否救回来。

### 结论：**MTP 在本机不可启用**（平台级拒绝，与模型包无关）

该包确实带 MTP 头（`config.json` 里有 `language_model.mtp.layers.0.*`，40 层主干 + 1 层 MTP），
但 rapid-mlx **两个构建都拒绝为这个 family 注入**：

| 构建 | 结果 |
|---|---|
| homebrew **0.12.12**（`manage.sh` 实际解析到的那个） | `[MTP-vendored] dispatch_mtp_inject returned False for model_type='qwen3_5_moe'` → `RuntimeError: MTP speculative-config was set but the family MTP injector rejected the model` → **startup failed** |
| `.venv-rapidmlx-0143` **0.14.3** | 同样的 `family MTP injector rejected the model` → startup failed |

⇒ 与 AGENTS.md「hybrid 骨干被 rapid-mlx 门控关闭投机解码」一致。**MTP 假设被证伪**，
不是"换包就能快"，而是 runtime 层面这条路本机走不通。

### oQ4e 包（不开 MTP）的实测

| 指标 | oQ4e（0.14.3） | 官方 MLX-4bit（对照） |
|---|---|---|
| decode（1,644 tok 长输出） | **90.2 tok/s** | 105.9 tok/s |
| prefill（18,018 tok，~70K 字符） | **~2,070 tok/s**（8.7s） | 未单测；agentic 实测每轮中位 44.3s |

decode 变慢是预期的——oQ4e 把大量层放在 8-bit（config 里 visible 的 `bits: 8`），
权重更大 ⇒ 带宽受限的 decode 更慢；换来的是质量（混合精度的初衷）。
**prefill 本身不慢（~2,070 tok/s，与 Splash 同档）** ⇒ 进一步佐证 V1 的判读：
7.7× 的每轮差距来自 **prefix cache 命中率（77% vs 92%）+ Splash 的 DFlash2 投机解码**，
不是 raw prefill 吞吐。

### 顺带发现（配置漂移）

`manage.sh` 起主引擎时解析到的是 **homebrew 的 rapid-mlx 0.12.12**
（`/opt/homebrew/Cellar/rapid-mlx/0.12.12`），而 `tools/engines.sh`（修过路径解析后）用的是
**`.venv-rapidmlx-0143` 的 0.14.3** ⇒ **主/辅引擎跑在两个不同版本的 rapid-mlx 上**。
这会让"同一个 conf 在主档与 aux 档行为不同"，建议后续统一（把主档也指向 venv，或反过来）。

### 产物

- conf：`configs/ornith-35b-a3b-oq4e-mtp.conf`（**默认不开 MTP**，注释里记了根因与两个构建的报错）
- 权重：`~/models/.partial/ornith-35b-a3b-oq4e-mtp`（20.15 GiB，可删）
- 生产已恢复（splash OptiQ / proxy 200 / :8084 已释放）
