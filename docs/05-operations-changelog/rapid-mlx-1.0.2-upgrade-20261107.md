# rapid-mlx 升级到 1.0.2（2026-11-07）

> 从 **0.14.3 直接跨到 1.0.2**（中间跨 0.15.x / 0.16.x / 1.0.0 / 1.0.1 共 30+ 个版本）。
> 结论：**升级成功且带来关键收益** —— hybrid 前缀缓存终于能命中（同前缀 19,605/19,622 tokens
> 复用，TTFT 从 ~10s 降到 **0.7s**），decode 未见回归（102.5 tok/s）。

## 一、版本矩阵（升级前后）

| 位置 | 升级前 | 升级后 |
|---|---|---|
| `manage.sh`（主档，PATH） | homebrew **0.12.12** | **`.venv-rapidmlx-1002` 1.0.2**（走统一解析器） |
| `tools/engines.sh`（aux） | `.venv-rapidmlx-0143` 0.14.3 | **`.venv-rapidmlx-1002` 1.0.2**（sort -V 取最大） |
| homebrew `rapid-mlx` | 0.12.12（brew stable 1.0.1） | 未动（仅作 PATH 兜底，可用 `brew upgrade rapid-mlx` 另行跟进） |

**统一解析器**（`manage.sh:_resolve_rapid_mlx_bin()`，与 `tools/engines.sh` 同名函数同语义）：
`RAPID_MLX_BIN_OVERRIDE` > `.venv-rapidmlx/` > `.venv-rapidmlx-*/`（sort -V 最大）> PATH。
⇒ 主/辅引擎不再跑在两个版本上（此前主档 0.12.12、aux 0.14.3 的漂移已消除）。

> ⚠️ **Python 版本硬要求**：1.0.1 起要求 **Python ≥ 3.12**。仓库 venv 必须用
> `/opt/homebrew/bin/python3.14` 创建；用系统 `/usr/bin/python3`（3.9）会 `No matching distribution`
> （本次踩过：先用 python3 建 venv → 装不上，删掉重建）。

## 二、实测（Ornith-1.5-35B-A3B，manage.sh 主档 :8081）

| 指标 | 0.14.3（升级前） | **1.0.2（升级后）** |
|---|---|---|
| decode（1,154 tok 长输出） | 105.9 tok/s | **102.5 tok/s**（持平） |
| 冷 prefill（19,620 tok） | 未单测 | **~1,993 tok/s**（9.8s） |
| **同前缀二次请求** | `LCP unavailable … non_trimmable=True` → **MISS** | **HIT：cached 19,605 / 19,622，仅 17 tok 需 prefill → 0.7s** |

**这是本次升级最关键的一条**：AGENTS.md 里那条"hybrid 前缀缓存必须 `--hybrid-cache-entries 8`
但仍只做整条精确匹配"的约束，在 1.0.2 变成了"**有界 trim-free 前缀复用 + restore**"
（社区 PR #1111；官方 0.16.4 也给了 Qwen3.6-35B 32K 提示词的实测：重复请求 TTFT **18.6s → 0.39s**）。
⇒ 上一轮 A/B 里 Ornith 每轮 44s 的主因（缓存 MISS）在 1.0.2 上**大概率消失**，值得重跑 A/B V3。

## 三、0.14.3 → 1.0.2 里对我们有价值的特性

| 类别 | 变化 | 对我们的意义 |
|---|---|---|
| **hybrid 前缀缓存** | 有界 trim-free 复用 + restore；缓存压力下保留有用的 restore 边界（#1111, #4459） | 直接改善 agentic 每轮延迟（见上） |
| **`POST /v1/cache/prefill`** | 预热固定前缀但不生成文本 | 可替代自建的 `tools/splash_warmup.py`（rapid-mlx 侧） |
| **前缀命中的用量记账** | usage 块里给 prefix-cache hit（#478） | 代理可据此统计真实缓存命中率 |
| **MTP 自动化** | eligible 模型启动时自动下载 pinned MTP 头；`rapid-mlx benchmark` 可测 MTP/DFlash 运行时 | 但 **hybrid family 仍被注入器拒绝**（我们已实测 qwen3_5_moe 两种构建都拒） |
| **并发** | 4 路并发短 MTP 对话聚合 37.6→73.8 tok/s；长提示 prefill 在内存允许时并发准入 | 与 `PROXY_MAX_CONCURRENT` 策略对接（我们现为 1） |
| **`--tensorfold-lanes {1,2,4,8}`** | Qwen3.8-27B / Nemotron 可用；默认串行 | 27B 档可试（需实测质量/速度） |
| **`--idle-unload-seconds` / `--resident-model-idle-ttl`** | 空闲卸载模型但**保持 API 在线**，下次请求自动重载（1.0.2） | 相当于"Splash 的 idle-release"但更彻底（连 KV 一起卸） |
| **`rapid-mlx launch <agent>`** | 为 Claude Code / OpenCode / Codex 等维护独立 profile/端口/key | 可减少手工接线 |
| **下载体验** | 下载前检查内存/磁盘；Ctrl-C 可中断并续传；接受 HF 链接（含 hf-mirror） | 与我们的 `dl_parallel_hf.py` 互补 |
| **修复** | Qwen XML 工具调用不再留空回复/裸标记；严格 JSON-schema 请求不再长时间吐空白（#5373） | 我们此前冒烟偶见**空回复**，属这一类 |
| 其他 | 视频/语音模型、`/v1/rerank`、Desktop 相关 | 暂不需要 |

## 四、兼容性验证

- 我们用的全部 flag 在 1.0.2 仍存在：`--hybrid-cache-entries` / `--tool-call-parser` /
  `--enable-auto-tool-choice` / `--reasoning-parser` / `--cache-memory-mb` / `--max-num-seqs` /
  `--gpu-memory-utilization` / `--kv-cache-quantization*` / `--served-model-name` /
  `--speculative-config` / `--no-mllm` / `--no-thinking` / `--enable-prefix-cache` ✅
- 新增可用：`--tensorfold-lanes` / `--shared-prefix-wait-tokens` / `--decode-stall-target-ms` /
  `--scheduling-policy` / `--idle-unload-seconds` / `--resident-model-idle-ttl` / `--lazy-load` /
  `--use-paged-cache` / `--max-cache-blocks` / `--context-length` / `--max-prompt-tokens`
- `/v1/models` capabilities 含 `tools` ✅（DEF-211 的验收点）

## 五、回滚

```bash
# 单次回退到 0.14.3（保留旧 venv，不删）
RAPID_MLX_BIN_OVERRIDE=$PWD/.venv-rapidmlx-0143/bin/rapid-mlx ./manage.sh restart
```
旧 venv `.venv-rapidmlx-0143` 与 homebrew 0.12.12 都保留。

## 六、旁注

- `tools/engines.sh` 只支持 **rapid-mlx** 类引擎；`embedgemma2` 是 `llama-server`（GGUF），
  必须用 `./manage.sh start-aux embedgemma2`（本次误用 engines.sh restart 让它起不来，已恢复）。
- 升级后 aux 侧 `embedgemma2` 未受影响（仍走 llama-server），:8083 正常。
