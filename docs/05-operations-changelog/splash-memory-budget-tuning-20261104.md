# splash 内存预算调优 + 批间状态重置脚本（2026-11-04）

> 状态：**已落地并实机验证**。涉及 `configs/splash-qwen36-35b-optiq.conf`（后端启动参数）与新增
> `tools/reset-backend-cache.sh`（批间重置脚本）。**不改任何 `PROXY_*` 运行值**，代理侧无需 reload
> （并发 2→1 的回退由前一笔 016b2db 单独提交）。

## 1. 起因

2026-11-03 上午体检（splash 1.4.0 + Qwen3.6-35B-A3B-OptiQ-4bit，`--max-context 256K`）发现本地后端
吞吐低于基线；11-04 04:10 复查时已演变为**严重退化**（TTFT 51–95s、decode 42–56 tok/s）。

| 指标 | 基线 | 11-04 04:12（退化态） | 判据来源 |
|------|------|----------------------|----------|
| decode（实流量窗口） | 116–117 tok/s | 86.1 tok/s | `splash_decode_output_tokens_total / decode_wall_milliseconds_total` 增量 |
| draft 接受率 | 0.534–0.578 | 0.448 | `splash_draft_acceptance_ratio` |
| TTFT | p50 0.87s | 51–95s | splash 请求日志 `Done · … TTFT …` |
| prefix 命中 | — | 43,168 / 93,657 = **46.1%** | 同上 `cached` 字段 |
| Metal 占用 / 预算 | — | 29.25GB / 30.06GB（贴顶） | `splash_memory_current_bytes` / `memory_limit_bytes` |
| 分配拒绝 | 0 | **525,985**（≈2.6k/分钟） | `splash_memory_denied_reservations_total` |
| SSD 配额 | — | 8.59GB / 8.59GB（**99.997%**） | `splash_disk_used_bytes` / `disk_limit_bytes` |
| slot 文件物理占用 | — | **32GiB**（表观 51.7GiB 稀疏） | `du` / `stat` on `~/Library/Caches/Splash/prefix-cache/*/` |
| 系统 free% | — | 18–28%（swap 29.2/30GB） | `memory_pressure` / `vm.swapusage` |

## 2. 根因（三层，逐层排除）

1. **Metal 预算被 auto 撑爆**：auto 预算 = 41GiB（`memory_limit_bytes=44,023,414,784`），几乎吃掉整机
   48GB → 引擎自报 `memory_pressure=warning` + 11 万次分配拒绝。
2. **SSD 前缀缓存与 Metal cap 打架**：32GiB 自动配额被用满后，引擎启动要
   `took back 655 restore points over 32674 KV blocks (32766 MiB)` —— 把 32GB KV 块从 SSD 回填进
   Metal 预算，mmap 页被换出 → swap 29GB、decode 退化。
3. **累积不衰减（真正的长期病因）**：`--idle-release 120m` **只释放权重，不释放 KV/state 缓存**；
   19.3h / 55 个会话后 KV 页从 2,560 涨到 **16,640**，Metal 贴顶 + SSD 满 + prefix 无法再扩 →
   命中冻结在 43,168 → 每轮冷 prefill ~50K tokens。

**关键澄清（避免下次误判）**：`--max-cache-disk` 是**逻辑配额**，降配额**不会**缩小已分配的 slot 文件
物理足迹（本次 32GiB→8GiB 后物理占用仍 32GiB）——这正是 swap 一直下不来的原因。

## 3. 变更内容

### 3.1 `configs/splash-qwen36-35b-optiq.conf`（后端启动参数，需 restart 生效）

```
SPLASH_EXTRA_ARGS="--max-memory 28G --max-cache-disk 16G --max-context 256K --state-format bf16 \
                   --language-only --default-reasoning-effort low --thinking-token-budget 512 --idle-release 120m"
```

| 段 | 参数 | 理由 |
|----|------|------|
| ① | `--max-memory 28G` | 把 Metal 预算从 auto(41GiB) 压回，给 OS/IDE/agent 留余量（help 明确"只能下压 auto"） |
| ② | `--max-cache-disk 16G` | 引擎 auto = `min(32G, max(10G, 卷空闲/4))` = 32G，8G 低于引擎自己的 10G 地板属欠配；卷可用 239.4GiB，磁盘不是约束；净增速 ≈0.45GiB/h → 16G 约 36h 填满 |
| ③ | 去掉 `--persistent-cache` | 批跑期不需要跨重启复用前缀；关闭后引擎不再写/回填持久缓存 |

**代价（已知且接受）**：重启后**首个**请求是冷 prefill（44K–70K tokens ≈ 30–50s TTFT）；
跨重启不再有前缀命中；批内同一会话后续轮次仍走内存内 prefix cache（实测 hit 99%+），不受影响。

**验收判据**：denied_reservations 增量归零 / TTFT 回到 1–2s / prefix 命中 >90% / 系统 free% ≥35%。

### 3.2 新增 `tools/reset-backend-cache.sh`（批间重置，hygiene）

```bash
tools/reset-backend-cache.sh              # 交互确认：停 → 清 → 起 → 验收
tools/reset-backend-cache.sh --yes        # 非交互（批跑脚本用）
tools/reset-backend-cache.sh --dry-run    # 只打印将要执行的动作
tools/reset-backend-cache.sh --keep-cache # 只重启，不删缓存
tools/reset-backend-cache.sh --no-start   # 只停+清，稍后手工起
tools/reset-backend-cache.sh --drain-wait 120
```

设计要点（均已实机跑通）：

