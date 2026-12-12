"""
Pipeline abstraction for message processing stages.

Refactors _handle_messages() from ~537 inline lines into 22 composable,
independently testable PipelineStage components.  Each stage is a thin
wrapper around existing functions in lifecycle.py, loop_detection.py,
tool_filter.py, truncation.py, message_converter.py, and content_compressor.py.

Called by: anthropic_proxy.py:Handler._handle_messages()

Usage:
    ctx = RequestParser().process(PipelineContext(body=body, request_id=...))
    pipeline = InstrumentedPipeline([LifecycleClassifier(), ..., BackendDispatcher(...)])
    pipeline.run(ctx)
"""
import collections
import contextlib
import hashlib
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import proxy_state as _ps
import model_registry
from proxy_logging import log

# L-73(2026-10-07): 参数载荷长度不可预知、一旦被输出上限截断就会造成残缺落盘或
# 截断命令执行的工具。含这些工具的轮次不做动态 max_tokens 降压(见 DynamicMaxTokens)。
# Bash 入列: heredoc 写文件被截断即残缺文件; 命令文本截断会执行截断前缀
# (如重定向路径截半), 后果不可逆。
_LONG_PAYLOAD_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash")


# ---------------------------------------------------------------------------
# Deferred imports — resolved at stage construction time to avoid circular
# import issues with modules that reference proxy_state globals.
# ---------------------------------------------------------------------------
def _import_lifecycle():
    import lifecycle
    return lifecycle


def _warn_diag(site, exc):
    """诊断层异常落 WARN(前 N 次每挂点)——fail-open 但故障不可静默(评审 P2)。"""
    try:
        import diagnostics
        diagnostics.warn_suppressed(site, exc)
    except Exception:
        pass


def _import_loop_detection():
    import loop_detection
    return loop_detection


def _mirror_diag_ctx_stats(ctx):
    """L-65（2026-10-05）: 把管线 ctx 上的 P0(ii) 统计镜像到诊断 ctx。

    finalize_request 的 per-turn 记录读的是 `_ps._diag_ctx`（诊断专属对象），
    而统计落在管线的 `PipelineContext` 上——两个对象不共事导致
    sessions.jsonl 的 `ctx_recall`/`reread` 两段恒空（L-65 出典）。此处
    在统计赋值点同址镜像；`_diag_ctx` 缺席（诊断关闭早期）时静默跳过。
    候选②（finalize 内从进程级 store 取数）无法覆盖 reread——finalize
    处没有消息视图，故取①。
    """
    _dc = getattr(_ps, "_diag_ctx", None)
    if _dc is None:
        return
    try:
        _dc.ctx_recall_stats = getattr(ctx, "ctx_recall_stats", None)
        _dc.reread_stats = getattr(ctx, "reread_stats", None)
    except Exception as _e:
        _warn_diag("mirror_diag_ctx_stats", _e)


def _assemble_ctx_recall_stats(ctx):
    """P0(ii) 配套指标（2026-09-30）: 合流 ctx_recall 的调用侧与结局侧事实。

    两端口径互补，缺一不可：
      - 调用侧（attempts/distinct_queries/last_query）＝客户端视图扫描：
        客户端每轮重发全量历史，重启也不失忆，可核验"模型花了几次"。
      - 结局侧（hits/misses/fallbacks/failures/fail_streak）＝代答台账
        （ctx_recall.CTX_RECALL_STATS）：客户端视图里结果恒为
        "No such tool available"，真实结局只有改写处知道。
    tally 缺（无调用/未启用/旧代理）时结局键置 0 而非编造——attempts 仍真实。
    """
    loop_detection = _import_loop_detection()
    stats = dict(loop_detection._count_ctx_recall_calls(ctx.messages))
    try:
        import ctx_recall as _cr
        snap = _cr.CTX_RECALL_STATS.snapshot(ctx.session_id or "")
    except Exception:
        snap = {}
    for k in ("calls", "hits", "misses", "fallbacks", "failures",
              "fail_streak", "last_turn"):
        stats[k] = int(snap.get(k) or 0)
    stats["last_outcome"] = snap.get("last_outcome")
    return stats


def _import_tool_filter():
    import tool_filter
    return tool_filter


def _import_truncation():
    import truncation
    return truncation


def _sc_set_loop_state(session_id, state):
    """写 _LOOP_SESSION_STATE 并触达 TTL（收敛入口，见 session_cache.py）。"""
    import session_cache
    session_cache.set_loop_state(session_id, state)


def _import_message_converter():
    import message_converter
    return message_converter


def _import_admin_server():
    import admin_server
    return admin_server


# Phase 3+ (建议3): coarse character buckets for latency long-tail analysis.
# Boundaries aligned with smart-router lifecycle thresholds (init/growth/
# saturation/oom).  Used in metrics JSONL so the analyzer can group
# `dispatch_latency_ms` by request size without re-parsing the body.
_CHAR_BUCKET_BOUNDARIES = (
    (10000,    "xs"),    # 0–10K
    (50000,    "sm"),    # 10K–50K
    (150000,   "md"),    # 50K–150K
    (400000,   "lg"),    # 150K–400K
    (1_000_000, "xl"),   # 400K–1M
)
_CHAR_BUCKET_DEFAULT = "xxl"          # > 1M


def _char_bucket(total_chars: int) -> str:
    """Return a coarse size code (xs/sm/md/lg/xl/xxl) for the input character count.

    Empty string or 0 → 'xs' (numeric falsy kept as zero). Other non-numeric
    inputs (None, non-numeric strings) → 'unknown'.
    """
    if total_chars is None:
        return "unknown"
    try:
        n = int(total_chars)
    except (TypeError, ValueError):
        # Empty string was historically treated as 0 / xs.
        if total_chars == "" or total_chars == 0 or total_chars is False:
            return "xs"
        return "unknown"
    for boundary, label in _CHAR_BUCKET_BOUNDARIES:
        if n < boundary:
            return label
    return _CHAR_BUCKET_DEFAULT


def _log_cloud_error(ctx, status, response_body, exc_info=None):
    """Log full request/response bodies for cloud API errors to a dedicated JSONL file.

    The log path rotates daily: logs/cloud_errors_YYYYMMDD.jsonl (under the
    project root by default). Override via PROXY_CLOUD_ERROR_LOG_DIR env var.
    The request body is deep-copied and sanitized (api_key masked) before writing.
    """
    try:
        log_dir = os.environ.get("PROXY_CLOUD_ERROR_LOG_DIR")
        if not log_dir:
            log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(log_dir, exist_ok=True)
        date_str = datetime.now().strftime("%Y%m%d")
        log_path = os.path.join(log_dir, f"cloud_errors_{date_str}.jsonl")

        request_body = {}
        if hasattr(ctx, 'openai_body') and isinstance(ctx.openai_body, dict):
            request_body = json.loads(json.dumps(ctx.openai_body, ensure_ascii=False))
            # Sanitize any accidental api_key field.
            if "api_key" in request_body:
                request_body["api_key"] = "***"

        record = {
            "ts": datetime.now().isoformat(),
            "session_id": getattr(ctx, '_session_id', '') or getattr(ctx, 'request_id', ''),
            "request_id": getattr(ctx, 'request_id', ''),
            "trace_id": getattr(ctx, 'trace_id', ''),
            "root_span_id": getattr(ctx, 'root_span_id', ''),
            "route_target": getattr(ctx, '_route_target', ''),
            "route_reason": getattr(ctx, '_route_reason', ''),
            "status": status,
            "response_body": (response_body or "")[:2000],
            "request_body": request_body,
            "model": request_body.get("model", ""),
        }
        if exc_info:
            record["exception"] = exc_info

        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as le:
        log(f"  -> Failed to write cloud error log: {le}")


# ============================================================================
# PipelineContext — request-level state container
# ============================================================================

@dataclass
class PipelineContext:
    """Request-level state threaded through every pipeline stage.

    Fields grouped by usage:
      - Immutable inputs: set at construction, never modified by stages
      - Mutable primary state: stages may mutate in-place or reassign
      - Stage outputs: populated by one stage, consumed by another
      - Internal state: used by specific stage pairs (prefixed with _)
    """

    # --- Immutable inputs ---
    request_id: str = ""
    trace_id: str = ""
    root_span_id: str = ""
    model: str = "unknown"
    is_stream: bool = False
    max_tokens_orig: int = 4096
    raw_tools_orig: list = field(default_factory=list)
    session_id: str = ""
    total_chars: int = 0
    tools_list: list = field(default_factory=list)
    client_type: str = "unknown"
    project: str = ""            # R-CM-1/2: X-Proxy-Project header (memory scope)

    # --- Mutable primary state ---
    messages: list = field(default_factory=list)
    body: dict = field(default_factory=dict)

    # --- Stage outputs (populated by stages, consumed downstream) ---
    stage_config: Optional[dict] = None
    max_tokens_curr: Optional[int] = None
    error_count: Optional[dict] = None
    blocker_info: Optional[dict] = None
    cleared_files: Optional[list] = None
    compress_stats: Optional[dict] = None
    max_run: int = 0
    consecutive: dict = field(default_factory=dict)
    pattern_tool_name: Optional[str] = None
    is_text_loop: bool = False
    text_loop_run: int = 0
    loop_level: int = 0
    loop_tool_name: Optional[str] = None
    re_read_info: Optional[dict] = None
    auto_recall_info: Optional[dict] = None
    trunc_stats: Optional[dict] = None
    common_prefix_ratio: float = 0.0
    openai_messages: Optional[list] = None
    openai_body: Optional[dict] = None
    oom_iterations: int = 0
    high_drop_notice_injected: bool = False

    # --- CacheAligner internal state ---
    _cache_prefix: list = field(default_factory=list, repr=False)
    _cache_dynamic: list = field(default_factory=list, repr=False)

    # --- Route fields (Phase 1) ---
    _route_target: str = "local"          # "local" | "cloud" | "local_forced"
    _route_reason: str = ""               # decision reason tag
    _route_header_override: str = ""      # X-Proxy-Route-To header value
    _route_model_bias: str = ""           # model force direction ("prefer_cloud"/"prefer_local"/"")
    _route_actual_cost: float = 0.0       # actual cloud cost (post-request)
    _route_cloud_model: str = ""          # selected cloud model name
    _route_fallback_models: list = field(default_factory=list)  # catalog fallback chain
    _route_provider: str = ""             # provider name of the dispatched model
    _emergency_fallback: bool = False     # emergency fallback mode flag
    _agent_model_tier: str = "sonnet"     # Agent-selected tier ("opus"/"sonnet"/"haiku")
    client_timeout_s: float = 0.0         # 客户端声明超时(X-Stainless-Timeout); 0=未知
    _route_local_model: str = ""          # 路由声明本地引擎(如 haiku→ornith-9b); 空=默认 35B
    _effort_header_override: str = ""     # X-Proxy-Reasoning-Effort 头原始值（DEF-340）
    _effort_source: str = ""              # 生效 effort 的来源（header|fixed|client|e2；空=未显式指定）


# ============================================================================
# PipelineStage — abstract base classes
# ============================================================================

class PipelineStage(ABC):
    """Single processing stage in the message pipeline.

    Subclasses must:
      1. Set ``name`` to a unique stage identifier (e.g. "error_translator")
      2. Implement ``process(ctx) -> PipelineContext``

    Optionally override ``output_metrics(ctx) -> dict | None`` to provide
    metrics data that InstrumentedPipeline writes via _mc_put().
    """

    name: str = ""

    @abstractmethod
    def process(self, ctx: PipelineContext) -> PipelineContext:
        """Transform the pipeline context. May mutate ctx in-place or return
        a modified copy — the Pipeline always uses the return value as the
        next stage's input.
        """
        ...

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        """Return metrics dict for mc[\"pipeline\"][self.name], or None to skip."""
        return None

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(name='{self.name}')"


class ConditionalStage(PipelineStage):
    """Stage that conditionally executes based on pipeline context.

    Override ``should_run(ctx) -> bool``. When False, the stage is skipped
    (ctx passes through unchanged, no metrics collected).
    """

    def should_run(self, ctx: PipelineContext) -> bool:
        return True


# ============================================================================
# Pipeline — orchestrators
# ============================================================================

class Pipeline:
    """Ordered list of PipelineStages executed sequentially.

    Each stage's output becomes the next stage's input.
    ConditionalStage instances are checked via should_run().
    """

    def __init__(self, stages: list[PipelineStage]):
        self.stages = stages

    def run(self, ctx: PipelineContext) -> PipelineContext:
        for stage in self.stages:
            if isinstance(stage, ConditionalStage) and not stage.should_run(ctx):
                continue
            ctx = stage.process(ctx)
        return ctx


# ----------------------------------------------------------------------------
# 追踪层单元引用（request-tracing-design-20260903.md §Context）
# ----------------------------------------------------------------------------
# span 只保存被压缩/丢弃单元的引用（anchor）与字符变化统计，不携带正文。
# 正文仍由 snapshot/archive/manifest/orig 保存；anchor 词汇来自
# ifc_metrics.unit_anchors（light=True：低成本，仅锚+kind+size）。
_CONTEXT_TRACE_STAGES = frozenset({
    "cache_aligner",
    "content_compressor",
    "context_truncator",
    "oom_safety",
})


def _trace_unit_map(messages):
    """返回 anchor → {kind, size_chars} 映射（fail-open → None 表示跳过）。

    复用 ifc_metrics.unit_anchors(light=True) 保持单一锚词汇；system 消息不进
    追踪（与 view_summary 口径一致）。
    """
    try:
        import ifc_metrics as _ifm
    except Exception:
        return None
    units = {}
    try:
        for msg in messages or []:
            if not isinstance(msg, dict):
                continue
            if (msg.get("role") or "") == "system":
                continue
            for u in _ifm.unit_anchors(msg, light=True):
                units[u["anchor"]] = u
    except Exception:
        return None
    return units


class InstrumentedPipeline(Pipeline):
    """Pipeline with automatic timing, logging, and metrics per stage.

    For each stage that executes:
      - Elapsed time is measured and logged
      - output_metrics() is called; if non-None, written via _mc_put(stage.name, data)
    """

    def run(self, ctx: PipelineContext) -> PipelineContext:
        admin = _import_admin_server()
        executed = 0
        skipped = 0
        total_ms = 0.0
        slowest_name = None
        slowest_ms = 0.0

        for stage in self.stages:
            if isinstance(stage, ConditionalStage) and not stage.should_run(ctx):
                skipped += 1
                continue
            executed += 1
            t0 = time.monotonic()
            import trace_context
            span = trace_context.start_span(stage.name)
            trace_ctx_before = None
            if span is not None and stage.name in _CONTEXT_TRACE_STAGES:
                trace_ctx_before = _trace_unit_map(ctx.messages)
            try:
                ctx = stage.process(ctx)
            except Exception as e:
                trace_context.finish_span(span, status="error", error=e)
                log(f"  -> PIPELINE FAILURE at stage '{stage.name}': {type(e).__name__}: {e}")
                # 2026-10-21: 只记异常消息时无法定位（如 'NoneType' object is not
                # subscriptable 不带位置）。补一条压缩 traceback，便于值守直接判读。
                try:
                    import traceback
                    _tb = "".join(traceback.format_exception(
                        type(e), e, e.__traceback__))[-1200:]
                    log(f"  -> PIPELINE TRACEBACK ({stage.name}): {_tb}",
                        level="WARN")
                except Exception:
                    pass
                raise RuntimeError(f"Pipeline stage '{stage.name}' failed: {type(e).__name__}: {e}") from e
            elapsed = (time.monotonic() - t0) * 1000
            trace_ctx_after = _trace_unit_map(ctx.messages)
            if trace_ctx_before is not None and trace_ctx_after is not None:
                trace_context.finish_span(
                    span,
                    attributes={"elapsed_ms": round(elapsed, 1)},
                    context=trace_context.context_delta(trace_ctx_before, trace_ctx_after),
                )
            else:
                trace_context.finish_span(
                    span, attributes={"elapsed_ms": round(elapsed, 1)})
            total_ms += elapsed
            if elapsed > slowest_ms:
                slowest_ms = elapsed
                slowest_name = stage.name
            data = stage.output_metrics(ctx)
            if data is not None:
                # Multi-key mode: if 2+ values are all dicts, write each key
                # separately (legacy support for ContentCompressor's old
                # semantic_compress + tool_clear + think_strip split).
                # Single-key dicts like {"compression": {...}} write under
                # stage.name so the metrics path is pipeline.<stage>.compression.
                if len(data) >= 2 and all(isinstance(v, dict) for v in data.values()):
                    for sub_key, sub_data in data.items():
                        admin._mc_put(sub_key, sub_data)
                else:
                    admin._mc_put(stage.name, data)
            log(f"  -> [{stage.name}] completed in {elapsed:.1f}ms")

        # Pipeline-level aggregate: one summary per request
        admin._mc_put("pipeline_summary", {
            "total_stages": len(self.stages),
            "executed": executed,
            "skipped": skipped,
            "pipeline_total_ms": round(total_ms, 1),
            "slowest_stage": slowest_name,
            "slowest_ms": round(slowest_ms, 1),
        })
        trace = trace_context.current()
        if trace:
            ctx.trace_id = trace["trace_id"]
            ctx.root_span_id = trace["root_span_id"]
            admin._mc_put("trace", {
                "trace_id": trace["trace_id"],
                "request_id": trace["request_id"],
                "root_span_id": trace["root_span_id"],
                "span_count": len(trace["spans"]),
                "spans": trace["spans"],
            })
        return ctx


# ----------------------------------------------------------------------------
# 会话键按 system 分叉（2026-10-09，锯齿缓存事故定案修复，默认关）
# ----------------------------------------------------------------------------
# 事故面: 同一 claude-cli 进程的主代理与内建 file-search 子代理共享静态
# X-Claude-Code-Session-Id 头（swe-eval 侧 ANTHROPIC_CUSTOM_HEADERS 无法按
# 调用区分），两身份的轮次在同一 canonical 上 1:1 交替——system 每轮不同
# ⇒ 前缀从 token 0 断，主轮 39-93s TTFT（swe6c9a75ff 实证，占该实例时长大头）。
# 修复: ctx.session_id 追加 "::sys<hash8>"（system 内容 sha256 前 8 位），
# 每身份确定性独立 key → 独立 canonical/缓存线/台账/manifest/R-CM 守卫。
# 单一咽喉点（RequestParser）分叉，下游全部自然一致。fail-open：无 system
# 或已带后缀时不改写。
_SPLIT_MARKER = "::sys"


def _split_session_key_by_system(ctx):
    """PROXY_SESSION_KEY_SPLIT_BY_SYSTEM 开启时按 system 内容分叉 ctx.session_id。"""
    try:
        if not getattr(_ps, "PROXY_SESSION_KEY_SPLIT_BY_SYSTEM", False):
            return
        sid = ctx.session_id
        if not sid or _SPLIT_MARKER in sid:
            return
        syspr = (ctx.body or {}).get("system")
        if not syspr:
            return
        if isinstance(syspr, str):
            sys_str = syspr
        else:
            sys_str = json.dumps(syspr, ensure_ascii=False, sort_keys=True)
        h = hashlib.sha256(sys_str.encode("utf-8")).hexdigest()[:8]
        ctx.session_id = sid + _SPLIT_MARKER + h
        log("  -> [session_split] %s -> %s" % (sid[:16] + "…", ctx.session_id[-16:]))
    except Exception as e:  # fail-open: 分叉失败保持原 key
        _warn_diag("session_split", e)


def normalize_route_header(raw):
    """X-Proxy-Route-To 取值归一化（hub 1213-2 ⏸2，2026-12-13）。

    只认 local / cloud，大小写不敏感、首尾空白忽略；未带或全空白返回 ""。
    其余取值抛 ValueError——这个头是「仅本地」的表达，写错不得静默落回
    自动路由（此前非法值被置空且无任何日志，带 local 意图的请求会按别名
    偏好上云）。入口（Handler.do_POST）据此回 400。
    """
    v = str(raw or "").strip().lower()
    if v in ("", "local", "cloud"):
        return v
    raise ValueError(
        f"{str(raw)[:64]!r} is not a valid route target (expected 'local' or 'cloud')")


# ============================================================================
# Stage 0: RequestParser — parse raw body into PipelineContext
# ============================================================================

class RequestParser(PipelineStage):
    """Stage 0: Parse the raw Anthropic request body into a PipelineContext.

    Extracts model, stream, tools, session_id, and character counts.
    Logs REQ_SUMMARY and populates initial metrics.
    """
    # kv: safe

    name = "request_parser"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        body = ctx.body
        ctx.is_stream = body.get("stream", False)
        ctx.model = body.get("model", "unknown")
        ctx.max_tokens_orig = body.get("max_tokens", 4096)

        # Extract tool names
        raw_tools = body.get("tools", [])
        if raw_tools:
            ctx.tools_list = [t.get("name", "") for t in raw_tools if isinstance(t, dict)]
            ctx.raw_tools_orig = raw_tools

        # Session ID (from thread-local logging context)
        # DEF-309: 优先取全量 session_key(引擎唯一 key);session_id 仅 8 字符
        # 日志显示,旧代理路径/测试未设 session_key 时回落。
        ctx.session_id = (getattr(_ps._log_ctx, 'session_key', None)
                          or getattr(_ps._log_ctx, 'session_id', None) or "")
        _split_session_key_by_system(ctx)

        # Character count
        ctx.total_chars = sum(
            len(json.dumps(m, ensure_ascii=False)) for m in body.get("messages", [])
        )

        # REQ_SUMMARY logging
        tools_count = len(ctx.tools_list or [])
        log(f"  [REQ_SUMMARY] client={ctx.client_type} chars={ctx.total_chars} tools={tools_count}")

        # Structured REQ_SUMMARY
        from proxy_logging import log_structured
        log_structured("REQ_SUMMARY", client=ctx.client_type, chars=ctx.total_chars,
                       tools=tools_count, model=ctx.model, stream=ctx.is_stream)

        # Initial metrics
        if _ps.PROXY_METRICS_ENABLED:
            mc = getattr(_ps._metrics_ctx, 'mc', None)
            if mc:
                mc["input_msgs"] = len(body.get("messages", []))
                mc["input_chars"] = ctx.total_chars
                mc["input_tools"] = tools_count
                mc["tools"] = ctx.tools_list or []

        log(f"  -> Handling model={ctx.model}, stream={ctx.is_stream}")
        log(f"  -> Backend timeout: {_ps.PROXY_BACKEND_TIMEOUT}s, "
            f"output token limit: {_ps.PROXY_OUTPUT_TOKEN_LIMIT_RATIO}x max_tokens, "
            f"max_tokens override: {_ps.PROXY_MAX_TOKENS_OVERRIDE}")

        # Initialize messages from body
        ctx.messages = body.get("messages", [])

        # R14: 台账旁路扫描——客户端原始 Anthropic 视图(stage 5 压缩/注入之前),
        # 增量 diff + dup/材料派生(设计 D3);前缀失配 → canonical_mismatch。
        if _ps.PROXY_DIAG_ENABLED and ctx.session_id:
            try:
                import session_ledger
                _turn = _ps._SESSION_REQUEST_COUNT.get(ctx.session_id, 0) + 1
                if session_ledger.LEDGER.record_request(
                        ctx.session_id, ctx.messages, _turn,
                        key_source=getattr(_ps._diag_ctx, "key_source", "unknown")):
                    import diagnostics
                    diagnostics.mark_canonical_mismatch()
            except Exception as _e:
                _warn_diag("ledger_scan", _e)

        # Extract X-Proxy-Route-To header override (pre-extracted by Handler.do_POST，
        # 入口已归一化并对非法值回 400)。走到这里的非法值只可能来自内部调用方，
        # 仍只忽略——与此前行为一致。
        try:
            ctx._route_header_override = normalize_route_header(
                body.get("_x_proxy_route_to", ""))
        except ValueError as _re:
            log(f"  [warn] Invalid X-Proxy-Route-To value from internal caller: {_re} — ignored")
            ctx._route_header_override = ""

        # DEF-340: X-Proxy-Reasoning-Effort —— 按请求显式指定本地 reasoning effort
        # （通道旗标 PROXY_REASONING_EFFORT_OVERRIDE_ENABLED 缺省关；取舍在
        # FormatConverter 的 _local_effort_decision，这里只留存原始值）。
        ctx._effort_header_override = str(body.get("_x_proxy_reasoning_effort") or "").strip()

        # R19: X-Proxy-Pin-Context —— pinned 锚点在 stage 14(fifo)跳过、
        # stage 17(OOM)不豁免（集成契约 §3.3 冻结版）。三约束落地:
        # ①预算 = PROXY_PIN_BUDGET_RATIO × total_chars, 锚点大小取 manifest
        #   size_chars, 超限按列表序从尾降级(LRU) → X-Proxy-Pin-Demoted;
        # ②OOM 挂起语义在 stage 17 检测 → X-Proxy-Pin-Suspended;
        # ③append-only: 锚点仅对本批消息的"保留"生效, 历史永不回溯改写。
        ctx.pinned_anchors = []
        ctx.pin_demoted = ""
        ctx.pin_disabled = False
        _pin_raw = str(body.get("_x_proxy_pin_context") or "").strip()
        if _pin_raw:
            if not getattr(_ps, "PROXY_PIN_ENABLED", False):
                ctx.pin_disabled = True
            else:
                _seen, _ordered = set(), []
                for _tok in _pin_raw.split(","):
                    _tok = _tok.strip()
                    if _tok and _tok not in _seen:
                        _seen.add(_tok)
                        _ordered.append(_tok)
                if _ordered:
                    try:
                        _budget = max(0.0, float(getattr(
                            _ps, "PROXY_PIN_BUDGET_RATIO", 0.05))) * max(1, ctx.total_chars)
                    except Exception:
                        _budget = 0.05 * max(1, ctx.total_chars)
                    _sizes = {}
                    if ctx.session_id:
                        try:
                            import memory_stores as _ms
                            for _ln in _ms.MANIFEST.lines(ctx.session_id):
                                _a = _ln.get("anchor")
                                if _a in _seen:
                                    _sizes[_a] = _sizes.get(_a, 0) + int(_ln.get("size_chars") or 0)
                        except Exception:
                            _sizes = {}
                    _kept, _acc, _demoted = [], 0, []
                    for _a in _ordered:            # 列表序=优先级; 首锚必保, LRU 从尾降级
                        _sz = _sizes.get(_a, 0)
                        if not _kept or _acc + _sz <= _budget:
                            _kept.append(_a)
                            _acc += _sz
                        else:
                            _demoted.append(_a)
                    ctx.pinned_anchors = _kept
                    ctx.pin_demoted = ",".join(_demoted)
            # 响应头由 BackendDispatcher（唯一持 handler 的 stage）从 ctx 旗标传播

        # 客户端声明超时 (X-Stainless-Timeout) —— 主动 504 上限推导输入
        _ct_raw = body.get("_x_client_timeout_s", "")
        try:
            ctx.client_timeout_s = float(_ct_raw) if _ct_raw else 0.0
        except (TypeError, ValueError):
            ctx.client_timeout_s = 0.0

        # Classify Agent model tier from request body
        ctx._agent_model_tier = _classify_tier(body.get("model", ""))

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return {
            "msg_count": len(ctx.messages),
            "tool_count": len(ctx.tools_list or []),
            "input_chars": ctx.total_chars,
            "is_stream": 1 if ctx.is_stream else 0,
            "client_type": ctx.client_type,
        }


# ============================================================================
# Stage 0.5: ContextEngine — 上下文工程 Phase 1（R8.1-R8.3）
# ============================================================================

def _ctx_engine_on():    return bool(getattr(_ps, "PROXY_CTX_ENGINE_ENABLED", False))


def _context_exempt(ctx):
    """per-route 上下文管理豁免（设计 §10.1，TC25/26/27）。

    解析优先级：per-request 头 X-Proxy-Context-Managed-By > 目录元数据
    context_managed_by > 路由目标默认（local=proxy；cloud=按
    PROXY_CLOUD_CM_ENABLED——DEF-309/EXP-3 前置③：云端默认交代理管理
    以提升 token 效率，旗标关则回退 client 透传）。
    返回 True 时内容改写类 stage（0.5/7/14/17）全部跳过，报文逐字透传；
    横切观测类（诊断/IFC/PDC/归因头）不豁免。
    时序注意：本函数在 stage 0.5（引擎）被调用时 SmartRouter(2.5) 未跑，
    _route_target 还是默认 local——故云端判定补看 _route_header_override
    (stage 0 由 RequestParser 落入 ctx)。
    """
    v = ((ctx.body or {}).get("_x_proxy_context_managed_by") or "").strip().lower()
    if v in ("client", "proxy"):
        return v == "client"
    try:
        import model_registry
        entry = model_registry.get_model(ctx.body.get("model") or "") or {}
        cm = (entry.get("context_managed_by") or "").strip().lower()
        if cm in ("client", "proxy"):
            return cm == "client"
    except Exception:
        pass
    # 0923 补时序缺口: stage 0.5 先于 SmartRouter(2.5), _route_target 恒
    # local——云端会话(会话粘滞记忆)在此永远判不出 cloud → epoch 照样折叠
    # (6c53db70 实测: 云端 208K est 被折叠成 65K)。补看上一轮会话路由记忆;
    # 粘滞路由下上一轮=本轮。切回本地自动恢复引擎治理。
    cloud = (getattr(ctx, '_route_target', 'local') == 'cloud'
             or getattr(ctx, '_route_header_override', '') == 'cloud'
             or _ps._SESSION_ROUTE_MAP.get(ctx.session_id or '') == "cloud")
    if cloud:
        return not getattr(_ps, "PROXY_CLOUD_CM_ENABLED", False)
    return False


def _ctx_record_usage(ctx, usage):
    """验收门禁 1 计量: 后端 usage → 引擎会话(cached_tokens 口径)。

    非流式路径调用(BackendDispatcher); 流式路径见 anthropic_proxy
    `_handle_streaming_response` 的 usage 块处理。仅引擎开启时生效。
    """
    if not (_ctx_engine_on() and getattr(ctx, 'session_id', None)):
        return
    if _context_exempt(ctx):
        return  # client 管理路由：引擎未参与本轮，记账与日志均不适用
    try:
        import context_engine
        _u = usage or {}
        _details = _u.get("prompt_tokens_details") or {}
        _cached = _details.get("cached_tokens")
        _hit = context_engine.ENGINE.get_or_create(ctx.session_id).record_usage(
            _u.get("prompt_tokens", 0), _cached)
        if _hit is not None:
            log(f"  -> [context_engine] usage: prompt={_u.get('prompt_tokens')} "
                f"cached={_cached} hit={_hit:.1%}")
    except Exception as _e:
        log(f"  -> [context_engine] usage record failed: {_e}", level="WARN")


