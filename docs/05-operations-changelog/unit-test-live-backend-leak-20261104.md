# 单测层真连生产后端 ⇒ 后端刷 model_not_found（DEF-331，2026-11-04）

> 状态：**已修复并实机验收**。涉及 `test/lib/config_sentinel.py`（新增 live-backend 硬门）与 5 个单测文件
> （补 mock）。不改任何生产代码路径、不改任何运行参数。

## 1. 起因

2026-11-03/04 的本地后端体检里发现 splash 日志里累计 **5,895** 条

```
Error · model_not_found · POST /v1/chat/completions
```

这条错误与当天的性能退化（TTFT 51–95s、decode 42–56 tok/s）**无关**，是另一条独立线索——
但它污染了后端错误面，必须查清。排查结论：**每一次单测（含每次 pre-commit）都在往在跑的生产后端打真请求。**

## 2. 根因（urllib 调用栈实测）

```
test_proxy_fallback.py::test_stage_specified_keep_rounds_iterates_to_fit_budget
 → truncation.truncate_messages_if_needed            (truncation.py:1204)
 → truncation._apply_rounds_truncation                 (truncation.py:2015)
 → truncation._incremental_compress                    (truncation.py:868)
 → truncation._compress_middle_with_llm                (truncation.py:799)
 → urllib.request.urlopen("http://127.0.0.1:8081/v1/chat/completions")
```

两个事实叠加成灾：

1. `proxy_state.LLAMA_BASE` 默认 `http://127.0.0.1:8081/v1` —— **那就是在跑的生产后端**；
2. `proxy_state.MODEL_NAME` 默认 `unsloth/Qwen3.6-35B-A3B-UD-MLX-4bit` —— 生产后端
   （splash / Qwen3.6-35B-A3B-OptiQ-4bit）**并不服务这个模型码** ⇒ 后端 404 `model_not_found`。

而用例只断言“压缩是否触发/结果是否变短”，助手把 404 catch 掉退回规则压缩 ⇒ **用例照样通过，泄漏长期隐形**。

单测一次运行触发的后端请求（实测）：**25 条 `chat/completions`（各带 model_not_found）+ 约 30 条 `/v1/models` 探活**。
5,895 ÷ 25 ≈ 236 次单测运行 ≈ 236 次 pre-commit。

其余三处泄漏（只读探活，但同样打真实服务）：

| 位置 | 探什么 | 备注 |
|------|--------|------|
| `admin_server._probe_backend_models` | `:8081/v1/models` | 状态页/JSON 状态用 |
| `admin_server._get_local_engines_status` | `:8084/v1/models` 等辅助引擎端口 | 9B 引擎若在跑就会被探 |
| `test_payload_limit` 的 `Handler.do_POST` | `:8081/v1/chat/completions` | 未超限用例会真 dispatch |

## 3. 影响面

1. **污染生产**：每次单测向在跑的引擎打 25 个真请求 + ~30 次探活 —— 与同期 KV 页累积（2,560→16,640）、
   Metal 贴顶、TTFT 恶化叠加，是"批期被测试搅动"的隐性来源之一。
2. **日志淹没**：后端错误面被 5,895 条噪音占满，真故障会被埋没（本次即如此）。
3. **付费隐患**：本地失败会走 `PROXY_ROUTE_FALLBACK_ENABLED`（默认 **true**）的云端回退；若开发者
   shell 里有 `PROXY_CLOUD_API_KEY`，单测会发出**付费**云请求。本次环境无 key，未实际产生费用，
   但风险真实存在。

## 4. 修复

### 4.1 硬门：`test/lib/config_sentinel.py` 新增 `LiveBackendGuard`

单测层的第二道哨兵（第一道是配置漂移哨兵）：

- 拦截所有指向回环地址（127.0.0.1 / localhost / ::1 / 0.0.0.0）的 `urllib.request.urlopen`；
- 就地抛 `RuntimeError`（助手 catch 后退回规则压缩 ⇒ **用例语义不变**），请求**不外发**；
- 记录肇事调用点（栈里最靠近的 `test/unit/` 帧：文件:行号）；
- 套件结束报出清单并**让整层失败**（exit 1）—— 把"单测不得触网"从注释约定变成**可执行的门**。

### 4.2 补齐 mock（把泄漏点从源头掐掉）

| 文件 | 处理 |
|------|------|
| `test/unit/test_proxy_fallback.py` | 3 个类（`TestDef001PreTruncation` / `TestPhase1RoundsBudgetIterate` / `TestPhase1RoundsStrategyBudgetLoop`）的 `setUp` 里 mock `_compress_middle_with_llm` / `_merge_summaries_with_llm` → `None`（= 生产里"压缩不可用"的同语义） |
| `test/unit/test_compression_result.py` | rounds 策略用例同上 mock |
| `test/unit/test_admin_server.py` | **模块级** mock `_probe_backend_models` / `_probe_backend_model_name` / `_get_local_engines_status`（本文件多处用例都调状态页/JSON） |
| `test/unit/test_model_registry.py` | 状态 JSON 断言同样 mock 探针 |
| `test/unit/test_payload_limit.py` | 只给"未超限"用例把 `BackendDispatcher._do_dispatch` 置空（体积闸在 413 用例里已单独覆盖；模块级置空会连 413 判定一起抹掉——踩过一次，已回退为用例级） |

## 5. 验收（2026-11-04）

```
bash test/run_tests.sh --unit
  ✓ unit: 2222 tests passed (config sentinel ✓)     # 用例数与修复前一致，无回归
  单测期间后端 model_not_found 增量 = 0               # 此前每次 +25
  UNIT-GUARD 命中 = 0                                 # 泄漏点已全部补 mock
bash test/run_tests.sh --signature   ✓ all 185 function signatures preserved
bash test/run_tests.sh --snapshot    ✓ all behavior snapshots match
```

## 6. 遗留

- `docs/04-analysis-diagnostics/DEFECT-LIST.md` DEF-331 已登记（权威缺陷台账）。
- 顺带确认（**非本次缺陷**）：路由表里 `ornith-9b` 的 `local_model` 指向 `ornith-ai/Ornith-1.5-9B-MLX-4bit`，
  而在跑的本地后端是 splash/Qwen3.6-35B（provider `local-9b` 的 base_url 写死 :8084，**该端口无监听**
  ——9B 未常驻）⇒ 用 `model=ornith-9b` 请求会先打本地失败再回退云端（实测
  `proxy_route.reason=local_failure_fallback`，落到 glm-5.3-flash-cn）。这是**设计内的兜底**，
  但每次都白跑一次本地尝试。**已于同日修复**：`configs/models.json` 该路由 `local_model` 改绑
  `local-default`（与 2026-10-21 对 `claude-haiku-4-5` 的处理同构）⇒ 本地臂直接命中常驻引擎，
  不再有失败尝试与云端回退；`models['ornith-9b']`（provider=local-9b）条目**保留未动**，
  9B 拉起为常驻引擎时改回一个字段即可。目录热重载即生效（catalog_hash
  `ee8a67eae102af55` → `63ec4b411bf821cc`，无需重启代理）。

## 7. 参考

- `docs/04-analysis-diagnostics/DEFECT-LIST.md` → DEF-331
- `test/run_tests.sh`（分层说明："test/unit/ — pure logic, no network"）
- `test/lib/config_sentinel.py`（两道哨兵：配置漂移 + live-backend guard）
- `truncation.py:799`（`_compress_middle_with_llm`，生产侧正常调用点）
