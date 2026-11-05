# 27B 降思考微调评估（ThinkingCap 3.8 / Swift 1.5）——2026-11-05

> **结论**：两臂**均不采纳**。ThinkingCap DWQ 的导出在两台引擎上都残废（Splash 加载失败 / Kapitsa 输出不可解析）；Swift 1.5 的可用格式在本环境无法落地（Splash 不支持 compressed-tensors int4-g128；MLX-5bit/GGUF 在 ModelScope 缺失、HF 不可达）。
> 附带产出：**官方 Qwen3.8-27B-4bit 在 Splash 1.5.0 上的基线 = 质量门 95.2% / decode 36.1 tok/s（热）**——27B 档的生产可用参考。

## 一、四门与预注册判据

| 门 | 判据 |
|---|---|
| ① 加载兼容 | Splash 1.5.0（或退路引擎）可加载并正常产出 |
| ② 质量 | 质量门 v3 ≥ 93.5%（27B 官方基线 95.2%） |
| ③ 思考降幅 | 同探针思考 chars 降 ≥30% |
| ④ decode | 对比官方 27B（Splash 36 tok/s / Kapitsa 23 tok/s） |

**规则**：②不达标 → 直接放弃（③④不再测）。

## 二、实测结果

| 模型 | ① 加载 | ② 质量门 | 判定 |
|------|--------|----------|------|
| **官方 Qwen3.8-27B-4bit**（基线） | ✅ Splash 1.5.0，18s 就绪，64K ctx | **PASS 59/62 = 95.2%**（all 类过线，summary 7/7） | 基线（decode **36.1 tok/s** 热） |
| **ThinkingCap 3.8 MLX-4bit-DWQ**（22.6GB） | ❌ Splash：`non-finite GDN decay`（DWQ 混合量化破坏 GDN 衰减参数） | Kapitsa 可服务（MTP depth 4 + KFlash 激活），但**输出全空**：4096 tokens 全消耗、content/reasoning 均 0 chars（finish=length）→ 1/62 | ❌ **导出缺陷**，两引擎双杀 |
| **Swift 1.5 INT4**（19.6GB） | ❌ Splash：`quantization_config ... pack-quantized int4 group 128`——仅接受 NVFP4/FP8 的 compressed-tensors | 未测 | ❌ **格式不支持**（MLX-5bit 在 ModelScope 无、HF 不可达；GGUF 仓为空壳） |

## 三、关键经验（模型准入清单）

1. **先验量化格式，再下 20GB**：Splash 1.5.0 可加载 = MLX affine（4/5/6/8bit）或 GGUF；compressed-tensors 仅 NVFP4/FP8。`compressed-tensors int4-group-128`（vLLM 生态常见）**不可用**。
2. **DWQ（混合 4/8-bit）导出需先做 1 分钟冒烟**：两个引擎均异常 → 优先怀疑导出本身（GDN 衰减参数被量化破坏 / think 通道未落地），而不是引擎。
3. **思考型微调必须验证「开关可关」**：ThinkingCap 即便在 Kapitsa 上也没有可用输出通道；质量门 768 预算对这种模型天然不友好——先跑一次 4096 预算探针看 content/reasoning 分布。
4. 官方 27B 在 Splash 1.5.0 上是**质量最高档（95.2%）**但吞吐仅 36 tok/s —— 适合质量优先的离线任务，不适合吞吐主力。

## 四、产物与现场

- 权重：`~/models/thinkingcap-27b-dwq`（22.6GB）、`~/models/swift-27b-int4`（19.6GB）——按需保留/清理
- 生产已恢复：splash 1.5.0 + `splash-qwen36-35b-optiq.conf`（:8081 healthy，proxy 200，embedgemma2 8083 在跑）
- 队列：`thinkingcap-swift-27b-1104` 完成（不采纳）；下一项 `clover-eval-1101`（块扩散，需 kapitsa 0.2.25 + ~20GB 下载）

## 五、oMLX 运行时评估（2026-11-06）

背景：社区 M5 Pro 报告 oQ4e-mtp + oMLX 达 76.2 tok/s（88K ctx），远高于 Splash 同权重的 33 tok/s。验证该路径是否可复现。