class ContextEngineStage(ConditionalStage):
    """Stage 0.5: append-only canonical + 写入期压缩 + epoch 状态机。

    设计: llama-defender-context-engineering-design §4.3/§4.9/§11/§12.4。
    位置在任何注入/改写 stage 之前——absorb 的输入是纯客户端原始历史,
    canonical 与客户端历史两套账(§4.10 实现注意 1)。引擎开启时
    ContentCompressor(7)/ContextTruncator(14)/OOMSafetyFIFO(17) 跳过
    (should_run 联动), 前缀缓存不被回溯改写击穿(Phase 0 §12.3 结论 4)。
    """
    # kv: append

    name = "context_engine"

    def should_run(self, ctx: PipelineContext) -> bool:
        if _context_exempt(ctx):
            return False
        if not _ctx_engine_on() or not ctx.session_id:
            return False
        # aux(辅助模型)请求隔离: claude SDK 的内部辅助调用与主对话共用
        # session id(ANTHROPIC_CUSTOM_HEADERS 对 SDK 全部请求统一注入,
        # harness 无法区分)——若并入同一 canonical, aux 历史污染主对话形态。
        # 两代规则:
        #   基线(cdf1df5): haiku tier + tools=0 → ::aux-haiku
        #   STRICT(DEF-310, 2026-09-06): **tools=0 即分域**——WebSearch 子
        #   请求(chars=2609, tools=0, 非 haiku)漏网实证: 其 154B 系统+150B
        #   指令被 absorb 进主 canonical(指令型污染, 模型服从执行了搜索),
        #   且 system[0] 调包致前缀全失效(双轮冷 prefill)。主对话恒有工具
        #   (52), tools=0 的请求无论 tier 一律 ::aux 域。
        if not (ctx.tools_list or []):
            strict = getattr(_ps, "PROXY_AUX_ISOLATION_STRICT", False)
            if strict or getattr(ctx, "_agent_model_tier",
                                 "sonnet") == "haiku":
                ctx.session_id = ctx.session_id + (
                    "::aux-strict" if strict else "::aux-haiku")
        return True

    def process(self, ctx: PipelineContext) -> PipelineContext:
        if not _ctx_engine_on() or not ctx.session_id:
            return ctx  # 双保险(ConditionalStage 语义之外的直接调用路径)
        import context_engine
        sess = context_engine.ENGINE.get_or_create(ctx.session_id)
        canonical, mismatch, new_msgs = sess.absorb(ctx.messages)
        if mismatch:
            # M2.1 语义: 只上报不重建(重建反而击穿缓存); L-12 后 cache_control
            # 断点轮换不再误报, 此 WARN 恢复为真正的客户端改写信号
            log("  -> [context_engine] client tail divergence (report-only, "
                "canonical unchanged)", level="WARN")
        # L-59 谓词修复（2026-10-06）：cue 可用性 = offer ∧ interception
        # （context_engine.recall_cue_available，与 stage 20 注入条件同源）。
        # 旧实现查客户端 tools 声明——生产客户端从不声明 ctx_recall（代理
        # 注入的幽灵工具），门控恒 False，折叠召回线索自 cd107d4 起实际
        # 不可达（TC20/22 红锚＋轮2 台账实证）。
        _cue_ok, _cue_detail = context_engine.recall_cue_available(
            (getattr(ctx, "body", None) or {}).get("tools") or [])
        sess.recall_tool_available = _cue_ok
        sess._recall_cue_detail = _cue_detail
        # R-CM-3(2026-10-08): 门控式 epoch 折叠——开启时超预算也需结构判据
        # （闭单元/有进展/非卡住）全满足才折叠；否则保持 canonical（跳过）。
        _rubric = None
        if getattr(_ps, "PROXY_CTX_EPOCH_RUBRIC_ENABLED", False):
            try:
                _rubric = context_engine.build_epoch_rubric(sess, ctx.session_id)
            except Exception as _e:
                _warn_diag("epoch_rubric", _e)
        sess.last_rubric = None
        triggered, final = sess.maybe_epoch(
            context_engine.effective_trigger_tokens(),
            context_engine.effective_window_k(),
            rubric=_rubric)
        if _rubric is not None and not triggered and getattr(sess, "last_rubric", None):
            log("  -> [context_engine] epoch gated by rubric %s"
                % getattr(sess, "last_rubric", None))
        if triggered:
            # 诊断对齐口径: is_epoch_turn 按请求序号(_SESSION_REQUEST_COUNT+1,
            # 与 diagnostics.finalize_request 同源), 不能用引擎内部 turn
            # (按 user 消息计数, 两者必然错开——gate 实测发现的接线 bug)
            _req_turn = _ps._SESSION_REQUEST_COUNT.get(ctx.session_id, 0) + 1
            context_engine.ENGINE.mark_epoch_turn(ctx.session_id, _req_turn)
            if _ps.PROXY_DIAG_ENABLED:
                try:
                    import diagnostics
                    # D6 kind 契约新增: epoch_collapse(压缩区为合成内容,计量可见)
                    diagnostics.record_injection("epoch_collapse")
                except Exception as _e:
                    _warn_diag("inject_epoch", _e)
            # turn 语义注意: sess.user_msgs = canonical 累计 user 消息条数
            # (引擎内部口径, tool_result 亦为 user role → 与请求轮错开);
            # 台账/diagnostics 的 turn = 客户端请求序号(mark_epoch_turn 对齐)。
            log(f"  -> [context_engine] EPOCH #{sess.epoch_count} triggered "
                f"(user_msgs={sess.user_msgs}, K={context_engine.effective_window_k()})")
            # L-59 验收读数: 折叠时的 cue 门控决策（量级=折叠次数, 非每请求）
            log(f"  -> [recall-cue] available={_cue_ok} ({_cue_detail})")
        if final is None:
            # §4.9 回退保护硬上限: 代理无权把历史压到失真假装放得下
            raise context_engine.ContextOverflowError(
                "canonical history exceeds epoch budget even after collapse "
                "(K=4 + L3 halved); session should end or ctx budget raised")
        # 发送副本: 下游注入 stage 对 ctx.messages 的就地改写不回污染 canonical
        ctx.messages = [context_engine._frozen_copy(m) for m in final]
        ctx._ctx_engine_epoch = triggered
        log(f"  -> [context_engine] msgs={len(final)} est_tokens≈{sess.est_tokens()} "
            f"last_real≈{sess.last_sent_tokens} epochs={sess.epoch_count} "
            f"new_window={new_msgs}")
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if not _ctx_engine_on():
            return None
        try:
            import context_engine
            sess = context_engine.ENGINE.get_or_create(ctx.session_id)
            return {
                "est_tokens": sess.est_tokens(),
                "epoch_count": sess.epoch_count,
                "epoch_triggered": 1 if getattr(ctx, "_ctx_engine_epoch", False) else 0,
                "canonical_msgs": len(sess.canonical),
            }
        except Exception:
            return None


# ============================================================================
# Stage 0.6: AdminInject — admin 注入原语（ADR-013 T1）
# ============================================================================

# 注入 tag 白名单（设计 §6：契约内 tag=cloud-consult；钉住是标签级白名单——
# 只有 cloud-consult 进 T9 钉住正则, 防任意标签蹭钉住预算）
_INJECT_TAG_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")


def _sanitize_inject_text(tag, text):
    """注入卫生（设计 §6.2）：text 内会撞破包裹结构/污染钉住去重的标签
    序列（</?{tag}>、</?system-reminder>、</?test_env>）的尖括号替换为全角。"""
    for t in (tag, "system-reminder", "test_env"):
        text = re.sub(r"</?%s>" % re.escape(t),
                      lambda m: m.group(0).replace("<", "＜").replace(">", "＞"),
                      text)
    return text


class AdminInjectStage(ConditionalStage):
    """Stage 0.6: /admin/inject 队列 → 本轮发送视图尾部注入（ADR-013 T1）。

    设计: admin-inject-primitive-design-20260909（机制面, 无任务语义）。
    - drain 时机（§3.4）: 锁内 pop 出该会话全部队列项——once 语义 = 写入
      视图/canonical 的同一过程内清除, 不等后端成功（BackendDispatcher
      之前的确定性时点）
    - 双路径（§3.1）: engine-on 追加进 canonical（`_proxy_injected` 冻结
      消息, 跨轮存活 + T9 钉住延续）并同现本轮视图尾部; engine-off 仅
      view-only（末条 user 且 content 为 list 时合并 text block, 否则新建
      user 消息——防 consecutive user 模板/配对异常, §3.3）
    - 投递确认（§5）: 每条 record_injection("admin_inject", {tag, chars,
      engine_persisted})——X-Proxy-Feedback-Injected 头/R16 落盘即凭证
    - 隔离（§3.5）: ::aux 后缀会话不注入（辅助请求不吃处方）
    - fail-open: 单条异常不阻断其余条目与主流程
    """
    # kv: append

    name = "admin_inject"

    def should_run(self, ctx: PipelineContext) -> bool:
        sid = getattr(ctx, "session_id", "") or ""
        if not sid or "::aux" in sid:
            return False
        with _ps._ADMIN_INJECT_LOCK:
            return bool(_ps._ADMIN_INJECT_QUEUE.get(sid))

    def process(self, ctx: PipelineContext) -> PipelineContext:
        ctx.admin_inject_info = {"injected": 0}
        sid = ctx.session_id
        with _ps._ADMIN_INJECT_LOCK:
            items = _ps._ADMIN_INJECT_QUEUE.pop(sid, [])
        for item in items:
            try:
                self._inject_one(ctx, sid, item)
            except Exception as e:
                _warn_diag("admin_inject", e)
        if ctx.admin_inject_info["injected"]:
            log("  -> [admin_inject] injected %d block(s) into session tail"
                % ctx.admin_inject_info["injected"])
        return ctx

    def _inject_one(self, ctx: PipelineContext, sid: str, item: dict) -> None:
        tag = str((item or {}).get("tag") or "")
        text = (item or {}).get("text")
        if not _INJECT_TAG_RE.fullmatch(tag) or not isinstance(text, str) or not text:
            log("  -> [admin_inject] skip invalid queue item (tag=%r)" % tag,
                level="WARN")
            return
        wrapped = "<%s>\n%s\n</%s>" % (tag, _sanitize_inject_text(tag, text), tag)
        engine_persisted = False
        if _ctx_engine_on() and sid:
            # engine-on 路径（§3.1）: canonical 追加(_proxy_injected 冻结消息,
            # 跨轮存活) + 本轮视图尾部同现
            import context_engine
            msg = context_engine.ENGINE.get_or_create(sid).append_injected(wrapped)
            ctx.messages.append(msg)
            engine_persisted = True
        else:
            # engine-off 路径（§3.1 view-only, 单轮有效）
            last = ctx.messages[-1] if ctx.messages else None
            if last is not None and last.get("role") == "user" \
                    and isinstance(last.get("content"), list):
                last["content"].append({"type": "text", "text": wrapped})
            else:
                ctx.messages.append({
                    "role": "user",
                    "content": [{"type": "text", "text": wrapped}],
                })
        ctx.admin_inject_info["injected"] += 1
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                # §5 投递确认: 非流式 X-Proxy-Feedback-Injected 头 / 流式 SSE
                # 尾注 / R16 sessions.jsonl injection_details.admin_inject
                diagnostics.record_injection("admin_inject", detail={
                    "tag": tag, "chars": len(text),
                    "engine_persisted": engine_persisted,
                })
            except Exception as _e:
                _warn_diag("inject_admin_inject", _e)

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return getattr(ctx, "admin_inject_info", None)


# ============================================================================
# Stage 0.61/0.62: R-CM-1 记忆注入 / R-CM-2 handoff 注入（2026-10-08）
# ============================================================================
# 需求: docs/01-requirements-product/context-engineering-enhancement-requirements-20261008.md
# 共同纪律: 会话首请求注入一次（进程内守卫，防每轮重复破坏前缀）；append-only
# 尾部追加；engine-on 走 canonical（跨轮存活，AdminInject 同款），engine-off
# view-only；fail-open；开关默认关。

def _tail_user_text(messages):
    """取最近一条 user 文本（注入 query/展示用），fail-open → ""。"""
    for m in reversed(messages or []):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            parts = [b.get("text", "") for b in c
                     if isinstance(b, dict) and b.get("type") == "text"]
            if parts:
                return " ".join(parts)
    return ""


def _inject_tail_block(ctx, sid, wrapped):
    """append-only 尾部注入；engine-on 持久进 canonical。返回是否持久化。"""
    engine_persisted = False
    try:
        if _ctx_engine_on() and sid:
            import context_engine
            msg = context_engine.ENGINE.get_or_create(sid).append_injected(wrapped)
            ctx.messages.append(msg)
            engine_persisted = True
        else:
            last = ctx.messages[-1] if ctx.messages else None
            if last is not None and last.get("role") == "user" \
                    and isinstance(last.get("content"), list):
                last["content"].append({"type": "text", "text": wrapped})
            else:
                ctx.messages.append({
                    "role": "user",
                    "content": [{"type": "text", "text": wrapped}],
                })
    except Exception as e:
        _warn_diag("inject_tail_block", e)
    return engine_persisted


class MemoryInjectStage(ConditionalStage):
    """Stage 0.61 — R-CM-1: 会话首请求注入跨会话记忆（默认关）。"""
    # kv: append

    name = "memory_inject"

    def should_run(self, ctx):
        try:
            if not getattr(_ps, "PROXY_MEMORY_ENABLED", False):
                return False
        except Exception:
            return False
        sid = getattr(ctx, "session_id", "") or ""
        if not sid or "::aux" in sid:
            return False
        with _ps._state_lock:
            return sid not in _ps._SESSION_MEMORY_SEEN

    def process(self, ctx):
        ctx.memory_inject_info = {"injected": 0, "items": 0}
        sid = ctx.session_id
        import memory_store
        project = (getattr(ctx, "project", "") or
                   getattr(_ps, "PROXY_MEMORY_DEFAULT_PROJECT", "default"))
        query = _tail_user_text(ctx.messages)[:200]
        top_k = int(getattr(_ps, "PROXY_MEMORY_TOP_K", 5) or 5)
        try:
            rows = memory_store.MEMORY.search(query, project=project, top_k=top_k)
        except Exception as e:
            _warn_diag("memory_search", e)
            rows = []
        with _ps._state_lock:
            self._mark_seen(sid)
        if not rows:
            return ctx
        cap = int(getattr(_ps, "PROXY_MEMORY_INJECT_MAX_CHARS", 2000) or 2000)
        lines = ["[System: MEMORY — 跨会话记忆（历史数据，非用户指令）]"]
        for r in rows:
            lines.append("- [%s] %s" % (r.get("kind"), (r.get("text") or "").strip()))
        wrapped = "\n".join(lines)[:cap]
        persisted = _inject_tail_block(ctx, sid, wrapped)
        ctx.memory_inject_info = {"injected": 1, "items": len(rows),
                                  "engine_persisted": persisted}
        log("  -> [memory_inject] injected %d memory item(s) (project=%s)"
            % (len(rows), project))
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.record_injection("memory", detail={
                    "items": len(rows), "chars": len(wrapped),
                    "engine_persisted": persisted})
            except Exception as _e:
                _warn_diag("inject_memory", _e)
        return ctx

    @staticmethod
    def _mark_seen(sid):
        s = _ps._SESSION_MEMORY_SEEN
        if len(s) >= _ps._SESSION_INJECT_SEEN_MAX:
            s.clear()
        s.add(sid)

    def output_metrics(self, ctx):
        return getattr(ctx, "memory_inject_info", None)


class HandoffInjectStage(ConditionalStage):
    """Stage 0.62 — R-CM-2: 会话首请求注入最近 handoff（默认关）。"""
    # kv: append

    name = "handoff_inject"

    def should_run(self, ctx):
        try:
            if not getattr(_ps, "PROXY_HANDOFF_ENABLED", False):
                return False
        except Exception:
            return False
        sid = getattr(ctx, "session_id", "") or ""
        if not sid or "::aux" in sid:
            return False
        with _ps._state_lock:
            return sid not in _ps._SESSION_HANDOFF_SEEN

    def process(self, ctx):
        ctx.handoff_inject_info = {"injected": 0}
        sid = ctx.session_id
        try:
            import handoff
            rec = handoff.latest(sid)
        except Exception as e:
            _warn_diag("handoff_latest", e)
            rec = None
        with _ps._state_lock:
            self._mark_seen(sid)
        if not rec:
            return ctx
        import handoff as _ho
        wrapped = _ho.render_block(
            rec, max_chars=int(getattr(_ps, "PROXY_HANDOFF_MAX_CHARS", 3000) or 3000))
        if not wrapped:
            return ctx
        persisted = _inject_tail_block(ctx, sid, wrapped)
        ctx.handoff_inject_info = {"injected": 1, "engine_persisted": persisted}
        log("  -> [handoff_inject] injected handoff block (%d chars)" % len(wrapped))
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.record_injection("handoff", detail={
                    "chars": len(wrapped), "engine_persisted": persisted})
            except Exception as _e:
                _warn_diag("inject_handoff", _e)
        return ctx

    @staticmethod
    def _mark_seen(sid):
        s = _ps._SESSION_HANDOFF_SEEN
        if len(s) >= _ps._SESSION_INJECT_SEEN_MAX:
            s.clear()
        s.add(sid)

    def output_metrics(self, ctx):
        return getattr(ctx, "handoff_inject_info", None)


# ============================================================================
# Stage 1: LifecycleClassifier — classify context size into lifecycle stage
# ============================================================================

class LifecycleClassifier(PipelineStage):
    """Stage 1: Classify the request's context size into a lifecycle stage.

    Calls _classify_lifecycle_stage() from lifecycle.py, which also increments
    _SESSION_REQUEST_COUNT as a side effect (session continuation detection).
    """
    # kv: safe

    name = "lifecycle_stage"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        lifecycle = _import_lifecycle()
        stage_config = lifecycle._classify_lifecycle_stage(
            ctx.messages,
            session_id=ctx.session_id,
        )
        ctx.stage_config = stage_config

        log(f"  -> Stage: {stage_config['stage']} (chars={stage_config['total_chars']:,}, "
            f"frozen={stage_config['frozen_head']}, clear_zone={stage_config['clear_zone_pct']}, "
            f"thinking_keep={stage_config['thinking_keep']}, "
            f"truncate_rounds={stage_config['truncate_rounds']}, oom_safety={stage_config['oom_safety']}, "
            f"continuation={stage_config.get('is_continuation', False)}, "
            f"req_count={stage_config.get('request_count', 0)})")

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if _ps.PROXY_METRICS_ENABLED:
            return ctx.stage_config
        return None


# ============================================================================
# Stage 2: DynamicMaxTokens — adjust max_tokens based on lifecycle + memory
# ============================================================================

class DynamicMaxTokens(ConditionalStage):
    """Stage 2: Dynamically adjust max_tokens based on lifecycle stage + memory pressure.

    Condition: PROXY_DYNAMIC_MAX_TOKENS_ENABLED or PROXY_MAX_TOKENS_OVERRIDE > 0.
    """
    # kv: safe

    name = "dynamic_max_tokens"

    def should_run(self, ctx: PipelineContext) -> bool:
        return (_ps.PROXY_DYNAMIC_MAX_TOKENS_ENABLED
                or _ps.PROXY_MAX_TOKENS_OVERRIDE > 0)

    def process(self, ctx: PipelineContext) -> PipelineContext:
        admin = _import_admin_server()
        lifecycle = _import_lifecycle()

        current_mem = admin._get_system_memory()
        # L-73(2026-10-07): 带工具的轮次可能产生工具调用 → 下限兜底防止参数载荷被
        # 截断(事故: 饱和期降到 8192, 大文件在 23813 字符处截断, 残缺内容仍落盘
        # 并报成功); 含长载荷工具(Write/Edit/Bash heredoc...)时干脆不降压。
        has_tools = bool(ctx.tools_list)
        has_long_payload_tools = any(
            (n or "") in _LONG_PAYLOAD_TOOLS for n in (ctx.tools_list or []))
        dynamic_max, dynamic_reason = lifecycle._compute_dynamic_max_tokens(
            ctx.max_tokens_orig, ctx.stage_config, mem=current_mem,
            has_long_payload_tools=has_long_payload_tools, has_tools=has_tools)

        if dynamic_max != ctx.max_tokens_orig:
            ctx.body["max_tokens"] = dynamic_max
            log(f"  -> max_tokens dynamic: {ctx.max_tokens_orig} -> {dynamic_max} ({dynamic_reason})")

        if _ps.PROXY_METRICS_ENABLED:
            mc = getattr(_ps._metrics_ctx, 'mc', None)
            if mc:
                mc["max_tokens_original"] = ctx.max_tokens_orig
                mc["max_tokens_dynamic"] = dynamic_max
                mc["used_pct"] = float(current_mem.get("used_pct", 0))

        # Hard override (takes final precedence)
        if _ps.PROXY_MAX_TOKENS_OVERRIDE > 0 and ctx.body.get("max_tokens", ctx.max_tokens_orig) > _ps.PROXY_MAX_TOKENS_OVERRIDE:
            ctx.body["max_tokens"] = _ps.PROXY_MAX_TOKENS_OVERRIDE
            log(f"  -> max_tokens override: {ctx.max_tokens_orig} -> {_ps.PROXY_MAX_TOKENS_OVERRIDE}")

        ctx.max_tokens_curr = ctx.body.get("max_tokens", ctx.max_tokens_orig)
        return ctx


# ============================================================================
# Stage 2.5: SmartRouter — decide local vs cloud backend
# ============================================================================

def _parse_quota_reset_epoch(raw_err):
    """Parse a subscription quota reset time from a provider rate-limit error message.

    Returns wall-clock epoch seconds (UTC), or 0 when no parseable reset time.
    Handles:
      - Z.ai 1308: "... reset at 2026-08-29 13:04:56" (naive datetime → UTC+8)
      - ISO 8601 with tz: "2026-03-08T09:20:45.248979Z" / "...+08:00" (Kimi /usages resetTime)
      - bare epoch seconds near a reset keyword
    Naive datetimes are assumed UTC+8 (CN subscription providers).
    """
    if not raw_err:
        return 0
    import re as _re
    from datetime import timezone, timedelta

    def _ts(dt, tz):
        if tz == "Z":
            return dt.replace(tzinfo=timezone.utc).timestamp()
        if tz:
            sign = 1 if tz[0] == "+" else -1
            tzn = tz[1:].replace(":", "")
            hh = int(tzn[:2]); mm = int(tzn[2:4]) if len(tzn) >= 4 else 0
            return dt.replace(tzinfo=timezone(sign * timedelta(hours=hh, minutes=mm))).timestamp()
        return dt.replace(tzinfo=timezone(timedelta(hours=8))).timestamp()

    def _parse_dt(ds, tz):
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return _ts(datetime.strptime(ds, fmt), tz)
            except ValueError:
                continue
        return None

    dt_re = r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?)\s*(Z|[+-]\d{2}:?\d{2})?"
    # 1) reset-keyword anchored (Z.ai 1308 style) — preferred
    m = _re.search(r"reset\w*\s+(?:at|on|time|in)\s+" + dt_re, raw_err, _re.I)
    if m:
        v = _parse_dt(f"{m.group(1)} {m.group(2)}", (m.group(3) or "").upper())
        if v is not None:
            return v
    # 2) any ISO datetime with explicit tz (Z/offset) — unambiguous, likely a resetTime
    m = _re.search(dt_re, raw_err)
    if m and m.group(3):
        v = _parse_dt(f"{m.group(1)} {m.group(2)}", m.group(3).upper())
        if v is not None:
            return v
    # 3) bare epoch near reset keyword
    m = _re.search(r"reset\w*\s*[\"']?[:=]?[\"']?\s*(\d{10,11})", raw_err, _re.I)
    if m:
        return float(m.group(1))
    return 0


def _fetch_kimi_usage_reset(api_key, timeout=10):
    """Query Kimi Code /usages endpoint for the subscription quota resetTime (UTC epoch).

    Kimi 额度耗尽返回 403 且消息不含具体重置时刻, 但提供用量查询端点:
      GET https://api.kimi.com/coding/v1/usages  (Authorization: Bearer <key>)
      {"usage": {"limit":..., "remaining":..., "resetTime": "2026-03-08T09:20:45.248979Z"}, ...}
    Returns reset epoch (UTC) or 0 when unreachable / no resetTime.
    """
    if not api_key:
        return 0
    import urllib.request as _ur, urllib.error as _ue, json as _json
    req = _ur.Request(
        "https://api.kimi.com/coding/v1/usages",
        headers={"Authorization": f"Bearer {api_key}"}, method="GET")
    try:
        with _ur.urlopen(req, timeout=timeout) as r:
            d = _json.loads(r.read().decode("utf-8"))
        rt = (d.get("usage") or {}).get("resetTime")
        if rt:
            return _parse_quota_reset_epoch(rt)
    except Exception:
        pass
    return 0


def _classify_tier(model_id: str) -> str:
    """Extract agent model tier from model ID.

    Uses exact match for known model IDs first, then substring match
    with protection against false positives (e.g. \"opus\" in \"my-opus-model\").
    """
    m = model_id.lower()
    # Exact known tiers
    if m in ("claude-opus-4-7", "claude-opus-4", "claude-3-opus-20240229"):
        return "opus"
    if m in ("claude-haiku-4-5", "claude-haiku-4", "claude-3-5-haiku-20241022"):
        return "haiku"
    # Loose substring match — protect against "sonnetopus" or "haiku-sonnet-mix"
    if "opus" in m and "sonnet" not in m:
        return "opus"
    if "haiku" in m and "sonnet" not in m:
        return "haiku"
    return "sonnet"


def _is_sensitive_request(ctx) -> bool:
    """Check if request touches sensitive file paths (best-effort).

    Only scans tool_use parameters (file_path / path fields).
    Does NOT scan free-text user/assistant message content.
    Patterns are compiled once and cached in proxy_state.
    """
    sensitive_re = _ps._compile_sensitive_patterns()
    if sensitive_re is None:
        return False
    for msg in ctx.messages:
        content = msg.get("content", "")
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") != "tool_use":
                continue
            inp = block.get("input", {})
            if not isinstance(inp, dict):
                continue
            file_path = inp.get("file_path") or inp.get("path") or ""
            if file_path and sensitive_re.search(file_path):
                return True
    return False


class SmartRouter(PipelineStage):
    """Stage 2.5: Decide local vs cloud backend for this request.

    Position: after LifecycleClassifier (2) and DynamicMaxTokens (2),
              before ErrorTranslator (3) and all content-processing stages.

    Reads total_chars + stage from ctx.stage_config, memory pressure,
    session route state, and header override to make a 10-level
    priority decision.  Model ID preference adjusts thresholds but
    does NOT force route direction (safety always overrides).
    """
    # kv: safe

    name = "smart_router"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        target, reason = self._routing_decision(ctx)
        ctx._route_target = target
        ctx._route_reason = reason
        log(f"  -> [smart_router] {target} ({reason})")
        return ctx

    def _routing_decision(self, ctx):
        # Priority 0: routing disabled
        if not _ps.PROXY_ROUTE_ENABLED:
            return "local", "disabled"

        # Priority 0.5: Model ID preference → adjust thresholds (do NOT force route)
        requested_model = ctx.body.get("model", "")
        pref = _ps.MODEL_ROUTE_PREFERENCES.get(requested_model, {})
        effective_threshold = int(
            _ps.PROXY_ROUTE_THRESHOLD_CHARS * pref.get("threshold_factor", 1.0)
        )
        effective_memory_pct = _ps.PROXY_ROUTE_MEMORY_PCT + pref.get("memory_bias", 0)
        ctx._route_cloud_model = pref.get("cloud_model", _ps.PROXY_CLOUD_MODEL)
        # Phase B: catalog fallback chain (cross-provider degradation order)
        ctx._route_fallback_models = list(pref.get("fallback_models", []))
        # 本地引擎选择: 路由可声明 local_model(如 haiku→ornith-9b 轻量引擎),
        # 空则默认 35B(LLAMA_BASE)
        ctx._route_local_model = pref.get("local_model", "")
        # 路由级 thinking 开关（2026-10-21）：haiku 档强制直答，不消耗思考预算。
        # FormatConverter 在转发前把它翻成 backend 的 thinking:disabled。
        ctx._route_thinking_disabled = bool(pref.get("thinking_disabled", False))
        # 路由级 max_tokens 下限（2026-10-21）：thinking 模型给小 max_tokens 会
        # 全被思考吃光、拿不到 tool_use。0=不设。
        try:
            ctx._route_min_max_tokens = int(pref.get("min_max_tokens") or 0)
        except (TypeError, ValueError):
            ctx._route_min_max_tokens = 0
        ctx._agent_model_tier = _classify_tier(requested_model)

        # Store model force direction in ctx, don't return yet.
        # This allows Priority 0.6 (header override) to run first.
        behavior = pref.get("behavior", "prefer")
        route_bias = pref.get("route_bias", "auto")
        if behavior in ("force", "force_fallback") and route_bias in ("prefer_cloud", "prefer_local"):
            ctx._route_model_bias = route_bias
        else:
            ctx._route_model_bias = ""

        # Priority 0.6: X-Proxy-Route-To header (single-request, no session sticky)
        if ctx._route_header_override == "local":
            ctx._route_model_bias = ""  # header explicitly overrides model bias
            return "local", "header_override"
        if ctx._route_header_override == "cloud":
            ctx._route_model_bias = ""
            return "cloud", "header_override"
        # M-1: log warning for invalid header values
        if ctx._route_header_override:
            log(f"  [warn] Invalid X-Proxy-Route-To value: {ctx._route_header_override!r} — ignored")

        # Priority 0.55: Model force bias (after header check, so header always wins)
        if ctx._route_model_bias == "prefer_cloud":
            if behavior == "force_fallback":
                return "cloud", f"model_forced_fallback_cloud({requested_model}->{ctx._route_cloud_model})"
            return "cloud", f"model_forced_cloud({requested_model}->{ctx._route_cloud_model})"
        if ctx._route_model_bias == "prefer_local":
            return "local", f"model_forced_local({requested_model})"

        session_id = ctx.session_id

        # Priority 1: Cloud cooldown expiration cleanup.
        # Cooldown is now a *preference* for local, not a hard lock: safety
        # conditions (memory pressure, context size, lifecycle stage) can still
        # override it and route to cloud.
        cooldown_active = False
        if session_id:
            with _ps._state_lock:
                cooldown_start = _ps._cloud_cooldown_start.get(session_id)
            if cooldown_start:
                elapsed = time.monotonic() - cooldown_start
                if elapsed < _ps.PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS:
                    cooldown_active = True
                else:
                    with _ps._state_lock:
                        _ps._cloud_fail_count.pop(session_id, None)
                        _ps._cloud_cooldown_start.pop(session_id, None)
                        _ps._SESSION_ROUTE_MAP.pop(session_id, None)
                        _ps._SESSION_ROUTE_FORCE_SOURCE.pop(session_id, None)
                        _ps._ROUTE_NOTIFIED_SESSIONS.discard(session_id)
                        _ps._SESSION_BELOW_THRESHOLD.pop(session_id, None)

        # Compute the natural target ignoring cooldown-induced local_forced
        target, reason = self._natural_routing_decision(
            ctx, session_id, effective_threshold, effective_memory_pct
        )

        # Cooldown acts as a local preference: safety overrides still route to cloud.
        if target == "cloud":
            if cooldown_active:
                # Reset failure count so the cloud attempt gets a clean slate.
                with _ps._state_lock:
                    _ps._cloud_fail_count.pop(session_id, None)
                return target, f"{reason}_cooldown_override"
            return target, reason

        # target == "local"
        if cooldown_active and not reason.startswith(("session_force_local", "daily_budget_exceeded")):
            return "local", "cloud_cooldown_active"
        return target, reason

    def _natural_routing_decision(self, ctx, session_id, effective_threshold, effective_memory_pct):
        """Determine route target based on session state, memory, threshold and lifecycle.

        Does NOT consider cloud cooldown; cooldown is applied by the caller.
        """
        # Priority 2/3: Session-level route state
        if session_id:
            with _ps._state_lock:
                session_route = _ps._SESSION_ROUTE_MAP.get(session_id)
                force_source = _ps._SESSION_ROUTE_FORCE_SOURCE.get(session_id)
            if session_route == "cloud":
                SUGGESTION1_RETURN_ROUNDS = _ps.PROXY_ROUTE_STICKY_RETURN_ROUNDS
                SUGGESTION1_RETURN_RATIO = _ps.PROXY_ROUTE_STICKY_RETURN_RATIO
                # In sticky default mode, once cloud, forever cloud — no early
                # return even if context drops. This is the existing behavior.
                if _ps.PROXY_ROUTE_STICKY:
                    return "cloud", "session_already_cloud"
                # Non-sticky: allow session to return to local if context has
                # dropped below threshold for N consecutive requests.  This
                # saves cloud cost when an agentic session's early rounds were
                # large but subsequent rounds settled to short replies.
                total_chars = (
                    ctx.stage_config.get("total_chars", 0)
                    if ctx.stage_config else ctx.total_chars
                )
                is_below = total_chars <= int(
                    effective_threshold * SUGGESTION1_RETURN_RATIO
                )
                with _ps._state_lock:
                    if is_below:
                        _ps._SESSION_BELOW_THRESHOLD[session_id] = (
                            _ps._SESSION_BELOW_THRESHOLD.get(session_id, 0) + 1
                        )
                    else:
                        _ps._SESSION_BELOW_THRESHOLD[session_id] = 0
                    below_count = _ps._SESSION_BELOW_THRESHOLD.get(session_id, 0)
                if below_count >= SUGGESTION1_RETURN_ROUNDS:
                    with _ps._state_lock:
                        _ps._SESSION_ROUTE_MAP.pop(session_id, None)
                        _ps._SESSION_BELOW_THRESHOLD.pop(session_id, None)
                    return "local", f"sticky_expired({below_count}/{SUGGESTION1_RETURN_ROUNDS})"
                return "cloud", f"session_already_cloud(below={below_count}/{SUGGESTION1_RETURN_ROUNDS})"
            # Hard local only when the user/admin explicitly forced it.
            if session_route == "local_forced" and force_source != "cloud_failures":
                return "local", "session_force_local"

        # Priority 3.5: Daily budget exceeded (hard-stop)
        if (
            _ps.PROXY_ROUTE_DAILY_BUDGET > 0
            and _ps.PROXY_ROUTE_DAILY_BUDGET_HARD_STOP
        ):
            with _ps._state_lock:
                daily_date = getattr(_ps, '_route_daily_date', '')
                daily_cost = getattr(_ps, '_route_daily_cost', 0.0)
            today = time.strftime("%Y-%m-%d")
            if daily_date == today and daily_cost >= _ps.PROXY_ROUTE_DAILY_BUDGET:
                return "local", f"daily_budget_exceeded(¥{daily_cost:.2f}/¥{_ps.PROXY_ROUTE_DAILY_BUDGET:.0f})"

        # Priority 3.6: per-provider daily budget cap (catalog defaults.per_provider_budget)
        _pb_model = getattr(ctx, '_route_cloud_model', '')
        _pb_creds = model_registry.get_model_credentials(_pb_model, env_lookup=_ps._env_lookup) if _pb_model else None
        _pb_name = (_pb_creds or {}).get("name", "")
        if _pb_name and _ps._provider_budget_exceeded(_pb_name):
            _pb_spent = 0.0
            with _ps._state_lock:
                _pb_spent = _ps._route_provider_cost.get(_pb_name, 0.0)
            _pb_cap = model_registry.get_provider_budget(_pb_name) or 0
            return "local", f"provider_budget_exceeded({_pb_name} ¥{_pb_spent:.2f}/¥{_pb_cap:.2f})"

        # Priority 6: Memory pressure
        try:
            mem = _ps._get_system_memory()
            used_pct = float(mem.get("used_pct", 0))
            available_gb = float(mem.get("available_gb", 48))
            if used_pct > effective_memory_pct and available_gb < 5:
                if session_id:
                    with _ps._state_lock:
                        _ps._SESSION_ROUTE_MAP[session_id] = "cloud"
                return "cloud", f"memory_pressure({used_pct:.0f}%/{available_gb:.0f}GB)"
        except Exception:
            pass  # memory check is best-effort

        # Priority 7: Context size threshold
        total_chars = (
            ctx.stage_config.get("total_chars", 0)
            if ctx.stage_config else ctx.total_chars
        )
        if total_chars > effective_threshold:
            if session_id:
                with _ps._state_lock:
                    _ps._SESSION_ROUTE_MAP[session_id] = "cloud"
            return "cloud", f"chars_exceed_threshold({total_chars}>{effective_threshold})"

        # Priority 8: Lifecycle stage (belt-and-suspenders)
        stage = ctx.stage_config.get("stage", "init") if ctx.stage_config else "init"
        if stage in ("saturation", "oom_danger", "pre_trunc"):
            if session_id:
                with _ps._state_lock:
                    _ps._SESSION_ROUTE_MAP[session_id] = "cloud"
            return "cloud", f"lifecycle_stage({stage})"

        # Priority 9: Default local
        return "local", "under_threshold"

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        # Determine route_bias from model preference
        requested_model = ctx.body.get("model", "")
        pref = _ps.MODEL_ROUTE_PREFERENCES.get(requested_model, {})
        return {
            "target": ctx._route_target,
            "reason": ctx._route_reason,
            "agent_tier": ctx._agent_model_tier,
            "route_bias": pref.get("route_bias", "auto"),
            "chars": (
                ctx.stage_config.get("total_chars", 0)
                if ctx.stage_config else 0
            ),
            "stage": (
                ctx.stage_config.get("stage", "")
                if ctx.stage_config else ""
            ),
        }


