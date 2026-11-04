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