- **安装**：oMLX 0.7.4.dev1 wheel（GitHub Releases，41MB，**含预编译自定义内核**）装入独立 venv（Python 3.12）；`native_kernel_status` 四项（attention/lowbit/quant_matmul/sparse_index）全 available。本机无完整 Xcode，走 wheel 而非源码编译。
- **服务**：`omlx serve --model-dir ~/models/qwen38-27b-oq4e-mtp --port 8086`（模型识别为 `qwen38-27b-oq4e-mtp`，262K ctx）。
- **MTP 已激活**（日志实证）：`MTP path activated`（model has mtp_forward），`MTP finish=length tokens=64 cycles=31 tok/cycle=2.06 accept=26/48 (54.2%)`。
- **实测 decode（1024 tok 稳态，两跑一致）**：**26.1 tok/s**（430/436 tok ÷ 16.5-16.7s）；8K prompt 冷 prefill 场景 5.8 tok/s（4256 prompt）。
- **调参尝试**：默认 memory-guard（ceiling 31.8GB）→ `--memory-guard-gb 40` 复测仍 **26.1**（非内存节流瓶颈；瓶颈是 MTP patch 的周期率 ≈12.7 cycles/s）。
- **结论**：**oMLX 路线否掉**。同权重下 Splash 36.0 vs oMLX 26.1；社区 76.2 未能复现（推测为 64GB 机/不同测量口径）。27B 本地最优解维持 **Splash 1.5.0 + mlx-community 4bit**（36 tok/s / prefill 528-800 / 门 95.2%）。

产物：`~/models/qwen38-27b-oq4e-mtp`（16GB，可清理）；`/tmp/opencode/omlx-venv`（可清理）。

## 六、oMLX 调优实测（2026-11-06）

在 §五 基础上做一轮定向调优，验证「加深 MTP + ANE prefill + 4-bit KV」能否突破 26.1 tok/s。

| 调优项 | 设置 | 生效证据 |
|---|---|---|
| MTP 深度 | `mtp_fixed_depth=3` | `depth[d1=104/158, d2=52/104, d3=27/52]`，accept 58.3–70.1%，tok/cycle **2.17**（512tok）/ **2.72**（8K prompt），未调时 2.06 |
| ANE prefill | `qwen35_ane_prefill_enabled=true` | 8K prompt prefill ~4–5s |
| KV 量化 | `turboquant_kv_enabled=true` | 15/64 层转 4-bit KV |

- **实测 decode：23.7（512 tok）/ 23.8（1024 tok）tok/s**；8K prompt + 128 tok = 14.2 tok/s。（首跑 3.7 为 JIT 冷启，不计。）
- **调优后反而低于未调优的 26.1**：turboquant 转换与 ANE 路径在 backbone 上引入额外开销，而 MTP 加深只把 tok/cycle 从 2.06 提到 2.17——**backbone 周期率才是瓶颈**。
- **瓶颈定量**：单轮 backbone=13.9s / 总 14.4s，MTP 开销仅 86ms → 再加深 MTP 收益必然趋零。
- **结论**：oMLX 调优天花板 ≈24–26 tok/s，**低于 Splash 36.0**；社区 76.2 在本机不可复现。oMLX 路线彻底否掉，配置已回滚（备份 `~/.omlx/model_settings.json.bak-*`）。

**27B 本地部署最终结论**：Splash 1.5.0 + `mlx-community/Qwen3.8-27B-4bit`（int8 KV、ANE 默认、30G 上限、256K ctx、persistent-cache 16G/512M、idle 120m）——36 tok/s / prefill 528–800 / 质量门 95.2%；定位质量档，日常 agent 仍用 35B-MoE（131–170 tok/s）。

## 七、社区 76.2 tok/s 配置复现尝试（2026-11-06）

社区数字出处：Reddit r/LocalLLM《Qwen3.8-27B local inference on an M5 Pro (64 GB)》（2 天前）——
`Splash 1.5.0 | Jundot oQ4e + DFlash2 | ctx 88,535 | prefill 225.51s (392.6 tok/s) | decode 76.2 tok/s | output 2,048`。

按同一组合在本机（M5 Pro **48GB / 16 核**）复跑：

| 项 | 社区（64GB） | 本机（48GB/16 核） |
|---|---|---|
| 引擎/权重/草稿 | Splash 1.5.0 + oQ4e + DFlash2 | 同（权重 16GB + 草稿 3.85GB 均为本地资产） |
| decode | **76.2 tok/s** | **29.7 / 32.3 / 33.9**（256/512/1024 tok） |
| 草稿接受率 | 未公布 | **24.1%**（drafted 4368 / accepted 1053） |
| prefill | 392.6 tok/s | **530 tok/s**（9.4K prompt；优于社区口径） |

结论：
1. 草稿确实生效（计数可证），但 24.1% 接受率使投机增益≈0（无草稿同权重 33.1，接草稿 33.9）；
2. **prefill 反而优于社区**（530 vs 392.6）→ 差异不在 prefill 口径/机器降频；
3. decode 差 2.2× 无法用「48GB vs 64GB / 16 核 vs 20 核」完全解释，社区数字疑含更优 kernel 版本或测量口径差异（如 token 计数含草稿接受批量）；
4. **本机 27B 上限维持 Splash + mlx-community 4bit = 36.0 tok/s / prefill 528-800 / 质量门 95.2%**；oQ4e 与 oMLX 路线均无优势。

配置/产物：oQ4e 16GB 与 DFlash2 3.85GB 保留在盘备查；生产已恢复（splash 1.5.0 + 35B OptiQ）。