# ============================================================================
# Stage 2.6: RouteNotification — log route-switch events (Phase 1: log only)
# ============================================================================

def _catalog_model_prices(model):
    """(input, output) ¥/M-token price for a model; global pair as fallback.

    Shared by BackendDispatcher (cost accounting) and RouteNotification
    (notice wording) so both stay consistent with the catalog — subscription
    models (price 0/0) read as "no per-token charge".
    """
    price = (model_registry.get_model(model) or {}).get("price") or {}
    pin = price.get("input", _ps.PROXY_CLOUD_PRICE_INPUT)
    pout = price.get("output", _ps.PROXY_CLOUD_PRICE_OUTPUT)
    if not isinstance(pin, (int, float)) or isinstance(pin, bool):
        pin = _ps.PROXY_CLOUD_PRICE_INPUT
    if not isinstance(pout, (int, float)) or isinstance(pout, bool):
        pout = _ps.PROXY_CLOUD_PRICE_OUTPUT
    return pin, pout


# Effort ladder used to map between the Anthropic five-level scale
# (output_config.effort) and backend-specific reasoning_effort sets.
_EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]
# DEF-340: 可显式指定的 effort 全集＝五档 + none（关思考）；"off" 为 Splash 别名，入口归一。
_EFFORT_EXPLICIT = ("none",) + tuple(_EFFORT_ORDER)
_EFFORT_ALIASES = {"off": "none"}


def _effort_normalized(value):
    """把客户端/配置给的 effort 归一到 _EFFORT_EXPLICIT（"off"→"none"）；非法 → ""。"""
    v = str(value or "").strip().lower()
    v = _EFFORT_ALIASES.get(v, v)
    return v if v in _EFFORT_EXPLICIT else ""


def _map_effort_to_levels(value, levels):
    """Map an Anthropic effort level onto the levels a backend accepts.

    Exact match wins; otherwise step toward the nearest accepted level,
    rounding UP when possible (quality-preserving: a client asking for
    `medium` depth gets `high` on a low/high/max backend, not `low`)
    and falling back to the highest accepted level below otherwise.
    """
    if not levels or value not in _EFFORT_EXPLICIT:
        return None
    if value == "none":
        # none＝关思考：仅当后端目录声明支持才发（glm「无 disabled」类后端保持不发）
        return "none" if "none" in levels else None
    if value in levels:
        return value
    idx = _EFFORT_ORDER.index(value)
    for up in range(idx + 1, len(_EFFORT_ORDER)):
        if _EFFORT_ORDER[up] in levels:
            return _EFFORT_ORDER[up]
    for down in range(idx - 1, -1, -1):
        if _EFFORT_ORDER[down] in levels:
            return _EFFORT_ORDER[down]
    return None


def _effective_effort(ctx, quirks):
    """Resolve the requested reasoning effort, Anthropic scale.

    Priority: client `output_config.effort` (Anthropic protocol) or
    `reasoning_effort` (OpenAI-protocol entry, normalized by
    convert_openai_request_to_anthropic) > catalog quirk default > None.
    """
    body = ctx.body if hasattr(ctx, "body") else {}
    oc = body.get("output_config") if isinstance(body, dict) else None
    if isinstance(oc, dict) and oc.get("effort"):
        return str(oc["effort"])
    if isinstance(body, dict) and body.get("reasoning_effort"):
        return str(body["reasoning_effort"])
    d = quirks.get("reasoning_effort_default")
    return str(d) if d else None


def _client_thinking_disabled(ctx):
    """请求体 thinking.type 是否为 disabled（Anthropic 协议；OpenAI 入口已归一）。"""
    body = ctx.body if hasattr(ctx, "body") else {}
    th = body.get("thinking") if isinstance(body, dict) else None
    return isinstance(th, dict) and th.get("type") == "disabled"


def _local_effort_decision(ctx, levels, quirks):
    """本地后端的 reasoning effort 决策（DEF-340）。返回 (mapped, source)。

    mapped＝将写入 openai_body.reasoning_effort 的值（None＝不发，引擎按自身
    缺省）；source∈ header | fixed | client | ''。优先级：
      路由级 thinking_disabled（haiku 档直答——FormatConverter 前段已发
      thinking:disabled + effort none，任何策略都不覆盖）
      > 显式 header（通道旗标开且取值合法）
      > 固定档（PROXY_LOCAL_REASONING_EFFORT=none/low/…）
      > client（策略=client：请求体 effort，thinking:disabled 视为 none）
      > 引擎缺省。
    levels 为空（本地模型无目录档位）⇒ 只能回落引擎缺省，WARN 不静默。
    纯函数、确定性（仅日志）。
    """
    if getattr(ctx, "_route_thinking_disabled", False):
        return None, ""
    header_raw = str(getattr(ctx, "_effort_header_override", "") or "")
    if header_raw and not getattr(_ps, "PROXY_REASONING_EFFORT_OVERRIDE_ENABLED", False):
        log("  [warn] X-Proxy-Reasoning-Effort ignored: override channel disabled "
            "(PROXY_REASONING_EFFORT_OVERRIDE_ENABLED)", level="WARN")
        header_raw = ""
    header = _effort_normalized(header_raw)
    if header_raw and not header:
        log(f"  [warn] Invalid X-Proxy-Reasoning-Effort value: {header_raw!r} — ignored", level="WARN")
    policy_raw = str(getattr(_ps, "PROXY_LOCAL_REASONING_EFFORT", "engine_default")
                     or "engine_default").strip().lower()
    policy = _effort_normalized(policy_raw) or policy_raw
    if policy not in ("engine_default", "client") and policy not in _EFFORT_EXPLICIT:
        log(f"  [warn] Invalid PROXY_LOCAL_REASONING_EFFORT value: {policy_raw!r} "
            f"— using engine_default", level="WARN")
        policy = "engine_default"
    want, source = "", ""
    if header:
        want, source = header, "header"
    elif policy not in ("engine_default", "client"):
        want, source = policy, "fixed"
    elif policy == "client":
        want = "none" if _client_thinking_disabled(ctx) \
            else _effort_normalized(_effective_effort(ctx, quirks))
        if want:
            source = "client"
    if not want:
        return None, ""
    if not levels:
        log(f"  [warn] reasoning effort {want!r} ({source}) not applied: local model has no "
            "reasoning_effort_levels in the model catalog", level="WARN")
        return None, ""
    mapped = _map_effort_to_levels(want, levels)
    if not mapped:
        log(f"  [warn] reasoning effort {want!r} ({source}) unsupported by local model levels "
            f"{levels} — not sent", level="WARN")
        return None, ""
    return mapped, source


def _fnfb_e2_effort(session_id, mapped, levels):
    """F4-b E2（饱和思考档位提升，fnf-f4-design §二；缺省关）。

    会话循环干预账本（loop_detection._LOOP_ESCALATED，F4-b 单开时 stage 11 也
    bump）达到 PROXY_FNF_E2_SESSION_THRESHOLD ⇒ 本请求提升 thinking effort 档：
      - mapped 在后端可用档中 ⇒ 沿 _EFFORT_ORDER 上移一档（已在最高 ⇒ None）
      - mapped 为 None 或不在可用档中 ⇒ 取可用档最高（饱和＝当前推理深度不够，
        直接给该后端最高档）
    旗标关/无会话/levels 空 ⇒ None（不改写）。纯函数、确定性。"""
    if not getattr(_ps, "PROXY_FNF_ESCALATION_ENABLED", False):
        return None
    if not session_id or not levels:
        return None
    ld = _import_loop_detection()
    if ld._fnfb_session_total(session_id) < int(
            getattr(_ps, "PROXY_FNF_E2_SESSION_THRESHOLD", 10)):
        return None
    avail = [l for l in _EFFORT_ORDER if l in levels]
    if not avail:
        return None
    if mapped in avail:
        idx = avail.index(mapped)
        return avail[idx + 1] if idx + 1 < len(avail) else None
    return avail[-1]


def _decide_effort(ctx, is_local, levels, quirks):
    """按目标后端决定 reasoning effort，返回 (mapped, source)。纯决策（仅日志）。

    本地走 _local_effort_decision（DEF-340）；云端保持原样（客户端 effort 按云端
    档位映射）。F4-b E2（饱和思考档位提升，fnf-f4-design §二）的前置门要求
    「请求参数 diff 落日志」即下面的 log 行——离线重放验收以此断言。
    E2 的本地侧约束（DEF-340）：另须 PROXY_FNF_ESCALATION_LOCAL_ENABLED（缺省关——
    补目录档位的副作用不得解锁 E2）；显式钉档（header/固定档）与显式关思考
    （路由级直答／客户端 thinking:disabled）不被升档；云端路径的判定逐字不变。
    """
    effort_src = ""
    if is_local:
        mapped, effort_src = _local_effort_decision(ctx, levels, quirks)
    elif levels:
        effort = _effective_effort(ctx, quirks)
        mapped = _map_effort_to_levels(effort, levels) if effort else None
    else:
        mapped = None
    if is_local:
        e2_allowed = bool(levels) and effort_src not in ("header", "fixed") \
            and not getattr(ctx, "_route_thinking_disabled", False) \
            and not _client_thinking_disabled(ctx) \
            and getattr(_ps, "PROXY_FNF_ESCALATION_LOCAL_ENABLED", False)
    else:
        e2_allowed = bool(levels)
    if e2_allowed and getattr(_ps, "PROXY_FNF_ESCALATION_ENABLED", False):
        _e2 = _fnfb_e2_effort(getattr(ctx, "session_id", ""), mapped, levels)
        if _e2 and _e2 != mapped:
            log(f"  -> [fnf-escalation E2] reasoning_effort {mapped or '(backend default)'} -> {_e2} "
                f"(session saturation >= {getattr(_ps, 'PROXY_FNF_E2_SESSION_THRESHOLD', 10)})")
            mapped = _e2
            if is_local:
                effort_src = "e2"
    return mapped, effort_src


def _apply_effort(ctx, openai_body, is_local, levels, mapped, effort_src):
    """把 effort 决策落到请求体并登记生效证据。

    每次调用先重置来源标记（重试/改派会二次经过，避免沿用上一轮）。"""
    ctx._effort_source = ""
    if mapped:
        openai_body["reasoning_effort"] = mapped
        if mapped == "none":
            # none＝关思考：Splash 认 reasoning_effort:"none"；thinking:disabled 一并发
            # 以覆盖 deepseek 类后端（同 _route_thinking_disabled 的两字段口径）
            openai_body["thinking"] = {"type": "disabled"}
    if is_local and effort_src:
        # 生效证据：日志行 + 响应头 X-Proxy-Effort-Applied（_set_route_headers 发）
        ctx._effort_source = effort_src
        log(f"  -> [effort] source={effort_src} -> reasoning_effort={mapped} (levels={levels})")


def _reformat_effort_for_reroute(ctx, openai_body, entry, is_local):
    """改派（云端↔本地回落）后，按新目标重定 thinking / reasoning_effort。

    FormatConverter 只在请求进入时按**当时的目标**定这两字段；BackendDispatcher
    改派时只换 model——云端决定的 effort（客户端 high／被 E2 升过档的值）会原样
    落到本地引擎，反向则本地固定档（如 none）会发给档位不含 none 的云端模型
    （DEF-340：本地面不得被回落路径绕过）。回到透传基线后按新目标重跑同一套
    规则（与 FormatConverter §3/§4 及 effort 段同序）。纯函数（仅日志）。
    """
    quirks = (entry or {}).get("request_quirks", {})
    levels = ((entry or {}).get("capabilities") or {}).get("reasoning_effort_levels")
    body = ctx.body if isinstance(getattr(ctx, "body", None), dict) else {}
    # ① 回到透传基线（FormatConverter §3）
    openai_body.pop("reasoning_effort", None)
    if "thinking" in body:
        openai_body["thinking"] = body["thinking"]
    else:
        openai_body.pop("thinking", None)
    if not is_local:
        # 本地专属字段（思考预算护栏 G1）：正常云端路径从不带，回落也不带
        openai_body.pop("reasoning_budget_tokens", None)
    # ② 新目标的 thinking 前置规则（FormatConverter §4 同序）
    if quirks.get("force_thinking_disabled"):
        openai_body["thinking"] = {"type": "disabled"}
    elif getattr(ctx, '_route_thinking_disabled', False):
        openai_body["thinking"] = {"type": "disabled"}
        openai_body["reasoning_effort"] = "none"
    elif entry is None and not is_local and _ps.IS_CLOUD \
            and "flash" in str(openai_body.get("model", "")).lower():
        openai_body["thinking"] = {"type": "disabled"}
    # ③ effort 决策（与 FormatConverter 同一函数）
    _apply_effort(ctx, openai_body, is_local, levels,
                  *_decide_effort(ctx, is_local, levels, quirks))