- 只用 `manage.sh stop-backend`（**禁 kill -9**：强杀会让 Metal 挂起，需重启系统，见 AGENTS.md §8.6）；
- 缓存目录删除有路径闸（绝对路径、非 `/` 或家目录顶层、≥2 级深度），用 `find -delete` 不用 `rm -rf` 通配符；
- **残留进程检查只认主后端**（按后端类型给匹配式），不得误杀辅助引擎；
- 先等在途请求排空（`--drain-wait`），非交互且无 `--yes` 时不动任何东西；
- 非 splash 后端自动退化为纯重启；
- 输出前后指标快照 + 4 项验收（ready / Metal 占用≤预算 / denied=0 / KV 页已清零），退出码 0=通过。

**首跑实测暴露的两个 bug（已修，写在这里防止重犯）**：
① 宽进程匹配 `llama-server` 把辅助引擎 `llama-server-eg2`（embedgemma2）当残留 SIGTERM 掉 →
改为按后端类型精确匹配；② bash 会把 `$cache_dir（`（中文全角括号紧跟变量名）当成变量名的一部分 →
`cache_dir?: unbound variable`，全部改为 `${var}` 形式。

### 3.3 效果（11-04 04:21 / 04:28 两次重启后实测）

| 指标 | 退化态 | 调优后 |
|------|--------|--------|
| decode（50s 窗口） | 86.1 tok/s | **98.6–107.6 tok/s**（单请求 76.6–130.0） |
| draft 接受率 | 0.448 | **0.482–0.521** |
| TTFT | 51–95s | **0.3–2.0s** |
| prefix 命中 | 冻结 43,168（46.1%） | **99%+（45,504→52,896 持续跟上）** |
| denied_reservations | 525,985 | **0** |
| Metal 占用 / 预算 | 29.25 / 30.06 GB | **23.8–25.9 / 30.06 GB** |
| 系统 free% | 28% | **32–41%** |
| 引擎 / 代理错误 | — | **0 / 0** |

## 4. 待办 / 遗留

1. ~~**`model_not_found` 累计 5,895 次**（本次改动**之前**就存在）~~ → **已排查并修复（DEF-331）**：
   根因是**单测层真连生产后端**（`truncation` 的 LLM 压缩助手未 mock 时按 `proxy_state` 默认值真连
   `:8081` 且带生产后端不服务的默认模型码），每次单测 +25 条；已在
   `test/lib/config_sentinel.py` 加 live-backend 硬门 + 5 个单测文件补 mock 修掉。详见
   [`unit-test-live-backend-leak-20261104.md`](unit-test-live-backend-leak-20261104.md)。
   排查中另确认（**设计内兜底，非缺陷**）：路由 `ornith-9b` 的 `local_model` 指向 9B 引擎的模型码，
   而在跑的是 splash/Qwen3.6-35B ⇒ 用 `model=ornith-9b` 会先本地失败再回退云端。**已于同日修复**
   （`configs/models.json` 该路由 `local_model` 改绑 `local-default`，与 2026-10-21 对
   `claude-haiku-4-5` 的处理同构；9B 未常驻时不再有失败尝试与计费云回退；
   `models['ornith-9b']` 条目保留，9B 拉起为常驻引擎时改回一个字段即可）。
2. **swap 仍 29GB**：macOS 不主动缩 swapfile；`sudo purge` 需密码，请手动执行一次。
3. **扩配额只延后不治本**：净增速 ≈0.45GiB/h，16G 约 36h 再满 → **批间必须跑重置脚本**，
   建议固化为批跑 hygiene（每批/每夜一次）。
4. **epoch 阈值方案（本次未采纳）**：`PROXY_CTX_EPOCH_TRIGGER_TOKENS=150000 → 60–80K` 已被否——
   按 `docs/05-operations-changelog/epoch-trigger-threshold-drift-20261027.md` 的判据，S 必须显著高于 p90，
   且 `tools/rerun_gate.py --max-epoch-collapse` 默认 0（**一次折叠即判批次失败**）；当前会话实测
   prompt 93,657 < 150,000 ⇒ epochs=0，现状本就无折叠。改阈值会**正向制造** epoch_collapse 与冷 prefill
   重建，且 150K 在当前 prefill 能力（1101–1600 tok/s）下仍有 3.5× 余量。**保持 150000 不动。**

## 5. 复现与验证

```bash
# 体检（引擎指标 + 系统内存）
curl -s http://127.0.0.1:8081/metrics | grep -E "memory_(limit|current)_bytes|memory_pressure|disk_used_bytes|denied_reservations|kv_pages_allocated|decode_tokens_per_second|draft_acceptance"
vm_stat | head -4; sysctl vm.swapusage; memory_pressure | tail -2

# 批间重置（先看计划，再实跑）
tools/reset-backend-cache.sh --dry-run
tools/reset-backend-cache.sh --yes

# 引擎侧请求样本（TTFT / cached / tok/s）
grep -a "Done ·" logs/llama-server.log | tail -10
```

## 6. 参考

- `configs/splash-qwen36-35b-optiq.conf`（参数与判据的完整注释在文件内）
- `docs/05-operations-changelog/epoch-trigger-threshold-drift-20261027.md`（epoch 阈值判据，本次未采纳该方案）
- `docs/06-reference-metrics/splash-model-capability-research-20261020.md`（引擎能力基线）
- `docs/06-reference-metrics/memory-ledger-arbitration-20261029.md`（内存账本与互斥纪律）
- `docs/05-operations-changelog/engine-restart-coordination-20260906.md`（引擎重启协调协议）
