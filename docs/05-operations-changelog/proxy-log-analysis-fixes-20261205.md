# 代理日志分析修复（2026-12-05）

> 起因：`logs/anthropic_proxy.log`（11-21~12-04）分析发现 5 项现象，其中 3 项可修、
> 2 项为负载特征无需代码改动。本文件记录实际落地的 3 项修复。

## 分析结论

| # | 现象 | 结论 |
|---|------|------|
| 1 | ctx_recall WARN 文案称"重启代理、reload 不生效" | **文案 bug**：`PROXY_PD_MICRO_TURN_ENABLED` 在 `_RELOAD_SPEC` 内，SIGHUP 热生效 |
| 2 | `PROXY_CLEAR_ENABLED=true`（本地后端） | **配置隐患**：与 AGENTS.md §8.4 建议冲突（Wasted call 死亡循环） |
| 3 | 前缀复用 0% | 负载特征：请求多为单条标题生成/探针，`previous=0~1 msgs`，无可复用历史。非 bug，不改 |
| 4 | 36 字符探针占日志 94%（245/261） | **噪声**：探针脚本在 swe-eval 仓，本仓无静默机制 |
| 5 | 负载极轻（峰值 25K tok） | 测量结论，非缺陷；压测另议，不改代码 |

## 落地修复

### ① 修 WARN 文案（anthropic_proxy.py）
启动自检的 WARN 由"重启代理（不在 _RELOAD_SPEC，reload 不生效）"改为
"reload（该旗标在 _RELOAD_SPEC 内，SIGHUP 热生效，无需重启代理）"。

### ② 启用 ctx_recall 自答 + 关闭工具结果清除（configs/kapitsa-qwen36-35b-4bit.conf）
```
export PROXY_CLEAR_ENABLED=false
export PROXY_PD_MICRO_TURN_ENABLED=true
export PROXY_PD_MICRO_TURN_HOLD_TEXT=true
```
均为 `_RELOAD_SPEC` 热生效项。`HOLD_TEXT=true` 是 L-62 结论（38/38 次召回带旁白，
不开则微轮门槛不过、召回形同虚设）。运行验证日志：`ctx_recall: injected (micro-turn on)`、
`Tool clearing: disabled (local backend)`。

### ③ 探针日志静默（两仓配合）
- 本仓 `proxy_logging.py`：`log()` 对 `_log_ctx.quiet=True` 的请求抑制所有 `  -> `
  前缀的逐阶段 INFO 行，保留 POST/Body/REQ_SUMMARY/后端结果/WARN/ERROR。
- 本仓 `anthropic_proxy.py`：`do_POST` 从 `X-Proxy-Log-Quiet: 1` 头设置/复位
  `_log_ctx.quiet`（每请求重置，避免线程复用串味）。
- swe-eval `scripts/provider_health_canary.py`：glm lane 探针加该头。
- 效果：探针日志从 ~40 行降到 ~5 行；真实请求不受影响。
- 新增单测 `TestQuietProbeLog`（test/unit/test_proxy_logging.py）。

## 验收
- unit 2242 / signature 185 / snapshot 57 / trace 30 全过。
- 生产代理已重启加载代码改动（PID 72875→74053），引擎未动（PID 5786）。
- 运行后 `/api/status` 正常，关键 flag 值确认，端到端探针验证逐阶段日志已静默。

## 未处理（非缺陷）
- 前缀 0%：若需提升，需改变客户端会话形态（多轮复用同一 session），
  或排查 `session_cache.store_last_messages` 快照是否因探针覆盖而失效——属后续观察项。
- 负载压测：如需评估多客户端表现，另起并发基准。