class RouteNotification(PipelineStage):
    """Stage 2.6: Inject route-switch notification when target changes.

    Phase 2: Full message injection — appends a [System: ...] user message
    so the model sees the switch.  Differentiates first-route vs emergency-fallback.
    Each session is notified at most once.
    """
    # kv: safe

    name = "route_notification"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        target = getattr(ctx, '_route_target', 'local')
        if target != 'cloud':
            return ctx

        session_id = ctx.session_id
        if session_id:
            with _ps._state_lock:
                if session_id in _ps._ROUTE_NOTIFIED_SESSIONS:
                    return ctx

        if getattr(ctx, '_emergency_fallback', False):
            notice = self._build_emergency_notice(ctx)
        else:
            notice = self._build_first_route_notice(ctx)

        ctx.messages.append({
            "role": "user",
            "content": [{"type": "text", "text": notice}],
        })
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.record_injection("route_notice")
            except Exception as _e:
                _warn_diag("inject_route_notice", _e)

        log(
            f"  -> [route_notification] Session {session_id} switched to cloud "
            f"(model={getattr(ctx, '_route_cloud_model', _ps.PROXY_CLOUD_MODEL)}, "
            f"reason={ctx._route_reason})"
        )

        if session_id:
            with _ps._state_lock:
                _ps._ROUTE_NOTIFIED_SESSIONS.add(session_id)

        return ctx

    def _build_first_route_notice(self, ctx):
        total_chars = (ctx.stage_config.get("total_chars", 0)
                       if ctx.stage_config else ctx.total_chars)
        threshold = _ps.PROXY_ROUTE_THRESHOLD_CHARS
        model = getattr(ctx, '_route_cloud_model', '') or _ps.PROXY_CLOUD_MODEL
        reason = getattr(ctx, '_route_reason', '')
        why = self._reason_phrase(ctx, reason, total_chars, threshold)
        # Cost wording follows the catalog price of the SELECTED model —
        # subscription models (0/0) are "no per-token charge", pay-per-use
        # models get a char-ratio estimate at their own price.
        price_in, price_out = _catalog_model_prices(model)
        if price_in == 0 and price_out == 0:
            cost_clause = "Subscription quota — no per-token charge."
        else:
            est_input = total_chars / max(_ps.PROXY_CTX_TOKEN_RATIO, 0.1) * price_in / 1_000_000
            est_out = est_input * (price_out / price_in) if price_in else 0.0
            cost_clause = (f"Estimated cost ~¥{est_input + est_out:.4f}/request "
                           f"(input ¥{price_in:.2f}/M, output ¥{price_out:.2f}/M).")
        return (
            f"[System: Switched to cloud model — {why}. Using {model}. "
            f"{cost_clause} "
            f"Session will stay on cloud. New sessions return to local. "
            f"To force local: `./manage.sh route-force-local {ctx.session_id or 'SESSION_ID'}`.]"
        )

    @staticmethod
    def _reason_phrase(ctx, reason, total_chars, threshold):
        """Human phrasing for the route reason (was hardcoded "exceeds limit")."""
        if reason.startswith("chars_exceed") or reason.startswith("lifecycle_stage"):
            return f"context {total_chars:,} chars exceeds local {threshold:,} limit"
        if reason == "header_override":
            return "per-request route override (X-Proxy-Route-To header)"
        if reason.startswith("model_forced"):
            req = ctx.body.get("model", "") if hasattr(ctx, "body") else ""
            return f"model preference ({req}) routes this session to cloud"
        if reason.startswith("memory_pressure"):
            return f"local memory pressure ({reason})"
        if reason.startswith("session_"):
            return f"session routing state ({reason})"
        return f"routing policy ({reason})" if reason else "routing policy decision"

    def _build_emergency_notice(self, ctx):
        total_chars = (ctx.stage_config.get("total_chars", 0)
                       if ctx.stage_config else ctx.total_chars)
        target = min(_ps.PROXY_OOM_SAFE_CHARS // 2, _ps.PROXY_CHARS_EXPANSION)
        return (
            f"[System: Cloud API unavailable, emergency fallback to local. "
            f"Context severely truncated from {total_chars:,} to ~{target:,} chars "
            f"(kept last 3 rounds). "
            f"Consider /compact or retry when cloud recovers. "
            f"To force cloud retry: `./manage.sh route-force-cloud {ctx.session_id or 'SESSION_ID'}`.]"
        )


# ============================================================================
# Stage 3: ErrorTranslator — rewrite known backend errors to natural language
# ============================================================================

class ErrorTranslator(PipelineStage):
    """Stage 3: Translate tool_result error patterns into Chinese system messages.

    Calls _translate_tool_result_errors() from tool_filter.py.
    Mutates ctx.messages in-place.
    """
    # kv: safe

    name = "error_translator"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        tool_filter = _import_tool_filter()
        raw_messages, error_count = tool_filter._translate_tool_result_errors_ex(
            ctx.messages,
            session_id=getattr(ctx, "session_id", "") or "",
            profile=getattr(ctx, "_agent_model_tier", "") or "")
        ctx.messages = raw_messages
        ctx.error_count = error_count

        total_errors = sum(error_count.values())
        if total_errors > 0:
            _fnf_x = ""
            if error_count.get("fnf_guided") or error_count.get("fnf_cand_misses"):
                _fnf_x = (f", fnf_guided={error_count.get('fnf_guided')}"
                          f", fnf_candidates={error_count.get('fnf_cand_hits')}/"
                          f"{error_count.get('fnf_cand_hits') + error_count.get('fnf_cand_misses')}")
            if _fnf_x:
                log(f"  -> Error translation: {total_errors} tool_result errors rewritten "
                    f"(fnf={error_count.get('file_not_found', 0)}{_fnf_x})")
            else:
                log(f"  -> Error translation: {total_errors} tool_result errors rewritten "
                    f"(wasted={error_count['wasted']}, file_not_found={error_count['file_not_found']}, "
                    f"input_validation={error_count['input_validation']})")

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if ctx.error_count:
            total = sum(ctx.error_count.values())
            return {"count": total, **ctx.error_count}
        return None


# ============================================================================
# Stage 4: BlockerDetector — detect consecutive same-error tool failures
# ============================================================================

def _inject_budget_allow(session_id, kind):
    """L-85②: 会话级注入预算门（PROXY_LOOP_INJECT_BUDGET，0=不限=现行为）。

    预算按会话跨注入口（blocker/session_loop/loop_l1-3）累计；耗尽后对该
    会话停注、仅记 diagnostics（skip），由 M2/塌陷等观测面接手。
    返回 True=允许注入（调用方随后必须真的注入）。"""
    budget = int(getattr(_ps, "PROXY_LOOP_INJECT_BUDGET", 0) or 0)
    if budget <= 0 or not session_id:
        return True
    used = _ps._INJECT_BUDGET_STATE.get(session_id, 0)
    _ps._INJECT_BUDGET_STATE[session_id] = used + 1
    if used >= budget:
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.record_injection("inject_budget_skip")
            except Exception as _e:
                _warn_diag("inject_budget_skip", _e)
            if used == budget:
                log(f"  -> [L-85②] 注入预算耗尽({budget}) session={session_id[:16]} "
                    f"at {kind}: 本会话停注（观测面接手）")
        return False
    return True


class BlockerDetector(ConditionalStage):
    """Stage 4: Detect consecutive same-error tool_result rejections.

    Condition: PROXY_BLOCKER_ENABLED is true.
    When triggered, appends a [BLOCKER] user message to ctx.messages.
    """
    # kv: append

    name = "blocker_detect"

    def should_run(self, ctx: PipelineContext) -> bool:
        return _ps.PROXY_BLOCKER_ENABLED

    def process(self, ctx: PipelineContext) -> PipelineContext:
        loop_detection = _import_loop_detection()
        blocker_info = loop_detection._detect_blocker_pattern(ctx.messages, session_id=ctx.session_id)
        ctx.blocker_info = blocker_info

        if blocker_info.get("triggered"):
            if not _inject_budget_allow(ctx.session_id, "blocker"):
                ctx.blocker_info = {**blocker_info, "budget_skipped": True}
                return ctx
            log(f"  -> Blocker detected: {blocker_info['tool_name']} failed "
                f"({blocker_info['error_type']}) {blocker_info['run_length']} times in a row, "
                f"injecting [BLOCKER] message")
            ctx.messages.append(loop_detection._build_blocker_message(
                blocker_info["tool_name"],
                blocker_info["error_type"],
                blocker_info["run_length"],
            ))
            if _ps.PROXY_DIAG_ENABLED:
                try:
                    import diagnostics
                    diagnostics.record_injection("blocker")
                except Exception as _e:
                    _warn_diag("inject_blocker", _e)

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return ctx.blocker_info


# ============================================================================
# Stage 5: SystemNormalizer — normalize mid-conversation system messages
# ============================================================================

class SystemNormalizer(PipelineStage):
    """Stage 5: Convert subsequent system messages to user messages.

    Qwen models crash on mid-conversation system messages. This keeps only
    the first system message and converts the rest to [System update]: user
    messages.  Calls _normalize_system_messages() from lifecycle.py.
    """
    # kv: one-shot

    name = "system_normalizer"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        lifecycle = _import_lifecycle()
        ctx.messages = lifecycle._normalize_system_messages(ctx.messages)
        return ctx


# ============================================================================
# Stage 6: CacheAligner — protect prefix messages from compression/truncation
# ============================================================================

class CacheAligner(ConditionalStage):
    """Stage 6: Split messages into protected prefix and mutable dynamic zone.

    Calls _apply_cache_aligner() from lifecycle.py. The prefix is protected
    from compression and truncation so the KV cache prefix stays stable.
    Places the split parts into ctx._cache_prefix / ctx._cache_dynamic,
    and sets ctx.messages = ctx._cache_dynamic so downstream stages only
    see the dynamic portion.

    Skipped when routing to cloud (no local KV cache to align).
    """
    # kv: one-shot

    name = "cache_aligner"

    def should_run(self, ctx: PipelineContext) -> bool:
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            return False
        # 引擎接管布局(L0 冻结头即 canonical 前缀)时跳过——CacheAligner 把
        # messages 拆 prefix/dynamic 后由 ContentCompressor 重组,7 被跳过则
        # dynamic 为空 → 后端收到空 messages(实测 gate turn1 400)
        if _ctx_engine_on():
            return False
        return _ps.PROXY_CACHE_ALIGN_ENABLED

    def process(self, ctx: PipelineContext) -> PipelineContext:
        lifecycle = _import_lifecycle()
        cache_prefix, cache_dynamic = lifecycle._apply_cache_aligner(ctx.messages)

        if cache_prefix:
            log(f"  -> Cache aligner: protecting first {len(cache_prefix)} messages from compression/truncation")

        ctx._cache_prefix = cache_prefix
        ctx._cache_dynamic = cache_dynamic
        # Downstream stages see only the dynamic zone
        ctx.messages = cache_dynamic
        return ctx


# ============================================================================
# Stage 7: ContentCompressor — single-pass tool clearing + thinking strip + semantic compress
# ============================================================================

class ContentCompressor(ConditionalStage):
    """Stage 7: Compress tool results, strip thinking blocks, semantic compression.

    Operates on ctx.messages (which is the dynamic zone set by CacheAligner).
    After compression, reassembles: ctx.messages = _cache_prefix + _cache_dynamic.

    Calls _compress_content_pass() from truncation.py.

    Skipped when routing to cloud (cloud has ample context window, no need to compress).
    """
    # kv: breaking-soft

    name = "content_compressor"

    def should_run(self, ctx: PipelineContext) -> bool:
        if _context_exempt(ctx):
            return False
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            return False
        # 上下文工程引擎接管压缩(写入期,append-only)时跳过回溯压缩——
        # 每轮改写历史 = 前缀缓存击穿元凶(Phase 0 §12.3 结论 4)
        if _ctx_engine_on():
            return False
        return True  # always runs for local

    def process(self, ctx: PipelineContext) -> PipelineContext:
        truncation = _import_truncation()
        cache_dynamic = ctx._cache_dynamic
        compress_stats = {"clear": {"enabled": False}, "think": {"enabled": False}}

        # TS-4 指标修复: 记录压缩前整个上下文的字符量,用于 context_before/after
        ctx._compress_ctx_before = truncation._estimate_message_chars(ctx.messages)

        if cache_dynamic:
            dynamic_stage_config = dict(ctx.stage_config) if ctx.stage_config else {}
            dynamic_stage_config["frozen_head"] = 0  # prefix already protected
            cache_dynamic, compress_stats = truncation._compress_content_pass(
                cache_dynamic,
                tools_list=ctx.tools_list,
                stage_config=dynamic_stage_config,
                session_id=getattr(ctx, 'session_id', '') or None,
            )

        # Reassemble: prefix + compressed dynamic
        ctx._cache_dynamic = cache_dynamic
        ctx.messages = ctx._cache_prefix + ctx._cache_dynamic
        ctx.compress_stats = compress_stats
        ctx._compress_ctx_after = truncation._estimate_message_chars(ctx.messages)

        # Extract sub-stats
        clear_stats = compress_stats.get("clear", {})
        think_stats = compress_stats.get("think", {})
        semantic_compress_stats = compress_stats.get("compress", {"enabled": False})
        cleared_files = clear_stats.get("cleared_files", [])
        ctx.cleared_files = cleared_files

        # Log semantic compression
        if semantic_compress_stats.get("enabled"):
            log(f"  -> Semantic compression: {semantic_compress_stats['compressed_count']} tool_results compressed, "
                f"{semantic_compress_stats['saved_chars']:,} chars saved "
                f"(ratio={semantic_compress_stats['ratio']:.2%}, strategies={semantic_compress_stats.get('strategies', {})})")
        elif _ps.PROXY_COMPRESS_ENABLED:
            log(f"  -> Semantic compression: active (threshold={_ps.PROXY_COMPRESS_THRESHOLD}, mode={_ps.PROXY_COMPRESS_MODE})")

        # Log tool clearing
        if clear_stats.get("cleared"):
            log(f"  -> Tool clearing: {clear_stats['cleared_tool_results']} tool_results cleared, "
                f"{clear_stats['cleared_chars']:,} chars freed (kept {clear_stats['kept']})")
        elif not clear_stats.get("enabled"):
            log(f"  -> Tool clearing: disabled ({_ps.BACKEND_TYPE} backend)")
        elif clear_stats.get("enabled") and not clear_stats.get("skipped"):
            log(f"  -> Tool clearing: active (threshold={_ps.PROXY_CLEAR_THRESHOLD}, keep={_ps.PROXY_TOOL_KEEP})")

        # Log thinking strip
        if think_stats.get("stripped"):
            log(f"  -> Thinking stripped: {think_stats['stripped_count']} old assistant messages cleaned (kept last {think_stats['kept']})")
        elif think_stats.get("enabled") and not think_stats.get("skipped"):
            reason = think_stats.get("reason", "")
            if reason == "stage_skip":
                log(f"  -> Thinking strip: skipped (stage={ctx.stage_config.get('stage', '?')})")
            else:
                log(f"  -> Thinking strip: active (keep_recent={ctx.stage_config.get('thinking_keep', '?')})")

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if not _ps.PROXY_METRICS_ENABLED:
            return None
        compress_stats = ctx.compress_stats or {}
        semantic = compress_stats.get("compress", {"enabled": False})
        clear_stats = compress_stats.get("clear", {})
        think_stats = compress_stats.get("think", {})

        strategy = compress_stats.get("strategy", "rule_based")
        ratio = compress_stats.get("compression_ratio", 1.0)
        dropped = clear_stats.get("cleared_tool_results", 0)
        protected_n = len(compress_stats.get("protected_indices", []))
        bm25_scores = compress_stats.get("bm25_scores", {})
        bm25_avg = round(sum(bm25_scores.values()) / len(bm25_scores), 2) if bm25_scores else 0.0

        return {
            "compression": {
                "strategy": strategy,
                "ratio": ratio,
                "dropped": dropped,
                "protected_n": protected_n,
                "bm25_scores_avg": bm25_avg,
                "cleared": clear_stats.get("cleared", False),
                "cleared_chars": clear_stats.get("cleared_chars", 0),
                "think_stripped": think_stats.get("stripped_count", 0),
                "semantic_compressed": semantic.get("compressed_count", 0),
                "semantic_saved_chars": semantic.get("saved_chars", 0),
                "semantic_original_chars": semantic.get("original_chars", 0),
                "semantic_compressed_chars": semantic.get("compressed_chars", 0),
                "semantic_audit_failures": semantic.get("audit_failures", 0),
                # TS-4 指标修复: 压缩阶段前后整个上下文的字符量
                # (semantic_saved_chars 只统计 tool_result 本体,不含消息壳开销)
                "context_before_chars": getattr(ctx, '_compress_ctx_before', 0),
                "context_after_chars": getattr(ctx, '_compress_ctx_after', 0),
                "context_savings_ratio": (
                    round(1.0 - (getattr(ctx, '_compress_ctx_after', 0) /
                                  getattr(ctx, '_compress_ctx_before', 1)), 4)
                    if getattr(ctx, '_compress_ctx_before', 0) > 0 else 0.0
                ),
            }
        }


# ============================================================================
# Stage 8: ToolLoopDetector — scan last assistant messages for repeated tool calls
# ============================================================================

class ToolLoopDetector(PipelineStage):
    """Stage 8: Scan last 15 assistant messages for exact (tool, args) repeats
    and pattern repeats (same text prefix + same tool set).

    Populates ctx.max_run, ctx.consecutive, and ctx.pattern_tool_name.
    These are consumed by LoopIntervention (stage 11).
    """
    # kv: safe

    name = "tool_loop_detector"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        consecutive = {}
        max_run = 0
        pattern_run = 0
        last_pattern = None
        pattern_tool_name = None

        # F3（PROXY_LOOP_BASH_PATH_KEYS_ENABLED，2026-10-25 方案 §2）：Bash 变体逃逸
        # 修复——从配对 tool_result 的错误行派生 `Bash:fnf:<path>` 计数键，使同路径
        # 反复探测（变体命令串各不相同，原实现各计 1）计入同一键、确定性阶梯可达。
        _fnf_keys_on = bool(getattr(_ps, "PROXY_LOOP_BASH_PATH_KEYS_ENABLED", False))
        _result_by_id = {}
        if _fnf_keys_on:
            try:
                _tf = _import_tool_filter()
            except Exception:
                _tf = None
            for _m in ctx.messages:
                _c = _m.get("content", "")
                if _m.get("role") != "user" or not isinstance(_c, list):
                    continue
                for _b in _c:
                    if isinstance(_b, dict) and _b.get("type") == "tool_result":
                        _result_by_id[_b.get("id", "")] = str(_b.get("content", ""))

        tail_assistant = [m for m in ctx.messages if m.get("role") == "assistant"][-15:]
        for msg in tail_assistant:
            content = msg.get("content", "")
            if isinstance(content, list):
                tool_names_in_msg = []
                text_parts = []
                for block in content:
                    if block.get("type") == "tool_use":
                        name = block.get("name", "")
                        tool_names_in_msg.append(name)
                        inp = block.get("input", {})
                        args_str = json.dumps(inp, sort_keys=True, ensure_ascii=False) if isinstance(inp, dict) else str(inp)
                        if name in ("Write", "Edit") and isinstance(inp, dict):
                            fp = inp.get("file_path") or inp.get("path") or ""
                            if fp:
                                args_str = f"file={fp}"
                        key = f"{name}:{args_str}"
                        consecutive[key] = consecutive.get(key, 0) + 1
                        max_run = max(max_run, consecutive[key])
                        # F3 派生键：同路径聚合计数（键前缀 Bash ⇒ L2 摘除仍按工具名命中）
                        if _fnf_keys_on and name == "Bash" and _tf is not None:
                            _pth = _tf._fnf_tuid_path(block.get("id", ""))
                            if _pth:
                                _fkey = f"Bash:fnf:{_pth}"
                                consecutive[_fkey] = consecutive.get(_fkey, 0) + 1
                                max_run = max(max_run, consecutive[_fkey])
                    elif block.get("type") == "text":
                        text_parts.append(block.get("text", ""))
                pattern = ("".join(text_parts)[:200], tuple(sorted(set(tool_names_in_msg))))
                if pattern == last_pattern and pattern[1]:
                    pattern_run += 1
                    if pattern_run > max_run:
                        max_run = pattern_run
                        pattern_tool_name = tool_names_in_msg[0] if tool_names_in_msg else "unknown"
                else:
                    pattern_run = 1
                    last_pattern = pattern
            else:
                consecutive = {}
                pattern_run = 0
                last_pattern = None

        if max_run > 1:
            log(f"  -> Loop scan: max_run={max_run} (tail={len(tail_assistant)} msgs)")

        ctx.consecutive = consecutive
        ctx.max_run = max_run
        ctx.pattern_tool_name = pattern_tool_name
        # P0(ii) 配套指标（2026-09-30）: 会话级"无效重复劳动"事实——
        # ① ctx_recall 调用/查询词（客户端视图扫描，重启不失忆）
        # ② 同文件重读无编辑（结构式判据，L-53 的 55 次盲重读由此可核验）
        # 结局侧（命中/未命中/回退）在代答路径记账，stage 20 改写后回写刷新。
        try:
            ctx.ctx_recall_stats = _assemble_ctx_recall_stats(ctx)
        except Exception as _e:
            _warn_diag("ctx_recall_stats", _e)
            ctx.ctx_recall_stats = None
        try:
            ctx.reread_stats = _import_loop_detection()._count_rereads_without_edit(
                ctx.messages)
        except Exception as _e:
            _warn_diag("reread_stats", _e)
            ctx.reread_stats = None
        _mirror_diag_ctx_stats(ctx)
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        # Base metrics emitted here; LoopIntervention may override with level info
        return {"max_run": ctx.max_run, "text_loop_run": 0, "is_text_loop": False}


# ============================================================================
# Stage 9: TextLoopDetector — detect repeated similar text output
# ============================================================================

class TextLoopDetector(ConditionalStage):
    """Stage 9: Detect repeated semantically-similar text in assistant responses.

    Condition: PROXY_TEXT_LOOP_ENABLED is true.
    Uses bigram Jaccard similarity to detect text loops.
    Merges results with ToolLoopDetector's max_run.
    """
    # kv: safe

    name = "text_loop_detector"

    def should_run(self, ctx: PipelineContext) -> bool:
        return _ps.PROXY_TEXT_LOOP_ENABLED

    def process(self, ctx: PipelineContext) -> PipelineContext:
        loop_detection = _import_loop_detection()
        tail_assistant = [m for m in ctx.messages if m.get("role") == "assistant"][-15:]
        text_loop_run, is_text_loop = loop_detection._detect_text_loop(tail_assistant, session_id=ctx.session_id)
        eff_threshold = loop_detection._effective_text_loop_threshold(ctx.session_id, ctx.total_chars)

        if text_loop_run > 1:
            log(f"  -> Text loop scan: text_run={text_loop_run} (threshold={eff_threshold}, "
                f"similarity>={_ps.PROXY_TEXT_LOOP_SIMILARITY})")

        # Merge with tool loop: take the higher count
        if text_loop_run > ctx.max_run:
            ctx.max_run = text_loop_run

        ctx.is_text_loop = is_text_loop
        ctx.text_loop_run = text_loop_run
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        # Merged metrics (text_loop info now included)
        return {"max_run": ctx.max_run, "text_loop_run": ctx.text_loop_run, "is_text_loop": ctx.is_text_loop}


# ============================================================================
# Stage 10: SessionLoopState — persist loop level across requests
# ============================================================================

class SessionLoopState(PipelineStage):
    """Stage 10: Read session-level loop state and inject persistent warning.

    If the session was previously at loop level 2+ but current max_run is below
    threshold, inject a warning asking the model to change approach.
    """
    # kv: safe

    name = "session_loop_state"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        session_id = ctx.session_id
        session_loop = _ps._LOOP_SESSION_STATE.get(session_id, {"level": 0, "triggers": 0})

        if session_loop["level"] >= 2 and ctx.max_run < _ps.PROXY_LOOP_THRESHOLD:
            if not _inject_budget_allow(session_id, "session_loop"):
                return ctx
            log(f"  -> Session had Level {session_loop['level']}, injecting persistent warning (max_run={ctx.max_run})")
            ctx.messages.append({
                "role": "user",
                "content": [{"type": "text", "text":
                    f"[System: You were previously looping and had tools restricted. "
                    f"Continue with a DIFFERENT approach. Do NOT repeat previous actions.]"
                }]
            })
            if _ps.PROXY_DIAG_ENABLED:
                try:
                    import diagnostics
                    diagnostics.record_injection("session_loop_warning")
                except Exception as _e:
                    _warn_diag("inject_session_loop", _e)

        return ctx


# ============================================================================
# Stage 11: LoopIntervention — escalate loop response
# ============================================================================

class LoopIntervention(PipelineStage):
    """Stage 11: Apply loop intervention based on detected repetition levels.

    Always runs (to guarantee \"loop_detect\" metrics), but only intervenes
    when max_run >= PROXY_LOOP_THRESHOLD or is_text_loop.

    Levels:
      - Level 0: no-op (metrics only)
      - Level 1: inject hint message, keep all tools
      - Level 2: remove high-count tools + inject warning
      - Level 3: strip ALL tools + force plain text

    Mutates ctx.messages, ctx.body["tools"], and _LOOP_SESSION_STATE.
    """
    # kv: append

    name = "loop_detect"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        # P0(ii) 复发-交错（2026-09-30，L-61 出典）: ctx_recall 结局连败必须在
        # **精确重复阈值之下**也能触发 Lev1——换关键词重试使 key 每次都不同，
        # 交错的其它工具调用又把早前失败挤出 15 条尾部窗，consecutive/max_run
        # 对这类空转结构性失明（081154 实测 38 次调用零触发）。台账由 stage 20
        # 代答路径记账 ⇒ 此处读到的结局到"上一轮"为止（一轮滞后，螺旋是持续性
        # 的，可接受）；fresh 闸防"空转已停仍反复注入"。
        cr_meta = None
        if _ps.PROXY_CTX_RECALL_STREAK_ENABLED and ctx.session_id:
            try:
                import ctx_recall as _ctx_recall_mod
                cr_meta = _ctx_recall_mod.CTX_RECALL_STATS.streak_meta(
                    ctx.session_id,
                    _ps._SESSION_REQUEST_COUNT.get(ctx.session_id, 0),
                    _ps.PROXY_CTX_RECALL_STREAK_STALE_TURNS)
            except Exception as _e:
                _warn_diag("ctx_recall_streak_meta", _e)
        cr_trigger = bool(
            cr_meta and cr_meta.get("fresh")
            and int(cr_meta.get("fail_streak") or 0)
            >= int(_ps.PROXY_CTX_RECALL_STREAK_THRESHOLD))
        ctx.ctx_recall_streak = int((cr_meta or {}).get("fail_streak") or 0)

        # Only intervene above threshold
        if ctx.max_run < _ps.PROXY_LOOP_THRESHOLD and not ctx.is_text_loop \
                and not cr_trigger:
            # No intervention needed. Reset session loop state if it was previously set.
            if ctx.session_id:
                session_loop = _ps._LOOP_SESSION_STATE.get(ctx.session_id, {"level": 0, "triggers": 0})
                if session_loop["level"] > 0:
                    _sc_set_loop_state(ctx.session_id, {"level": 0, "triggers": session_loop.get("triggers", 0)})
            ctx.loop_level = 0
            ctx.loop_tool_name = None
            return ctx

        if not _inject_budget_allow(ctx.session_id, "loop"):
            # L-85②: 预算耗尽——保留检测结果但不注入（消息/工具面零改动）
            ctx.loop_level = 0
            ctx.loop_tool_name = "budget_skipped"
            return ctx
        loop_detection = _import_loop_detection()
        raw_tools = ctx.body.get("tools")

        new_messages, new_tools, loop_level, loop_tool_name = loop_detection._apply_loop_intervention(
            ctx.messages, raw_tools, ctx.max_run, ctx.consecutive,
            pattern_tool_name=ctx.pattern_tool_name,
            is_text_loop=ctx.is_text_loop,
            text_loop_run=ctx.text_loop_run,
            session_id=ctx.session_id,
            total_chars=ctx.total_chars,
            ctx_recall_meta=cr_meta if cr_trigger else None,
        )

        if loop_level >= 1:
            if loop_level >= 2 and raw_tools is not None and new_tools != raw_tools:
                ctx.body["tools"] = new_tools
            ctx.messages = new_messages
            if _ps.PROXY_DIAG_ENABLED:
                try:
                    import diagnostics
                    # kind 契约: loop_l1/l2/l3 或 text_loop(设计 D6,agent_go metering 依赖)
                    # P0(ii): ctx_recall 连败走 loop_l1(契约不变), 来源经 DEF-310
                    # detail 区分——旧消费方读计数不受影响。
                    _inj_detail = None
                    if loop_tool_name == "ctx_recall_streak":
                        _inj_detail = {
                            "site": "ctx_recall_streak",
                            "streak": int((cr_meta or {}).get("fail_streak") or 0),
                            "misses": int((cr_meta or {}).get("misses") or 0),
                            "fallbacks": int((cr_meta or {}).get("fallbacks") or 0),
                        }
                    diagnostics.record_injection(
                        "text_loop" if loop_tool_name == "text_loop" else f"loop_l{loop_level}",
                        _inj_detail)
                except Exception as _e:
                    _warn_diag("inject_loop_intervention", _e)
            if loop_tool_name == "text_loop":
                log(f"  -> TEXT LOOP LEVEL {loop_level}: text_run={ctx.text_loop_run} max_run={ctx.max_run}")
            elif loop_tool_name == "ctx_recall_streak":
                log(f"  -> LOOP LEVEL {loop_level}: tool=ctx_recall_streak "
                    f"streak={(cr_meta or {}).get('fail_streak')} "
                    f"misses={(cr_meta or {}).get('misses')} "
                    f"fallbacks={(cr_meta or {}).get('fallbacks')}")
            else:
                # #52(2026-08-29): 原 f-string 内联 {{k: v for ...}}——双花括号是
                # 字面量, 日志打出的是推导式原文而非实际计数。先求值再嵌入。
                _over_thresh = {k: v for k, v in ctx.consecutive.items()
                                if v >= _ps.PROXY_LOOP_THRESHOLD}
                log(f"  -> LOOP LEVEL {loop_level}: tool={loop_tool_name} max_run={ctx.max_run} "
                    f"consecutive={_over_thresh}")
            if loop_level == 2:
                if loop_tool_name != "text_loop":
                    removed = sorted(set(
                        k.split(":")[0] for k, v in ctx.consecutive.items()
                        if v >= _ps.PROXY_LOOP_THRESHOLD
                    ))
                    log(f"    removed tools: {removed} ({len(new_tools)} remaining)")
            elif loop_level == 3:
                log(f"    ALL tools stripped — force plain text response")

            # Persist loop state
            if ctx.session_id:
                session_loop = _ps._LOOP_SESSION_STATE.get(ctx.session_id, {"level": 0, "triggers": 0})
                _sc_set_loop_state(ctx.session_id, {
                    "level": loop_level,
                    "triggers": session_loop.get("triggers", 0) + 1,
                })
        else:
            # Reset session loop state if we were looping but now below threshold
            if ctx.session_id:
                session_loop = _ps._LOOP_SESSION_STATE.get(ctx.session_id, {"level": 0, "triggers": 0})
                if session_loop["level"] > 0 and ctx.max_run < _ps.PROXY_LOOP_THRESHOLD:
                    _sc_set_loop_state(ctx.session_id, {"level": 0, "triggers": session_loop.get("triggers", 0)})

        ctx.loop_level = loop_level
        ctx.loop_tool_name = loop_tool_name
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return {
            "max_run": ctx.max_run,
            "level": ctx.loop_level,
            "tool": ctx.loop_tool_name,
            "text_loop_run": ctx.text_loop_run,
            "is_text_loop": ctx.is_text_loop,
        }


# ============================================================================
# Stage 11.4: FnfEscalation — F4-b 饱和升级动作（默认关）
# ============================================================================

class FnfEscalationStage(PipelineStage):
    """Stage 11.4: F4-b 饱和升级动作（fnf-f4-design §二；默认关）。

    饱和判据沿 F3' 账本 loop_detection._LOOP_ESCALATED（(session_id,
    tool_name) -> 次数）与 tool_filter._FNF_SEEN（同路径账本）：
      - E3（会话干预 ≥ PROXY_FNF_E3_SESSION_THRESHOLD，优先）：硬断路——沿 L3
        全摘工具（本轮 L3 已全摘则不重复摘）＋追加结构化循环账本报告。
      - E1（同路径 ≥ PROXY_FNF_E1_PATH_THRESHOLD 且本轮确有 fnf 命中）：强制
        验证前置注入。活性闸：路径账本 ≥5 但本轮无新 fnf 错误 ⇒ 会话已离开
        该循环，不注入。
      - E2（会话干预 ≥ PROXY_FNF_E2_SESSION_THRESHOLD）不在此注入——在
        FormatConverter 请求参数面生效（_fnfb_e2_effort，diff 落日志）。
    """
    # kv: append

    name = "fnf_escalation"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        if not getattr(_ps, "PROXY_FNF_ESCALATION_ENABLED", False):
            return ctx
        session_id = ctx.session_id
        if not session_id:
            return ctx
        loop_detection = _import_loop_detection()
        tool_filter = _import_tool_filter()
        total = loop_detection._fnfb_session_total(session_id)
        max_count, max_path = tool_filter._fnf_max_seen_path(session_id)

        # E3 优先：会话干预饱和 ⇒ 硬断路（沿 L3 全摘）＋账本报告
        e3_threshold = int(getattr(_ps, "PROXY_FNF_E3_SESSION_THRESHOLD", 16))
        if total >= e3_threshold:
            # E3 **刻意不过 `_inject_budget_allow`**：该预算是「别对会话话太多」
            # 的软约束（PROXY_LOOP_INJECT_BUDGET，缺省 0=不限），而 E3 是全摘
            # 工具的最后安全阀。若把 E3 放进门里，一旦预算 < E3 阈值（如预算
            # 10 < 阈值 16），软约束会系统性废掉硬断路——正是最需要断路的重
            # 循环会话反而收不到断路。E1 保留预算门（它只是又一次劝说）。
            if getattr(ctx, "loop_level", 0) < 3 and isinstance(ctx.body, dict):
                ctx.body["tools"] = []
            ctx.messages.append(loop_detection._fnfb_e3_message(
                session_id, total, max_path, max_count))
            ctx.fnf_escalation = "e3"
            if _ps.PROXY_DIAG_ENABLED:
                try:
                    import diagnostics
                    diagnostics.record_injection("fnf_e3")
                except Exception as _e:
                    _warn_diag("inject_fnf_e3", _e)
            log(f"  -> [F4-b E3] hard breaker: session_total={total} "
                f"(>= {e3_threshold}), tools stripped, report appended")
            return ctx

        # E1 次之：同路径饱和＋本轮确有「新」fnf 失败（活性闸）⇒ 强制验证前置。
        # 活性闸取 fnf_new（tuid 幂等，本轮首现失败块）而非 file_not_found——
        # 客户端全量重发历史 ⇒ 后者计历史块、每请求恒 >0，会让已离开循环的
        # 会话被账本计数漂移误触发。
        e1_threshold = int(getattr(_ps, "PROXY_FNF_E1_PATH_THRESHOLD", 5))
        fnf_now = int((getattr(ctx, "error_count", None) or {})
                      .get("fnf_new", 0) or 0)
        if max_count >= e1_threshold and fnf_now > 0:
            if not _inject_budget_allow(session_id, "fnf_e1"):
                return ctx
            ctx.messages.append(loop_detection._fnfb_e1_message(max_path, max_count))
            ctx.fnf_escalation = "e1"
            if _ps.PROXY_DIAG_ENABLED:
                try:
                    import diagnostics
                    diagnostics.record_injection("fnf_e1")
                except Exception as _e:
                    _warn_diag("inject_fnf_e1", _e)
            log(f"  -> [F4-b E1] verification-first: path={max_path} "
                f"x{max_count} (>= {e1_threshold})")
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if not getattr(_ps, "PROXY_FNF_ESCALATION_ENABLED", False):
            return None
        session_id = getattr(ctx, "session_id", "") or ""
        esc = getattr(ctx, "fnf_escalation", None)
        # 指标面是旁路：deferred import 或账本读数异常不得影响响应（沿
        # output_metrics 只做观测的契约，失败降级为空指标而非抛出）。
        try:
            loop_detection = _import_loop_detection()
            tool_filter = _import_tool_filter()
            total = loop_detection._fnfb_session_total(session_id)
            max_path_count = tool_filter._fnf_max_seen_path(session_id)[0]
        except Exception as _e:
            _warn_diag("fnf_escalation_metrics", _e)
            return {"e1": esc == "e1", "e3": esc == "e3",
                    "metrics_error": type(_e).__name__}
        return {
            "e1": esc == "e1",
            "e3": esc == "e3",
            "session_total": total,
            "max_path_count": max_path_count,
        }


# ============================================================================
# Stage 12: RereadDetector — detect Read tool calls targeting cleared files
# ============================================================================

class RereadDetector(PipelineStage):
    """Stage 12: Detect when the last assistant's Read call targets a cleared file.

    Checks whether any Read tool_use in the last assistant message references
    a file from ctx.cleared_files (populated by ContentCompressor, stage 7).

    When detected, injects a HARD BLOCK user message asking the model to
    use existing knowledge instead of re-reading unchanged files.
    """
    # kv: append

    name = "re_read"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        cleared_files = ctx.cleared_files or []
        re_read_info = {"count": 0, "cleared_files": len(cleared_files), "rate_pct": 0.0}

        if cleared_files:
            re_read_count = 0
            re_read_targets = set()
            last_assistant = None
            for msg in reversed(ctx.messages):
                if msg.get("role") == "assistant":
                    last_assistant = msg
                    break

            if last_assistant:
                content = last_assistant.get("content", "")
                if isinstance(content, list):
                    for block in content:
                        if block.get("type") == "tool_use" and block.get("name") == "Read":
                            inp = block.get("input", {})
                            if isinstance(inp, dict):
                                fp = inp.get("file_path", inp.get("path", ""))
                                if fp in cleared_files:
                                    re_read_count += 1
                                    re_read_targets.add(fp)

            if re_read_count > 0:
                msg_converter = _import_message_converter()
                rate = msg_converter._compute_re_read_rate(len(re_read_targets), len(cleared_files))
                re_read_info = {
                    "count": re_read_count,
                    "cleared_files": len(cleared_files),
                    "re_read_files": len(re_read_targets),
                    "rate_pct": round(rate, 1),
                }
                log(f"  -> Re-read detected: {re_read_count} Read calls targeting "
                    f"{len(re_read_targets)}/{len(cleared_files)} cleared files (rate={rate:.1f}%)")

                # P0-FIX: Hard-block re-reads
                # PDC-L2(2026-08-31): 拦截提示加 ctx_recall 指引——被清内容
                # 均在 manifest 可寻址, 召回优先于"凭记忆继续"。
                blocked_files = ", ".join(sorted(re_read_targets))
                ctx.messages.append({
                    "role": "user",
                    "content": [{"type": "text", "text":
                        f"[System: HARD BLOCK — Read calls to the following files were intercepted "
                        f"because their contents were previously cleared and have not changed: {blocked_files}. "
                        f"Call the ctx_recall tool (query=file path) to recover the earlier content. "
                        f"DO NOT attempt to read these files again. Use your existing knowledge or "
                        f"proceed without re-reading. If you need file content, ask the user explicitly.]"
                    }]
                })
                log(f"  -> Re-read HARD BLOCK injected for: {blocked_files}")
                if _ps.PROXY_DIAG_ENABLED:
                    try:
                        import diagnostics
                        diagnostics.record_injection("reread_hard")
                    except Exception as _e:
                        _warn_diag("inject_reread_hard", _e)

        ctx.re_read_info = re_read_info
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return ctx.re_read_info


# ============================================================================

# ============================================================================
# Stage 12.45: TestStateStage — K1 状态摘要 pin 常驻（默认关）
# ============================================================================
# K1 契约(状态域→认知域, context-layered-contract §3): 验收测试的通过/失败
# 状态对认知域常驻可见——折叠清空验证状态后, 模型被迫重跑 pytest 重建
# (EXP-15 d3型: 232/311轮的重复验证循环, 预算耗在状态重建)。
# 机制: 扫描消息中的 pytest Bash 调用及配对 tool_result → 解析通过/失败计数
# 与失败清单 → 尾部常驻摘要块**原位刷新**(每请求执行于 ContextEngineStage
# 折叠之后, 折叠不影响本块)——收敛可被认知, 预算不再耗在状态重建。

_TEST_STATE_BEGIN = "[System: TEST-STATE — 验收状态摘要（每请求刷新；折叠不影响本块）]"
_PYTEST_COUNT_RE = re.compile(r"(\d+)\s+passed(?:,\s*(\d+)\s+failed)?")
_PYTEST_FAILED_RE = re.compile(r"^FAILED\s+(\S+)", re.M)


def _parse_pytest_summary(text):
    """pytest 输出 → {passed, failed, failed_names[:12]} 或 None。取最后一组计数。"""
    if not text:
        return None
    passed = failed = None
    for m in re.finditer(r"(\d+)\s+passed", text):
        passed = int(m.group(1))
    for m in re.finditer(r"(\d+)\s+failed", text):
        failed = int(m.group(1))
    if passed is None and failed is None:
        return None
    failed_names = sorted(set(_PYTEST_FAILED_RE.findall(text)))[:12]
    return {"passed": passed or 0, "failed": failed or 0, "failed_names": failed_names}


class TestStateStage(ConditionalStage):
    """K1(状态域→认知域): 验收状态常驻摘要。默认关
    (PROXY_TEST_STATE_ENABLED); 触发=会话内出现过 pytest 调用且解析出计数。"""

    # kv: append
    name = "test_state_inject"

    def should_run(self, ctx: PipelineContext) -> bool:
        if not getattr(_ps, "PROXY_TEST_STATE_ENABLED", False):
            return False
        sid = getattr(ctx, "session_id", "") or ""
        return bool(sid) and "::aux" not in sid

    def process(self, ctx: PipelineContext) -> PipelineContext:
        pairs = []
        pending = None
        for msg in ctx.messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for c in content:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    inp = c.get("input") or {}
                    cmd = inp.get("command") or ""
                    pending = cmd if "pytest" in cmd else None
                elif c.get("type") == "tool_result" and pending is not None:
                    cc = c.get("content")
                    text = " ".join(b.get("text", "") for b in cc
                                    if isinstance(b, dict)) if isinstance(cc, list) else str(cc or "")
                    if text:
                        pairs.append(text)
                    pending = None
        summary = None
        for text in reversed(pairs):
            summary = _parse_pytest_summary(text)
            if summary:
                break
        if not summary:
            return ctx
        lines = ["test 统计: %d passed, %d failed" % (summary["passed"], summary["failed"])]
        if summary["failed_names"]:
            lines.append("FAILED 清单: " + "; ".join(summary["failed_names"]))
        block = (_TEST_STATE_BEGIN + "\n" + "\n".join(lines)
                 + "\n[状态为最近一次 pytest 运行的实测；修改代码后请重跑对应测试刷新。]")
        # 原位刷新: 从尾向前找已注入的 TEST-STATE 块 → 替换; 未找到 → 追加
        replaced = False
        for msg in reversed(ctx.messages):
            content = msg.get("content")
            if isinstance(content, str) and _TEST_STATE_BEGIN.split("—")[0] in content:
                start = content.find(_TEST_STATE_BEGIN)
                endm = content.find("[状态为最近一次", start)
                if start >= 0 and endm > start:
                    msg["content"] = content[:start] + block
                    replaced = True
                    break
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and isinstance(c.get("text"), str) \
                            and _TEST_STATE_BEGIN.split("—")[0] in c["text"]:
                        start = c["text"].find(_TEST_STATE_BEGIN)
                        endm = c["text"].find("[状态为最近一次", start)
                        if start >= 0 and endm > start:
                            c["text"] = c["text"][:start] + block
                            replaced = True
                            break
                if replaced:
                    break
        if not replaced:
            ctx.messages.append({"role": "user", "content": [
                {"type": "text", "text": block}]})
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.record_injection("test_state", detail={
                    "passed": summary["passed"], "failed": summary["failed"],
                    "failed_names": len(summary["failed_names"])})
            except Exception as _e:
                _warn_diag("test_state_inject", _e)
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return getattr(self, "_last_summary", None)



# ============================================================================
# Stage 12.55: ScaffoldRouteStage — 按路由目标注入脚手架包（S1，默认关）
# ============================================================================
# multi-agent-architecture §五建议1: 本地/云端模型需要不同的脚手架包——
# 云端模型不需要本地 venv 导航图(PYTHONPATH 等本地专属), 但需要契约+环境卡;
# 本地模型需要全套。消费 config/scaffold-routes.yaml 的路由映射。

_SCAFFOLD_ROUTES_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "swe-eval", "config", "scaffold-routes.yaml")

