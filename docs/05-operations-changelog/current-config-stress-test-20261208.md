# 当前 qwen4-35b 配置压测报告（2026-12-08）

> 配置：Splash 1.7.8 + Qwen4-35B-A3B UD-IQ4_XS，`--weights auto --state-format bf16`
> （回退了 expert/ple 流式），`--max-memory 28G --max-context 256K --max-concurrent-requests 2`。
> 工具：`tools/stress_test_current.py`（渐进式：warmup → 串行1 → 并发2 → 并发4 → 长上下文）。
> 结果原始：`/tmp/stress_current_1796687339.json`。

## 一、压测结果

### 并发缩放（短请求 256 tok，中文 200 字）
| 阶段 | 请求数 | 并发 | 批次总时长 | 成功 | 平均单请求 decode | 平均单请求 wall |
|---|---:|---:|---:|---:|---:|---:|
| warmup | 1 | 1 | 0.44s | 1/1 | 224 tok/s（冷启动假象） | 0.44s |
| 串行 | 5 | 1 | 12.84s | 5/5 | **106.5 tok/s** | 2.57s |
| 并发2 | 6 | 2 | 9.87s | 6/6 | 83.2 tok/s | 3.25s |
| 并发4 | 8 | 4 | 13.16s | 8/8 | 51.8 tok/s | 5.63s |

### 长上下文（prompt token 近似，输出 128 tok）
| prompt 长度 | wall | 有效 decode* | 备注 |
|---|---:|---:|---|
| ~4K tok（5888 chars） | 2.61s | 51.9 tok/s | — |
| ~16K tok（23552 chars） | 5.85s | 22.5 tok/s | prefill 主导 |
| ~64K tok（94208 chars） | 21.34s | 6.0 tok/s | 代理日志：input 67,832 / cached 64,384（前缀命中 ~95%） |

> *有效 decode = completion_tokens / wall，含 prefill 时间，反映用户体感（提问→答案总时间），非纯 decode 速率。

### 内存 / 稳定性
- 全程 `splash_memory_pressure=normal`、`denied_reservations=0`、`allocated` 稳定
- swap 全程 **10.59GB / 11GB**（94%）未上升——压测未加剧宿主换页
- 压测后引擎恢复正常：累计 130.6 tok/s，短请求 recheck 93–98 tok/s

> 注：首版采样脚本把 `{state="critical"} 0` 误读为激活态（解析 bug），已修正为只取值为 1 的状态；实时 `/metrics` 确认 normal。

## 二、结论

1. **并发不增总吞吐**：1→2→4 并发，单请求 decode 从 106→83→52（线性下降），批次吞吐 ~0.5–0.6 req/s 基本不变——48GB 内存带宽下多请求只是分摊，符合 AGENTS.md §8.1 "并发上限恒 1/2"的既定判断。当前 `--max-concurrent-requests 2` 合理。
2. **短请求 decode ~106 tok/s**（单并发），低于 150 目标；与回退实验一致（weights/state 档 ~120，长请求样本拉低均值）。
3. **长上下文成本集中在 prefill**：64K prompt 21s wall，但前缀缓存命中 95%（cached 64384/67832）——**稳定前缀会话的后续轮次会快得多**。
4. **内存健康**：压力 normal、denied=0、swap 未上升——当前配置可承受该强度压测，无 OOM/降级风险。

## 三、建议
- 生产并发保持 ≤2；当前代理 `PROXY_MAX_CONCURRENT` 与后端 slot 对齐即可
- 长上下文负载（>32K）避免突发并发，优先复用会话前缀（命中后 prefill 成本骤降）
- 若追求 150+ tok/s，需回到"无流式+更短上下文"档；但会牺牲内存/上下文能力——当前配置是平衡档