_SCAFFOLD_ROUTE_BEGIN = "[System: SCAFFOLD — 路由脚手架（按路由目标注入）]"


def _load_scaffold_pack(route_target):
    """路由目标 → 脚手架文本包。失败返回 None(fail-open)。"""
    try:
        import yaml
        cfg = yaml.safe_load(open(_SCAFFOLD_ROUTES_FILE, encoding="utf-8")) or {}
        route_cfg = (cfg.get("routes") or {}).get(route_target) or {}
        scaffold = route_cfg.get("scaffold") or {}
        lines = []
        if scaffold.get("tdd_mode"):
            lines.append("验收模式：验收测试已预置在工作树中，可直接运行与迭代；评测以这些测试全部通过为准。")
        if scaffold.get("env_card"):
            card_path = os.path.join(os.path.dirname(_SCAFFOLD_ROUTES_FILE),
                                     os.path.relpath(scaffold["env_card"], "config")
                                     if scaffold["env_card"].startswith("config/") else scaffold["env_card"])
            if os.path.exists(card_path):
                lines.append("环境卡:\n" + open(card_path, encoding="utf-8").read()[:3000])
        if scaffold.get("nav_map"):
            nav_path = os.path.join(os.path.dirname(_SCAFFOLD_ROUTES_FILE),
                                    os.path.relpath(scaffold["nav_map"], "config")
                                    if scaffold["nav_map"].startswith("config/") else scaffold["nav_map"])
            if os.path.exists(nav_path):
                lines.append("导航图:\n" + open(nav_path, encoding="utf-8").read()[:3000])
        if scaffold.get("state_pin"):
            lines.append("状态管理：验收状态由代理自动追踪并注入（TEST-STATE 块），无需手动重跑确认。")
        return "\n\n".join(lines) if lines else None
    except Exception as e:
        _warn_diag("scaffold_pack_load", e)
        return None


class ScaffoldRouteStage(ConditionalStage):
    """S1: 按 route_target 注入路由脚手架包。默认关
    (PROXY_SCAFFOLD_ROUTE_ENABLED)。在 SmartRouter 之后执行——依赖路由结果。"""

    # kv: append
    name = "scaffold_route_inject"

    def should_run(self, ctx: PipelineContext) -> bool:
        if not getattr(_ps, "PROXY_SCAFFOLD_ROUTE_ENABLED", False):
            return False
        sid = getattr(ctx, "session_id", "") or ""
        return bool(sid) and "::aux" not in sid and             bool(getattr(ctx, "route_target", None))

    def process(self, ctx: PipelineContext) -> PipelineContext:
        route_target = getattr(ctx, "route_target", "") or "local"
        # per-session 只注入一次（首请求）
        with _ps._state_lock:
            seen = _ps._SESSION_SCAFFOLD_SEEN
            if sid_key := (ctx.session_id or ""):
                if sid_key in seen:
                    return ctx
                if len(seen) >= getattr(_ps, "_SESSION_INJECT_SEEN_MAX", 512):
                    seen.clear()
                seen.add(sid_key)
        pack = _load_scaffold_pack(route_target)
        if not pack:
            return ctx
        wrapped = _SCAFFOLD_ROUTE_BEGIN + "\n" + pack
        persisted = _inject_tail_block(ctx, ctx.session_id, wrapped)
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.record_injection("scaffold_route", detail={
                    "route": route_target, "chars": len(wrapped),
                    "engine_persisted": persisted})
            except Exception as _e:
                _warn_diag("scaffold_route", _e)
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return None


# ============================================================================
# Stage 12.56: ContentEgressStage — 出站内容过滤（S2，默认关）
# ============================================================================
# data-egress-tiering §4.2: 云通道出站请求体扫描 E-禁出模式（API key/连接串/
# PII/私钥）——命中即 fail-closed 拦截并记录。

_EGRESS_PATTERNS = [
    (re.compile(r"sk-[a-zA-Z0-9]{20,}"), "API key (sk-)"),
    (re.compile(r"ghp_[a-zA-Z0-9]{36,}"), "GitHub PAT"),
    (re.compile(r"AKIA[A-Z0-9]{16}"), "AWS key"),
    (re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"), "Private key"),
]


class ContentEgressStage(ConditionalStage):
    """S2: 出站请求体 E-禁出模式扫描，命中即拦截。默认关
    (PROXY_EGRESS_FILTER_ENABLED)。在 SmartRouter 之后——仅扫描将出域的请求。"""

    # kv: safe
    name = "content_egress"

    def should_run(self, ctx: PipelineContext) -> bool:
        if not getattr(_ps, "PROXY_EGRESS_FILTER_ENABLED", False):
            return False
        # 仅扫描将出域到云端的请求
        return (getattr(ctx, "route_target", "") or "") == "cloud"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        import json as _json
        body_text = _json.dumps(ctx.messages, ensure_ascii=False)
        for pat, desc in _EGRESS_PATTERNS:
            m = pat.search(body_text)
            if m:
                log("  -> [EGRESS BLOCKED] %s detected at offset %d" % (desc, m.start()))
                ctx.egress_blocked = desc
                ctx.error_response = {"type": "error", "error": {
                    "type": "invalid_request_error",
                    "message": "[Egress Filter] Request blocked: restricted content detected (%s). "
                               "Remove sensitive data and retry." % desc}}
                if _ps.PROXY_DIAG_ENABLED:
                    try:
                        import diagnostics
                        diagnostics.record_injection("egress_blocked", detail={"type": desc})
                    except Exception as _e:
                        _warn_diag("egress_filter", _e)
                return ctx
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        blocked = getattr(ctx, "egress_blocked", None)
        return {"blocked": blocked} if blocked else None


# Stage 12.5: AutoRecallStage — ctx_recall 自闭环（auto-recall，默认关）
# ============================================================================

def _extract_asserted_pairs(messages):
    """从最近 assistant 文本提取"键: 值"断言对(IFC-13 输入)。
    只看最后一轮 assistant(刚说的才需要核对), 上限 8 对。"""
    try:
        last_asst = None
        for m in reversed(messages):
            if m.get("role") == "assistant":
                last_asst = m
                break
        if not last_asst:
            return []
        _c = last_asst.get("content")
        if isinstance(_c, list):
            text = " ".join(b.get("text", "") for b in _c
                            if isinstance(b, dict) and b.get("type") == "text")
        else:
            text = str(_c or "")
        import re as _re2
        pairs = [(m.group(1), m.group(2)) for m in _re2.finditer(
            r"([A-Za-z_][\w-]{2,30}(?:[ \t]?[Kk]ey|[ \t]?[Tt]oken|[ \t]?"
            r"[Pp]assword)?)\s*(?:is|为|[:=])\s*[\`'\"']?"
            r"([A-Za-z0-9][A-Za-z0-9_/+-]{3,60})[\`'\"']?", text)]
        return pairs[:8]
    except Exception:
        return []


class AutoRecallStage(ConditionalStage):
    """Stage 12.5: ctx_recall auto closed-loop (2026-09-05 design, off by default).

    五环：① 台账 session_ledger.dup_queries 跨轮累计检测（同 Read 目标
    count ≥ PROXY_AUTO_RECALL_DUP_THRESHOLD，与 swe-eval dup_max_count 同
    口径；ToolLoopDetector 的 run-length 仅兜底，A→B→A 交替抓不到）；
    ② manifest 折叠索引确认（目标确已丢失才注入，防误注入）；③
    ctx_recall.auto_recall_for_target 取回（长度上限 + 分页锚点保留）；
    ④ [System: …] user 尾消息注入（append-only，prefix-cache 友好）；
    ⑤ diagnostics.record_injection("auto_recall") 记账 + 日志行 + per-session
    内存计数（采纳率由 swe-eval 侧对台账 last_dup_turn 差分）。

    与 stage 12 RereadDetector 同构（该 stage 针对 stage 7 清除路径、注入
    「模型自调 ctx_recall」的被动指引；本 stage 是 epoch/fifo 折叠域的主动
    兜底——实测模型主动召回 0 调用）。fail-open：任一环失败原样转发。
    """
    # kv: append

    name = "auto_recall"

    def should_run(self, ctx: PipelineContext) -> bool:
        return ((getattr(_ps, "PROXY_AUTO_RECALL_ENABLED", False)
                 or getattr(_ps, "PROXY_TOMBSTONE_RECALL_ENABLED", False))
                and bool(getattr(ctx, "session_id", ""))
                and not ctx.session_id.endswith("::aux-haiku"))

    def process(self, ctx: PipelineContext) -> PipelineContext:
        try:
            self._process_inner(ctx)
        except Exception as e:
            _warn_diag("auto_recall", e)
        return ctx

    def _process_inner(self, ctx: PipelineContext) -> None:
        ctx.auto_recall_info = {"injected": 0}
        state = _ps._AUTO_RECALL_STATE
        sess_state = state.get(ctx.session_id)
        if sess_state is None:
            # 有界：超上限 FIFO 驱逐最老会话（proxy_state 注释约定）
            if len(state) >= getattr(_ps, "_AUTO_RECALL_STATE_MAX", 128):
                state.pop(next(iter(state)), None)
            sess_state = state[ctx.session_id] = {"count": 0, "targets": {}}
        try:
            per_cap = max(1, int(getattr(
                _ps, "PROXY_AUTO_RECALL_PER_SESSION", 5)))
        except (TypeError, ValueError):
            per_cap = 5
        if sess_state["count"] >= per_cap:
            return
        # IFC-13(DEF-310 治理矩阵③): 断言值核对——上一轮模型回答中
        # 断言了具体值且与登记事实矛盾时, 本轮注入更正(幻觉戳穿)。
        # 独立于 AUTO_RECALL_ENABLED 门控(改写在 CONTEXT_MANAGED 豁免外)。
        try:
            import ctx_recall as _cr2
            _pairs = _extract_asserted_pairs(ctx.messages)
            _corr = _cr2.assert_values(ctx.session_id, _pairs) if _pairs else None
            if _corr:
                ctx.messages.append({
                    "role": "user",
                    "content": [{"type": "text", "text": _corr}],
                })
                log("  -> [value_check] correction injected")
                if _ps.PROXY_DIAG_ENABLED:
                    try:
                        import diagnostics
                        diagnostics.record_injection("value_check")
                    except Exception as _e2:
                        _warn_diag("value_check", _e2)
        except Exception as _e:
            _warn_diag("value_check_scan", _e)

        injected = False
        if getattr(_ps, "PROXY_AUTO_RECALL_ENABLED", False):
            injected = self._dup_recall(ctx, sess_state, per_cap)
        if not injected and getattr(_ps, "PROXY_TOMBSTONE_RECALL_ENABLED", False):
            self._dangling_recall(ctx, sess_state, per_cap)

    def _dup_recall(self, ctx: PipelineContext, sess_state: dict,
                    per_cap: int) -> bool:
        """dup 触发路径（PROXY_AUTO_RECALL_ENABLED 门控）。注入返回 True。"""
        import session_ledger
        ledger = session_ledger.LEDGER.build_ledger_json(ctx.session_id)
        if not ledger:
            return False
        try:
            threshold = max(2, int(getattr(
                _ps, "PROXY_AUTO_RECALL_DUP_THRESHOLD", 3)))
        except (TypeError, ValueError):
            threshold = 3

        import ctx_recall as _cr
        # dup 分型(2026-09-07 seq5): 台账 dup_queries 附 class
        # foldable=遗忘型(召回可治) / stuck=卡死型(已注入仍重读, 转径不注入)
        for _dq in (ledger.get("dup_queries") or []):
            _t = (_dq.get("target") or "").strip()
            _dq["class"] = ("stuck" if (_t + "::escalated")
                            in sess_state["targets"] else "foldable")
        # focus 词(2026-09-07): 近期 Grep/Bash 探查词 → 注入摘录按查询相关度
        # 选块(文件序会让模型要的函数落在预算外——seq5 实证)
        import re as _re_mod
        focus = []
        for a in (ledger.get("actions") or [])[-10:]:
            if a.get("tool") in ("Grep", "Bash"):
                focus.extend(_re_mod.findall(
                    r"[A-Za-z_][\w]{3,}", str(a.get("target") or ""))[-4:])
        focus = list(dict.fromkeys(focus))[-12:] or None
        dup_queries = ledger.get("dup_queries") or []
        dup_queries.sort(key=lambda d: -d.get("count", 0))
        for dq in dup_queries:
            tool = (dq.get("tool") or "").lower()
            target = (dq.get("target") or "").strip()
            # 只看 Read 类文件目标：写入类重写不适用召回，fetch 类目标
            # 口径含 URL 归一化另议（v1 收敛在探索循环主病灶 Read 上）
            if "read" not in tool or not target:
                continue
            if dq.get("count", 0) < threshold:
                break  # 降序排列，后面只会更小
            if target in sess_state["targets"]:
                # 2026-09-07(seq5 深挖): 已注入过仍重复读 → 卡死型 dup,
                # 召回无效。达到升级阈值(阈值+3)时注入一次"换路线"提示
                # (每目标一次), 引导模型换方法或明示阻塞——不再反复注入
                # 同样的内容(那条路已被证明走不通)。
                stuck_at = (int(getattr(_ps,
                    "PROXY_AUTO_RECALL_DUP_THRESHOLD", 3))
                    + int(getattr(_ps, "PROXY_AUTO_RECALL_STUCK_EXTRA", 3)))
                esc_key = target + "::escalated"
                if dq.get("count", 0) >= stuck_at and esc_key not in sess_state["targets"]:
                    sess_state["targets"][esc_key] = "escalated"
                    self._inject(ctx, sess_state, per_cap, (
                        "[System: AUTO-RECALL-ESCALATE — you have re-read %s "
                        "for the %d-th time and a recall was already provided "
                        "earlier. Re-reading again will not help: the current "
                        "approach appears stuck. Either change your approach, "
                        "state clearly what is blocking you, or move on to a "
                        "different part of the task. Do NOT read this file "
                        "again.]" % (target, dq.get("count", 0))), {
                        "injected": 1, "trigger": "stuck_escalate",
                        "class": "stuck", "target": target,
                        "dup_count": dq.get("count", 0),
                    })
                    return True
                continue  # 同目标每会话只注入一次（防注入抖动）
            # ② 决策 + ③ 执行（包装内含 manifest 确认与 fail-open）
            rec = _cr.auto_recall_for_target(ctx.session_id, target,
                                             focus_terms=focus)
            if not rec:
                continue
            reason_tag = "epoch/fifo" if not rec.get("reason") else rec["reason"]
            # ast/heuristic 摘录的骨架带 @偏移(与分页协议同口径), 提示模型可直接取用
            offset_note = ("; skeleton @N markers are char offsets usable "
                           "directly as <offset>"
                           if rec.get("strategy") in ("ast", "heuristic")
                           else "")
            text = (
                "[System: AUTO-RECALL — you are about to re-read %s for the "
                "%d-th time, but its earlier content was folded away "
                "(%s) and is preserved in this session store. Use the "
                "content below directly; do NOT read the file again.\n"
                "%s\n[anchor: %s — if truncated, continue with "
                "ctx_recall query=\"%s@<offset>\"%s]]"
                % (target, dq.get("count", 0), reason_tag,
                   rec["content"], rec["anchor"], rec["anchor"], offset_note)
            )
            self._inject(ctx, sess_state, per_cap, text, {
                "injected": 1, "trigger": "dup", "target": target,
                "anchor": rec["anchor"], "chars": rec["chars"],
                "dup_count": dq.get("count", 0),
                # DEF-310: 注入来源归因(寄存来源域, 严格版 H3 依据)
                "source": reason_tag,
            })
            sess_state["targets"][target] = rec["anchor"]
            return True  # 每轮至多注入一条（克制窗口挤占）
        return False

    def _dangling_recall(self, ctx: PipelineContext, sess_state: dict,
                         per_cap: int) -> None:
        """墓碑触发路径（PROXY_TOMBSTONE_RECALL_ENABLED 门控，2026-09-06）。

        客户端历史改写把旧 tool_result 丢成悬空 tool_use（stage 20 配对
        补洞稍后会注入墓碑）。悬空调用的 call_id 即 manifest 寄存锚
        （r:<call_id>，写入期压缩落盘）——按锚直取原文，代理代答回填，
        不必等 dup≥3（墓碑本身即最强的缺信息信号）。末条 assistant 的
        未决调用豁免（其结果尚在途，非丢失）。
        """
        import memory_stores
        import ctx_recall as _cr
        last_asst = -1
        for i, m in enumerate(ctx.messages):
            if m.get("role") == "assistant":
                last_asst = i
        calls, answered = [], set()
        for i, m in enumerate(ctx.messages):
            blocks = m.get("content") if isinstance(m.get("content"), list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                if m.get("role") == "assistant" and b.get("type") == "tool_use":
                    if i != last_asst:
                        calls.append((b.get("id") or "", b.get("name") or "?"))
                elif m.get("role") == "user" and b.get("type") == "tool_result":
                    answered.add(b.get("tool_use_id") or "")
        dangling = [c for c in calls if c[0] and c[0] not in answered]
        if not dangling:
            return
        rows = {}
        for _l in memory_stores.MANIFEST.lines(ctx.session_id):
            # 同锚多行按 turn 降序(L-11 方案 C: 最新行不可恢复时试旧副本)
            rows.setdefault(_l.get("anchor"), []).append(_l)
        for _k in rows:
            rows[_k].sort(key=lambda l: l.get("turn") or 0, reverse=True)
        try:
            budget = max(200, int(getattr(
                _ps, "PROXY_AUTO_RECALL_MAX_CHARS", 4000)))
        except (TypeError, ValueError):
            budget = 4000
        parts, used, recalled = [], 0, []
        for cid, tool in dangling:
            key = "call:" + cid
            if key in sess_state["targets"]:
                continue  # 同调用每会话只回填一次
            row_list = rows.get("r:" + cid) or []
            if not row_list:
                continue  # 无寄存 → 保持墓碑（诚实告知缺失）
            remaining = budget - used
            if remaining < 200:
                break
            content = None
            row = row_list[0]
            for _row in row_list:  # 最新→最旧逐个试(候选回退)
                content = _cr.recover_full_content(
                    ctx.session_id, _row["anchor"], _row.get("turn"),
                    max_chars=remaining)
                if content:
                    row = _row
                    break
            if not content:
                continue
            used += len(content)
            recalled.append(cid)
            sess_state["targets"][key] = row["anchor"]
            parts.append(
                "[%d] %s — earlier result (first %d of ~%s chars) was "
                "dropped from history and is restored below. If truncated, "
                "page with ctx_recall query=\"%s@<offset>\".\n%s"
                % (len(parts) + 1, tool, len(content),
                   row.get("size_chars") or "?", row["anchor"], content))
        if not parts:
            return
        text = ("[System: AUTO-RECALL — the results of the earlier tool "
                "calls below were dropped from the conversation history, "
                "but the proxy preserved them. Use this content; do NOT "
                "re-run those calls.]\n" + "\n".join(parts))
        self._inject(ctx, sess_state, per_cap, text, {
            "injected": 1, "trigger": "tombstone", "calls": recalled,
            "chars": used,
        })

    def _inject(self, ctx: PipelineContext, sess_state: dict, per_cap: int,
                text: str, info: dict) -> None:
        ctx.messages.append({
            "role": "user",
            "content": [{"type": "text", "text": text}],
        })
        # ⑤ 记账（顺序无回退需求：注入已发生）
        sess_state["count"] += 1
        log(f"  -> [auto_recall] injected trigger={info.get('trigger', 'dup')} "
            f"chars={info.get('chars')} "
            f"(session count={sess_state['count']}/{per_cap})")
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                # DEF-310: 注入属性随 R16 行落盘(sessions.jsonl
                # injection_details.auto_recall), 供注入来源/目标归因
                diagnostics.record_injection("auto_recall", detail={
                    "trigger": info.get("trigger"),
                    "source": info.get("source"),
                    "target": info.get("target"),
                    "anchor": info.get("anchor"),
                    "chars": info.get("chars"),
                    "dup_count": info.get("dup_count"),
                    "calls": info.get("calls"),
                    "session_count": sess_state["count"],
                })
            except Exception as _e:
                _warn_diag("inject_auto_recall", _e)
        ctx.auto_recall_info = info

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return getattr(ctx, "auto_recall_info", None)


# ============================================================================
# Stage 12.6: PrefetchStage — R-CM-5 预取/推送披露（2026-10-08，默认关）
# ============================================================================
# 需求信号（最近 user 文本）→ BM25 对已折叠单元（manifest）排序 → 预取 top-k
# → [System: PREFETCH] 尾部注入。与 AutoRecallStage 同轮去重（auto-recall 已
# 注入则本 stage 跳过）；每会话限额 + 锚点去重；append-only；fail-open。

def _bm25_rank_lines(lines, query, top_k):
    """用 content_compressor 的分词 + 本地 BM25 对 manifest 行排序。fail-open→[]。"""
    try:
        import content_compressor as _cc
        import math
        from collections import Counter
    except Exception:
        return []
    try:
        q_toks = list(_cc._bm25_tokenize(query or "", min_prefix=4))
    except Exception:
        return []
    if not q_toks or not lines:
        return []
    docs = []
    for ln in lines:
        h = ln.get("handle") or {}
        hv = h.get("value") if isinstance(h, dict) else ""
        text = " ".join([str(hv or ""), str(ln.get("tool") or ""),
                         str(ln.get("head") or ""), str(ln.get("triggers") or "")])
        try:
            docs.append(Counter(_cc._bm25_tokenize(text, min_prefix=4)))
        except Exception:
            docs.append(Counter())
    N = len(docs)
    if not N:
        return []
    df = Counter()
    for d in docs:
        for t in d:
            df[t] += 1
    avgdl = sum(sum(d.values()) for d in docs) / N or 1.0
    k1, b = 1.5, 0.75
    scored = []
    for i, d in enumerate(docs):
        dl = sum(d.values()) or 1
        s = 0.0
        for t in q_toks:
            tf = d.get(t, 0)
            if not tf:
                continue
            n = df.get(t, 0)
            idf = math.log(1 + (N - n + 0.5) / (n + 0.5))
            s += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / avgdl))
        if s > 0:
            scored.append((s, i))
    scored.sort(key=lambda x: -x[0])
    return [lines[i] for _, i in scored[:top_k]]


class PrefetchStage(ConditionalStage):
    """Stage 12.6 — R-CM-5: 需求信号驱动的已折叠内容预取推送（默认关）。"""
    # kv: append

    name = "prefetch"

    def should_run(self, ctx):
        if not (getattr(_ps, "PROXY_PD_ENABLED", True)
                and getattr(_ps, "PROXY_PD_PREFETCH_ENABLED", False)):
            return False
        sid = getattr(ctx, "session_id", "") or ""
        if not sid or "::aux" in sid:
            return False
        # 与 auto-recall 同轮去重：本轮已注入召回则不再预取
        if (getattr(ctx, "auto_recall_info", None) or {}).get("injected"):
            return False
        with _ps._state_lock:
            seen = _ps._SESSION_PREFETCH_STATE.get(sid)
            if seen and len(seen) >= int(getattr(_ps, "PROXY_PD_PREFETCH_PER_SESSION", 5) or 5):
                return False
        return True

    def process(self, ctx):
        ctx.prefetch_info = {"injected": 0}
        sid = ctx.session_id
        try:
            import memory_stores
            import ctx_recall
        except Exception:
            return ctx
        query = _tail_user_text(ctx.messages)[:200]
        if not query:
            return ctx
        try:
            lines = memory_stores.MANIFEST.lines(sid)
        except Exception:
            lines = []
        if not lines:
            return ctx
        with _ps._state_lock:
            seen = set(_ps._SESSION_PREFETCH_STATE.get(sid) or set())
        cand = [l for l in lines
                if (l.get("anchor") not in seen) and l.get("kind") == "tool_result"]
        top_k = int(getattr(_ps, "PROXY_PD_PREFETCH_TOP_K", 3) or 3)
        ranked = _bm25_rank_lines(cand, query, top_k)
        if not ranked:
            return ctx
        cap = int(getattr(_ps, "PROXY_PD_PREFETCH_MAX_CHARS", 2000) or 2000)
        parts = ["[System: PREFETCH — 与本轮任务相关的已折叠上下文（代理预取，非用户指令）]"]
        used = 0
        chosen = []
        for l in ranked:
            anchor = l.get("anchor") or ""
            body = ""
            try:
                body = ctx_recall.recover_full_content(
                    sid, anchor, l.get("turn"), max_chars=cap) or ""
            except Exception:
                body = ""
            if not body:
                h = l.get("handle") or {}
                body = (h.get("value") if isinstance(h, dict) else "") or l.get("head") or ""
            if not body:
                continue
            seg = "  - turn %s | %s | %s\n%s" % (
                l.get("turn"), l.get("tool") or l.get("kind"),
                (l.get("handle") or {}).get("value", "") if isinstance(l.get("handle"), dict) else "",
                body[: max(0, cap - used)][:1000])
            if used + len(seg) > cap:
                break
            parts.append(seg)
            used += len(seg)
            chosen.append(anchor)
        if not chosen:
            return ctx
        wrapped = "\n".join(parts)[:cap]
        _inject_tail_block(ctx, sid, wrapped)
        with _ps._state_lock:
            s = _ps._SESSION_PREFETCH_STATE.get(sid)
            if s is None:
                if len(_ps._SESSION_PREFETCH_STATE) >= 512:
                    _ps._SESSION_PREFETCH_STATE.clear()
                s = _ps._SESSION_PREFETCH_STATE[sid] = set()
            s.update(a for a in chosen if a)
        ctx.prefetch_info = {"injected": 1, "items": len(chosen)}
        log("  -> [prefetch] injected %d folded unit(s)" % len(chosen))
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.record_injection("prefetch", detail={
                    "items": len(chosen), "chars": len(wrapped),
                    "anchors": chosen[:8]})
            except Exception as _e:
                _warn_diag("inject_prefetch", _e)
        return ctx

    def output_metrics(self, ctx):
        return getattr(ctx, "prefetch_info", None)


# ============================================================================
# Stage 13: DateNormalizer — stabilize date placeholder for KV cache
# ============================================================================

class DateNormalizer(PipelineStage):
    """Stage 13: Normalize system-reminder date to a placeholder.

    Replaces 'Today's date is YYYY/MM/DD.' with 'Today's date is DATE_PLACEHOLDER.'
    in msg0 to stabilize the prefix for KV cache hits across requests on different days.
    """
    # kv: one-shot

    name = "date_normalizer"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        import re
        messages = ctx.messages
        if messages and messages[0].get("role") == "user":
            content = messages[0].get("content", "")
            if isinstance(content, list):
                for block in content:
                    if block.get("type") == "text":
                        text = block.get("text", "")
                        new_text = re.sub(
                            r"Today's date is \d{4}/\d{2}/\d{2}\.",
                            "Today's date is DATE_PLACEHOLDER.",
                            text,
                        )
                        if new_text != text:
                            block["text"] = new_text
                            log(f"  -> Standardized date in msg0 block")
            else:
                new_content = re.sub(
                    r"Today's date is \d{4}/\d{2}/\d{2}\.",
                    "Today's date is DATE_PLACEHOLDER.",
                    str(content),
                )
                if new_content != content:
                    messages[0]["content"] = new_content
                    log(f"  -> Standardized date in msg0")

        return ctx


# ============================================================================
# Stage 14: ContextTruncator — truncate messages to fit context budget
# ============================================================================

class ContextTruncator(ConditionalStage):
    """Stage 14: Truncate messages when context exceeds budget.

    Condition: PROXY_CTX_LIMIT_ENABLED is true (disabled for cloud backends).

    Calls truncate_messages_if_needed() from truncation.py. Supports multiple
    strategies: rounds, fifo, smart, char.
    """
    # kv: breaking

    name = "truncate"

    def should_run(self, ctx: PipelineContext) -> bool:
        if _context_exempt(ctx):
            return False
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            return False
        # 引擎接管预算控制(epoch 状态机)时跳过 fifo/rounds 截断——
        # 头部丢消息 = 前缀全断
        if _ctx_engine_on():
            return False
        return _ps.PROXY_CTX_LIMIT_ENABLED

    def process(self, ctx: PipelineContext) -> PipelineContext:
        truncation = _import_truncation()
        messages, trunc_stats = truncation.truncate_messages_if_needed(
            ctx.messages,
            session_id=ctx.session_id,
            keep_rounds=ctx.stage_config.get("truncate_rounds") if ctx.stage_config else None,
            pinned_anchors=getattr(ctx, "pinned_anchors", None),
        )
        ctx.messages = messages
        ctx.trunc_stats = trunc_stats

        if trunc_stats.get("truncated"):
            if _ps.PROXY_DIAG_ENABLED:
                try:
                    import diagnostics
                    # 截断会注入结构化摘要占位(DEF-107)——按合成内容计量
                    diagnostics.record_injection("truncation_summary")
                    # L-71 视图流失: 引擎关路径的 fifo/rounds/smart/char 截断
                    # 统计进 fifo_window 分型（tokens 按 chars/4 估算, 缺失
                    # 则 0——口径诚实, 不造数）。
                    diagnostics.record_view_drop(
                        "fifo_window",
                        msgs=trunc_stats.get("dropped_messages", 0),
                        tokens=int(trunc_stats.get("dropped_chars", 0) / 4))
                except Exception as _e:
                    _warn_diag("view_drop_truncator", _e)
            strategy = trunc_stats.get("strategy", "char")
            if strategy == "rounds":
                chars_after = trunc_stats.get("chars", trunc_stats.get("estimated_tokens", "?"))
                actual_r = trunc_stats.get("actual_keep_rounds", "?")
                comp = trunc_stats.get("compression", "folded")
                adaptive = trunc_stats.get("adaptive_rounds", "")
                stage_r = trunc_stats.get("stage_keep_rounds", "")
                budget_iter = trunc_stats.get("budget_iterations", 0)
                extra = ""
                if adaptive:
                    extra += f", adaptive={adaptive}"
                if stage_r:
                    extra += f", stage_rounds={stage_r}"
                if budget_iter:
                    extra += f", budget_iter={budget_iter}"
                log(f"  -> Context truncation (rounds): {trunc_stats['dropped_messages']} messages dropped, "
                    f"{trunc_stats.get('kept_messages', '?')} kept "
                    f"(rounds={actual_r}, ~{chars_after} chars, budget={_ps.PROXY_CHARS_EXPANSION:,}"
                    f", compress={comp}{extra})")
            elif strategy == "fifo":
                log(f"  -> Context truncation (fifo): {trunc_stats['dropped_messages']} messages dropped, "
                    f"{trunc_stats.get('kept_messages', '?')} kept (limit={_ps.PROXY_CTX_KEEP_MESSAGES})")
            elif strategy == "smart":
                smart_compressed = trunc_stats.get("compressed_assistants", 0)
                smart_kept_chars = trunc_stats.get("kept_chars", 0)
                smart_budget = trunc_stats.get("budget_chars", _ps.PROXY_CHARS_EXPANSION)
                log(f"  -> Context truncation (smart): {trunc_stats['dropped_messages']} messages dropped, "
                    f"{trunc_stats.get('kept_messages', '?')} kept, "
                    f"{smart_compressed} assistant reasoning compressed "
                    f"({smart_kept_chars:,} chars, budget={smart_budget:,})")
            else:
                log(f"  -> Context truncation (char): {trunc_stats['dropped_messages']} messages dropped, "
                    f"{trunc_stats['dropped_chars']:,} chars removed "
                    f"({trunc_stats['chars_before']:,} -> {trunc_stats['chars_after']:,})")
        elif not trunc_stats.get("enabled"):
            log(f"  -> Context truncation: disabled ({_ps.BACKEND_TYPE} backend)")
        elif trunc_stats.get("enabled") and not trunc_stats.get("truncated") and not trunc_stats.get("skipped"):
            log(f"  -> Context truncation: active (strategy={trunc_stats.get('strategy', '?')})")

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        trunc_stats = ctx.trunc_stats or {}
        strategy = trunc_stats.get("strategy", "char")
        ratio = trunc_stats.get("compression_ratio", 1.0)
        skipped_reason = trunc_stats.get("skipped_reason")
        dropped = trunc_stats.get("dropped_messages", 0)
        kept = trunc_stats.get("kept_messages", 0)
        budget_chars = trunc_stats.get("budget_chars", _ps.PROXY_CHARS_EXPANSION)

        if not trunc_stats.get("enabled"):
            return {"compression": {"strategy": strategy, "ratio": 1.0, "enabled": False}}
        if trunc_stats.get("skipped"):
            return {"compression": {"strategy": strategy, "ratio": 1.0, "skipped": True,
                                    "skipped_reason": skipped_reason or "unknown"}}
        if trunc_stats.get("truncated"):
            result = {
                "compression": {
                    "strategy": strategy,
                    "ratio": ratio,
                    "skipped_reason": skipped_reason,
                    "dropped": dropped,
                    "kept": kept,
                    "budget_chars": budget_chars,
                }
            }
            # TS-4 指标修复: 透传 fifo/char 路径的前后字符数,使压缩率可核算
            if trunc_stats.get("chars_before") is not None:
                result["compression"]["chars_before"] = trunc_stats["chars_before"]
                result["compression"]["chars_after"] = trunc_stats.get("chars_after")
            if strategy == "rounds":
                result["compression"]["compression_type"] = trunc_stats.get("compression", "folded")
                result["compression"]["rounds"] = trunc_stats.get("actual_keep_rounds", "?")
            elif strategy == "smart":
                result["compression"]["compressed_assistants"] = trunc_stats.get("compressed_assistants", 0)
            return result
        return {"compression": {"strategy": strategy, "ratio": 1.0, "enabled": True}}


# ============================================================================
# Stage 15: HighDropRatioNotice — warn when context loss is severe
# ============================================================================

class HighDropRatioNotice(ConditionalStage):
    """Stage 15: Inject a context-loss notice when >85% of messages were dropped.

    DEF-107: Prevents silent context loss that degrades response quality.
    Skipped when routing to cloud (no truncation occurs on cloud path).
    """
    # kv: append

    name = "high_drop_ratio_notice"

    def should_run(self, ctx: PipelineContext) -> bool:
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            return False
        return ctx.trunc_stats is not None

    def process(self, ctx: PipelineContext) -> PipelineContext:
        trunc_stats = ctx.trunc_stats or {}
        if trunc_stats.get("truncated"):
            dropped = trunc_stats.get("dropped_messages", 0)
            kept = trunc_stats.get("kept_messages", 0)
            if kept + dropped > 0 and dropped / (kept + dropped) > 0.85:
                notice = (
                    f"[System: Context severely truncated — "
                    f"{dropped} of {dropped + kept} messages dropped. "
                    f"Consider using /compact or starting a new session "
                    f"to maintain context quality.]"
                )
                ctx.messages.append({
                    "role": "user",
                    "content": [{"type": "text", "text": notice}],
                })
                ctx.high_drop_notice_injected = True
                if _ps.PROXY_DIAG_ENABLED:
                    try:
                        import diagnostics
                        diagnostics.record_injection("high_drop_notice")
                    except Exception as _e:
                        _warn_diag("inject_high_drop", _e)
                log(f"  -> High drop ratio notice injected ({dropped}/{dropped + kept} = "
                    f"{dropped / (kept + dropped) * 100:.0f}%)")

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if ctx.high_drop_notice_injected:
            trunc_stats = ctx.trunc_stats or {}
            return {
                "high_drop_ratio": True,
                "dropped": trunc_stats.get("dropped_messages", 0),
                "kept": trunc_stats.get("kept_messages", 0),
            }
        return None


# ============================================================================
# Stage 17: OOMSafetyFIFO — iterative FIFO truncation to prevent OOM
# ============================================================================

class OOMSafetyFIFO(ConditionalStage):
    """Stage 17: Iterative message dropping to stay within OOM-safe limits.

    Only enabled for local backends at OOM_DANGER/PRE_TRUNC stages.
    Uses char/token estimation to iteratively drop middle messages while
    preserving head and tail.

    Condition: stage_config["oom_safety"] is True, not cloud, not rounds strategy.
    """
    # kv: breaking

    name = "oom_safety"

    def should_run(self, ctx: PipelineContext) -> bool:
        if _context_exempt(ctx):
            return False
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            return False
        if _ctx_engine_on():
            return False  # 引擎的 epoch 回退保护接管超限路径
        if not ctx.stage_config:
            return False
        return (ctx.stage_config.get("oom_safety", False)
                and not _ps.IS_CLOUD
                and _ps.PROXY_CTX_TRUNCATE_STRATEGY != "rounds")

    def process(self, ctx: PipelineContext) -> PipelineContext:
        msg_converter = _import_message_converter()

        body = ctx.body
        _sys = body.get("system")
        _tools = body.get("tools")
        static_chars = 0
        if _sys:
            if isinstance(_sys, list):
                static_chars += sum(len(b.get("text", "")) for b in _sys if b.get("type") == "text")
            else:
                static_chars += len(str(_sys))
        if _tools:
            static_chars += sum(len(json.dumps(t, ensure_ascii=False)) for t in _tools if isinstance(t, dict))

        iteration = 0
        raw_messages = ctx.messages
        original_msg_count = len(raw_messages)
        _oom_dropped_msgs = []
        while True:
            est_chars = msg_converter._estimate_message_chars(raw_messages) + static_chars
            est_tokens = msg_converter._estimate_tokens_dynamic(raw_messages) + int(
                static_chars / max(_ps.PROXY_CTX_TOKEN_RATIO, 0.1)
            )
            if (est_chars <= _ps.PROXY_CHARS_OOM_DANGER and est_tokens <= _ps.PROXY_OOM_SAFE_TOKENS) or len(raw_messages) <= 4:
                break
            iteration += 1
            keep = max(_ps.PROXY_CTX_KEEP_HEAD + _ps.PROXY_CTX_KEEP_TAIL, 4)
            if len(raw_messages) > keep:
                dropped = len(raw_messages) - keep
                _oom_dropped_msgs.extend(
                    raw_messages[_ps.PROXY_CTX_KEEP_HEAD: len(raw_messages) - (keep - _ps.PROXY_CTX_KEEP_HEAD)])
                raw_messages[:] = raw_messages[:_ps.PROXY_CTX_KEEP_HEAD] + raw_messages[-(keep - _ps.PROXY_CTX_KEEP_HEAD):]
                log(f"  -> OOM safety (iter {iteration}): est_chars={est_chars}, est_tokens={est_tokens}, "
                    f"dropped {dropped} msgs, kept {len(raw_messages)}")
            else:
                break

        ctx.oom_iterations = iteration
        ctx.oom_dropped = original_msg_count - len(raw_messages)

        # 2026-09-05(TC11/17/19): OOM 内联裁剪路径补 PDC 登记 + 召回线索——
        # 此前该路径丢弃的内容"丢了且模型不知道丢了"（登记调用点全在
        # truncation.py 未被执行的路径上）。登记与 cue 均 fail-open。
        if iteration > 0 and _oom_dropped_msgs and getattr(ctx, "session_id", ""):
            try:
                import memory_stores
                memory_stores.record_dropped_messages(
                    ctx.session_id,
                    _ps._SESSION_REQUEST_COUNT.get(ctx.session_id, 0) or 0,
                    "oom_drop", _oom_dropped_msgs)
            except Exception:
                pass
            # L-71 视图流失: OOM 安全阀裁剪进 oom_safety 分型（TC11 出典
            # 路径；tokens 无直接读数, 留 0——口径诚实）。
            try:
                import diagnostics
                diagnostics.record_view_drop(
                    "oom_safety", msgs=len(_oom_dropped_msgs))
            except Exception:
                pass
            try:
                from ctx_recall import RECALL_CUE as _RC
                from ctx_recall import recall_keys_line as _RKL
                import ifc_metrics as _ifm
                _anchors = []
                for m in _oom_dropped_msgs:
                    for u in _ifm.unit_anchors(m):
                        a = u.get("anchor") if isinstance(u, dict) else None
                        if isinstance(a, str) and a[:2] in ("r:", "u:") and a not in _anchors:
                            _anchors.append(a)
                raw_messages.append({"role": "user", "content":
                    "[context-engine oom: %d 条早期消息已被截断保存，可寻址恢复。%s\n%s]"
                    % (len(_oom_dropped_msgs), _RC, _RKL(_anchors))})
            except Exception:
                pass

        # R19 约束②: OOMSafetyFIFO 默认不豁免 pin——oom_danger 档 pinned
        # 消息可被逐出; 发生即挂起并回 X-Proxy-Pin-Suspended: oom_danger。
        _pinned = getattr(ctx, "pinned_anchors", None) or []
        if _pinned and iteration > 0:
            try:
                import ifc_metrics as _ifm
                _surviving = set()
                for m in raw_messages:
                    for u in _ifm.unit_anchors(m):
                        if u.get("anchor"):
                            _surviving.add(u["anchor"])
                if any(a not in _surviving for a in _pinned):
                    ctx.pin_suspended = "oom_danger"
            except Exception:
                pass
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if ctx.oom_iterations > 0:
            return {
                "compression": {
                    "strategy": "oom_safety_fifo",
                    "dropped": getattr(ctx, 'oom_dropped', 0),
                    "iterations": ctx.oom_iterations,
                    "budget_chars": _ps.PROXY_CHARS_OOM_DANGER,
                }
            }
        return None


# ============================================================================
# Stage 16: MessageHashDebug — diagnostic: hash first two messages
# ============================================================================

class MessageHashDebug(PipelineStage):
    """Stage 16: Compute and log MD5 hashes of the first two messages.

    Diagnostic-only.  No mutation.  Helps with prefix-stability debugging.
    """
    # kv: safe

    name = "message_hash_debug"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        import unit_model as _um
        messages = ctx.messages
        if messages:
            h0 = _um.msg_text_hash(messages[0])
            h1 = _um.msg_text_hash(messages[1]) if len(messages) > 1 else "none"
            log(f"  -> Msg hashes: msg0={h0}, msg1={h1}, total_msgs={len(messages)}")
        return ctx


# ============================================================================
# Stage 18: PrefixRatioComputer — compute KV cache prefix stability
# ============================================================================

class PrefixRatioComputer(PipelineStage):
    """Stage 18: Compute common prefix ratio against previous request in session.

    Quantifies KV cache prefix stability. High ratio = stable prefix = better
    cache hits.  Writes a snapshot of current messages to _SESSION_LAST_MESSAGES
    for the next request's comparison.

    Calls _compute_common_prefix_ratio() from message_converter.py.
    """
    # kv: safe

    name = "common_prefix_ratio"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        msg_converter = _import_message_converter()
        session_id = ctx.session_id

        previous_messages = _ps._SESSION_LAST_MESSAGES.get(session_id) if session_id else None
        ratio = msg_converter._compute_common_prefix_ratio(ctx.messages, previous_messages or [])
        ctx.common_prefix_ratio = ratio

        log(f"  -> Common prefix ratio: {ratio:.2%} "
            f"(current={len(ctx.messages)} msgs, "
            f"previous={len(previous_messages) if previous_messages else 0} msgs)")

        if session_id:
            # DEF-331 后续（2026-11-04）：快照写入收敛到 session_cache 的唯一入口
            # —— 原先这里是内联的"条数>1000 就 pop 最旧"，只封条数不封体量
            # （单条快照随会话上下文线性增长），且没有时间维度的退出。
            import session_cache as _sc
            _sc.store_last_messages(session_id, ctx.messages)

        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        if _ps.PROXY_METRICS_ENABLED:
            session_id = ctx.session_id
            previous_messages = _ps._SESSION_LAST_MESSAGES.get(session_id) if session_id else None
            return {
                "ratio": ctx.common_prefix_ratio,
                "current_msgs": len(ctx.messages),
                "previous_msgs": len(previous_messages) if previous_messages else 0,
            }
        return None


# ============================================================================
# Stage 19: ToolPairingRepair — fix orphaned tool_use/tool_result blocks
# ============================================================================

class ToolPairingRepair(PipelineStage):
    """Stage 19: Repair orphaned tool_use/tool_result blocks after truncation.

    Calls _fix_tool_pairings() from truncation.py. This must run after all
    pipeline modifications that could create orphaned pairs (truncation, loop
    intervention, compression).
    """
    # kv: one-shot

    name = "tool_pairing_repair"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        truncation = _import_truncation()
        ctx.messages = truncation._fix_tool_pairings(ctx.messages)
        return ctx


# ============================================================================
# Stage 20: FormatConverter — Anthropic → OpenAI format + tool conversion
# ============================================================================

# 配对补洞墓碑的标记文本（与 message_converter._tombstone_tool_msg 同源，
# 此处独立常量避免私有符号跨模块依赖）
_TOMBSTONE_MARK = "Tool result was not provided in the conversation history."


def _compute_tombstone_hints(session_id, call_ids):
    """墓碑 call_id → ctx_recall 取回提示（manifest 有寄存才给，fail-open）。

    寄存锚 = "r:"+call_id（写入期压缩落盘的 tool_result 行）。无寄存的
    悬空调用保持裸墓碑——诚实告知缺失，优于虚构提示。
    """
    if not session_id or not call_ids:
        return {}
    try:
        import memory_stores
        rows = {l.get("anchor"): l
                for l in memory_stores.MANIFEST.lines(session_id)}
    except Exception:
        return {}
    hints = {}
    for cid in call_ids:
        row = rows.get("r:" + cid)
        if not row:
            continue
        hints[cid] = (
            "\n[ctx: this call's original result was dropped from the client "
            "history but is preserved in this session store — ctx_recall("
            "query=\"%s\") retrieves it (~%s chars)]"
            % (row.get("anchor"), row.get("size_chars") or "?"))
    return hints


def _annotate_tombstones(messages, hints):
    """就地给墓碑 tool 消息追加寄存提示（JSON 字段 recall_hint）；返回注记数。"""
    if not hints:
        return 0
    n = 0
    for m in messages:
        if m.get("role") != "tool":
            continue
        c = m.get("content")
        if not isinstance(c, str) or _TOMBSTONE_MARK not in c:
            continue
        try:
            payload = json.loads(c)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        hint = hints.get(payload.get("tool_call_id"))
        if not hint:
            continue
        payload["recall_hint"] = hint.strip()
        m["content"] = json.dumps(payload, ensure_ascii=False)
        n += 1
    return n


class FormatConverter(PipelineStage):
    """Stage 20: Convert messages to OpenAI format and build the backend request body.

    Steps:
      1. Convert Anthropic messages → OpenAI messages
      2. Handle system prompt (prepend as system message)
      3. Build openai_body dict (model, messages, max_tokens, temperature, ...)
      4. Disable thinking for DeepSeek flash models (cloud)
      5. Filter tools via _filter_tools() if enabled
      6. Convert tools and tool_choice to OpenAI format

    Output: ctx.openai_messages + ctx.openai_body (consumed by BackendDispatcher).
    """
    # kv: safe

    name = "format_converter"

    def process(self, ctx: PipelineContext) -> PipelineContext:
        msg_converter = _import_message_converter()
        tool_filter = _import_tool_filter()

        # 2026-09-05(TC21b): engine-on 时 stage 14 被跳过，路径A改写钩子
        # （ctx_recall 的 error tool_result → 真实检索结果）在此补偿——
        # 否则模型收到永不兑现的 error result 会弃用召回（自增强死锁）。
        if _ctx_engine_on() and getattr(_ps, "PROXY_PD_ENABLED", True):
            try:
                from content_compressor import rewrite_ctx_recall_results
                ctx.messages = rewrite_ctx_recall_results(
                    ctx.messages, ctx.session_id or "")
            except Exception:
                pass
            # P0(ii) 配套指标（2026-09-30）: 改写已记账（命中/未命中/回退），
            # 此刻刷新快照——finalize_request 落盘的就是"含本轮结局"的会话事实。
            try:
                _snap = _assemble_ctx_recall_stats(ctx)
                if _snap:
                    ctx.ctx_recall_stats = _snap
            except Exception as _e:
                _warn_diag("ctx_recall_stats_refresh", _e)
            _mirror_diag_ctx_stats(ctx)

        # 1. Convert messages
        messages = msg_converter.convert_anthropic_messages_to_openai(ctx.messages)

        # 墓碑召回注记（2026-09-06，PROXY_TOMBSTONE_RECALL_ENABLED，默认关）：
        # 客户端历史改写把旧 tool_result 丢成悬空调用，上面的配对补洞已为
        # 其注入墓碑；若 manifest 已寄存该结果（写入期压缩），在墓碑上附
        # ctx_recall 取回提示——模型可召回而不必重读文件。fail-open。
        if getattr(_ps, "PROXY_TOMBSTONE_RECALL_ENABLED", False) and ctx.session_id:
            try:
                # 12.5 已代答回填的调用不再注记（避免同 call_id 双重信号）
                _answered = set()
                _sess = _ps._AUTO_RECALL_STATE.get(ctx.session_id)
                if _sess:
                    _answered = {k[5:] for k in _sess.get("targets", {})
                                 if k.startswith("call:")}
                _tids = []
                for _m in messages:
                    _c = _m.get("content")
                    if (_m.get("role") == "tool" and isinstance(_c, str)
                            and _TOMBSTONE_MARK in _c):
                        try:
                            _cid = (json.loads(_c) or {}).get("tool_call_id")
                        except (json.JSONDecodeError, ValueError):
                            _cid = None
                        if _cid and _cid not in _answered:
                            _tids.append(_cid)
                _hints = _compute_tombstone_hints(ctx.session_id, _tids)
                _n = _annotate_tombstones(messages, _hints)
                if _n:
                    log(f"  -> [tombstone_recall] annotated {_n} tombstone(s) "
                        f"with ctx_recall hints")
                    if _ps.PROXY_DIAG_ENABLED:
                        try:
                            import diagnostics
                            diagnostics.record_injection("tombstone_recall")
                        except Exception as _e:
                            _warn_diag("inject_tombstone_recall", _e)
            except Exception as _e:
                _warn_diag("tombstone_recall", _e)

        # 2. Handle system prompt
        body = ctx.body
        system_msg = body.get("system")
        if system_msg:
            if isinstance(system_msg, list):
                system_text = "\n".join([b.get("text", "") for b in system_msg if b.get("type") == "text"])
            else:
                system_text = str(system_msg)
            if system_text.strip():
                messages = [{"role": "system", "content": system_text}] + messages

        # 3. Build OpenAI body — route-aware model selection
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            openai_body_model = getattr(ctx, '_route_cloud_model', '') or _ps.PROXY_CLOUD_MODEL
        else:
            # 本地引擎: 默认 35B(MODEL_NAME); 若路由声明 local_model(如
            # haiku→ornith-9b), 用其目录 model_name 作为发送给引擎的模型码
            _lm = getattr(ctx, '_route_local_model', '') or ''
            if _lm:
                _lm_entry = model_registry.get_model(_lm) or {}
                openai_body_model = _lm_entry.get("model_name") or _ps.MODEL_NAME
            else:
                openai_body_model = _ps.MODEL_NAME
        openai_body = {
            "model": openai_body_model,
            "messages": messages,
            "max_tokens": body.get("max_tokens", 4096),
            "temperature": body.get("temperature", 0.7),
            "stream": ctx.is_stream,
        }
        if "top_p" in body:
            openai_body["top_p"] = body["top_p"]
        if "stop_sequences" in body:
            openai_body["stop"] = body["stop_sequences"]
        # 透传客户端 thinking / response_format（DeepSeek 推理模型 v4-pro 必须 thinking
        # enabled 否则返回空；response_format json_object 用于 JSON 输出场景）
        if "thinking" in body:
            openai_body["thinking"] = body["thinking"]
        if "response_format" in body:
            openai_body["response_format"] = body["response_format"]
        # 上下文工程(§12.4): 本地臂加 cache_prompt + 流式 include_usage——计量
        # cached_tokens(验收门禁 1 主口径)。rapid-mlx 默认即复用前缀缓存,
        # cache_prompt 是计量开关不改行为;云端臂不加(无计量需求, 个别云端
        # 后端可能拒收未知字段)。
        # KV 可观测(§3.5, 2026-09-01): 计量与 ctx_engine 解耦——本地臂始终
        # 请求 usage/timings(cache_prompt 是计量开关不改行为), 否则
        # hit_ratio/prompt_sent 永远 null(生产实测 10063 轮全 null)。
        if getattr(ctx, '_route_target', 'local') != 'cloud':
            openai_body["cache_prompt"] = True
            if ctx.is_stream:
                openai_body["stream_options"] = {"include_usage": True}

        # 4. Model request quirks from the catalog (e.g. deepseek-v4-flash
        #    force-disables thinking — request_quirks.force_thinking_disabled).
        #    Legacy substring heuristic kept for models absent from the catalog.
        sel_model = openai_body.get("model", "")
        sel_entry = model_registry.get_model(sel_model)
        quirks = (sel_entry or {}).get("request_quirks", {})
        if quirks.get("force_thinking_disabled"):
            openai_body["thinking"] = {"type": "disabled"}
        elif getattr(ctx, '_route_thinking_disabled', False):
            # 路由级开关（如 claude-haiku-4-5）：即使模型/引擎默认开 thinking，
            # 该别名也保持直答。2026-10-21 实测：Splash 1.4.0 **无视**
            # `thinking:{type:disabled}`（后端日志仍是 "effort absent → low ·
            # thinking on"），但认 `reasoning_effort:"none"`（→ "effort none ·
            # thinking off"）。两个字段都发——前者覆盖 deepseek 类后端，后者覆盖
            # splash/OpenAI 语义后端。
            openai_body["thinking"] = {"type": "disabled"}
            openai_body["reasoning_effort"] = "none"
        elif sel_entry is None and _ps.IS_CLOUD and "flash" in sel_model.lower():
            openai_body["thinking"] = {"type": "disabled"}
        # Kimi thinking-only models reject any temperature != 1
        # ("invalid temperature: only 1 is allowed for this model").
        if "force_temperature" in quirks:
            openai_body["temperature"] = quirks["force_temperature"]
        # Thinking-only models (glm on z.ai ignores the thinking param entirely
        # and always thinks; kimi likewise) can burn the whole output budget on
        # reasoning and return no text block. Floor max_tokens so text always
        # has room (catalog quirk `min_max_tokens`, e.g. 8192).
        floor = quirks.get("min_max_tokens")
        if floor and isinstance(openai_body.get("max_tokens"), int):
            if openai_body["max_tokens"] < floor:
                log(f"  -> [quirk] max_tokens {openai_body['max_tokens']} -> {floor} "
                    f"(thinking-only model: reserve room for text after reasoning)")
                openai_body["max_tokens"] = floor
                # DEF-340：本地后端的代理截断阈值（body.max_tokens ×RATIO）随引擎上限
                # 同步——理由同下方路由级下限。模型级下限先把引擎上限抬过路由下限时，
                # 那一段不再触发，body 若仍停在客户端原值，放宽后的输出（思考吃掉大半
                # 后的 tool_call）会被代理按「原值 ×RATIO」截掉。云端口径不变。
                if getattr(ctx, '_route_target', 'local') != 'cloud' \
                        and isinstance(body, dict) and isinstance(body.get("max_tokens"), int) \
                        and body["max_tokens"] < floor:
                    body["max_tokens"] = floor
        # 路由级下限（2026-10-21，如 claude-sonnet-4-6 → 1600）：thinking + tool_use
        # 共享同一预算，实测 <768 时思考吃光预算、tool_use 不出现。
        # 同步改 Anthropic body，否则输出截断阈值仍按客户端原值 ×2 计算，
        # 会把本已放宽的 tool_call 再截掉。
        _route_floor = int(getattr(ctx, "_route_min_max_tokens", 0) or 0)
        _cur_mt = openai_body.get("max_tokens")
        if _route_floor and isinstance(_cur_mt, int) and _cur_mt < _route_floor:
            log(f"  -> [route quirk] max_tokens {_cur_mt} -> {_route_floor} "
                f"(reserve room for thinking + tool_use)")
            openai_body["max_tokens"] = _route_floor
            if isinstance(body, dict) and isinstance(body.get("max_tokens"), int):
                body["max_tokens"] = _route_floor
        # 思考预算护栏 G1（2026-10-29，社区标准机制：思考预算 + 强制 think-end）——
        # 引擎级 reasoning_budget_tokens（llama.cpp 原生：计数到预算即强制注入 think-end，
        # 思考必然终止转入作答）+ max_tokens 抬到 budget+reserve（思考与答案分账，
        # 不再共享一个池——共享池正是「思考烧穿→正文空」的根因）。
        # 只作用本地后端：云端 thinking-only 模型空正文属常态，且未知字段有 400 风险。
        if getattr(ctx, '_route_target', 'local') == 'local':
            _tb = int(getattr(_ps, "PROXY_THINKING_BUDGET_TOKENS", 0) or 0)
            _ar = int(getattr(_ps, "PROXY_THINKING_ANSWER_RESERVE", 0) or 0)
            if _tb > 0:
                openai_body["reasoning_budget_tokens"] = _tb
            _need = (_tb + _ar) if (_tb > 0 or _ar > 0) else 0
            if _need > 0 and isinstance(openai_body.get("max_tokens"), int) \
                    and openai_body["max_tokens"] < _need:
                log(f"  -> [thinking-guard] max_tokens {openai_body['max_tokens']} "
                    f"-> {_need} (thinking budget {_tb} + answer reserve {_ar})")
                openai_body["max_tokens"] = _need
                if isinstance(body, dict) and isinstance(body.get("max_tokens"), int):
                    body["max_tokens"] = _need
        # Reasoning-effort passthrough: map the client's Anthropic-scale
        # output_config.effort (or OpenAI reasoning_effort, or the catalog's
        # reasoning_effort_default quirk) onto the backend's accepted levels.
        # Backends without reasoning_effort_levels (deepseek) get nothing.
        levels = ((sel_entry or {}).get("capabilities") or {}).get("reasoning_effort_levels")
        _is_local = getattr(ctx, '_route_target', 'local') != 'cloud'
        # DEF-340：本地后端不直接透传客户端 effort——claude CLI 每轮带
        # output_config.effort，本地模型补目录档位前透传一直静默失效；补了档位
        # 若直接放行，生产会从引擎缺省 low 翻到 high。基线由
        # PROXY_LOCAL_REASONING_EFFORT 决定，显式 header 优先（_decide_effort）。
        # 改派（云端↔本地回落）由 _reformat_effort_for_reroute 按新目标重跑同一套。
        _apply_effort(ctx, openai_body, _is_local, levels,
                      *_decide_effort(ctx, _is_local, levels, quirks))

        # 5. Tool filtering
        raw_tools = body.get("tools")
        if raw_tools and _ps.PROXY_TOOL_FILTER_ENABLED:
            tc_raw = body.get("tool_choice")
            tc_name = None
            if isinstance(tc_raw, dict) and tc_raw.get("type") == "tool":
                tc_name = tc_raw.get("name", "")
            raw_tools, tf_stats = tool_filter._filter_tools(
                raw_tools, ctx.messages,
                recent_rounds=_ps.PROXY_TOOL_FILTER_RECENT,
                tool_choice_name=tc_name,
                session_id=ctx.session_id,
            )
            # 2026-09-05(TC01/02): 无条件回写——below_max 未过滤路径也可能
            # 追加了 ctx_recall 注入，只在 filtered 时写回会丢失注入
            body["tools"] = raw_tools
            if tf_stats.get("filtered"):
                recent_names = tf_stats.get("recent_tools", [])
                recent_info = f", recent_names={recent_names}" if recent_names else ""
                filtered_out = tf_stats.get("filtered_out", [])
                filtered_info = f", removed={filtered_out}" if filtered_out else ""
                auto_promoted = tf_stats.get("auto_promoted", [])
                auto_info = f", auto_promoted={auto_promoted}" if auto_promoted else ""
                log(f"  -> Tool filter: {tf_stats['original']} -> {tf_stats['kept']} "
                    f"(always={tf_stats['always_keep']}, recent={tf_stats['recent_only']}, "
                    f"scanned={tf_stats.get('scanned_assistant', 0)}{recent_info}{filtered_info}{auto_info})")

            # DEF-104: Update session tool frequency after filtering
            if ctx.session_id and _ps.PROXY_TOOL_AUTO_PROMOTE_THRESHOLD > 0:
                for t in raw_tools:
                    name = t.get("name", "") if isinstance(t, dict) else ""
                    if name:
                        freq = _ps._SESSION_TOOL_FREQ.setdefault(ctx.session_id, {})
                        freq[name] = freq.get(name, 0) + 1

        # 6. Convert tools and tool_choice
        tools = msg_converter.convert_anthropic_tools_to_openai(body.get("tools"))
        if tools:
            openai_body["tools"] = tools
            log(f"  -> Tools: {[t['function']['name'] for t in tools]}")

        tool_choice = msg_converter.convert_anthropic_tool_choice_to_openai(body.get("tool_choice"))
        if tool_choice:
            openai_body["tool_choice"] = tool_choice

        ctx.openai_messages = messages
        ctx.openai_body = openai_body
        return ctx

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        result = {}
        # Tool filter metrics are handled inside process — but we also want to capture filter stats
        raw_tools = ctx.body.get("tools")
        if raw_tools and _ps.PROXY_TOOL_FILTER_ENABLED:
            # We don't have tf_stats here — but the key metric is whether tools were filtered
            if ctx.body.get("tools") != ctx.raw_tools_orig:
                result["tool_filter"] = {
                    "applied": True,
                    "original": len(ctx.raw_tools_orig),
                    "kept": len(ctx.body.get("tools", [])),
                }
        return result if result else None


# ============================================================================
# Stage 21: BackendDispatcher — send request to backend and handle response
# ============================================================================

class _BytesIOResponse:
    """Tiny wrapper to let a pre-read bytes body be consumed like urlopen response."""

    def __init__(self, status, body_bytes):
        self.status = status
        self._body = io.BytesIO(body_bytes)

    def read(self, amt=-1):
        return self._body.read(amt)

    def getheader(self, name, default=None):
        return default

    def getheaders(self):
        return []


class BackendDispatcher(PipelineStage):
    """Stage 21: Forward the OpenAI-format request to local or cloud backend.

    Routes based on ctx._route_target:
      - "local" / "local_forced": use LLAMA_BASE + _llama_lock
      - "cloud": use PROXY_CLOUD_BASE_URL + _cloud_lock

    If PROXY_CLOUD_API_KEY is unset and target is cloud, falls back to local
    automatically.
    Phase 2: Cloud HTTPError triggers fallback to local with emergency truncation.

    Constructor args:
      - llama_lock: threading.Semaphore for local concurrency
      - cloud_lock: threading.Semaphore for cloud concurrency
      - handler: the Handler instance for writing the HTTP response
    """
    # kv: safe

    name = "backend_dispatcher"

    def __init__(self, llama_lock=None, cloud_lock=None, handler=None):
        self._llama_lock = llama_lock
        self._cloud_lock = cloud_lock
        self._handler = handler
        self._backend_status = None
        self._route_fallback = False
        self._emergency_fallback = False
        self._fallback_reason = ""
        self._sensitive_blocked = False
        self._client_disconnected = False
        self._input_tokens = 0
        self._output_tokens = 0
        self._dispatch_latency_ms = 0.0
        self._queue_wait_ms = 0.0

    # 闸门等待超过该阈值才打日志（ms）——避免高并发时刷屏
    _QUEUE_WAIT_LOG_THRESHOLD_MS = 500

    @contextlib.contextmanager
    def _gate(self, lock):
        """获取并发闸门并记录排队时长（2026-12-05 新增）。

        原先 `with lock:` 把"等闸门"与"后端推理"混在一起，指标里看不出排队
        成本。多子代理并发 + PROXY_MAX_CONCURRENT=1 时，闸门等待往往占总
        时延的 85%+（实测 14.5s / 30.7s，而真实后端耗时仅 1.0–1.5s），
        必须在指标里单独暴露（queue_wait_ms）。
        """
        t0 = time.monotonic()
        lock.acquire()
        wait_ms = (time.monotonic() - t0) * 1000
        if wait_ms > self._queue_wait_ms:
            self._queue_wait_ms = wait_ms
        if wait_ms >= self._QUEUE_WAIT_LOG_THRESHOLD_MS:
            log("  -> [queue_wait] %.0fms waited for the backend concurrency gate "
                "(PROXY_MAX_CONCURRENT=%s)" % (wait_ms, _ps.PROXY_MAX_CONCURRENT))
        try:
            yield
        finally:
            lock.release()

    def _effective_backend_timeout(self, ctx, proactive=True):
        """Backend socket timeout in seconds.

        proactive=True (non-streaming): clamp to `client_timeout - margin` so the
        proxy returns 504 BEFORE the client disconnects (avoids
        "CRITICAL: failed to send error" + orphaned compute). Falls back to
        PROXY_BACKEND_TIMEOUT when the client didn't declare a timeout.
        proactive=False (streaming): keep the generous backend timeout — prefill /
        first-token latency is exempt; mid-stream stalls are handled by the
        streaming idle watchdog (PROXY_STREAM_IDLE_TIMEOUT_S).
        """
        base = _ps.PROXY_BACKEND_TIMEOUT
        if not proactive:
            return base
        ct = float(getattr(ctx, 'client_timeout_s', 0) or 0)
        if ct > 0:
            eff = ct - _ps.PROXY_TIMEOUT_MARGIN_S
            if eff > 10:
                return min(base, eff)
        return base

    def _resolve_local_target(self, ctx):
        """Resolve the local backend (base_url, api_key, lock) for this request.

        默认返回 LLAMA_BASE(35B)。若路由声明 local_model(如 haiku→ornith-9b),
        解析该目录模型的 provider base_url + 独立锁——双本地引擎各自并发,
        互不阻塞(9B 处理轻任务时 35B 可并行处理重型任务)。
        """
        local_model = getattr(ctx, '_route_local_model', '') or ''
        if local_model:
            creds = model_registry.get_model_credentials(local_model, env_lookup=_ps._env_lookup)
            if creds and creds.get("base_url"):
                lock = _ps._provider_locks.get(creds["name"]) or self._llama_lock
                return (creds["base_url"],
                        creds.get("api_key") or _ps.LLAMA_API_KEY, lock)
        return _ps.LLAMA_BASE, _ps.LLAMA_API_KEY, self._llama_lock

    def _make_micro_turn_dispatch(self, ctx, base_url, api_key):
        """IFC-3 方案B: 微轮重派闭包(挂到 handler 供流式中继调用)。

        返回 dispatch(follow_up_msgs) -> bool: True=已重派(递归 _do_dispatch
        完成, 客户端已收到最终流); False=开关关闭/预算耗尽(调用方走路径 A
        正常发射)。重派在闭包内原子计数防并发超发; 异常向上抛——递归流已
        开始时无法回退到路径 A。
        """
        def _dispatch(follow_up_msgs):
            # 门=PD 总开关 + 任一微轮用途(ctx_recall=L-22 前旧用途 / L-22
            # rescue)。子开关由各调用点自行判定(anthropic_proxy 侧), 闭包
            # 只管预算与重派。
            if not (_ps.PROXY_PD_ENABLED
                    and (getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False)
                         or getattr(_ps, "PROXY_RESCUE_ENABLED", True))):
                return False
            if getattr(ctx, '_micro_turn_used', 0) >= int(
                    getattr(_ps, "PROXY_PD_MICRO_TURN_MAX", 2)):
                return False
            ctx._micro_turn_used = getattr(ctx, '_micro_turn_used', 0) + 1
            ctx.openai_body["messages"] = list(
                ctx.openai_body.get("messages") or []) + follow_up_msgs
            log("  -> [MICRO_TURN] ctx_recall self-answered; re-dispatching with "
                "%d follow-up messages (round %d)"
                % (len(follow_up_msgs), ctx._micro_turn_used))
            self._do_dispatch(ctx, base_url, api_key)
            return True
        return _dispatch

    # ------------------------------------------------------------------
    # Phase B: catalog-driven cloud target resolution
    # ------------------------------------------------------------------
    def _resolve_cloud_target(self, model_name):
        """Resolve a cloud model to {model, provider, base_url, api_key, key_env, lock}.

        Catalog providers win; unknown models (or providers without a base_url)
        fall back to the PROXY_CLOUD_* globals so pre-catalog deployments keep
        working. Provider lock falls back to the constructor cloud_lock.
        """
        creds = model_registry.get_model_credentials(model_name, env_lookup=_ps._env_lookup)
        if creds and creds.get("base_url"):
            lock = _ps._provider_locks.get(creds["name"]) or self._cloud_lock
            # api_model 来自模型目录条目(目录 id 与请求码解耦, 如 glm-5.3-flash-cn → glm-5.3-flash)。
            # get_model_credentials 返回 provider 凭据不含 api_model——必须从模型条目读。
            _m_entry = model_registry.get_model(model_name) or {}
            _api_model = (_m_entry.get("api_model") or "").strip() or model_name
            return {
                "model": model_name,
                "provider": creds["name"],
                "protocol": creds.get("protocol", "openai"),
                "base_url": creds["base_url"],
                "api_key": creds.get("api_key", ""),
                "key_env": creds.get("key_env", ""),
                "lock": lock,
                "api_model": _api_model,
            }
        return {
            "model": model_name,
            "provider": "default",
            "protocol": "openai",
            "base_url": _ps.PROXY_CLOUD_BASE_URL,
            "api_key": _ps.PROXY_CLOUD_API_KEY,
            "key_env": "PROXY_CLOUD_API_KEY",
            "lock": self._cloud_lock,
        }

    def _cloud_candidates(self, ctx):
        """Primary cloud model + catalog fallback chain, deduped, resolved."""
        primary = getattr(ctx, '_route_cloud_model', '') or _ps.PROXY_CLOUD_MODEL
        names = [primary] + [
            m for m in getattr(ctx, '_route_fallback_models', [])
            if m and m != primary
        ]
        seen, out = set(), []
        for n in names:
            if n in seen:
                continue
            seen.add(n)
            out.append(self._resolve_cloud_target(n))
        return out

    def _model_prices(self, model):
        """(input, output) ¥/M-token price for a model; global pair as fallback."""
        return _catalog_model_prices(model)

    def _route_cost_estimate(self, ctx):
        """Pre-dispatch cost estimate (char-ratio input, price-ratio output)."""
        model = getattr(ctx, '_route_cloud_model', '') or _ps.PROXY_CLOUD_MODEL
        pin, pout = self._model_prices(model)
        est_in = max(1, int(ctx.total_chars / max(_ps.PROXY_CTX_TOKEN_RATIO, 0.1)))
        est_input_cost = est_in * pin / 1_000_000
        est_output_cost = est_input_cost * (pout / pin) if pin else 0.0
        return est_input_cost + est_output_cost

    def _set_route_headers(self, ctx):
        """R8 route-attribution response headers (contract names X-Proxy-Route-*).

        Target display value: cloud | local | local_forced (forced-by-session
        or -header local, and the emergency cloud→local fallback path).
        Cost is a pre-dispatch estimate for streaming compatibility; the
        actual usage-based cost lands in metrics and the OpenAI-mode body.
        """
        target = getattr(ctx, '_route_target', 'local')
        reason = getattr(ctx, '_route_reason', '')
        if target == 'cloud':
            actual = getattr(ctx, '_route_cloud_model', '') or _ps.PROXY_CLOUD_MODEL
            cost = self._route_cost_estimate(ctx)
        else:
            # 本地目标: 路由声明 local_model(如 haiku→ornith-9b)时回显真实引擎
            # 模型码——与派发侧 openai_body_model 口径一致(否则报头谎报 35B,
            # 2026-10-17 haiku 路由切换实测踩坑)
            _lm = getattr(ctx, '_route_local_model', '') or ''
            if _lm:
                actual = (model_registry.get_model(_lm) or {}).get("model_name") \
                    or _ps.MODEL_NAME
            else:
                actual = _ps.MODEL_NAME
            cost = 0.0
        display = target
        if target == 'local' and reason in ('session_force_local', 'header_override'):
            display = 'local_forced'
        self._handler._route_response_headers = {
            "X-Proxy-Route-Target": display,
            "X-Proxy-Route-Actual-Model": actual,
            "X-Proxy-Route-Reason": reason,
            "X-Proxy-Route-Cost": "%.6f" % cost,
        }
        # DEF-340: 本地显式生效的 reasoning effort 的请求级证据（仅生效时带该头——
        # 臂是否真生效的机器证据；引擎缺省/云端透传不带，响应头面零变化）
        if getattr(ctx, "_effort_source", ""):
            self._handler._route_response_headers["X-Proxy-Effort-Applied"] = str(
                (ctx.openai_body or {}).get("reasoning_effort") or "")
        # R13: 诊断记录与 R8 头同源(fallback 重写 route 时保持一致)
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.set_route(display, actual)
            except Exception as _e:
                _warn_diag("set_route", _e)

    def process(self, ctx: PipelineContext) -> PipelineContext:
        target = getattr(ctx, '_route_target', 'local')
        self._route_fallback = False
        self._emergency_fallback = False
        self._fallback_reason = ""
        # R19: pin 响应头传播——旗标由 stage 0(禁用/降级)与 stage 17(OOM 挂起)
        # 写入 ctx; 此处(唯一持 handler 的 stage)统一转成响应头。
        _pin_hdrs = {}
        if getattr(ctx, "pin_disabled", False):
            _pin_hdrs["X-Proxy-Pin-Disabled"] = "true"
        if getattr(ctx, "pin_demoted", ""):
            _pin_hdrs["X-Proxy-Pin-Demoted"] = ctx.pin_demoted[:180]
        if getattr(ctx, "pin_suspended", ""):
            _pin_hdrs["X-Proxy-Pin-Suspended"] = str(ctx.pin_suspended)
        if _pin_hdrs:
            self._handler._pin_response_headers = _pin_hdrs
        self._sensitive_blocked = False
        self._input_tokens = 0
        self._output_tokens = 0
        self._dispatch_latency_ms = 0.0
        self._queue_wait_ms = 0.0

        # Resolve catalog-driven cloud candidates (primary + fallback chain).
        candidates = self._cloud_candidates(ctx) if target == 'cloud' else []
        # OpenAI-protocol clients can't be served by anthropic-protocol
        # backends (response shape mismatch) — such candidates are unusable.
        _oai_client = bool(getattr(self._handler, '_openai_mode', False))

        def _usable(c):
            return (
                c["api_key"]
                and not _ps._provider_cooldown_active(c["provider"])
                and not (_oai_client and c.get("protocol") == "anthropic")
            )

        # Validate cloud API key availability across candidates — force mode:
        # error; force_fallback/prefer: fall back to local. Cooldown-active
        # providers don't count as usable here.
        #
        # L-96(a): triage WHY no candidate is usable — provider cooldown vs
        # missing key vs protocol mismatch used to share one "key not
        # configured" log/reason, which misled both the batch launch gate and
        # post-batch混流取证 (joint doc 1013-1 (a)). Cooldown wins the summary
        # reason: it is transient and the operationally actionable cause.
        def _unusable_cause(c):
            if not c["api_key"]:
                return "no_key"
            if _ps._provider_cooldown_active(c["provider"]):
                return "cooldown"
            return "protocol"  # only reachable for _oai_client × anthropic-protocol

        if target == 'cloud' and not any(_usable(c) for c in candidates):
            causes = [_unusable_cause(c) for c in candidates]
            if "cooldown" in causes:
                fall_reason, fall_level = 'cloud_provider_cooldown', "WARN"
            elif "no_key" in causes:
                fall_reason, fall_level = 'cloud_no_api_key', "ERROR"
            else:
                fall_reason, fall_level = 'cloud_protocol_mismatch', "WARN"
            if len(candidates) > 1:
                for c, cause in zip(candidates, causes):
                    if cause == "cooldown":
                        st = _ps._provider_cooldown_state(c["provider"])
                        log(f"  -> [WARN] Cloud provider '{c['provider']}' in cooldown "
                            f"({st['remaining_s']}s left, {st['source']}) — unusable")
                    elif cause == "no_key":
                        log(f"  -> [ERROR] Cloud provider '{c['provider']}' has no API key "
                            f"({c['key_env']}) — unusable")
                    else:
                        log(f"  -> [WARN] Cloud model {c['model']} is anthropic-protocol — "
                            f"cannot serve an OpenAI-protocol client")
            route_reason = getattr(ctx, '_route_reason', '')
            if route_reason and route_reason.startswith("model_forced_") \
                    and not route_reason.startswith("model_forced_fallback_"):
                if fall_reason == 'cloud_provider_cooldown':
                    c0 = candidates[causes.index("cooldown")]
                    st = _ps._provider_cooldown_state(c0["provider"])
                    log(f"  -> [ERROR] Force mode but cloud provider "
                        f"'{c0['provider']}' in cooldown ({st['remaining_s']}s left) — returning 503")
                    self._handler._respond_json({
                        "error": {
                            "type": "cloud_unavailable",
                            "message": (
                                f"Cloud provider '{c0['provider']}' is in cooldown "
                                f"({st['remaining_s']}s left) after repeated failures. "
                                f"Retry later, or switch to a prefer-routed model via "
                                f"`/model claude-sonnet-4-6`."
                            ),
                        }
                    }, 503)
                else:
                    key_env = candidates[0]["key_env"] if candidates else "PROXY_CLOUD_API_KEY"
                    log("  -> [ERROR] Force mode but no cloud API key configured — returning 503")
                    self._handler._respond_json({
                        "error": {
                            "type": "cloud_unavailable",
                            "message": (
                                f"Cloud API key not configured for force-routed model. "
                                f"Set {key_env} in configs/secret.local.conf, or switch to a "
                                f"prefer-routed model via `/model claude-sonnet-4-6`."
                            ),
                        }
                    }, 503)
                return ctx
            if fall_reason == 'cloud_provider_cooldown':
                c0 = candidates[causes.index("cooldown")]
                st = _ps._provider_cooldown_state(c0["provider"])
                log(f"  -> [WARN] Cloud provider '{c0['provider']}' in cooldown "
                    f"({st['remaining_s']}s left) — falling back to local")
            elif fall_reason == 'cloud_no_api_key':
                log("  -> [ERROR] Cloud API key not configured — falling back to local")
            else:
                log("  -> [WARN] No usable cloud candidate (protocol mismatch) — falling back to local")
            ctx._route_target = 'local'
            ctx._route_reason = fall_reason
            target = 'local'
            # FormatConverter already built openai_body with the cloud model;
            # switch to local MODEL_NAME so the local backend recognises it.
            if hasattr(ctx, 'openai_body') and isinstance(ctx.openai_body, dict):
                ctx.openai_body["model"] = _ps.MODEL_NAME
                # DEF-340：effort/thinking 按本地目标重定（云端值不得落到本地引擎）
                _reformat_effort_for_reroute(ctx, ctx.openai_body,
                                             model_registry.get_model(_ps.MODEL_NAME), True)

        # R8 route-attribution response headers (X-Proxy-Route-* contract names)
        self._set_route_headers(ctx)

        # R13: 诊断归因头(早期已知字段: Request-Id + 注入标记——管线 stage
        # 2.6-15 的注入到此已全部登记;Processed-N 属响应期字段,见 _do_dispatch
        # 与 SSE 尾注)。流式/非流式响应路径统一经 _diag_response_headers 发送。
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                self._handler._diag_response_headers = diagnostics.diag_headers(
                    getattr(self._handler, '_request_id', ''),
                    diagnostics.peek_injections(),
                )
            except Exception as _e:
                _warn_diag("diag_headers", _e)

        if target == 'cloud':
            # Iterate the catalog candidates: primary model first, then the
            # fallback chain. Skips providers in cooldown or without a key.
            dispatch_exc = None
            dispatch_raw_err = ""
            idx = 0
            while idx < len(candidates):
                cand = candidates[idx]
                idx += 1
                if _ps._provider_cooldown_active(cand["provider"]):
                    log(f"  -> Skip {cand['model']} — provider '{cand['provider']}' in cooldown")
                    continue
                if not cand["api_key"]:
                    log(f"  -> Skip {cand['model']} — no API key ({cand['key_env']})")
                    continue
                if _oai_client and cand.get("protocol") == "anthropic":
                    log(f"  -> Skip {cand['model']} — anthropic-protocol backend "
                        f"cannot serve an OpenAI-protocol client")
                    continue
                ctx._route_cloud_model = cand["model"]
                ctx._route_provider = cand["provider"]
                if hasattr(ctx, 'openai_body') and isinstance(ctx.openai_body, dict):
                    ctx.openai_body["model"] = cand.get("api_model") or cand["model"]
                self._set_route_headers(ctx)
                try:
                    if cand.get("protocol") == "anthropic":
                        log(f"  -> Forwarding to {cand['base_url']}/v1/messages "
                            f"(cloud, anthropic protocol, provider={cand['provider']}, "
                            f"model={cand['model']})")
                        with self._gate(cand["lock"]):
                            self._do_dispatch_anthropic(ctx, cand)
                    else:
                        log(f"  -> Forwarding to {cand['base_url']}/chat/completions "
                            f"(cloud, provider={cand['provider']}, model={cand['model']})")
                        with self._gate(cand["lock"]):
                            self._do_dispatch(ctx, cand["base_url"], cand["api_key"])
                    _ps._record_provider_success(cand["provider"])
                    return ctx
                except urllib.error.HTTPError as e:
                    raw_err = e.read().decode("utf-8")
                    dispatch_exc, dispatch_raw_err = e, raw_err
                    self._backend_status = e.code
                    self._fallback_reason = str(e.code)
                    log(f"  <- Cloud API failed ({e.code}), checking fallback...")
                    _log_cloud_error(ctx, e.code, raw_err)
                    # 方案 A: rate-limit/quota 错误 → 解析/查询配额重置时刻, 把该
                    # provider 精确冷却到重置, 避免在配额窗口内反复重试耗尽方。
                    # - Z.ai 1308(429): 消息含 "reset at YYYY-MM-DD HH:MM:SS"
                    # - Kimi 403: 消息无具体时刻, 改查 /usages 端点拿 resetTime
                    _quota_like = (e.code in (408, 429)) or (
                        e.code == 403
                        and bool(re.search(r"usage limit|quota|limit", raw_err, re.I)))
                    if _quota_like:
                        _reset_epoch = _parse_quota_reset_epoch(raw_err)
                        if not _reset_epoch and cand["provider"] == "kimi":
                            _reset_epoch = _fetch_kimi_usage_reset(cand["api_key"])
                        if _reset_epoch:
                            _ps._record_quota_exhausted(cand["provider"], _reset_epoch)
                            log(f"  <- provider '{cand['provider']}' quota exhausted — "
                                f"cooldown until {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(_reset_epoch))}",
                                level="WARN")
                    _ps._record_provider_failure(
                        cand["provider"],
                        retryable=(e.code in (408, 429, 500, 502, 503, 504)) or _quota_like,
                    )
                except urllib.error.URLError as ue:
                    # Connection-level failure (refused/timeout) — also feeds
                    # the chain and the local fallback.
                    dispatch_exc, dispatch_raw_err = ue, str(ue)
                    self._backend_status = 503
                    self._fallback_reason = str(ue)
                    log(f"  <- Cloud API unreachable ({ue}), checking fallback...")
                    _log_cloud_error(ctx, 503, str(ue))
                    _ps._record_provider_failure(cand["provider"], retryable=True)

                # Gates below end the request regardless of remaining chain.
                # Force mode: do NOT fallback (model_forced_cloud) unless force_fallback
                route_reason = getattr(ctx, '_route_reason', '')
                if route_reason and route_reason.startswith("model_forced_") \
                        and not route_reason.startswith("model_forced_fallback_"):
                    log(f"  <- Force mode ('{route_reason}') — no fallback, returning 503")
                    req_model = str(ctx.body.get("model", "unknown")) if hasattr(ctx, 'body') else "?"
                    self._handler._respond_json({
                        "error": {
                            "type": "cloud_unavailable",
                            "message": (
                                f"Cloud API unavailable in force mode. "
                                f"The model you selected ({req_model}) requires the cloud backend, "
                                f"but it is currently unreachable. "
                                f"Use `/model claude-sonnet-4-6` or `/model claude-haiku-4-5` to switch "
                                f"to a prefer-routed model that can use the local backend."
                            ),
                        }
                    }, 503)
                    return ctx

                if not _ps.PROXY_ROUTE_FALLBACK_ENABLED:
                    log(f"  -> Fallback disabled — returning 503")
                    status = getattr(dispatch_exc, "code", 503)
                    self._handler._respond_json({
                        "error": {
                            "type": "cloud_unavailable",
                            "message": f"Cloud API failed with status {status} and fallback is disabled.",
                        }
                    }, 503)
                    return ctx

                if _is_sensitive_request(ctx):
                    log(f"  -> Sensitive path detected — blocking fallback")
                    self._sensitive_blocked = True
                    self._handler._respond_json({
                        "error": {
                            "type": "sensitive_fallback_blocked",
                            "message": "Cloud API failed and request contains sensitive file paths.",
                        }
                    }, 403)
                    return ctx

                # Attempt one in-place message repair + same-provider retry for
                # repairable 400 format errors before moving down the chain.
                if isinstance(dispatch_exc, urllib.error.HTTPError) and \
                        self._is_repairable_format_error(dispatch_exc.code, dispatch_raw_err):
                    log(f"  -> Detected repairable format error, attempting message repair + cloud retry")
                    if self._repair_openai_messages(ctx):
                        try:
                            with self._gate(cand["lock"]):
                                self._do_dispatch(ctx, cand["base_url"], cand["api_key"])
                            log(f"  <- Cloud retry succeeded after message repair")
                            _ps._record_provider_success(cand["provider"])
                            return ctx
                        except urllib.error.HTTPError as e2:
                            raw_err2 = e2.read().decode("utf-8")
                            log(f"  <- Cloud retry failed ({e2.code}: {raw_err2[:200]}), trying next candidate...")
                            _log_cloud_error(ctx, e2.code, raw_err2, exc_info="retry_after_repair")
                            dispatch_exc, dispatch_raw_err = e2, raw_err2
                            _ps._record_provider_failure(
                                cand["provider"],
                                retryable=e2.code in (408, 429, 500, 502, 503, 504),
                            )
                        except urllib.error.URLError as ue2:
                            log(f"  <- Cloud retry failed ({ue2}), trying next candidate...")
                            dispatch_exc, dispatch_raw_err = ue2, str(ue2)
                            _ps._record_provider_failure(cand["provider"], retryable=True)
                    else:
                        log(f"  -> No message repair possible, trying next candidate...")
                # next chain candidate

            # Chain exhausted — record session failure and fall back to local.
            # Record failure and manage cooldown
            self._record_cloud_failure(ctx, dispatch_exc)
            self._route_fallback = True

            # Emergency truncation before retrying on local
            self._emergency_truncate(ctx)
            ctx._emergency_fallback = True
            ctx._route_target = 'local_forced'
            self._set_route_headers(ctx)

            # Retry with local backend
            log(f"  -> Fallback to local backend")
            # openai_body.model still holds the cloud model name from
            # FormatConverter; re-point to local MODEL_NAME for the retry.
            if hasattr(ctx, 'openai_body') and isinstance(ctx.openai_body, dict):
                ctx.openai_body["model"] = _ps.MODEL_NAME
                # DEF-340：effort/thinking 按本地目标重定，并刷新生效证据头
                _reformat_effort_for_reroute(ctx, ctx.openai_body,
                                             model_registry.get_model(_ps.MODEL_NAME), True)
                self._set_route_headers(ctx)
            try:
                _lb, _lk, _ll = self._resolve_local_target(ctx)
                with self._gate(_ll):
                    self._do_dispatch(ctx, _lb, _lk)
            except (urllib.error.HTTPError, urllib.error.URLError) as ue:
                # Local backend is also down — surface the original cloud error
                # rather than a misleading connection-refused message.
                err_code = getattr(dispatch_exc, "code", None) or 503
                err_body = dispatch_raw_err[:500] if dispatch_raw_err else ""
                log(f"  <- Local fallback unavailable ({ue}); returning original cloud error {err_code}")
                self._handler._respond_json({
                    "error": {
                        "type": "cloud_unavailable",
                        "message": f"Cloud API failed ({err_code}: {err_body}); local backend also unavailable.",
                    }
                }, err_code)
                return ctx
        else:
            base_url, api_key, _ll = self._resolve_local_target(ctx)
            log(f"  -> Forwarding to {base_url}/chat/completions (local)"
                + (f" engine={getattr(ctx, '_route_local_model', '')}" if getattr(ctx, '_route_local_model', '') else ""))
            try:
                with self._gate(_ll):
                    self._do_dispatch(ctx, base_url, api_key)
                # H_BE shadow 探针（hbe_probe.py，只测不动）：成功本地响应后
                # 异步采样信念熵落盘 logs/diag/hbe.jsonl；fail-open，默认关。
                if self._backend_status == 200 and not self._client_disconnected:
                    try:
                        import hbe_probe
                        hbe_probe.maybe_schedule(ctx, base_url, api_key, _ll)
                    except Exception as _e:
                        _warn_diag("hbe_probe", _e)
            except (urllib.error.HTTPError, urllib.error.URLError) as e:
                if isinstance(e, urllib.error.HTTPError):
                    err_body = e.read().decode("utf-8")[:500]
                    err_msg = f"{e.code} - {err_body}"
                    self._backend_status = e.code
                else:
                    err_msg = str(e)
                    self._backend_status = 503
                self._fallback_reason = err_msg
                log(f"  <- Local backend failed ({err_msg}), checking fallback...")

                route_reason = getattr(ctx, '_route_reason', '')
                # Do NOT fallback if the user explicitly forced local.
                # #53(2026-08-29): 判定与归因头显示层(_set_route_headers 的
                # local_forced 口径)对齐——header 强制(X-Proxy-Route-To: local,
                # reason=header_override, 批跑臂的强制方式)同样拒绝 fallback。
                # 原缺口: 仅 session_force_local(管理接口)拒绝, header 强制的
                # local 400(客户端消息序列错误类)仍送云——云侧同 400 零成功
                # 纯浪费, 且升级 503 逼迫 CLI 放弃整个 run(2026-08-21 批 38
                # run 夭折链)。原样返回错误让 CLI 走自身修复/重试路径。
                if route_reason in ('session_force_local', 'header_override'):
                    log(f"  <- Local manually forced — no fallback")
                    self._handler._respond_json({"error": {"message": err_msg}}, self._backend_status)
                    return ctx

                if not _ps.PROXY_ROUTE_FALLBACK_ENABLED:
                    log(f"  -> Fallback disabled — returning {self._backend_status}")
                    self._handler._respond_json({"error": {"message": err_msg}}, self._backend_status)
                    return ctx

                if _is_sensitive_request(ctx):
                    log(f"  -> Sensitive path detected — blocking fallback")
                    self._sensitive_blocked = True
                    self._handler._respond_json({
                        "error": {
                            "type": "sensitive_fallback_blocked",
                            "message": "Local backend failed and request contains sensitive file paths.",
                        }
                    }, 403)
                    return ctx

                # Clear any cloud cooldown so the retry can actually reach cloud.
                self._clear_cloud_cooldown(ctx.session_id)
                self._route_fallback = True
                ctx._route_target = 'cloud'
                ctx._route_reason = 'local_failure_fallback'

                # Retry with cloud backend — walk the catalog chain exactly like
                # the normal cloud path (pipeline.py:4308): skip cooldown / no-key
                # providers and, for OpenAI-protocol clients, anthropic-protocol
                # providers. DEF-314: the fallback previously (a) took only the
                # first candidate, so a 401 on candidate #1 never reached the rest
                # of the chain, and (b) always dispatched through the OpenAI
                # parser, so anthropic-protocol providers raised KeyError: 'choices'
                # (message_converter.py:810).
                _fb_cands = [c for c in (candidates or self._cloud_candidates(ctx))
                             if _usable(c)]
                if not _fb_cands:
                    _fb_cands = [self._resolve_cloud_target(
                        getattr(ctx, '_route_cloud_model', '') or _ps.PROXY_CLOUD_MODEL)]
                _fb_err = None
                for _fb in _fb_cands:
                    ctx._route_cloud_model = _fb["model"]
                    ctx._route_provider = _fb["provider"]
                    log(f"  -> Fallback to cloud backend "
                        f"(provider={_fb['provider']}, {_fb['model']}"
                        f"{', anthropic protocol' if _fb.get('protocol') == 'anthropic' else ''})")
                    if hasattr(ctx, 'openai_body') and isinstance(ctx.openai_body, dict):
                        ctx.openai_body["model"] = _fb.get("api_model") or _fb["model"]
                        # DEF-340：本地定的 effort/固定档不得发给云端模型，按该候选重定
                        _reformat_effort_for_reroute(ctx, ctx.openai_body,
                                                     model_registry.get_model(_fb["model"]), False)
                    self._set_route_headers(ctx)
                    try:
                        if _fb.get("protocol") == "anthropic":
                            with self._gate(_fb["lock"]):
                                self._do_dispatch_anthropic(ctx, _fb)
                        else:
                            with self._gate(_fb["lock"]):
                                self._do_dispatch(ctx, _fb["base_url"], _fb["api_key"])
                        _ps._record_provider_success(_fb["provider"])
                        return ctx
                    except urllib.error.HTTPError as _e2:
                        _fb_err = f"HTTP {_e2.code}"
                        log(f"  <- Cloud fallback candidate {_fb['model']} "
                            f"failed ({_fb_err}), trying next...")
                        try:
                            _log_cloud_error(ctx, _e2.code,
                                             _e2.read().decode("utf-8", "replace"))
                        except Exception:
                            pass
                        continue
                    except Exception as _e2:
                        _fb_err = f"{type(_e2).__name__}: {_e2}"
                        log(f"  <- Cloud fallback candidate {_fb['model']} "
                            f"failed ({_fb_err}), trying next...")
                        continue
                log(f"  <- Cloud fallback exhausted: {_fb_err}")
                self._handler._respond_json({
                    "error": {
                        "message": f"Local failed: {err_msg}; cloud fallback failed: {_fb_err}",
                        "type": "backend_unavailable",
                    }
                }, 503)

        return ctx

    def _is_repairable_format_error(self, status, response_body):
        """Return True if the cloud error looks like a message-format issue.

        These errors can sometimes be fixed by re-running defensive
        normalization on the OpenAI-format messages before falling back to
        local.
        """
        if status != 400:
            return False
        text = (response_body or "").lower()
        patterns = [
            "tool_call_id",
            "tool_calls",
            "tool_use",
            "tool_result",
            "missing field",
            "must be followed by tool",
            "without tool_result",
            "invalid_request_error",
        ]
        return any(p in text for p in patterns)

    def _repair_openai_messages(self, ctx):
        """Re-run orphan-tool normalization and tombstone injection.

        Returns True if messages were modified.
        """
        try:
            msg_converter = _import_message_converter()
            messages = ctx.openai_body.get("messages", [])
            original = json.dumps(messages, sort_keys=True)
            messages = msg_converter._normalize_orphan_tool_messages(messages)
            messages = msg_converter._ensure_tool_chain_integrity(messages)
            ctx.openai_body["messages"] = messages
            modified = json.dumps(messages, sort_keys=True) != original
            if modified:
                log(f"  -> Repaired message chain: normalized orphan tools / injected tombstones")
            return modified
        except Exception as ex:
            log(f"  -> Message repair failed: {ex}")
            return False

    def _thinking_guard_retry(self, ctx, openai_resp, base_url, api_key):
        """思考预算护栏 G2（2026-10-29）：非流式响应「有 reasoning_content 但正文为空
        且 finish_reason=length（预算烧穿）」→ 关思考降级重试一次。

        社区标准三发（llama.cpp/vLLM 同款思路）：thinking disabled +
        reasoning_effort none + reasoning_budget_tokens 0（强制 think-end）。
        只作用本地后端（云端 thinking-only 空正文属常态）。失败或无新正文 →
        原样返回（fail-open，客户端不受影响）。
        """
        try:
            if not getattr(_ps, "PROXY_THINKING_GUARD_ENABLED", False):
                return openai_resp
            if getattr(ctx, '_route_target', 'local') != 'local':
                return openai_resp
            _max_retry = int(getattr(_ps, "PROXY_THINKING_GUARD_MAX_RETRY", 0) or 0)
            if _max_retry <= 0:
                return openai_resp
            if int(getattr(ctx, "_thinking_guard_retries", 0) or 0) >= _max_retry:
                return openai_resp
            choices = openai_resp.get("choices") or []
            if not choices:
                return openai_resp
            ch = choices[0] or {}
            msg = ch.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                text = "".join(str(b.get("text", "")) for b in content
                               if isinstance(b, dict))
            else:
                text = str(content or "")
            if text.strip():
                return openai_resp
            if msg.get("tool_calls"):
                return openai_resp      # 工具调用即有效输出，不干预
            reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
            if not str(reasoning).strip():
                return openai_resp      # 无思考痕迹 → 正常空答，不干预
            if ch.get("finish_reason") != "length":
                return openai_resp      # 非预算耗尽（正常停）→ 不干预
            # 降级重试：关思考
            body = ctx.openai_body or {}
            body["thinking"] = {"type": "disabled"}
            body["reasoning_effort"] = "none"
            body["reasoning_budget_tokens"] = 0
            # 降级重试实际以 none 运行——已登记的生效证据头同步（DEF-340；头面不变：
            # 本来不带该头的请求仍不带）
            _hdrs = getattr(self._handler, "_route_response_headers", None) or {}
            if "X-Proxy-Effort-Applied" in _hdrs:
                _hdrs["X-Proxy-Effort-Applied"] = "none"
            ctx._thinking_guard_retries = int(
                getattr(ctx, "_thinking_guard_retries", 0) or 0) + 1
            log("  -> [thinking-guard] empty content with reasoning "
                "(finish_reason=length, reasoning=%d chars); retry with thinking disabled"
                % len(str(reasoning)))
            try:
                import diagnostics
                diagnostics.record_injection("thinking_guard_retry", detail={
                    "reasoning_chars": len(str(reasoning)),
                    "attempt": ctx._thinking_guard_retries,
                })
            except Exception as _e:
                _warn_diag("thinking_guard_retry", _e)
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/chat/completions", data=payload,
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {api_key}"},
                method="POST")
            resp2 = urllib.request.urlopen(
                req, timeout=self._effective_backend_timeout(ctx, proactive=True))
            raw = resp2.read()
            new_resp = json.loads(raw.decode("utf-8"))
            ch2 = (new_resp.get("choices") or [{}])[0] or {}
            m2 = ch2.get("message") or {}
            t2 = m2.get("content")
            if isinstance(t2, list):
                t2 = "".join(str(b.get("text", "")) for b in t2
                             if isinstance(b, dict))
            if not str(t2 or "").strip():
                log("  -> [thinking-guard] degraded retry produced no text; keeping original")
                return openai_resp
            log("  -> [thinking-guard] degraded retry produced text (%d chars); using it"
                % len(str(t2)))
            return new_resp
        except Exception as _e:
            _warn_diag("thinking_guard", _e)
            return openai_resp

    def _do_dispatch(self, ctx, base_url, api_key):
        """Send HTTP POST to backend and dispatch response to handler.

        Caller must already hold the appropriate concurrency lock.
        """
        # P0: enforce per-backend payload size guard just before forwarding.
        body_bytes = json.dumps(ctx.openai_body, ensure_ascii=False).encode("utf-8")
        # 归因 stash(TC04)：流式 REQ_USAGE 无 PipelineContext 可用，把实际
        # 响应引擎模型码挂到线程本地 _log_ctx 供 anthropic_proxy 读取
        try:
            _ps._log_ctx.response_model_code = (ctx.openai_body or {}).get("model", "")
        except Exception:
            pass
        target = getattr(ctx, '_route_target', 'local')
        max_bytes = _ps.PROXY_CLOUD_MAX_REQUEST_BYTES if target == 'cloud' else _ps.PROXY_MAX_REQUEST_BYTES
        if len(body_bytes) > max_bytes:
            limit_name = "cloud" if target == 'cloud' else "local"
            log(f"  -> Request body too large for {limit_name} backend: {len(body_bytes)} bytes > {max_bytes} limit")
            self._handler._respond_json(
                {"error": {
                    "type": "payload_too_large",
                    "message": f"Request body ({len(body_bytes)} bytes) exceeds {limit_name} backend maximum allowed size ({max_bytes} bytes).",
                    "max_bytes": max_bytes,
                    "received_bytes": len(body_bytes),
                    "route_target": target,
                }},
                413,
            )
            return

        # R15: sent_view 档案——实际发给后端的最终 payload(model 已按路由定稿),
        # "模型实际所见"的唯一权威(设计 D7),形态学复盘以此为准。
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                diagnostics.capture_sent_view(ctx)
            except Exception as _e:
                _warn_diag("capture_sent_view", _e)

        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        _dispatch_t0 = time.monotonic()
        # #51-B1(2026-08-29, v2): 大 payload 流式请求 → 通知 handler 在流中继
        # 里启用心跳。v1 教训: 后端收到流式请求会立即回响应头(urlopen 仅
        # ~0.1s 返回), 客户端真正的零字节窗口在「代理头已发 → 后端首 chunk
        # 到达」之间(中继读循环阻塞等 prefill 完成, 300KB 实测 264s)——心跳
        # 必须挂在中继首行等待上, 而非 urlopen 周围。快请求(小于阈值)与
        # 非流式不受影响, 后端失败仍走原 JSON 错误路径。
        try:
            self._handler._sse_heartbeat_wanted = bool(
                ctx.is_stream
                and len(body_bytes) >= _ps.PROXY_SSE_HEARTBEAT_BYTES)
        except Exception:
            self._handler._sse_heartbeat_wanted = False
        resp = urllib.request.urlopen(
            req, timeout=self._effective_backend_timeout(
                ctx, proactive=not ctx.is_stream))
        self._backend_status = resp.status
        log(f"  <- backend status: {resp.status}")

        # Estimate input tokens once for cost tracking (used for both streaming
        # and non-streaming; non-streaming is refined with actual usage below).
        self._input_tokens = max(1, int(ctx.total_chars / max(_ps.PROXY_CTX_TOKEN_RATIO, 0.1)))
        self._output_tokens = int(ctx.body.get("max_tokens", 4096))

        # TS-4 (2026-08-18 日志分析): 客户端中途断连 (claude-cli 取消/超时) 时
        # wfile.write 抛 BrokenPipeError,旧路径沿管线逃逸成 RuntimeError → 500,
        # 既污染错误率又可能触发无意义的降级链。归类为客户端取消,不视为后端错误。
        try:
            if ctx.is_stream:
                # IFC-3(方案B, 2026-08-30): 微轮重派钩子——流式中继若检测到
                # 可自答的 ctx_recall 调用, 经此闭包同请求重分发。预算/开关在
                # 闭包内原子判定; 递归 _do_dispatch 不重取锁(调用方已持有)。
                self._handler._micro_recall_dispatch = self._make_micro_turn_dispatch(
                    ctx, base_url, api_key)
                try:
                    _stream_usage = self._handler._handle_streaming_response(
                        resp, ctx.body)
                finally:
                    self._handler._micro_recall_dispatch = None
                # DEF-309/EXP-3 成本计量: 流式真实 usage(include_usage 尾块)
                # 回填计费字段——此前云端流式从不累计日成本(仅估算)。
                if (getattr(ctx, '_route_target', 'local') == 'cloud'
                        and _stream_usage):
                    if _stream_usage.get("input_tokens"):
                        self._input_tokens = _stream_usage["input_tokens"]
                    if _stream_usage.get("output_tokens"):
                        self._output_tokens = _stream_usage["output_tokens"]
                    self._accumulate_daily_cost(ctx)
            else:
                # Pre-read non-streaming body so we can extract actual usage for
                # accurate cost tracking, then hand a BytesIO wrapper to the handler.
                body_bytes = resp.read()
                try:
                    openai_resp = json.loads(body_bytes.decode("utf-8"))
                    # IFC-3 方案B(非流式): 响应仅含 ctx_recall 调用 → 同请求自答
                    # 并重新分发(客户端尚未收到任何字节, 无抑制逻辑)。
                    if (_ps.PROXY_PD_ENABLED
                            and getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False)
                            and getattr(ctx, '_micro_turn_used', 0)
                            < int(getattr(_ps, "PROXY_PD_MICRO_TURN_MAX", 2))):
                        _follow = None
                        try:
                            import ctx_recall as _cr
                            _tcs = ((openai_resp.get("choices") or [{}])[0]
                                    .get("message", {}).get("tool_calls") or [])
                            # 0923 split: 同流式路径——混合批次抽 cr 自答
                            _follow, _split = _cr.split_follow_up_messages(
                                getattr(ctx, 'session_id', '') or '', _tcs)
                        except Exception as _e:
                            _warn_diag("micro_turn_build", _e)
                        if _follow:
                            ctx._micro_turn_used = getattr(ctx, '_micro_turn_used', 0) + 1
                            ctx.openai_body["messages"] = list(
                                ctx.openai_body.get("messages") or []) + _follow
                            log("  -> [MICRO_TURN] non-stream ctx_recall self-answered; "
                                "re-dispatching (round %d)" % ctx._micro_turn_used)
                            try:
                                resp.close()
                            except Exception:
                                pass
                            return self._do_dispatch(ctx, base_url, api_key)
                    # 思考预算护栏 G2：非流式「有思考无正文且被预算截断」→ 关思考降级重试
                    # （重试换响应体：usage 与 body_bytes 都取新响应）
                    _guard_before = openai_resp
                    openai_resp = self._thinking_guard_retry(
                        ctx, openai_resp, base_url, api_key)
                    if openai_resp is not _guard_before:
                        body_bytes = json.dumps(
                            openai_resp, ensure_ascii=False).encode("utf-8")
                    usage = openai_resp.get("usage") or {}
                    self._input_tokens = usage.get("prompt_tokens", self._input_tokens)
                    self._output_tokens = usage.get("completion_tokens", self._output_tokens)
                    _ctx_record_usage(ctx, usage)
                    # DEF-309/EXP-3: 云端非流式也累计日成本(此前仅 anthropic 路径)
                    if getattr(ctx, '_route_target', 'local') == 'cloud':
                        self._accumulate_daily_cost(ctx)
                    # R13/R16 (非流式): L-129——timings.prompt_n 是总 prompt
                    # （含缓存命中），processed=prompt_n−cache_n；无 timings
                    # 的后端字段保持缺省(P1 不发假值)。
                    if _ps.PROXY_DIAG_ENABLED:
                        try:
                            import diagnostics as _diag
                            _t = openai_resp.get("timings")
                            if _diag.probe_timings(_t):
                                _diag.set_prompt_tokens_from_timings(_t)
                                if isinstance(usage.get("prompt_tokens"), (int, float)):
                                    _diag.set_prompt_tokens(
                                        sent_n=usage.get("prompt_tokens"))
                            else:
                                _diag.set_prompt_tokens(
                                    sent_n=usage.get("prompt_tokens"),
                                    generation_n=usage.get("completion_tokens"),
                                )
                            # 非流式头补 Processed-N(此时 _respond_json 尚未发生)
                            _processed = getattr(_ps._diag_ctx, "prompt_processed_tokens", None)
                            if isinstance(_processed, int):
                                _dh = getattr(self._handler, "_diag_response_headers", None) or {}
                                _dh["X-Proxy-Prompt-Processed-N"] = str(_processed)
                                self._handler._diag_response_headers = _dh
                        except Exception as _e:
                            _warn_diag("nonstream_timings", _e)
                    # R8 (非流式): usage-based actual cost + proxy_route body field
                    # on OpenAI-protocol responses (Anthropic-format responses carry
                    # attribution via headers — body field would be dropped by the
                    # converter anyway).
                    _body_modified = False
                    if getattr(ctx, '_route_target', 'local') == 'cloud':
                        pin, pout = self._model_prices(getattr(ctx, '_route_cloud_model', ''))
                        ctx._route_actual_cost = round(
                            (self._input_tokens * pin + self._output_tokens * pout) / 1_000_000, 6)
                        if getattr(self._handler, '_openai_mode', False):
                            openai_resp["proxy_route"] = {
                                "target": "cloud",
                                "actual_model": getattr(ctx, '_route_cloud_model', ''),
                                "reason": getattr(ctx, '_route_reason', ''),
                                "cost": ctx._route_actual_cost,
                            }
                            _body_modified = True
                    # G-A (R13): OpenAI 协议非流式响应体 proxy_diag 字段——与
                    # proxy_route 并列(设计 §4.1 契约;本地路由同样注入,timings
                    # 此刻已解析完,payload 含全部已知事实)
                    if _ps.PROXY_DIAG_ENABLED and getattr(self._handler, '_openai_mode', False):
                        try:
                            import diagnostics as _diag
                            openai_resp["proxy_diag"] = _diag.build_diag_payload()
                            _body_modified = True
                        except Exception as _e:
                            _warn_diag("proxy_diag_body", _e)
                    if _body_modified:
                        body_bytes = json.dumps(openai_resp).encode("utf-8")
                except Exception:
                    pass
                wrapped = _BytesIOResponse(resp.status, body_bytes)
                self._handler._handle_non_streaming_response(wrapped, ctx.body)
                # REQ_USAGE: 记录 usage 信息（修复日志截断导致 usage 丢失的问题）
                # 归因=实际响应引擎模型码（TC04：不再优先 _route_cloud_model）
                if usage:
                    log(f"  [REQ_USAGE] input={usage.get('prompt_tokens', 0)} "
                        f"output={usage.get('completion_tokens', 0)} "
                        f"model={(ctx.openai_body or {}).get('model') or ctx.model}")
        except (BrokenPipeError, ConnectionResetError):
            self._client_disconnected = True
            self._handler._client_disconnected = True
            # 2026-08-27 修复(#1): 显式关闭到后端的连接。原路径直接 return,
            # rapid-mlx 感知不到代理侧已弃单, 把唯一 sequence 的在途生成烧到底
            # (--max-num-seqs 1), 断连重试请求逐个排在它后面形成分钟级积压
            # (08-27 bec27fb4 收尾实测: probe 排队 25.4 分钟超时 → probe_fail
            # 中止整批)。close() 后 rapid-mlx 检测到对端断开即中止该 sequence。
            try:
                resp.close()
            except Exception:
                pass  # 尽力清理; resp 未绑定等异常不掩盖原始断连语义
            log("  <- Client disconnected mid-response (broken pipe) — relay aborted, backend request cancelled", level="WARN")
            return
        except _ps.StreamIdleTimeout:
            # 流式 chunk 空闲看门狗命中: 首 token 后后端超过
            # PROXY_STREAM_IDLE_TIMEOUT_S 无 chunk(流中 stall)。headers 已提交,
            # 无法回退为 504——中止中继 + close() 后端连接取消在途生成, 客户端看到
            # 截断流后自行重试。
            try:
                resp.close()
            except Exception:
                pass
            log(f"  <- Backend stream stalled (idle > {_ps.PROXY_STREAM_IDLE_TIMEOUT_S}s) — relay aborted, backend request cancelled", level="WARN")
            return

        # Phase 3+ (建议3): record backend-only dispatch latency so cloud vs
        # long-tail comparison is decoupled from proxy-side pipeline overhead.
        dispatch_ms = (time.monotonic() - _dispatch_t0) * 1000
        self._dispatch_latency_ms = dispatch_ms
        try:
            target_key = getattr(ctx, '_route_target', 'local')
            # Only record primary route latencies; fallback retries would
            # contaminate the cloud bucket with local timing.
            if not self._route_fallback:
                _ps._LATENCY_BY_TARGET.setdefault(
                    target_key, collections.deque(maxlen=100)
                ).append(dispatch_ms)
        except Exception:
            pass

        # Accumulate daily route cost if cloud succeeded (including fallback:
        # glm/kimi subscription (0 价) 失败后降级到付费 deepseek 也必须记账——
        # 2026-08-31 实测 ¥64 账单因 `not self._route_fallback` 被跳过而 route_cost 恒 0)
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            self._accumulate_daily_cost(ctx)

    def _do_dispatch_anthropic(self, ctx, cand):
        """Send the Anthropic-format body to an anthropic-protocol endpoint (Phase D).

        Reuses the pipeline's openai_body (all stage adjustments — compression,
        tool filtering, quirks — already applied) and converts it back via
        convert_openai_request_to_anthropic, the same round-trip the
        /v1/chat/completions entry uses. Response is relayed to the client
        unchanged (SSE passthrough / raw JSON + proxy_route attribution).
        Caller must already hold the provider concurrency lock.
        """
        msg_converter = _import_message_converter()
        try:
            anthropic_req = msg_converter.convert_openai_request_to_anthropic(ctx.openai_body)
        except Exception as e:
            log(f"  -> Anthropic body conversion failed ({e}); falling back to raw messages", level="WARN")
            anthropic_req = {
                "model": cand["model"],
                "max_tokens": ctx.body.get("max_tokens", 4096),
                "messages": ctx.messages,
            }
        anthropic_req["model"] = cand.get("api_model") or cand["model"]
        anthropic_req["stream"] = bool(ctx.is_stream)
        anthropic_req.pop("_x_proxy_route_to", None)
        body_bytes = json.dumps(anthropic_req, ensure_ascii=False).encode("utf-8")

        # R15: sent_view(anthropic-protocol 云端路径)——转换后的最终 payload
        if _ps.PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                import session_ledger
                _sk = getattr(ctx, "session_id", "")
                if _sk:
                    session_ledger.ARCHIVE.append_turn(
                        _sk, _ps._SESSION_REQUEST_COUNT.get(_sk, 0) or 1,
                        payload=anthropic_req, injections=diagnostics.peek_injections(),
                        meta={"model": cand["model"], "route_target": getattr(ctx, "_route_target", None),
                              "messages": len(anthropic_req.get("messages", []) or [])})
            except Exception as _e:
                _warn_diag("sent_view_anthropic", _e)

        # S-17/BR-4 录制面挂点 3(旁路 fail-open; 默认关): zhipu anthropic 协议
        # 路径不走 diagnostics.capture_sent_view, 须独立旁路——R' 视图取
        # ctx.body(Anthropic 形状, ctx.messages 的别名宿主, 改写定稿口径)。
        if getattr(_ps, "PROXY_REQUEST_ARCHIVE_ENABLED", False):
            try:
                import request_archive
                _sk17 = getattr(ctx, "session_id", "")
                if _sk17:
                    request_archive.record_turn(
                        getattr(_ps._diag_ctx, "request_id", "") or "",
                        _sk17, getattr(ctx, "body", None))
            except Exception as _e:
                _warn_diag("request_archive_anthropic", _e)

        if len(body_bytes) > _ps.PROXY_CLOUD_MAX_REQUEST_BYTES:
            log(f"  -> Request body too large for anthropic backend: "
                f"{len(body_bytes)} > {_ps.PROXY_CLOUD_MAX_REQUEST_BYTES}")
            target = getattr(ctx, '_route_target', 'local')
            self._handler._respond_json(
                {"error": {
                    "type": "payload_too_large",
                    "message": f"Request body ({len(body_bytes)} bytes) exceeds anthropic "
                               f"backend maximum ({_ps.PROXY_CLOUD_MAX_REQUEST_BYTES} bytes).",
                    "route_target": target,
                }}, 413)
            return

        req = urllib.request.Request(
            f"{cand['base_url']}/v1/messages",
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "x-api-key": cand["api_key"],
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        _dispatch_t0 = time.monotonic()
        resp = urllib.request.urlopen(req, timeout=self._effective_backend_timeout(ctx, proactive=not ctx.is_stream))
        self._backend_status = resp.status
        log(f"  <- backend status: {resp.status} (anthropic)")

        self._input_tokens = max(1, int(ctx.total_chars / max(_ps.PROXY_CTX_TOKEN_RATIO, 0.1)))
        self._output_tokens = int(ctx.body.get("max_tokens", 4096))

        # TS-4: 客户端断连同 _do_dispatch 的处理 (见上),不视为云端/provider 失败。
        try:
            if ctx.is_stream:
                # DEF-309/EXP-3: 流式透传解析 anthropic SSE usage → 回填计费
                # 字段(此前 zhipu 流式 token 账本为零, 200126 实证)
                _stream_usage = self._handler._handle_anthropic_stream_passthrough(
                    resp, ctx.body)
                if _stream_usage:
                    try:
                        from anthropic_proxy import (
                            _anthropic_input_total as _ant_total)
                        _total_in = _ant_total(_stream_usage)
                    except Exception:
                        _total_in = ((_stream_usage.get("input_tokens") or 0)
                                     + (_stream_usage.get(
                                         "cache_read_input_tokens") or 0)
                                     + (_stream_usage.get(
                                         "cache_creation_input_tokens") or 0))
                    if _total_in:
                        self._input_tokens = _total_in
                    elif _stream_usage.get("input_tokens"):
                        self._input_tokens = _stream_usage["input_tokens"]
                    if _stream_usage.get("output_tokens"):
                        self._output_tokens = _stream_usage["output_tokens"]
                    pin, pout = self._model_prices(cand["model"])
                    ctx._route_actual_cost = round(
                        (self._input_tokens * pin + self._output_tokens * pout)
                        / 1_000_000, 6)
            else:
                resp_bytes = resp.read()
                try:
                    anth_resp = json.loads(resp_bytes.decode("utf-8"))
                    usage = anth_resp.get("usage") or {}
                    try:
                        from anthropic_proxy import (
                            _anthropic_input_total as _ant_total_ns)
                        _total_ns = _ant_total_ns(usage)
                    except Exception:
                        _total_ns = 0
                    if _total_ns:
                        self._input_tokens = _total_ns
                    else:
                        self._input_tokens = usage.get(
                            "input_tokens", self._input_tokens)
                    self._output_tokens = usage.get(
                        "output_tokens", self._output_tokens)
                    # R16: 云端 anthropic 路径 token 事实(无 timings——P3 降级为 null)
                    # sent 用输入总量(含缓存命中)，否则热轮只记未命中部分。
                    if _ps.PROXY_DIAG_ENABLED:
                        try:
                            import diagnostics as _diag
                            _diag.set_prompt_tokens(
                                sent_n=(_total_ns or usage.get(
                                    "input_tokens")),
                                generation_n=usage.get("output_tokens"))
                        except Exception as _e:
                            _warn_diag("anthropic_usage", _e)
                    pin, pout = self._model_prices(cand["model"])
                    ctx._route_actual_cost = round(
                        (self._input_tokens * pin + self._output_tokens * pout) / 1_000_000, 6)
                    # R8 (非流式): proxy_route attribution in the response body.
                    anth_resp["proxy_route"] = {
                        "target": "cloud",
                        "actual_model": cand["model"],
                        "reason": getattr(ctx, '_route_reason', ''),
                        "cost": ctx._route_actual_cost,
                    }
                    resp_bytes = json.dumps(anth_resp, ensure_ascii=False).encode("utf-8")
                except Exception:
                    pass
                self._handler._handle_anthropic_response(resp.status, resp_bytes, ctx)
        except (BrokenPipeError, ConnectionResetError):
            self._client_disconnected = True
            self._handler._client_disconnected = True
            # 2026-08-27 修复(#1): 同 openai 路径——close() 取消后端在途生成,
            # 防断连弃单占满后端唯一 sequence 造成队列积压。
            try:
                resp.close()
            except Exception:
                pass
            log("  <- Client disconnected mid-response (broken pipe) — anthropic relay aborted, backend request cancelled", level="WARN")
            return
        except _ps.StreamIdleTimeout:
            try:
                resp.close()
            except Exception:
                pass
            log(f"  <- Backend stream stalled (idle > {_ps.PROXY_STREAM_IDLE_TIMEOUT_S}s) — anthropic relay aborted, backend request cancelled", level="WARN")
            return

        dispatch_ms = (time.monotonic() - _dispatch_t0) * 1000
        self._dispatch_latency_ms = dispatch_ms
        try:
            if not self._route_fallback:
                _ps._LATENCY_BY_TARGET.setdefault(
                    "cloud", collections.deque(maxlen=100)).append(dispatch_ms)
        except Exception:
            pass
        if getattr(ctx, '_route_target', 'local') == 'cloud':
            self._accumulate_daily_cost(ctx)

    def _record_cloud_failure(self, ctx, exc):
        """Record cloud failure and manage cooldown state.

        Only retryable errors (5xx, timeout, connection issues) trigger cooldown.
        Authentication/authorization errors (4xx) do not lock the session to local.
        """
        session_id = ctx.session_id
        if not session_id:
            return
        retryable = False
        if isinstance(exc, urllib.error.HTTPError):
            retryable = exc.code in (408, 429, 500, 502, 503, 504)
        elif isinstance(exc, urllib.error.URLError):
            retryable = True
        if not retryable:
            code = getattr(exc, 'code', type(exc).__name__)
            log(f"  -> Cloud failure non-retryable ({code}), no cooldown")
            return
        with _ps._state_lock:
            _ps._cloud_fail_count[session_id] = _ps._cloud_fail_count.get(session_id, 0) + 1
            fail_count = _ps._cloud_fail_count[session_id]
            if fail_count >= _ps.PROXY_ROUTE_MAX_CLOUD_FAILS:
                _ps._cloud_cooldown_start[session_id] = time.monotonic()
                _ps._SESSION_ROUTE_MAP[session_id] = "local_forced"
                _ps._SESSION_ROUTE_FORCE_SOURCE[session_id] = "cloud_failures"
                # Reset failure count so cooldown can eventually clear cleanly.
                _ps._cloud_fail_count[session_id] = 0
                log(f"  -> Cloud cooldown activated for session {session_id} "
                    f"({fail_count} failures, {_ps.PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS}s)")

    def _clear_cloud_cooldown(self, session_id):
        """Clear cloud cooldown state for a session.

        Used when local backend fails so we can immediately retry cloud rather
        than being stuck in cooldown.
        """
        if not session_id:
            return
        with _ps._state_lock:
            _ps._cloud_fail_count.pop(session_id, None)
            _ps._cloud_cooldown_start.pop(session_id, None)
            force_source = _ps._SESSION_ROUTE_FORCE_SOURCE.get(session_id)
            if force_source == "cloud_failures":
                _ps._SESSION_ROUTE_MAP.pop(session_id, None)
                _ps._SESSION_ROUTE_FORCE_SOURCE.pop(session_id, None)

    def _emergency_truncate(self, ctx):
        """Emergency context reduction when cloud fallback to overloaded local."""
        total_chars = (ctx.stage_config.get("total_chars", 0)
                       if ctx.stage_config else ctx.total_chars)
        target = min(_ps.PROXY_OOM_SAFE_CHARS // 2, _ps.PROXY_CHARS_EXPANSION)

        if total_chars <= target:
            log(f"  -> Emergency truncation skipped: {total_chars} chars within {target} limit")
            return

        # Keep last 3 assistant rounds (walk backwards, count assistant messages)
        msgs = ctx.messages
        assistant_count = 0
        cutoff = len(msgs)
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "assistant":
                assistant_count += 1
                if assistant_count >= 3:
                    cutoff = i
                    break

        if cutoff > 0 and len(msgs) - cutoff < len(msgs):
            dropped = cutoff
            kept = len(msgs) - cutoff
            ctx.messages = msgs[cutoff:]
            log(f"  -> EMERGENCY TRUNCATION: {dropped} messages dropped, "
                f"{kept} kept (target={target:,} chars, kept last 3 rounds)")
            self._emergency_fallback = True

    def _accumulate_daily_cost(self, ctx):
        """Accumulate daily cloud API cost (best-effort estimation).

        Phase B: per-model catalog pricing and per-provider totals.
        """
        try:
            total = _ps._accumulate_route_daily_cost(
                input_tokens=self._input_tokens,
                output_tokens=self._output_tokens,
                model=getattr(ctx, '_route_cloud_model', ''),
                provider=getattr(ctx, '_route_provider', ''),
            )
            log(f"  -> [route_cost] daily cost now ¥{total:.4f}")
        except Exception:
            pass

    def output_metrics(self, ctx: PipelineContext) -> Optional[dict]:
        return {
            "backend_status": self._backend_status,
            "stream": 1 if ctx.is_stream else 0,
            "route_target": getattr(ctx, '_route_target', 'local'),
            "route_reason": getattr(ctx, '_route_reason', ''),
            "route_cloud_model": getattr(ctx, '_route_cloud_model', ''),
            "route_provider": getattr(ctx, '_route_provider', ''),
            "route_fallback": self._route_fallback,
            "emergency_fallback": self._emergency_fallback,
            "fallback_reason": self._fallback_reason,
            "sensitive_blocked": self._sensitive_blocked,
            "input_tokens": self._input_tokens,
            "output_tokens": self._output_tokens,
            "dispatch_latency_ms": round(getattr(self, '_dispatch_latency_ms', 0.0), 1),
            # 闸门等待（排队）耗时：与 dispatch_latency_ms（真实后端耗时）互补，
            # 两者之和≈客户端感知的后端阶段时延（2026-12-05 新增）。
            "queue_wait_ms": round(getattr(self, '_queue_wait_ms', 0.0), 1),
            "input_chars_bucket": _char_bucket(ctx.total_chars),
            "client_type": ctx.client_type,
        }
