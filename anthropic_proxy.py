#!/usr/bin/env python3
"""
Anthropic-to-OpenAI proxy for local llama-server.
Handles Qwen3.6 reasoning_content, streaming, and tool use correctly.
Includes XML->JSON fallback for Qwen tool calling quirks.
"""
import collections
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time as _time
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from datetime import datetime

from proxy_state import *
import proxy_state as _ps

# ---------------------------------------------------------------------------
# 会话级上下文溢出闩（DEF-329，2026-10-29）
# ctx engine 硬上限溢出（ContextOverflowError）是**终态**：§4.9 契约要求回 413
# 且**不可重试**（会话该结束或提高 ctx 预算）。此前分类器看不到被 pipeline 包装
# 后的原异常类型 ⇒ 落兜底 500 unknown_error ⇒ 客户端按 5xx 重试 1634 次，
# 每次重传 70 万字符，顺带把 swap 顶到 96%（双重损失：白烧带宽 + 内存压力）。
# 本闩：**同会话 + 请求体未变小 ⇒ 直接 413 短路**（不进管线、不占引擎队列）。
# 会话若裁剪历史（请求变小）⇒ 自动放行，不做永久封禁。
# ---------------------------------------------------------------------------
_SESSION_OVERFLOW = {}        # session_id -> {"chars": int, "ts": float}
_SESSION_OVERFLOW_MAX = 128   # 会话数上限（沿 DEF-313 模式 FIFO 驱逐）
_SESSION_OVERFLOW_TTL = 300   # 秒（超期未复现则清除）


def _overflow_latch_set(session_id, total_chars):
    """记录该会话已溢出（用于后续同量级请求短路 413）。"""
    if not session_id or not total_chars:
        return
    _SESSION_OVERFLOW[session_id] = {"chars": int(total_chars),
                                     "ts": _time.time()}
    while len(_SESSION_OVERFLOW) > _SESSION_OVERFLOW_MAX:
        try:
            _SESSION_OVERFLOW.pop(next(iter(_SESSION_OVERFLOW)))
        except (StopIteration, KeyError):
            break


def _overflow_latch_check(session_id, total_chars, request_id=""):
    """若该会话已溢出且本次请求**未变小** → 返回 413 响应体；否则 None。"""
    if not session_id:
        return None
    rec = _SESSION_OVERFLOW.get(session_id)
    if not rec:
        return None
    now = _time.time()
    if now - float(rec.get("ts", 0)) > _SESSION_OVERFLOW_TTL:
        _SESSION_OVERFLOW.pop(session_id, None)
        return None
    if int(total_chars) < int(rec.get("chars", 0)):
        # 客户端已裁剪历史 → 放行（并更新闩：本次量级成为新基准）
        rec["chars"] = int(total_chars)
        rec["ts"] = now
        return None
    return {
        "error": {
            "type": "context_window_exceeded",
            "message": (
                f"Context overflow: this session exceeded the context epoch budget "
                f"at {int(total_chars):,} chars (previous overflow at "
                f"{int(rec.get('chars', 0)):,}). This is terminal — retrying with the "
                f"same history will not help. End the session, trim the history, "
                f"or raise the context budget."
            ),
            "request_id": request_id,
            "retryable": False,
        }
    }

import proxy_config

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

LOG_SCHEMA_VERSION = "v1"


# ---------------------------------------------------------------------------
# SIGHUP hot-reload: re-read active.conf and update config in proxy_state + self.
# Dual setattr (proxy_state + self_mod) ensures both sub-modules (which read
# proxy_state.PROXY_* at call time) and local functions (which reference
# module-level names imported via `from proxy_state import *`) see updates.
# ---------------------------------------------------------------------------

import reload_config

def _reload_config(signum=None, frame=None):
    reload_config.reload_config(signum, frame, target_module=sys.modules[__name__])

# Register SIGHUP handler
signal.signal(signal.SIGHUP, _reload_config)


def _warn_diag(site, exc):
    """诊断层异常落 WARN(前 N 次每挂点)——fail-open 但故障不可静默(评审 P2)。"""
    try:
        import diagnostics
        diagnostics.warn_suppressed(site, exc)
    except Exception:
        pass


import loop_detection
from loop_detection import *

import session_identity
from session_identity import *

import queue_manager

import model_registry

# ---------------------------------------------------------------------------
# Pipeline abstraction: refactored _handle_messages processing stages.
# ---------------------------------------------------------------------------
from pipeline import (
    PipelineContext,
    InstrumentedPipeline,
    RequestParser,
    ContextEngineStage,
    AdminInjectStage,
    MemoryInjectStage,
    HandoffInjectStage,
    _INJECT_TAG_RE,
    _ctx_engine_on,
    normalize_route_header,
    LifecycleClassifier,
    DynamicMaxTokens,
    SmartRouter,
    RouteNotification,
    ErrorTranslator,
    BlockerDetector,
    SystemNormalizer,
    CacheAligner,
    ContentCompressor,
    ToolLoopDetector,
    TextLoopDetector,
    SessionLoopState,
    LoopIntervention,
    FnfEscalationStage,
    RereadDetector,
    TestStateStage,
    AutoRecallStage,
    ScaffoldRouteStage,
    ContentEgressStage,
    PrefetchStage,
    DateNormalizer,
    ContextTruncator,
    HighDropRatioNotice,
    MessageHashDebug,
    OOMSafetyFIFO,
    PrefixRatioComputer,
    ToolPairingRepair,
    FormatConverter,
    BackendDispatcher,
)








# ---------------------------------------------------------------------------
# Re-read prevention: when a Read tool targets a file whose content was just
# cleared, keep a preview of the original content to reduce re-read desire.
PROXY_REREAD_PREVIEW_CHARS = int(os.environ.get("PROXY_REREAD_PREVIEW_CHARS", "200"))

# ---------------------------------------------------------------------------
# Blocker detection: track consecutive same-error-type tool_result rejections
# (e.g. Read repeatedly returns "File does not exist"). When a tool fails the
# same way >= PROXY_BLOCKER_THRESHOLD times in a row, inject a [BLOCKER] user
# message nudging the model to switch tools or escalate. Disabled by default
# for cloud backends (1M+ token context, low marginal value).
# ---------------------------------------------------------------------------
PROXY_BLOCKER_ENABLED = os.environ.get("PROXY_BLOCKER_ENABLED", "true" if not IS_CLOUD else "false").lower() in ("1", "true", "yes")
PROXY_BLOCKER_THRESHOLD = int(os.environ.get("PROXY_BLOCKER_THRESHOLD", "2"))

# Markers written by the error-translation pass (lines ~2702-2737). Kept in
# one place so the blocker detector and the translation stay in sync.
# Order matters: longer/more specific markers are checked first.
_BLOCKER_ERROR_MARKERS = (
    ("wasted",            ["该文件自上次读取后未发生变化", "wasted call"]),
    ("file_not_found",    ["文件不存在", "file does not exist", "no such file"]),
    ("input_validation",  ["工具调用参数错误", "inputvalidationerror"]),
)

# ---------------------------------------------------------------------------
# Dynamic tool definition filtering: reduce token overhead from tool schemas
# ---------------------------------------------------------------------------
PROXY_TOOL_FILTER_ENABLED = os.environ.get("PROXY_TOOL_FILTER_ENABLED", "true" if not IS_CLOUD else "false").lower() in ("1", "true", "yes")
PROXY_TOOL_FILTER_MAX = int(os.environ.get("PROXY_TOOL_FILTER_MAX", "20"))
PROXY_TOOL_FILTER_RECENT = int(os.environ.get("PROXY_TOOL_FILTER_RECENT", "5"))
# Phase 1: use a tuple to preserve stable order for prefix cache alignment.
TOOL_ALWAYS_KEEP = (
    "Read", "Write", "Edit", "Bash", "Glob", "Grep",
    "LS", "Task", "WebFetch", "WebSearch",
    "TodoRead", "TodoWrite",
    "Skill", "Agent", "NotebookEdit",
    "EnterPlanMode", "ExitPlanMode",
    "AskUserQuestion",
    # MCP search tools — not in Claude Code's built-in set but essential
    # for real search results (SearXNG, Serper, WeChat).
    "mcp__searxng__search",
    "mcp__serper__google_search",
    "mcp__wechat-search__search_wechat",
)


# ---------------------------------------------------------------------------
# Keyword index (BM25 MVP): extract keywords from dropped messages and
# inject relevant context into tail for better continuity.
# ---------------------------------------------------------------------------
# TODO(roadmap-U1): BM25 Phase 2 — Bigram tokenization + inverted index
# TODO(roadmap-U1): BM25 Phase 3 — JSONL persistence for cross-session memory
PROXY_HISTORY_INDEX = os.environ.get("PROXY_HISTORY_INDEX", "rule")
PROXY_HISTORY_TOP_K = int(os.environ.get("PROXY_HISTORY_TOP_K", "5"))
PROXY_HISTORY_MAX_CHARS = int(os.environ.get("PROXY_HISTORY_MAX_CHARS", "500"))

# ---------------------------------------------------------------------------
# Semantic tool-result clearing: priority-based scoring
# ---------------------------------------------------------------------------
TOOL_SEMANTIC_PRIORITY = {
    "Read": 3, "Agent": 3, "WebFetch": 2, "WebSearch": 2,
    "Bash": 1, "Edit": 1, "Write": 1,
}
TOOL_RESULT_HIGH_VALUE_PATTERNS = [
    (re.compile(r'(function |class |def |import |from |\{\s*"[a-z]|\#include)', re.IGNORECASE), 3),
    (re.compile(r'(total \d+|drwx|\.py$|\.js$|\.ts$)', re.IGNORECASE), 1),
    (re.compile(r'(error|traceback|exception)', re.IGNORECASE), 2),
    (re.compile(r'Wasted call', re.IGNORECASE), 0),
]

# ---------------------------------------------------------------------------
# Structured request logging: JSON Lines to logs/proxy_requests.jsonl
# ---------------------------------------------------------------------------
_LOG_DIR = os.path.join(_SCRIPT_DIR, "logs")
_JSONL_PATH = os.path.join(_LOG_DIR, "proxy_requests.jsonl")
_jsonl_lock = threading.Lock()
# Maps request token -> output_chars (set by response handlers)
_jsonl_output_map = {}
_jsonl_counter = 0

# ---------------------------------------------------------------------------
# Structured metrics logging: JSON Lines to logs/proxy_metrics.jsonl
# Per-request pipeline stats for observability and tuning.
# ---------------------------------------------------------------------------
# All PROXY_METRICS_ENABLED, PROXY_METRICS_DIR, _METRICS_PATH, _metrics_lock,
# MODEL_ALIASES, _log_ctx, _metrics_ctx, and _state_lock are defined in
# proxy_state (single source of truth) and imported via from proxy_state import *.

import proxy_logging
from proxy_logging import *


from proxy_logging import *


from proxy_logging import *




from proxy_logging import *


from proxy_logging import *


LOG_SCHEMA_VERSION = "v1"


from proxy_logging import *


from proxy_logging import *


# ---------------------------------------------------------------------------
import tool_parser
from tool_parser import *
tool_parser._log = log  # wire structured logging without circular import

# (above moved to tool_parser.py: XML fallback, content-tools extraction,
#  parse_tool_arguments, _StreamingToolsExtractor, and helpers)


from message_converter import *

import lifecycle
from lifecycle import *
import content_compressor
from content_compressor import *



import truncation
from truncation import *


from truncation import *


from truncation import *


from truncation import *


# TODO(roadmap-U2): Phase-aware compression — detect exploration/implementation/debug stages
from truncation import *




from truncation import *


from truncation import *


from truncation import *


from truncation import *


from truncation import *


from truncation import *








from truncation import *


from truncation import *


from truncation import *


# ---------------------------------------------------------------------------
# Thinking/reasoning block stripping: remove old assistant thinking content
# to reduce context size. Operates defensively since current clients rarely
# send explicit thinking blocks (reasoning is usually inline text).
# (conversion helpers moved to message_converter.py)

import subprocess
import time

_LOG_PATH = os.path.join(_SCRIPT_DIR, "logs", "llama-server.log")
_PID_PATH = os.path.join(_SCRIPT_DIR, "llama-server.pid")


import admin_server
from admin_server import *

# 2026-12-05: 登记本模块为并发闸门的消费方——`from proxy_state import *`
# 把 `_llama_lock` 复制到了本模块命名空间，proxy_state.rebuild_llama_lock()
# 需要同步刷新这里的副本，动态并发/热重载才真正作用到闸门。
_ps.register_llama_lock_consumer(sys.modules[__name__])


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *


from admin_server import *



# TODO(roadmap-U4): Auto-tune thresholds/budget from quality_flags history
from admin_server import *


from admin_server import *


import tool_filter
from tool_filter import *


from tool_filter import *


from tool_filter import *


# ---------------------------------------------------------------------------
# Error translation (R5.1 / R5.2) — extracted from _handle_messages for testability
# ---------------------------------------------------------------------------
from tool_filter import *


# ---------------------------------------------------------------------------
# Loop intervention (R2.1) — extracted from _handle_messages for testability
# ---------------------------------------------------------------------------


def _timed_stream_lines(resp):
    """Wrap a backend SSE stream with an inter-chunk idle watchdog (select 版).

    首 token 后, 若连续 PROXY_STREAM_IDLE_TIMEOUT_S 无后端数据 → 抛
    StreamIdleTimeout(BackendDispatcher 捕获后中止中继并 close() 取消
    在途生成)。prefill/首 token 不受限(计时从首个 yield 之后起)。

    2026-08-29 select 重写(原 settimeout 版): 实测 sock.settimeout 在
    受控环境(socketpair)生效、但在 urlopen 真实后端链上不生效(v3 探针
    铁证: settimeout(3) 后 readline 阻塞 225s 无超时; 生产 194s 静默
    亦未触发 30s 看门狗)——两环境行为分叉, 根因在 urlopen 链某层。select
    为纯 OS 层等待, 与 #51-B1 v4 心跳同原语, 两环境实测可靠。
    sock 不可提取时退化为裸迭代(无看门狗, 与原版降级语义一致)。
    """
    import socket
    import select as _select
    sock = None
    try:
        sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    except Exception:
        sock = None
    first = True
    it = iter(resp)
    while True:
        if not first and sock is not None:
            try:
                r, _, _ = _select.select([sock], [], [], PROXY_STREAM_IDLE_TIMEOUT_S)
            except (OSError, ValueError, TypeError):
                r = True  # select 不可用(fake sock 无 fileno 等)则裸迭代
            if not r:
                # 已等满 idle 时限且 fd 无数据。极小概率误杀: fp 缓冲尚有
                # 未消费行而 fd 静默(SSE 场景消费方逐行高速消费, 窗口极小,
                # 接受此权衡——原 settimeout 版无此窗口但真实链不生效)。
                raise StreamIdleTimeout(
                    f"backend stream idle > {PROXY_STREAM_IDLE_TIMEOUT_S}s after first token")
        try:
            bline = next(it)
        except StopIteration:
            return
        except socket.timeout:
            # 兜底: sock 不可提取走裸迭代时, settimeout 若在该环境生效,
            # timeout 归类为 StreamIdleTimeout(向后兼容原语义)
            raise StreamIdleTimeout(
                f"backend stream idle > {PROXY_STREAM_IDLE_TIMEOUT_S}s after first token")
        first = False
        yield bline



def _huge_view_budget():
    """TC28: engine-on huge 准入的视图预算 = 引擎折叠预算 S
    （effective_trigger_tokens 热读，含 auto 推导）。"""
    try:
        from context_engine import effective_trigger_tokens
        return int(effective_trigger_tokens())
    except Exception:
        return 0



def _anthropic_input_total(usage):
    """Anthropic usage 输入总量 = input + cache_read + cache_creation。

    云端缓存命中时 input_tokens 仅为未命中部分(如 43)，真发送量藏在
    cache_read_input_tokens(如 16768)——台账/计费必须用总量，否则热轮
    看似只发了 1 个 token。缺失字段按 0 计；全缺失返回 0。
    """
    if not isinstance(usage, dict):
        return 0
    def _num(key):
        try:
            return int(usage.get(key) or 0)
        except (TypeError, ValueError):
            return 0
    return _num("input_tokens") + _num("cache_read_input_tokens") + _num(
        "cache_creation_input_tokens")


def _cache_usage_fields(prompt_n, cached_n):
    """L-129/P2(2026-11-05): 本地缓存分量 → Anthropic usage 字段。

    Anthropic 语义: input_tokens = 未命中部分, cache_read_input_tokens = 命中
    部分（两者之和=总 prompt）。任一非法/缺失返回空 dict（保持旧形态）。
    `cache_creation_input_tokens` 本地无对应语义，恒 0。
    """
    if (not isinstance(prompt_n, int) or isinstance(prompt_n, bool)
            or not isinstance(cached_n, int) or isinstance(cached_n, bool)
            or prompt_n < 0 or cached_n < 0):
        return {}
    return {"input_tokens": max(prompt_n - cached_n, 0),
            "cache_read_input_tokens": min(cached_n, prompt_n),
            "cache_creation_input_tokens": 0}


def _parse_anthropic_sse_usage(raw, acc):
    """DEF-309/EXP-3: 从 anthropic SSE 数据行提取 usage 到 acc(就地更新)。

    事件形态: message_start → message.usage.input_tokens;
              message_delta → usage.output_tokens(累计值)。
    非 data 行/坏 JSON 静默跳过——解析失败不影响透传。
    """
    if b'"usage"' not in raw:
        return
    try:
        data_part = raw.split(b"data:", 1)[1]
        d = json.loads(data_part)
    except (IndexError, json.JSONDecodeError, ValueError):
        return
    if not isinstance(d, dict):
        return
    etype = d.get("type")
    usage = d.get("usage")
    if etype == "message_start":
        usage = (d.get("message") or {}).get("usage")
    if etype not in ("message_start", "message_delta") or not isinstance(usage, dict):
        return
    try:
        _in = int(usage.get("input_tokens") or 0)
    except (TypeError, ValueError):
        _in = 0
    if _in:
        acc["input_tokens"] = _in
    # 缓存命中分量(message_start usage 原生字段)：只记非零值，保持 acc
    # 无缓存时的旧形态不变(旧单测断言精确相等)。
    for _ck in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        try:
            _cv = int(usage.get(_ck) or 0)
        except (TypeError, ValueError):
            _cv = 0
        if _cv:
            acc[_ck] = _cv
    try:
        _out = int(usage.get("output_tokens") or 0)
    except (TypeError, ValueError):
        _out = 0
    if _out:
        acc["output_tokens"] = _out


# ---- L-22 会话拯救（rescue，2026-09-12）：A1 工具协议漂移 + A3 首轮空转 ----
# EXP-3 v2 失败归因实证：纯文本响应（无任何工具调用）使 CLI 判"只说不做"
# 直接 end_turn——A1=长会话末轮泄漏 raw-XML 工具调用文本（全场工作作废）；
# A3=对完整任务 prompt 回 "No response requested." 模板短语。合计 16/83
# 失败，全部可由"整段拦截 + 纠错微轮重派"挽回。检测为固定签名，零误报源。
_RESCUE_IDLE_PHRASES = {
    "no response requested.",
    "no response required.",
    "no action required.",
}
_RESCUE_RAW_TOOL_RE = re.compile(r"</tool_call>|<parameter=\w+>|</function>")


def _classify_rescue_response(total_text, has_tool_use, thinking_chars=0):
    """纯文本响应坏模式分类：None=正常 / 'idle'=A3 空转 / 'raw_xml'=A1 漂移。

    仅对无任何工具调用的响应调用。空/近空（≤2 字符）与已知空转短语归
    idle；含 raw-XML 工具调用签名归 raw_xml。其余纯文本（正常任务总结）
    不拦。

    thinking_chars>0（2026-12-05）：模型产出了实质思考，只是正文为空——
    典型是 thinking 预算耗尽被截断。这既不是 A3 空转也不是协议漂移：重派
    会把纠错消息追加到上下文，让第二次生成更长、更容易被截断，同时把并发
    闸门的持有时间翻倍（实测一次重派 = 一次完整生成的额外成本）。故不再
    判 idle，交由客户端按"思考已展示、正文为空"处理。
    """
    if has_tool_use:
        return None
    t = (total_text or "").strip()
    if t.lower() in _RESCUE_IDLE_PHRASES:
        return "idle"
    if not t or len(t) <= 2:
        # 有实质思考 → 截断型空正文（非空转），不重派
        return None if thinking_chars > 0 else "idle"
    if _RESCUE_RAW_TOOL_RE.search(t):
        return "raw_xml"
    return None


def _build_rescue_follow_up(kind, text):
    """纠错微轮消息对（OpenAI 格式，与 ctx_recall 微轮同通道）。"""
    if kind == "raw_xml":
        tip = ("Your previous message contained a raw XML tool-call text "
               "(e.g. </tool_call>) instead of a proper tool_use block, so "
               "that call was NOT executed. Re-issue it through the standard "
               "tool calling mechanism now.")
    else:
        tip = ("You responded with an empty placeholder instead of doing the "
               "task. Start working on the task now: investigate the code and "
               "produce the fix using tool calls.")
    return [
        {"role": "assistant", "content": text or ""},
        {"role": "user", "content": tip},
    ]


def _estimate_prompt_tokens(anthropic_body):
    """L-23：请求体保守估算 token 数——回填 message_start.usage.input_tokens。

    rapid-mlx timings 覆盖率低（L-5，3.5%）导致此前恒 0，CLI auto-compact
    失明，全量会话历史滚到 32MB 请求体爆窗（EXP-3 v2 seq12/31/86 实证）。
    json.dumps 含结构开销 → 估算偏高 = 安全方向（促使 CLI 提前 compact）。

    **L-80 修订（2026-10-08）**：立论前提已不成立——DEF-309 会话键同源修复后
    真实后端口径可达（[REQ_USAGE]/stage 行 last_real 有值），估算器把 CLI 侧
    计量固定放大约 2.7×（实测 seq4：客户端 177,052 vs 后端 65,461）；而
    DISABLE_AUTO_COMPACT=1 下 CLI 的 compact 排气阀已关，高估不再"促使其提前
    压缩"，只把 CLI 硬阻断线 177,000 变成对 ≈65K 真实上下文生效。故新增
    `_cli_usage_tokens()`：开启 PROXY_HONEST_METERING 时改用引擎记录的上一轮
    真实后端口径；本估算器仅作首轮/缺值兜底。默认关闭＝保持本函数旧行为。
    """
    try:
        ratio = max(float(getattr(_ps, "PROXY_CTX_TOKEN_RATIO", 4) or 4), 0.1)
        chars = len(json.dumps(anthropic_body, ensure_ascii=False))
        return max(1, int(chars / ratio))
    except Exception:
        return 1


# --- L-80(2026-10-08) 诚实计量开关 -------------------------------------------
# PROXY_HONEST_METERING 未设/为 0 ⇒ 保持 L-23 估算回填(旧行为, 默认安全);
# 为 1/true/yes/on ⇒ message_start.usage.input_tokens 改用**本会话上一轮后端
# 口径真实值**(context_engine last_sent_tokens, 由 record_usage 写入), 使 CLI
# 上下文计量表 ≈ 真实 token(k 由 ~2.7 回到 ~1.0, 见 docs/l80-context-budget-
# landing-20261007.md §1.3b/§3)。不可得(首轮/无会话/异常)时回落估算器,
# fail-open 不编造 0。非法值告警一次并按关闭处理(L-47 键名静默教训)。
_HONEST_ON_VALUES = ("1", "true", "yes", "on", "y", "t")
_HONEST_OFF_VALUES = ("", "0", "false", "no", "off", "n", "f")
_honest_metering_warned = False


def _honest_metering_on():
    """L-80: PROXY_HONEST_METERING 开关(默认关)。"""
    global _honest_metering_warned
    raw = os.environ.get("PROXY_HONEST_METERING", "")
    v = str(raw).strip().lower()
    if v in _HONEST_ON_VALUES:
        return True
    if v in _HONEST_OFF_VALUES:
        return False
    if not _honest_metering_warned:
        _honest_metering_warned = True
        log(f"[L-80] PROXY_HONEST_METERING 非法值 {raw!r}(应为 1/0), 按关闭处理")
    return False


def _cli_usage_tokens(anthropic_body):
    """L-80: message_start.usage.input_tokens 的回填值(诚实计量见上)。"""
    if _honest_metering_on():
        try:
            _sid = (getattr(_log_ctx, "session_key", None)
                    or getattr(_log_ctx, "session_id", None))
            if _sid:
                import context_engine
                if context_engine.ENGINE.has_session(_sid):
                    _real = int(getattr(
                        context_engine.ENGINE.get_or_create(_sid),
                        "last_sent_tokens", 0) or 0)
                    if _real > 0:
                        return _real
        except Exception as _e:
            log(f"[L-80] 诚实计量回填失败(回落估算): {_e}")
    return _estimate_prompt_tokens(anthropic_body)


def _inject_session_known(session_key):
    """ADR-013 T1: /admin/inject 的会话存在性判定（设计 §2 fail-open 404 口径）。

    引擎（context_engine.ENGINE）/ 台账（session_ledger.LEDGER，内存优先 +
    档案兜底）/ 请求计数（_SESSION_REQUEST_COUNT）任一认识该 key 即已知；
    判定本身 fail-open——任一检查抛错不阻断其余检查。
    """
    try:
        import context_engine
        if context_engine.ENGINE.has_session(session_key):
            return True
    except Exception:
        pass
    try:
        import session_ledger
        if session_ledger.LEDGER.session_alive(session_key):
            return True
        # A3 档案兜底: 内存驱逐 ≠ 档案删除, 台账端点同口径
        if session_ledger.LEDGER.build_ledger_json(session_key) is not None:
            return True
    except Exception:
        pass
    return session_key in _ps._SESSION_REQUEST_COUNT


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _early_route_decision(self, parsed, total_chars):
        """Fast cloud/local heuristic used before OOM safety pre-truncation.

        Returns 'cloud' only when the request is unambiguously a cloud candidate
        based on model preference or context size. The full pipeline SmartRouter
        may still override this early hint (e.g. cloud cooldown / memory pressure).
        """
        if not PROXY_ROUTE_ENABLED:
            return "local"
        route_override = parsed.get("_x_proxy_route_to", "")
        if route_override == "cloud":
            return "cloud"
        if route_override == "local":
            return "local"

        requested_model = parsed.get("model", "")
        pref = MODEL_ROUTE_PREFERENCES.get(requested_model, {})
        behavior = pref.get("behavior", "prefer")
        route_bias = pref.get("route_bias", "auto")

        if behavior in ("force", "force_fallback") and route_bias == "prefer_cloud":
            return "cloud"
        if behavior == "prefer_cloud":
            return "cloud"

        threshold = int(PROXY_ROUTE_THRESHOLD_CHARS * pref.get("threshold_factor", 1.0))
        if total_chars > threshold:
            return "cloud"
        return "local"

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_DELETE(self):
        """R-CM-1: DELETE /admin/memory/<id> — 硬删一条记忆。"""
        try:
            if self.path.startswith("/admin/memory/"):
                rest = self.path[len("/admin/memory/"):].split("?", 1)[0]
                self._handle_delete_memory(rest)
            else:
                self._respond_json({"detail": "Not found"}, 404)
        except Exception as e:
            log(f"  -> DELETE error: {e}", level="ERROR")
            self._respond_json(
                {"error": {"type": "internal_error", "message": str(e)[:200]}}, 500)

    def do_GET(self):
        # DEF-309: 引擎会话 key 不再截 8 字符——header sid 全量(cap 64, 与
        # sanitize_session_key 上限对齐)经 _log_ctx.session_key 下发引擎;
        # session_id 仅存 8 字符日志显示。截断时代同前缀会话共享引擎状态
        # (内容经前缀失配重建无损但缓存互扰, gate 实测教训②)。
        # 2026-12-05: 会话身份解析收敛到 session_identity.resolve_session_key
        # （新增 OpenCode 头适配；主 agent 与子代理不再塌缩成同一个 key）。
        raw_sid, _sid_source = session_identity.resolve_session_key(
            self.headers, getattr(self, 'client_address', ('127.0.0.1', 0)))
        _log_ctx.session_key = raw_sid
        _log_ctx.session_id = raw_sid[:8]
        try:
            try:
                if self.path != "/status":
                    log(f"GET {self.path}")
                    log(f"  Headers: {_mask_sensitive(dict(self.headers))}")
                if self.path == "/v1/models":
                    aliases = _ps.get_model_aliases()
                    models = []
                    for name in aliases:
                        pref = _ps.MODEL_ROUTE_PREFERENCES.get(name, {})
                        route = pref.get("route_bias", "auto")
                        behavior = pref.get("behavior", "prefer")
                        if behavior in ("force", "force_fallback") and route == "prefer_cloud":
                            meta_route = "cloud"
                        elif behavior in ("force", "force_fallback") and route == "prefer_local":
                            meta_route = "local"
                        else:
                            meta_route = "auto"
                        # R10: capability metadata from the model catalog —
                        # agent_go's registry syncs from this instead of manual entry.
                        meta = {"route": meta_route}
                        real = pref.get("cloud_model")
                        if real:
                            meta["real_model"] = real
                            entry = model_registry.get_model(real)
                            if entry:
                                caps = entry.get("capabilities") or {}
                                thinking = caps.get("thinking")
                                meta["thinking_supported"] = (
                                    thinking in ("supported", "required", "only")
                                    if thinking is not None else None
                                )
                                meta["thinking_required"] = (
                                    thinking in ("required", "only")
                                    if thinking is not None else None
                                )
                                meta["json_compliance"] = caps.get("json")
                                meta["context_chars"] = caps.get("context_tokens")
                                meta["price"] = entry.get("price")
                                prov = model_registry.get_provider(entry.get("provider", "")) or {}
                                meta["direct_capable"] = bool(prov.get("anthropic_compatible", False))
                            if pref.get("fallback_models"):
                                meta["fallback_models"] = pref["fallback_models"]
                        models.append({
                            "id": name,
                            "object": "model",
                            "created": 1677610602,
                            "owned_by": "proxy-router",
                            "metadata": meta,
                        })
                    # 本地引擎直列: 目录中 provider=local/local-9b 的模型
                    # (ornith-9b → 9B 引擎 :8084, local-default → 35B :8081),
                    # 供客户端直选/探测双引擎
                    for _lm_name in model_registry.list_models():
                        _lm = model_registry.get_model(_lm_name) or {}
                        _lm_prov = _lm.get("provider", "")
                        if _lm_prov not in ("local", "local-9b"):
                            continue
                        _lcaps = _lm.get("capabilities") or {}
                        _creds = model_registry.get_provider_credentials(_lm_prov, env_lookup=_ps._env_lookup) or {}
                        models.append({
                            "id": _lm_name,
                            "object": "model",
                            "created": 1677610602,
                            "owned_by": "proxy-router",
                            "metadata": {
                                "route": "local",
                                "provider": _lm_prov,
                                "model_name": _lm.get("model_name"),
                                "real_model": _lm_name,
                                "thinking_supported": (_lcaps.get("thinking") in ("supported", "required", "only")
                                                       if _lcaps.get("thinking") is not None else None),
                                "thinking_required": (_lcaps.get("thinking") in ("required", "only")
                                                      if _lcaps.get("thinking") is not None else None),
                                "json_compliance": _lcaps.get("json"),
                                "context_chars": _lcaps.get("context_tokens"),
                                "price": _lm.get("price"),
                                "direct_capable": False,
                                "base_url": _creds.get("base_url") or "",
                            },
                        })
                    self._respond_json({"object": "list", "data": models})
                elif self.path == "/status":
                    html = _build_status_html()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    if not getattr(self, "_request_id", None):
                        self._request_id = f"req_{os.urandom(8).hex()}"
                    self.send_header("request-id", self._request_id)
                    self.end_headers()
                    self.wfile.write(html.encode("utf-8"))
                elif self.path == "/api/status":
                    status = _build_status_json()
                    http_code = 200 if status["state"] in ("healthy", "starting") else 503
                    self._respond_json(status, http_code)
                elif self.path == "/api/watchdog":
                    self._respond_json(_build_watchdog_json())
                elif self.path == "/api/queue":
                    self._respond_json(_build_queue_json())
                elif self.path == "/api/profiles":
                    self._respond_json({"profiles": _build_profiles_json()})
                elif self.path == "/api/route/policies":
                    # R9: sanitized routing policies + catalog (no key material)
                    self._respond_json(_build_route_policies_json())
                elif self.path == "/metrics" or self.path.startswith("/metrics?"):
                    self._handle_metrics_endpoint()
                elif self.path == "/metrics/history":
                    self._handle_metrics_history_endpoint()
                elif self.path == "/session" or self.path.startswith("/session?"):
                    from urllib.parse import parse_qs, urlparse
                    params = parse_qs(urlparse(self.path).query)
                    sid = params.get("sid", [""])[0].strip()
                    if not sid:
                        self._respond_json({"detail": "missing sid"}, 400)
                    else:
                        analysis = _analyze_session(sid)
                        accept = self.headers.get("Accept", "")
                        if "application/json" in accept:
                            self._respond_json(analysis)
                        else:
                            html = _build_session_html(sid)
                            self.send_response(200)
                            self.send_header("Content-Type", "text/html; charset=utf-8")
                            self.send_header("Access-Control-Allow-Origin", "*")
                            if not getattr(self, "_request_id", None):
                                self._request_id = f"req_{os.urandom(8).hex()}"
                            self.send_header("request-id", self._request_id)
                            self.end_headers()
                            self.wfile.write(html.encode("utf-8"))
                # ---- R13-R16 诊断数据面端点（见 diagnostics-dataplane-design）----
                elif self.path == "/api/sessions":
                    # R14: 会话发现（key 契约见设计 D5）
                    import session_ledger
                    self._respond_json(session_ledger.LEDGER.list_sessions())
                elif self.path.startswith("/api/session/"):
                    if not self._handle_diag_session_endpoint():
                        self._respond_json(
                            {"error": {"type": "not_found", "message": "unknown session endpoint"}}, 404)
                elif self.path == "/api/backend/props":
                    self._handle_backend_props_endpoint("props")
                elif self.path == "/api/backend/slots":
                    self._handle_backend_props_endpoint("slots")
                # R-CM-1: 读取记忆（GET /api/memory?project=&q=&limit=）
                elif self.path == "/api/memory" or self.path.startswith("/api/memory?"):
                    self._handle_get_memory()
                # R-CM-2: 读取最近交接（GET /api/handoff?session=KEY）
                elif self.path == "/api/handoff" or self.path.startswith("/api/handoff?"):
                    self._handle_get_handoff()
                else:
                    self._respond_json({"detail": "Not found"}, 404)
            except Exception as e:
                log(f"  -> GET error: {e}", level="ERROR")
                self._respond_json({"error": {"type": "internal_error", "message": str(e)[:200]}}, 500)
        finally:
            _log_ctx.session_id = None

    def do_POST(self):
        # DEF-309: 引擎会话 key 不再截 8 字符——header sid 全量(cap 64, 与
        # sanitize_session_key 上限对齐)经 _log_ctx.session_key 下发引擎;
        # session_id 仅存 8 字符日志显示。截断时代同前缀会话共享引擎状态
        # (内容经前缀失配重建无损但缓存互扰, gate 实测教训②)。
        # 2026-12-05: 会话身份解析收敛到 session_identity.resolve_session_key
        # （新增 OpenCode 头适配；主 agent 与子代理不再塌缩成同一个 key）。
        raw_sid, _sid_source = session_identity.resolve_session_key(
            self.headers, getattr(self, 'client_address', ('127.0.0.1', 0)))
        _log_ctx.session_key = raw_sid
        _log_ctx.session_id = raw_sid[:8]
        # 静默探针：X-Proxy-Log-Quiet: 1 标记的健康检查只抑制逐阶段 INFO 日志
        # （见 proxy_logging.log），结果面照常记录。每次请求重置，避免线程复用串味。
        _log_ctx.quiet = self.headers.get("X-Proxy-Log-Quiet", "").strip().lower() in ("1", "true", "yes")
        if PROXY_METRICS_ENABLED:
            _metrics_ctx.mc = {
                "ts": datetime.now().isoformat(),
                # metrics 行(session.jsonl/proxy_metrics.jsonl)随引擎 key
                # 走全量——按 8 字符截断聚合的跨批次串扰史见 #60(2026-08-29)
                "session_id": getattr(_log_ctx, 'session_key', None) or "",
                "client_type": _detect_client_type(self.headers.get('User-Agent', '')),
                "pipeline": {},
            }
        try:
            content_len = int(self.headers.get("Content-Length", 0))

            # Phase 1: read body and parse JSON. We intentionally do NOT reject
            # oversized payloads here; instead we let SmartRouter decide whether
            # the request should go to cloud (which can accept larger bodies) or
            # local. The local size guard now lives in BackendDispatcher just
            # before forwarding to the local backend.
            body = self.rfile.read(content_len).decode("utf-8")
            self._post_body = body  # admin 端点复用, 避免二次读取 rfile 为空
            log(f"POST {self.path}")
            log(f"  Headers: {_mask_sensitive(dict(self.headers))}")
            # Admin: HTTP hot-reload (R12) — checked before JSON parsing so an
            # empty-body POST is valid. Idempotent, serialized by _RELOAD_LOCK.
            if self.path == "/admin/reload":
                self._handle_admin_reload()
                return
            # ADR-013 T1: admin 注入原语——与 /admin/reload 同款前置分支
            # (dedup 之前: 重复注入相同处方是合法用法, 不应被去重窗口 429;
            # admin-inject-primitive-design-20260909 §2)
            if self.path == "/admin/inject":
                self._handle_admin_inject()
                return
            # R18: 任务上下文证据包（契约冻结版; 语义封装面, 机制面走 admin/debug）
            if self.path == "/api/task-context":
                self._handle_task_context()
                return
            # 2026-12-05: dedup key 加 session 维度（loop_detection._check_dedup）——
            # 避免不同会话/子代理的同 body 请求互相吃 429。
            if _check_dedup(body, session_id=raw_sid):
                log(f"  -> Duplicate request detected (body hash match within {PROXY_DEDUP_WINDOW}s), skipping", level="WARN")
                self._respond_json(
                    {"error": {"type": "duplicate_request", "message": "Duplicate request within dedup window"}},
                    429,
                    extra_headers={"Retry-After": str(PROXY_DEDUP_WINDOW)},
                )
                return
            try:
                parsed = json.loads(body)
                # Extract X-Proxy-Route-To header for single-request route override
                # 2026-12-13（hub 1213-2 ⏸2）：取值归一化（去首尾空白、转小写），
                # 其余非法值 400。此前非法值被静默置空并落回自动路由——「仅本地」
                # 写错会变成「可能上云」，且全程无日志。
                try:
                    parsed["_x_proxy_route_to"] = normalize_route_header(
                        self.headers.get("X-Proxy-Route-To", ""))
                except ValueError as _route_err:
                    log(f"  -> [route] Invalid X-Proxy-Route-To value: {_route_err} — rejected 400",
                        level="WARN")
                    self._respond_json(
                        {"error": {
                            "type": "invalid_route_header",
                            "message": f"Invalid X-Proxy-Route-To header: {_route_err}",
                            "allowed": ["local", "cloud"],
                        }},
                        400,
                    )
                    return
                # per-route 上下文管理豁免的 per-request 头（§10.1，TC25/27）
                parsed["_x_proxy_context_managed_by"] = self.headers.get("X-Proxy-Context-Managed-By", "")
                # 客户端超时（stainless SDK 的 X-Stainless-Timeout）——用于非流式
                # 主动 504 与流式空闲看门狗的上限推导；缺省则退回后端超时。
                parsed["_x_client_timeout_s"] = self.headers.get("X-Stainless-Timeout", "")
                # R19: X-Proxy-Pin-Context —— pinned 锚点列表(stage 14 跳过,
                # stage 17 不豁免; 预算/降级语义见集成契约 §3.3 冻结版)
                parsed["_x_proxy_pin_context"] = self.headers.get("X-Proxy-Pin-Context", "")
                # DEF-340: X-Proxy-Reasoning-Effort —— 按请求显式指定本地 reasoning
                # effort（通道旗标 PROXY_REASONING_EFFORT_OVERRIDE_ENABLED 缺省关）
                parsed["_x_proxy_reasoning_effort"] = self.headers.get("X-Proxy-Reasoning-Effort", "")
            except json.JSONDecodeError:
                log(f"  Body (invalid JSON): {body[:500]}", level="WARN")
                self._respond_json(
                    {"error": {"type": "invalid_request_error", "message": "Invalid JSON"}},
                    400,
                )
                return

            try:
                with open("/tmp/anthropic_request_body.json", "w") as f:
                    f.write(json.dumps(parsed, ensure_ascii=False, indent=2))
            except OSError as e:
                log(f"  debug body write failed: {e}")
            log(f"  Body: {json.dumps(parsed, ensure_ascii=False)[:1500]}")

            # Admin: force route target for a session
            if self.path == "/admin/route/force-local":
                self._handle_admin_route_force(parsed, "local")
                return
            if self.path == "/admin/route/force-cloud":
                self._handle_admin_route_force(parsed, "cloud")
                return

            # R-CM-1: 写记忆（POST /admin/memory）
            if self.path == "/admin/memory":
                self._handle_admin_memory(parsed)
                return
            # R-CM-2: 生成交接（POST /admin/handoff）
            if self.path == "/admin/handoff":
                self._handle_admin_handoff(parsed)
                return

            if self.path == "/v1/messages" or self.path.startswith("/v1/messages?") or \
               self.path == "/messages" or self.path.startswith("/messages?") or \
               self.path == "/v1/chat/completions" or self.path.startswith("/v1/chat/completions?"):
                # /messages 别名: ai-sdk(如 opencode @ai-sdk/anthropic 4.x)对
                # baseURL=http://localhost:4000 构造 POST /messages(无 /v1),
                # 与 /v1/messages 同语义(Anthropic 协议)。
                is_openai_chat = self.path.startswith("/v1/chat/completions")
                if is_openai_chat:
                    openai_model = parsed.get("model", MODEL_NAME)
                    parsed = convert_openai_request_to_anthropic(parsed)
                    self._openai_mode = True
                    self._openai_model = openai_model
                    log(f"  -> OpenAI chat request converted to Anthropic pipeline (model={openai_model})")
                # Phase 3: memory pressure active rejection
                mem_rejected, used_pct = _should_reject_for_memory()
                if mem_rejected:
                    log(f"  -> Memory pressure rejection: used_pct={used_pct:.1f}% > threshold={PROXY_MEMORY_REJECT_THRESHOLD:.1f}%", level="WARN")
                    if PROXY_METRICS_ENABLED:
                        mc = getattr(_metrics_ctx, 'mc', None)
                        if mc:
                            mc["memory_rejected"] = True
                            mc["used_pct"] = used_pct
                            _finalize_metrics(mc)
                            log_metrics(mc)
                    self._respond_json(
                        {
                            "error": {
                                "type": "backend_oom",
                                "message": f"System memory pressure is high (used {used_pct:.1f}%). Retry after {PROXY_RETRY_AFTER_SECONDS}s.",
                                "retryable": True,
                            }
                        },
                        503,
                        extra_headers={"Retry-After": str(PROXY_RETRY_AFTER_SECONDS)},
                    )
                    return

                # Log request summary with timestamp for status page tracking
                msgs = parsed.get("messages", [])
                total_chars = len(json.dumps(msgs, ensure_ascii=False)) if msgs else 0
                tools = parsed.get("tools", [])
                log(f"[REQ_SUMMARY] chars={total_chars} tools={len(tools)}")

                # 会话级溢出闩（DEF-329）：ctx engine 硬上限溢出是**终态**——会话该结束
                # （§4.9 契约：413 不可重试）。但客户端按 5xx 无限重试（实测 699K chars
                # 会话重试 1634 次，每次重传 70 万字符，把 swap 顶到 96%）。
                # ⇒ 同会话若请求体**未变小**，直接短路 413，不再进管线/引擎队列。
                _ov_body = _overflow_latch_check(
                    getattr(_log_ctx, "session_id", "") or "", total_chars,
                    getattr(self, "_request_id", "") or "")
                if _ov_body is not None:
                    self._respond_json(_ov_body, 413)
                    return

                # 请求优先级队列（Phase 1，PROXY_QUEUE_ENABLED=false 时完全跳过）：
                # 1) 准入控制：huge bucket 强制路由云端或 413 拒绝
                # 2) 非 huge：入队并在 _handle_messages 前等待 worker 名额
                _queue_ticket = None       # 非 None 表示需要在 finally 中 release
                _queue_bucket = ""
                if PROXY_QUEUE_ENABLED:
                    _qm = _ps.get_queue_manager()
                    _queue_bucket = queue_manager.classify_bucket(
                        total_chars,
                        _ps.PROXY_QUEUE_LARGE_THRESHOLD_CHARS,
                        _ps.PROXY_QUEUE_HUGE_THRESHOLD_CHARS,
                    )
                    if _queue_bucket == "huge":
                        # 2026-09-06(TC28): engine-on 会话先用引擎视图口径复检——
                        # 原始 405K chars 折叠后实际发送 ~33K tokens（s38dc8d1
                        # 实录），原始体积不代表后端负载；视图超折叠预算才拒绝。
                        _huge_verdict = queue_manager.engine_view_admissible(
                            msgs, _ps.PROXY_CTX_ENGINE_ENABLED,
                            _huge_view_budget())
                        if _huge_verdict is not None:
                            if _huge_verdict["admissible"]:
                                _queue_bucket = ""   # 引擎兜得住：按普通请求走管线
                                log(f"  -> [queue] huge bucket waived (engine view "
                                    f"~{_huge_verdict['view_tokens']:,} tokens <= budget "
                                    f"{_huge_verdict['budget']:,}; raw {total_chars:,} chars)",
                                    level="WARN")
                            else:
                                log(f"  -> [queue] huge bucket rejected (engine view "
                                    f"~{_huge_verdict['view_tokens']:,} tokens > budget "
                                    f"{_huge_verdict['budget']:,}; raw {total_chars:,} chars)",
                                    level="WARN")
                                if PROXY_METRICS_ENABLED:
                                    mc = getattr(_metrics_ctx, 'mc', None)
                                    if mc:
                                        mc["queue_bucket"] = "huge"
                                        mc["queue_rejected"] = "huge_context_not_supported_locally"
                                        _finalize_metrics(mc)
                                self._respond_json({"error": {
                                    "type": "huge_context_not_supported_locally",
                                    "message": f"Engine view ~{_huge_verdict['view_tokens']} tokens exceeds "
                                               f"epoch fold budget {_huge_verdict['budget']}; cannot carry this session locally.",
                                    "chars": total_chars,
                                    "engine_view_tokens": _huge_verdict["view_tokens"],
                                    "retryable": False}}, 413)
                                return
                        else:
                            # 无引擎口径（engine-off 或 est 失败）→ 原 chars 判定。
                            # huge 不入本地队列。准入决策由 decide_huge_action 决定：
                            # - local（显式 X-Proxy-Route-To: local 且未超本地上限）→ 放行本地，
                            #   由管线 OOM 保护 / ContextTruncator 兜底；
                            # - cloud（无 local 头 + 路由开启）→ 强制云端；
                            # - reject → 413 拒绝（本地确实无法承载 / 路由关闭）。
                            _client_route = parsed.get("_x_proxy_route_to", "")
                            # 模型级强制本地(如 haiku behavior=force+prefer_local, 数据保密)
                            # → 巨请求不得路由云端
                            _pref = _ps.MODEL_ROUTE_PREFERENCES.get(parsed.get("model", ""), {})
                            _force_local = bool(
                                _pref.get("behavior") == "force"
                                and _pref.get("route_bias") == "prefer_local")
                            _huge_action = queue_manager.decide_huge_action(
                                total_chars,
                                _client_route,
                                _ps.PROXY_QUEUE_HUGE_ACTION,
                                PROXY_ROUTE_ENABLED,
                                _ps.PROXY_CTX_CHARS_LIMIT,
                                force_local=_force_local,
                            )
                            if _huge_action["action"] == "local":
                                # 放行本地：保持 local 标记，SmartRouter / _early_route_decision 均走本地；
                                # 不入队（huge 语义），由 _llama_lock 串行化。
                                self._queue_response_headers = {"X-Queue-Bucket": "huge"}
                                log(f"  -> [queue] huge bucket ({total_chars:,} chars): explicit "
                                    f"X-Proxy-Route-To: local, forwarding locally "
                                    f"(ctx_limit={_ps.PROXY_CTX_CHARS_LIMIT:,})", level="WARN")
                            elif _huge_action["action"] == "cloud":
                                # 复用 X-Proxy-Route-To 内部标记，SmartRouter 会强制走云端；
                                # _early_route_decision 也会因此跳过 OOM 预截断。
                                parsed["_x_proxy_route_to"] = "cloud"
                                self._queue_response_headers = {"X-Queue-Bucket": "huge"}
                                log(f"  -> [queue] huge bucket ({total_chars:,} chars >= "
                                    f"{_ps.PROXY_QUEUE_HUGE_THRESHOLD_CHARS:,}): force route to cloud", level="WARN")
                            else:
                                log(f"  -> [queue] huge bucket rejected ({total_chars:,} chars, "
                                    f"action={PROXY_QUEUE_HUGE_ACTION}, route_enabled={PROXY_ROUTE_ENABLED})", level="WARN")
                                if PROXY_METRICS_ENABLED:
                                    mc = getattr(_metrics_ctx, 'mc', None)
                                    if mc:
                                        mc["queue_bucket"] = "huge"
                                        mc["queue_rejected"] = "huge_context_not_supported_locally"
                                        _finalize_metrics(mc)
                                        log_metrics(mc)
                                self._respond_json(
                                    {
                                        "error": {
                                            "type": "huge_context_not_supported_locally",
                                            "message": (f"Prompt of {total_chars:,} chars exceeds the local queue "
                                                        f"huge threshold ({_ps.PROXY_QUEUE_HUGE_THRESHOLD_CHARS:,}). "
                                                        "Enable routing (PROXY_ROUTE_ENABLED) to auto-route such requests to cloud."),
                                            "chars": total_chars,
                                            "threshold": _ps.PROXY_QUEUE_HUGE_THRESHOLD_CHARS,
                                            "retryable": False,
                                        }
                                    },
                                    413,
                                )
                                return
                    else:
                        _queue_ticket = _qm.enqueue({
                            "request_id": getattr(self, "_request_id", "") or "",
                            "total_chars": total_chars,
                            "stream": bool(parsed.get("stream")),
                            "bucket": _queue_bucket,
                        })
                        self._queue_response_headers = {
                            "X-Queue-Bucket": _queue_bucket,
                            "X-Queue-Position": str(_qm.position(_queue_ticket)),
                            "X-Queue-Estimated-Wait-Ms": str(_qm.estimated_wait_ms(_queue_bucket)),
                        }
                        log(f"  -> [queue] enqueued bucket={_queue_bucket} "
                            f"pos={self._queue_response_headers['X-Queue-Position']} "
                            f"est_wait={self._queue_response_headers['X-Queue-Estimated-Wait-Ms']}ms")
                        if PROXY_METRICS_ENABLED:
                            mc = getattr(_metrics_ctx, 'mc', None)
                            if mc:
                                mc["queue_bucket"] = _queue_bucket

                # DEF-001 fix: pre-truncate very large payloads to prevent rapid-mlx
                # OOM and 500 errors. Evidence: 65/67 of v0.5.0-baseline 500s came
                # from input_chars > 400K (session a309b181). Force rounds truncation
                # with tight budget when payload exceeds threshold.
                # Skip pre-truncation if the request is already a clear cloud candidate;
                # otherwise aggressive pre-truncation can drop context below the routing
                # threshold and prevent automatic cloud fallback.
                early_route = self._early_route_decision(parsed, total_chars)
                if early_route == "cloud":
                    log(f"  -> OOM safety pre-truncation skipped: early route decision=cloud ({total_chars:,} chars)")
                elif _ctx_engine_on() and total_chars > PROXY_OOM_SAFE_CHARS and msgs:
                    # §12.4「优先级最高」: 引擎开启时退役预截断——按轮砍重排历史与
                    # append-only 布局冲突(缓存全量击穿 + 模型静默失忆, 42355d18
                    # 死循环成因)。引擎的 canonical 视图已被写入期压缩兜底, 超限
                    # 走 §4.9 回退保护(ContextOverflowError → 413 拒绝)而非静默砍轮。
                    log(f"  -> OOM safety pre-truncation skipped: ctx engine on — "
                        f"overflow handled by epoch fallback 413 ({total_chars:,} chars)",
                        level="WARN")
                elif total_chars > PROXY_OOM_SAFE_CHARS and msgs:
                        log(f"  -> OOM safety pre-truncation triggered: {total_chars:,} chars > {PROXY_OOM_SAFE_CHARS:,} threshold", level="WARN")
                        pre_session_id = getattr(_log_ctx, 'session_id', None) or ""
                        msgs_truncated, pre_stats = _apply_rounds_truncation(
                            msgs, keep_rounds=2, session_id=pre_session_id
                        )
                        if pre_stats.get("truncated"):
                            parsed = {**parsed, "messages": msgs_truncated}
                            msgs = msgs_truncated
                            total_chars = len(json.dumps(msgs_truncated, ensure_ascii=False))
                            log(f"  -> Pre-truncated: dropped={pre_stats.get('dropped_msgs', 0)}, "
                                f"kept={len(msgs_truncated)} msgs, now {total_chars:,} chars")
                            # L-71 视图流失: 引擎关 OOM 预截断进 oom_safety 分型
                            if PROXY_DIAG_ENABLED:
                                try:
                                    import diagnostics
                                    diagnostics.record_view_drop(
                                        "oom_safety",
                                        msgs=pre_stats.get("dropped_msgs", 0))
                                except Exception:
                                    pass
                            if PROXY_METRICS_ENABLED:
                                mc = getattr(_metrics_ctx, 'mc', None)
                                if mc:
                                    _mc_put("pre_truncate", {
                                        "triggered": True,
                                        "original_chars": pre_stats.get("original_chars", 0),
                                        "truncated_chars": total_chars,
                                        "dropped_msgs": pre_stats.get("dropped_msgs", 0),
                                        "kept_rounds": pre_stats.get("actual_keep_rounds", 2),
                                    })
                        else:
                            log(f"  -> Pre-truncation did not reduce payload, proceeding")
                # Timing wrapper for structured logging
                import time as _time
                _t0 = _time.monotonic()
                _req_start_time = datetime.now().isoformat()
                if not getattr(self, "_request_id", None):
                    self._request_id = f"req_{os.urandom(8).hex()}"
                _req_id = self._request_id
                import trace_context
                _trace = trace_context.begin(
                    _req_id,
                    traceparent=self.headers.get("traceparent"),
                    trace_id=self.headers.get("X-Proxy-Trace-Id"),
                )
                self._last_jsonl_token = _next_jsonl_token()
                _jsonl_output_map[self._last_jsonl_token] = 0
                # R13-R16: 本请求诊断累积态初始化(key_source 记录会话 key 来源,
                # 供 /api/sessions 暴露无头回退 key 的合并风险,设计 D5)
                if PROXY_DIAG_ENABLED:
                    try:
                        import diagnostics
                        diagnostics.begin_request(
                            _req_id, raw_sid, _sid_source)
                        mc = getattr(_metrics_ctx, 'mc', None)
                        if mc:
                            mc["request_id"] = _req_id
                            mc["trace_id"] = _trace["trace_id"]
                            mc["root_span_id"] = _trace["root_span_id"]
                    except Exception as _e:
                        _warn_diag("begin_request", _e)
                # Phase 3: request failure snapshot — save original body before processing
                _write_request_snapshot(_req_id, parsed)
                _snapshot_written = False
                # 请求队列：等待 worker 名额（超时返回 False 并已自动出队）
                _queue_acquired = False
                if _queue_ticket is not None:
                    _queue_acquired = _qm.acquire(_queue_ticket, timeout=PROXY_QUEUE_TIMEOUT_SECONDS)
                    _queue_wait_ms = _queue_ticket.elapsed_wait_ms()
                    if not _queue_acquired:
                        log(f"  -> [queue] timeout after {_queue_wait_ms}ms "
                            f"(bucket={_queue_bucket}, limit={PROXY_QUEUE_TIMEOUT_SECONDS}s)", level="WARN")
                        if PROXY_METRICS_ENABLED:
                            mc = getattr(_metrics_ctx, 'mc', None)
                            if mc:
                                mc["queue_wait_ms"] = _queue_wait_ms
                                mc["queue_rejected"] = "queue_timeout"
                                _finalize_metrics(mc)
                                log_metrics(mc)
                        self._respond_json(
                            {
                                "error": {
                                    "type": "queue_timeout",
                                    "message": (f"Request waited {_queue_wait_ms}ms in queue "
                                                f"(bucket={_queue_bucket}), exceeding the "
                                                f"{PROXY_QUEUE_TIMEOUT_SECONDS}s limit. Retry later."),
                                    "request_id": _req_id,
                                    "retryable": True,
                                }
                            },
                            503,
                            extra_headers={"Retry-After": str(PROXY_RETRY_AFTER_SECONDS)},
                        )
                        return
                    if self._queue_response_headers is not None:
                        self._queue_response_headers["X-Queue-Wait-Ms"] = str(_queue_wait_ms)
                    if PROXY_METRICS_ENABLED:
                        mc = getattr(_metrics_ctx, 'mc', None)
                        if mc:
                            mc["queue_wait_ms"] = _queue_wait_ms
                    log(f"  -> [queue] acquired worker after {_queue_wait_ms}ms (bucket={_queue_bucket})")
                try:
                    self._handle_messages(parsed)
                    _dur = (_time.monotonic() - _t0) * 1000
                    _out_chars = _jsonl_output_map.pop(self._last_jsonl_token, 0)
                    # TS-4: 客户端中途断连 (BrokenPipe 已在 backend_dispatcher 捕获)
                    # 按 499 (client closed request) 记账,不计入 5xx 错误率。
                    _status = 499 if getattr(self, "_client_disconnected", False) else 200
                    # S-17/BR-4 录制面挂点 5a: 流式轮骨架 response 行 + 暂存清理
                    if PROXY_REQUEST_ARCHIVE_ENABLED:
                        try:
                            import request_archive
                            request_archive.finalize_request(_req_id, _status)
                        except Exception:
                            pass
                    log_request(
                        model=parsed.get("model", "unknown"),
                        input_chars=total_chars,
                        output_chars=_out_chars,
                        status=_status,
                        duration_ms=_dur,
                        start_time=_req_start_time,
                        session_id=raw_sid,
                        request_id=_req_id,
                        trace_id=_trace["trace_id"],
                    )
                    _record_request_for_concurrency(_dur, _status)
                    if PROXY_METRICS_ENABLED:
                        mc = getattr(_metrics_ctx, 'mc', None)
                        if mc:
                            mc["output_chars"] = _out_chars
                            mc["duration_ms"] = round(_dur, 1)
                            mc["status"] = _status
                            if not mc.get("request_id"):
                                mc["request_id"] = _req_id
                            _finalize_metrics(mc)
                            log_metrics(mc)
                    # R16: per-turn 深度记录落盘(sessions.jsonl,经 request_id 与
                    # proxy_metrics.jsonl 关联;canonical_mismatch → lifecycle 事件)
                    if PROXY_DIAG_ENABLED:
                        try:
                            import diagnostics
                            diagnostics.finalize_request(getattr(_metrics_ctx, 'mc', None) or {})
                        except Exception as _e:
                            _warn_diag("finalize_request", _e)
                except Exception as e:
                    _dur = (_time.monotonic() - _t0) * 1000
                    log(f"  -> Error: {e}", level="ERROR")
                    _jsonl_output_map.pop(self._last_jsonl_token, None)
                    # S-17/BR-4 录制面挂点 5b: 异常请求清理暂存(不落 response 行)
                    if PROXY_REQUEST_ARCHIVE_ENABLED:
                        try:
                            import request_archive
                            request_archive.finalize_request(_req_id, 500)
                        except Exception:
                            pass
                    status_code, _, _ = _classify_exception(e)
                    # DEF-329: 溢出是终态——记会话闩，后续同量级请求直接 413 短路
                    # （避免客户端按 5xx 无限重试、每次重传 70 万字符）
                    if status_code == 413:
                        _overflow_latch_set(raw_sid, total_chars)
                        log(f"  -> Context overflow latched for session "
                            f"{str(raw_sid)[:16]} ({total_chars:,} chars) — "
                            f"subsequent same-size requests short-circuit 413",
                            level="WARN")
                    log_request(
                        model=parsed.get("model", "unknown"),
                        input_chars=total_chars,
                        output_chars=0,
                        status=500,
                        duration_ms=_dur,
                        start_time=_req_start_time,
                        session_id=raw_sid,
                        request_id=_req_id,
                        trace_id=_trace["trace_id"],
                    )
                    _record_request_for_concurrency(_dur, status_code)
                    if PROXY_METRICS_ENABLED:
                        mc = getattr(_metrics_ctx, 'mc', None)
                        if mc:
                            mc["output_chars"] = 0
                            mc["duration_ms"] = round(_dur, 1)
                            mc["status"] = status_code
                            mc["error_type"] = type(e).__name__
                            mc["error"] = str(e)[:200]
                            _finalize_metrics(mc)
                            log_metrics(mc)
                    # Phase 3: failure snapshot — record pipeline state and error
                    if status_code >= 500:
                        _snapshot_written = _write_request_snapshot(_req_id, parsed, after_body=None, error=e)
                    # DEF-001 fix: classify error and return proper JSON response.
                    # Uses _classify_exception to pick 503/504/499/500 + Retry-After
                    # header for retryable errors (OOM, timeout, connection refused).
                    status_code, error_type, retryable = _classify_exception(e)
                    if status_code == 499:
                        # Client already disconnected, no point sending a response.
                        log(f"  -> Client disconnected (499): {type(e).__name__}", level="WARN")
                    else:
                        hdrs = {"Retry-After": str(PROXY_RETRY_AFTER_SECONDS)} if retryable else None
                        try:
                            self._respond_json(
                                {
                                    "error": {
                                        "type": error_type,
                                        "message": f"Proxy error: {type(e).__name__}: {str(e)[:500]}",
                                        "request_id": _req_id,
                                        "retryable": retryable,
                                    }
                                },
                                status_code,
                                extra_headers=hdrs,
                            )
                        except Exception as respond_err:
                            log(f"  -> CRITICAL: failed to send error response: {respond_err}", level="ERROR")
                    # No raise — let the connection close cleanly
                finally:
                    # 请求队列：释放 worker 名额并记录占用耗时（供等待时间估计）
                    if _queue_acquired:
                        try:
                            _qm.release(_queue_ticket,
                                        occupied_ms=(_time.monotonic() - _t0) * 1000)
                        except Exception:
                            pass
                    # Reset OpenAI chat mode flags for this connection
                    self._openai_mode = False
                    self._openai_model = None
                    # Phase 3: dynamic concurrency adjustment after every request
                    try:
                        _adjust_concurrency()
                    except Exception:
                        pass
                    if PROXY_METRICS_ENABLED:
                        mc = getattr(_metrics_ctx, 'mc', None)
                        if mc:
                            mc["snapshot_written"] = _snapshot_written
            else:
                log(f"  -> 404 (unknown path)", level="WARN")
                self._respond_json({"detail": "Not found"}, 404)
        finally:
            _log_ctx.session_id = None
            _log_ctx.quiet = False
            try:
                import trace_context
                trace_context.clear()
            except Exception:
                pass
            if PROXY_METRICS_ENABLED:
                _metrics_ctx.mc = None

    def _handle_messages(self, body):
        """Pipeline-based message processing — 34 stages.

        Architecture boundary (archmeta Phase 2 BC-2, 2026-12-13):
        D2/D3 proxy owns protocol adaptation, cache alignment, context mechanics,
        generic diagnostics, and hard safety rails. Do NOT add new task-planning,
        workflow-orchestration, or external-IDE policy stages here — place D4
        execution policy in agent_go.
        """
        import trace_context
        # S-17/BR-4 录制面挂点 1: R 视图(改写前原 body)暂存——旁路 fail-open,
        # 默认关。_handle_messages 全仓唯一调用点在 do_POST, 微轮续流/H_BE
        # 探针等内部重派不经此处, 天然只计客户端请求。
        if PROXY_REQUEST_ARCHIVE_ENABLED:
            try:
                import request_archive
                request_archive.begin_request(
                    getattr(self, '_request_id', ''), body,
                    is_stream=bool(body.get("stream")))
            except Exception:
                pass
        # Emergency rollback: set PROXY_PIPELINE_DISABLED=1 to use the old path
        # (requires reverting to a prior commit that still has the legacy code).
        ctx = PipelineContext(
            body=body,
            request_id=getattr(self, '_request_id', ''),
            trace_id=(trace_context.current() or {}).get("trace_id", ""),
            root_span_id=(trace_context.current() or {}).get("root_span_id", ""),
            client_type=_detect_client_type(self.headers.get('User-Agent', '')),
            project=(self.headers.get('X-Proxy-Project', '') or '')[:128],
        )
        InstrumentedPipeline([
            RequestParser(),              # 0
            ContextEngineStage(),         # 0.5 — 上下文工程引擎(默认关;开启时 7/14/17 跳过)
            AdminInjectStage(),           # 0.6 — admin 注入原语(ADR-013 T1)
            MemoryInjectStage(),          # 0.61 — R-CM-1 跨会话记忆注入(默认关)
            HandoffInjectStage(),         # 0.62 — R-CM-2 自动交接注入(默认关)
            LifecycleClassifier(),        # 1
            DynamicMaxTokens(),           # 2
            SmartRouter(),                # 2.5 — route decision (local vs cloud)
            RouteNotification(),          # 2.6 — route notification (log only in Phase 1)
            ErrorTranslator(),            # 3
            BlockerDetector(),            # 4
            SystemNormalizer(),           # 5
            CacheAligner(),               # 6
            ContentCompressor(),          # 7
            ToolLoopDetector(),           # 8
            TextLoopDetector(),           # 9
            SessionLoopState(),           # 10
            LoopIntervention(),           # 11
            FnfEscalationStage(),        # 11.4 — F4-b 饱和升级动作(默认关;读 PROXY_FNF_ESCALATION_ENABLED)
            RereadDetector(),             # 12
            TestStateStage(),             # 12.45 — K1 状态摘要 pin 常驻(默认关;读 PROXY_TEST_STATE_ENABLED)
            AutoRecallStage(),            # 12.5 — ctx_recall 自闭环(默认关;台账 dup 检测→manifest 确认→召回尾部注入)
            ScaffoldRouteStage(),         # 12.55 — 按路由目标注入脚手架包(S1,默认关;读 scaffold-routes.yaml)
            ContentEgressStage(),         # 12.56 — 出站内容 E-禁出过滤(S2,默认关;云端路由 fail-closed)
            PrefetchStage(),              # 12.6 — R-CM-5 预取推送(默认关;BM25 预取已折叠单元)
            DateNormalizer(),             # 13
            ContextTruncator(),           # 14
            HighDropRatioNotice(),        # 15
            MessageHashDebug(),           # 16
            OOMSafetyFIFO(),              # 17
            PrefixRatioComputer(),        # 18
            ToolPairingRepair(),          # 19
            FormatConverter(),            # 20
            BackendDispatcher(            # 21
                # 2026-12-05: 取 _ps._llama_lock（动态引用）而非模块内副本——
                # 保证动态并发/热重载重建闸门后立即生效（原先副本指向旧对象）。
                llama_lock=_ps._llama_lock,
                cloud_lock=_ps._cloud_lock,
                handler=self,
            ),
        ]).run(ctx)
        # Response already written to self.wfile by BackendDispatcher.

    def _handle_non_streaming_response(self, resp, anthropic_body):
        openai_resp = json.loads(resp.read().decode("utf-8"))

        # L-72(2026-10-06): 非流式路径此前零 token 回填——hit_ratio 断链
        # 的另一半。口径修正(同日排查): usage 的 cached_tokens 是**命中量**,
        # 须换算 processed = prompt_tokens − cached_tokens 后回填(直传即把
        # hit_ratio 写成未命中率), 换算集中在 set_prompt_tokens_from_usage。
        if PROXY_DIAG_ENABLED:
            try:
                import diagnostics
                _u = openai_resp.get("usage") or {}
                if _u:
                    diagnostics.set_prompt_tokens_from_usage(_u)
            except Exception as _e:
                _warn_diag("nonstream_usage", _e)

        if getattr(self, '_openai_mode', False):
            # Pipeline processed an OpenAI-format request; return the backend's
            # OpenAI-format response directly (after optional output truncation).
            max_tokens = anthropic_body.get("max_tokens", 4096)
            output_token_hard_limit = int(max_tokens * PROXY_OUTPUT_TOKEN_LIMIT_RATIO)
            output_chars_limit = int(output_token_hard_limit / 0.4)
            output_chars = 0
            force_stopped = False

            _choices = openai_resp.get("choices") or []
            choice = _choices[0] if _choices else {}
            message = choice.get("message", {})
            content = message.get("content") or ""
            if content:
                output_chars += len(content)
                if output_chars > output_chars_limit:
                    message["content"] = (
                        content[:output_chars_limit - (output_chars - len(content))]
                        + "\n\n[Output truncated by proxy: exceeded token limit]"
                    )
                    force_stopped = True
                    output_chars = output_chars_limit

            for tc in message.get("tool_calls") or []:
                raw_args = tc.get("function", {}).get("arguments", "{}")
                output_chars += len(raw_args)
                if output_chars > output_chars_limit and not force_stopped:
                    tc["function"]["arguments"] = raw_args[:output_chars_limit - (output_chars - len(raw_args))]
                    force_stopped = True
                    output_chars = output_chars_limit

            if force_stopped:
                choice["finish_reason"] = "length"
                log(f"  -> FORCE_STOPPED at {output_chars} chars (limit={output_chars_limit})", level="WARN")

            # 2026-10-21 DEF-319: thinking 模型的 content 可能是 JSON null（全部输出
            # 在 reasoning_content 里）。`.get("content", "")` 对"存在但为 None"
            # 返回 None，`None[:100]` → TypeError → 整个 /v1/chat/completions 500。
            content_summary = (message.get("content") or "")[:100]
            for tc in message.get("tool_calls") or []:
                content_summary += f"[tool_call: {tc.get('function', {}).get('name', '')}] "
            _jsonl_output_map[self._last_jsonl_token] = output_chars
            log(f"  <- Responding OpenAI mode: {content_summary[:200]} (output_chars={output_chars})")
            self._respond_json(openai_resp)
            return

        anthropic_resp = convert_openai_response_to_anthropic(
            openai_resp,
            anthropic_body.get("model", "claude-3-5-sonnet-20241022")
        )

        # Output token truncation for non-streaming path
        max_tokens = anthropic_body.get("max_tokens", 4096)
        output_token_hard_limit = int(max_tokens * PROXY_OUTPUT_TOKEN_LIMIT_RATIO)
        output_chars_limit = int(output_token_hard_limit / 0.4)
        output_chars = 0
        force_stopped = False

        # L-73: 输出预算必须计入工具参数——只数文本时, "几乎全是 Write 载荷"的响应
        # (事故形态)永远到不了限额, force_stopped 永不触发。与流式路径口径一致。
        for block in anthropic_resp.get("content", []):
            if block.get("type") == "tool_use":
                output_chars += len(json.dumps(block.get("input", {}), ensure_ascii=False))

        for block in anthropic_resp.get("content", []):
            if block.get("type") == "text":
                text = block.get("text", "")
                output_chars += len(text)
                if output_chars > output_chars_limit:
                    block["text"] = text[:output_chars_limit - (output_chars - len(text))]
                    block["text"] += "\n\n[Output truncated by proxy: exceeded token limit]"
                    force_stopped = True
                    output_chars = output_chars_limit
                    break

        # L-73(2026-10-07): 非流式路径的同一类风险——converter(message_converter.
        # convert_openai_response_to_anthropic → parse_tool_arguments)会在本守卫
        # 上游把截断参数补齐成"合法非空 dict", 因此守卫不能看转换后的 input
        # (旧的 input=={} 条件恰好放过事故形态), 必须回到 openai_resp 里的
        # **原始参数串**判定(converter 只读不回写, 原始串幸存)。谓词与流式路径
        # 统一为 _tool_args_cut_at_limit: 参数不完整 且 有触顶证据才拦。
        _choices0 = openai_resp.get("choices") or []
        _finish_reason = ""
        if _choices0:
            _finish_reason = _choices0[0].get("finish_reason") or ""
        try:
            _eff_max_ns = int(anthropic_body.get("max_tokens", 4096))
        except (TypeError, ValueError):
            _eff_max_ns = 0
        _usage_completion = ((openai_resp.get("usage") or {}).get("completion_tokens")) or 0

        if force_stopped:
            anthropic_resp["stop_reason"] = "max_tokens"
            log(f"  -> FORCE_STOPPED at {output_chars} chars (limit={output_chars_limit})", level="WARN")

        _msg0 = _choices0[0].get("message", {}) if _choices0 else {}
        _raw_args_by_name = {}
        for _tc in (_msg0.get("tool_calls") or []):
            _fn = _tc.get("function") or {}
            _raw_args_by_name.setdefault(_fn.get("name") or "", []).append(_fn.get("arguments") or "")

        _cut_blocks = []
        for block in anthropic_resp.get("content", []):
            if block.get("type") != "tool_use":
                continue
            for _raw in _raw_args_by_name.get(block.get("name", "")) or []:
                if not _raw.strip() or _raw.strip() == "{}":
                    continue  # 无参工具的正常调用, 不动
                if _tool_args_cut_at_limit(
                        _raw, finish_reason=_finish_reason, force_stopped=force_stopped,
                        output_tokens=_usage_completion, output_chars=output_chars,
                        effective_max_tokens=_eff_max_ns):
                    _cut_blocks.append(block)
                    break

        if _cut_blocks and getattr(_ps, "PROXY_BLOCK_CUT_TOOL_CALLS", True):
            _cut_names = []
            for block in _cut_blocks:
                _cut_names.append(block.get("name", ""))
                anthropic_resp["content"].remove(block)
                log(f"  !! [TOOL_CALL_CUT_BLOCKED] tool={block.get('name', '')}: args cut at "
                    f"output limit (finish={_finish_reason or 'proxy'}, out_tokens={_usage_completion}, "
                    f"out_chars={output_chars}, eff_max={_eff_max_ns}) — block dropped, "
                    f"retry expected", level="WARN")
            anthropic_resp["content"].append({
                "type": "text",
                "text": (f"\n\n[proxy] 错误: 工具调用 {', '.join(_cut_names)} 的参数在输出上限处"
                         f"被截断, 已阻止执行以免写入不完整内容。请重试; 写大文件请拆分为多次"
                         f"较小的写入。\n"),
            })
            anthropic_resp["stop_reason"] = "max_tokens"

        content_summary = ""
        output_chars = 0
        for block in anthropic_resp.get("content", []):
            if block.get("type") == "text":
                content_summary += block.get("text", "")[:100]
                output_chars += len(block.get("text", ""))
            elif block.get("type") == "tool_use":
                content_summary += f"[tool_use: {block.get('name', '')}] "
                output_chars += len(json.dumps(block.get("input", {}), ensure_ascii=False))
        _jsonl_output_map[self._last_jsonl_token] = output_chars
        log(f"  <- Responding: {content_summary[:200]} (output_chars={output_chars})")
        # S-17/BR-4 录制面挂点 4: 非流式响应完形(Anthropic 形状=mirror 并排基线;
        # OpenAI-mode 响应形状不同, 已在上方 return, 不到此处)
        if PROXY_REQUEST_ARCHIVE_ENABLED:
            try:
                import request_archive
                request_archive.record_response(
                    getattr(self, '_request_id', ''), anthropic_resp)
            except Exception:
                pass
        self._respond_json(anthropic_resp)

    # TODO(roadmap-U7): Stream reasoning progress — emit partial thinking events during long TTFT
    def _handle_streaming_response(self, resp, anthropic_body):
        if getattr(self, '_openai_mode', False):
            _micro_continue = getattr(self, '_micro_continuation', False)
            if _micro_continue:
                self._micro_continuation = False
            else:
                self._openai_stream_headers_sent = False
            self._handle_openai_streaming_response(resp)
            return

        # IFC-3 方案B: 微轮续流——重派后的递归调用复用已发出的 SSE 头与
        # message_start, 客户端整轮只见一条消息。标志在入口消费(置回 False),
        # 嵌套微轮会在重派前重新置 True。
        _micro_continue = getattr(self, '_micro_continuation', False)
        if _micro_continue:
            self._micro_continuation = False

        # #51-B1: 头段(v2 心跳挂 _heartbeat_lines 首行等待, 与此处解耦)
        if not _micro_continue:
            self._send_sse_stream_headers()

        model_name = anthropic_body.get("model", "claude-3-5-sonnet-20241022")
        msg_id = f"msg_{os.urandom(8).hex()}"
        total_text = ""
        # 2026-12-05: 思考内容累计字数（仅用于 RESCUE 分类判定）。
        # 模型的 reasoning_content 走 thinking 块，不计入 total_text → 正文为空
        # 时无法区分"真的空转(A3)"与"思考耗尽预算被截断"这两种截然不同的情形。
        total_thinking_chars = 0
        tool_calls_buffer = {}
        input_tokens = 0
        output_tokens = 0
        # L-129/P2: 后端 usage 的缓存分量（flag 开启时在 message_delta 上报）
        _cache_n = None
        _prompt_n = None
        text_block_started = False
        # 2026-10-21: thinking 块（PROXY_EMIT_THINKING_BLOCKS，默认开）。
        # 块索引动态分配，保持 Anthropic 要求的从 0 连续递增：
        #   thinking(若有) → text(若有) → tool_use…
        _emit_thinking = bool(getattr(_ps, "PROXY_EMIT_THINKING_BLOCKS", False))
        _next_block_idx = 0
        # 修法②(2026-12-18, THINK 闭块重派): 微轮二轮块索引接续——一轮已干净
        # 收尾思考块时，二轮从其后续索引继续（Anthropic 要求同一消息内块索引
        # 连续递增，不接续会与一轮撞号）。
        if _micro_continue:
            _next_block_idx = int(getattr(self, "_micro_next_block_idx", 0) or 0)
            self._micro_next_block_idx = 0
        _thinking_idx = None      # 已开启的 thinking 块索引；None=未开启
        _thinking_closed = False
        _text_idx = 0             # text 块索引，延迟到首个文本增量时分配
        tools_extractor = _StreamingToolsExtractor()
        content_tools_pending = []
        _first_token_time = None

        # Output token truncation for streaming path
        max_tokens = anthropic_body.get("max_tokens", 4096)
        output_token_hard_limit = int(max_tokens * PROXY_OUTPUT_TOKEN_LIMIT_RATIO)
        output_char_count = 0
        output_force_stopped = False

        # L-22: rescue 模式（微轮续流递归层关闭——递归层响应直接发射）。
        # 开启时首段文本缓冲不发射: 空转/漂移响应(A1/A3)在流末整段拦截重派,
        # 客户端零字节污染; 正常 agent 轮的文本在首个工具 delta 处一次性补发。
        _rescue_on = (not _micro_continue) and bool(
            getattr(_ps, "PROXY_RESCUE_ENABLED", True))
        _pending_text = []

        # L-62(2026-09-30): 旁白持有——首个工具 delta 是 ctx_recall 且微轮可用时
        # 暂不补发文本。旧行为在此处补发 ⇒ text_block_started=True ⇒ 微轮门槛
        # (`not text_block_started`)永不过 ⇒ 幽灵调用漏给客户端(EXP-12 081154:
        # 38/38 次带旁白调用零开火, 客户端 38/38 回 No such tool available,
        # 死环烧 38 轮; 同批落在无文本响应的会话正常开火 17/6 次)。
        # 判定不通过/微轮不成立时在发射前统一补发(fail-open, 见流末)。
        _hold_text_for_micro_turn = False

        def _hold_eligible():
            return bool(
                getattr(_ps, "PROXY_PD_MICRO_TURN_HOLD_TEXT", False)
                and getattr(_ps, "PROXY_PD_ENABLED", True)
                and getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False))

        def _is_ctx_recall_delta(tc_delta):
            """本批工具 delta 是否正流出 ctx_recall（工具名可能分片到达）。"""
            for _tc in tc_delta or []:
                _nm = ((_tc.get("function") or {}).get("name") or "").strip()
                if not _nm:
                    _ix = _tc.get("index", 0)
                    _nm = (((tool_calls_buffer.get(_ix) or {})
                            .get("function") or {}).get("name") or "").strip()
                if _nm and "ctx_recall".startswith(_nm):
                    return True
            return False

        def _emit_thinking_delta(t):
            """Emit a thinking delta SSE event, opening the thinking block lazily.

            2026-10-21: 后端的 reasoning_content 走这里，不再并入 text 增量
            （旧路径把思考当正文发，客户端无法区分，截断时还会冒充答案）。

            2026-12-05: 无论是否发射 thinking 块都累计字数——RESCUE 分类需要
            知道"模型是否真的思考过"（正文为空时区分空转 vs 思考耗尽截断）。
            """
            nonlocal _thinking_idx, _next_block_idx, total_thinking_chars
            if not t:
                return
            total_thinking_chars += len(t)
            if not _emit_thinking:
                return
            try:
                if _thinking_idx is None:
                    _thinking_idx = _next_block_idx
                    _next_block_idx += 1
                    _ev = {"type": "content_block_start", "index": _thinking_idx,
                           "content_block": {"type": "thinking", "thinking": "",
                                             "signature": ""}}
                    self.wfile.write(
                        f"event: content_block_start\ndata: {json.dumps(_ev)}\n\n".encode("utf-8")
                    )
                _ev = {"type": "content_block_delta", "index": _thinking_idx,
                       "delta": {"type": "thinking_delta", "thinking": t}}
                self.wfile.write(
                    f"event: content_block_delta\ndata: {json.dumps(_ev)}\n\n".encode("utf-8")
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                raise

        def _close_thinking_block():
            """Close the thinking block (signature_delta + content_block_stop)."""
            nonlocal _thinking_closed
            if _thinking_idx is None or _thinking_closed:
                return
            _thinking_closed = True
            try:
                _ev = {"type": "content_block_delta", "index": _thinking_idx,
                       "delta": {"type": "signature_delta",
                                 "signature": "proxy-thinking"}}
                self.wfile.write(
                    f"event: content_block_delta\ndata: {json.dumps(_ev)}\n\n".encode("utf-8")
                )
                _ev = {"type": "content_block_stop", "index": _thinking_idx}
                self.wfile.write(
                    f"event: content_block_stop\ndata: {json.dumps(_ev)}\n\n".encode("utf-8")
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                raise

        def _flush_text_delta(t):
            """Emit a text delta SSE event, opening the text block lazily."""
            nonlocal text_block_started, total_text, output_char_count, output_force_stopped
            nonlocal _next_block_idx, _text_idx
            if not t:
                return
            try:
                if not text_block_started:
                    text_block_started = True
                    # thinking 块（若已开启）必须先收尾，块索引才保持连续递增
                    _close_thinking_block()
                    _text_idx = _next_block_idx
                    _next_block_idx += 1
                    _ev = {"type": "content_block_start", "index": _text_idx,
                           "content_block": {"type": "text", "text": ""}}
                    self.wfile.write(
                        f"event: content_block_start\ndata: {json.dumps(_ev)}\n\n".encode("utf-8")
                    )
                total_text += t
                output_char_count += len(t)
                _ev = {"type": "content_block_delta", "index": _text_idx,
                       "delta": {"type": "text_delta", "text": t}}
                self.wfile.write(
                    f"event: content_block_delta\ndata: {json.dumps(_ev)}\n\n".encode("utf-8")
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                # 2026-08-27 修复: 原为 `pass`——吞掉后读循环继续消费后端流,
                # 客户端已消失仍让 rapid-mlx 烧完整段生成(MAX_CONCURRENT=1 下
                # 把唯一 sequence 占满, 后续请求排队放大成分钟级积压; 08-27
                # probe 排队 25 分钟事故根因)。改为向上抛给 backend_dispatcher
                # 的断连处理: 立即停止中继并 close() 到后端的连接取消在途生成。
                raise

        def _emit_text_delta(t):
            """L-22 rescue 分发: rescue 开启时缓冲, 否则直接发射。"""
            nonlocal total_text, output_char_count
            if not t:
                return
            if _rescue_on:
                _pending_text.append(t)
                total_text += t
                output_char_count += len(t)
                return
            _flush_text_delta(t)

        def _flush_pending_text():
            while _pending_text:
                _flush_text_delta(_pending_text.pop(0))

        # Send message_start
        # L-23(2026-09-12): input_tokens 用请求体估算回填——此前硬编码 0,
        # CLI auto-compact 依据 usage 占比触发, 恒 0 即永不压缩, 全量历史
        # 滚到 32MB 请求体爆窗(seq12/31/86)。引擎真实 timings 若可达, 仍
        # 照旧在流中提取并更新计费字段; 此处估算偏高=促使 CLI 提前 compact。
        if not _micro_continue:
            event = {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model_name,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": _cli_usage_tokens(anthropic_body), "output_tokens": 0}
                }
            }
            self.wfile.write(f"event: message_start\ndata: {json.dumps(event)}\n\n".encode("utf-8"))

        stream_finish_reason = None
        for line in self._heartbeat_lines(resp):
            line = line.decode("utf-8").strip()
            if not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            if output_force_stopped:
                break

            if _first_token_time is None:
                _first_token_time = time.monotonic()

            # include_usage 尾块 choices 为空列表(rapid-mlx 实测)——.get 默认值
            # 只在 key 缺席时生效, 空列表须显式兜底, 否则 [][0] IndexError
            # (2026-08-21 #39 门禁实测: 每个流式请求在生成末必崩, claude CLI
            # 全部降级非流式重试, 每轮双倍请求)。
            choices = chunk.get("choices") or []
            choice = choices[0] if choices else {}
            delta = choice.get("delta", {})

            # Track finish_reason from the stream
            if choice.get("finish_reason"):
                stream_finish_reason = choice["finish_reason"]

            # Extract usage from llama-server timings or OpenAI/DeepSeek usage field
            timings = chunk.get("timings")
            if timings:
                input_tokens = timings.get("prompt_n", input_tokens)
                output_tokens = timings.get("predicted_n", output_tokens)
                # R13/R16: timings 扩展采集(prompt_ms/predicted_ms + 能力探测)
                if PROXY_DIAG_ENABLED:
                    try:
                        import diagnostics
                        if diagnostics.probe_timings(timings):
                            # L-129: prompt_n 是总 prompt，processed=prompt_n−cache_n
                            diagnostics.set_prompt_tokens_from_timings(timings)
                    except Exception as _e:
                        _warn_diag("stream_timings", _e)
            usage = chunk.get("usage")
            if usage:
                input_tokens = usage.get("prompt_tokens", input_tokens)
                output_tokens = usage.get("completion_tokens", output_tokens)
                # L-129/P2: 缓存分量留待 message_delta（flag 门控上报 CLI）
                _u_cached = (usage.get("prompt_tokens_details") or {}).get(
                    "cached_tokens")
                if isinstance(_u_cached, int) and not isinstance(_u_cached, bool):
                    _cache_n = _u_cached
                if isinstance(usage.get("prompt_tokens"), int):
                    _prompt_n = usage.get("prompt_tokens")
                # 验收门禁 1: cached_tokens 回填引擎会话(流式路径; 需要
                # FormatConverter 的 stream_options.include_usage 使后端发本块)
                if _ctx_engine_on():
                    # DEF-309 口径对齐(2026-09-28 批期实测): 引擎 key 必须与
                    # pipeline ctx.session_id 同源——pipeline.py:443 明确"优先取
                    # 全量 session_key"; 旧实现取 _log_ctx.session_id(8 字符日志
                    # 显示 id), 致 usage 回填写进**另一个**引擎会话对象, 触发口径
                    # 退化为只剩 est×1.6 (EXP-12 轮1 实测: msgs= 行 last_real 恒 0,
                    # 而同期 usage 行正常, 有效触发 ≈83K 真实 token vs 名义 70K)。
                    _sid = (getattr(_log_ctx, 'session_key', None)
                            or getattr(_log_ctx, 'session_id', None))
                    if _sid:
                        try:
                            import context_engine
                            _details = usage.get("prompt_tokens_details") or {}
                            _hit = context_engine.ENGINE.get_or_create(_sid).record_usage(
                                usage.get("prompt_tokens", 0),
                                _details.get("cached_tokens"))
                            if _hit is not None:
                                log(f"  -> [context_engine] usage: "
                                    f"prompt={usage.get('prompt_tokens')} "
                                    f"cached={_details.get('cached_tokens')} "
                                    f"hit={_hit:.1%}")
                        except Exception as _e:
                            log(f"  -> [context_engine] usage record failed: {_e}",
                                level="WARN")
                # R13/R16: sent/usage 是 hit_ratio 分母(1 − prompt_n/prompt_tokens)
                if PROXY_DIAG_ENABLED:
                    try:
                        import diagnostics
                        # L-72 口径修正(2026-10-06 排查): Splash 世代无
                        # timings.prompt_n, 第二来源是 usage; 但 cached_tokens
                        # 是命中量, processed 必须取 prompt−cached(实算 prefill),
                        # fill-if-missing 不覆盖先到的 timings.prompt_n。
                        diagnostics.set_prompt_tokens_from_usage(usage)
                    except Exception as _e:
                        _warn_diag("stream_usage", _e)

            # Handle tool_calls in streaming
            tc_delta = delta.get("tool_calls")
            if tc_delta:
                # L-22 rescue: 首个工具 delta → 前段文本属正常 agent 轮, 补发
                # (顺序 text(index 0)→tools(index 1+), 块序不变)
                # L-62: ctx_recall 的首个 delta 例外——暂不补发, 留给微轮门槛
                # 判定(补发即 text_block_started=True, 微轮永不触发); 判定
                # 不通过时在发射前统一补发(fail-open, 见流末)。
                if _pending_text:
                    if _hold_eligible() and _is_ctx_recall_delta(tc_delta):
                        _hold_text_for_micro_turn = True
                    else:
                        _flush_pending_text()
                for tc in tc_delta:
                    idx = tc.get("index", 0)
                    if idx not in tool_calls_buffer:
                        tool_calls_buffer[idx] = {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                    if tc.get("id"):
                        tool_calls_buffer[idx]["id"] += tc["id"]
                    if tc.get("function", {}).get("name"):
                        tool_calls_buffer[idx]["function"]["name"] += tc["function"]["name"]
                    if tc.get("function", {}).get("arguments"):
                        args_chunk = tc["function"]["arguments"]
                        tool_calls_buffer[idx]["function"]["arguments"] += args_chunk
                        output_char_count += len(args_chunk)
                        est_tokens = output_char_count * 0.4
                        if est_tokens > output_token_hard_limit:
                            tool_name = tool_calls_buffer[idx]["function"].get("name", "?")
                            log(f"  -> !! Output token limit on tool_call: est={int(est_tokens)}, limit={output_token_hard_limit}, tool={tool_name}, forcing stop", level="WARN")
                            output_force_stopped = True
                            break
                continue

            # Check text output token limit
            if output_char_count * 0.4 > output_token_hard_limit:
                log(f"  -> FORCE_STOPPED: output est={int(output_char_count * 0.4)} tokens, limit={output_token_hard_limit}", level="WARN")
                output_force_stopped = True
                break

            # Handle content text — pass through state machine that strips <tools> blocks
            # 2026-10-21: reasoning_content 走独立 thinking 块（PROXY_EMIT_THINKING_BLOCKS）。
            # 旧路径是 `content or reasoning_content` 直接并进 text 增量——客户端
            # 分不清思考与答案，截断时还会把半截思考当正文返回。
            _reasoning_delta = delta.get("reasoning_content") or ""
            if _reasoning_delta:
                _emit_thinking_delta(_reasoning_delta)
            text = ((delta.get("content", "") or "") if _emit_thinking
                    else (delta.get("content", "") or delta.get("reasoning_content", "")))
            if not text:
                continue
            for kind, value in tools_extractor.feed(text):
                if kind == "text":
                    _emit_text_delta(value)
                else:  # "tool"
                    # L-22 rescue: 内联工具出现 → 前段文本属正常轮, 补发
                    # L-62: ctx_recall 的内联工具同样让位微轮判定(口径与结构化
                    # delta 一致; 内联路径的微轮门槛另受 content_tools_pending
                    # 约束, 判不通过时流末统一补发)。
                    if _pending_text:
                        _nm = (value.get("name") or "").strip() if isinstance(value, dict) else ""
                        if _hold_eligible() and _nm and "ctx_recall".startswith(_nm):
                            _hold_text_for_micro_turn = True
                        else:
                            _flush_pending_text()
                    content_tools_pending.append(value)

        # Flush any unfinished state-machine state.
        for kind, value in tools_extractor.finalize():
            if kind == "text":
                _emit_text_delta(value)
            else:
                content_tools_pending.append(value)

        # Prefer structured tool_calls; fallback to content-extracted tools if buffer is empty
        # or if structured args are empty/incomplete (Qwen3.6 qwen3_coder_xml parser bug).
        if content_tools_pending:
            if not tool_calls_buffer:
                for i, t in enumerate(content_tools_pending):
                    tool_calls_buffer[i] = {
                        "id": f"call_{os.urandom(8).hex()}",
                        "type": "function",
                        "function": {"name": t["name"], "arguments": json.dumps(t["arguments"])},
                    }
            else:
                # Replace empty/incomplete structured args with content-extracted ones
                for idx in list(tool_calls_buffer.keys()):
                    raw_args = tool_calls_buffer[idx]["function"].get("arguments", "")
                    parsed = parse_tool_arguments(raw_args, tool_calls_buffer[idx]["function"].get("name", ""))
                    if not parsed:
                        for t in content_tools_pending:
                            if t["name"] == tool_calls_buffer[idx]["function"].get("name"):
                                tool_calls_buffer[idx]["function"]["arguments"] = json.dumps(t["arguments"])
                                log(f"  [CONTENT_TOOLS_FALLBACK] replaced empty args for {t['name']} from content text")
                                break

        # Repair truncated JSON in tool_call arguments.
        # L-73(2026-10-07) 事故修复: 必须区分「轻微语法补齐」与「输出触顶被截」。
        # 前者载荷完整、只差闭合符号, 补齐安全; 后者载荷本身被 max_tokens 切断
        # (事故: 饱和期上限 8192, Write 的 content 停在 23813 字符处), 静默补齐
        # 会让客户端把残缺文件当成功写入落盘。触顶截断一律阻止执行:
        # 丢弃该调用 + 补发可见错误文本 + 强制 stop_reason=max_tokens, 由客户端重试。
        _eff_max = anthropic_body.get("max_tokens", 4096)
        try:
            _eff_max = int(_eff_max)
        except (TypeError, ValueError):
            _eff_max = 0
        _blocked_cuts = []
        for idx in list(tool_calls_buffer.keys()):
            tc = tool_calls_buffer[idx]
            raw_args = tc["function"].get("arguments", "{}")
            tool_name = tc["function"].get("name", "?")
            try:
                json.loads(raw_args)
                continue
            except json.JSONDecodeError:
                pass
            _looks_truncated = _is_truncated_json(raw_args)
            _cut_at_limit = _tool_args_cut_at_limit(
                raw_args, finish_reason=stream_finish_reason,
                force_stopped=output_force_stopped, output_tokens=output_tokens,
                output_chars=output_char_count, effective_max_tokens=_eff_max)
            if (_cut_at_limit and getattr(_ps, "PROXY_BLOCK_CUT_TOOL_CALLS", True)):
                log(f"  !! [TOOL_CALL_CUT_BLOCKED] streamed tool={tool_name}: args cut at "
                    f"output limit (eff_max={_eff_max}, out_tokens={output_tokens}, "
                    f"{len(raw_args)} chars) — call dropped, retry expected", level="WARN")
                _blocked_cuts.append((tool_name, len(raw_args)))
                del tool_calls_buffer[idx]
                continue
            if _looks_truncated:
                log(f"  [JSON_TRUNCATED] streamed tool={tool_name}, raw={raw_args[:200]!r}")
            repaired = _repair_truncated_json(raw_args)
            tc["function"]["arguments"] = repaired
            try:
                json.loads(repaired)
                log(f"  [JSON_REPAIRED] streamed tool={tool_name}: {len(raw_args)} -> {len(repaired)} chars")
            except json.JSONDecodeError:
                log(f"  [JSON_TRUNCATED_REPAIR_FAILED] streamed tool={tool_name}: {len(raw_args)} -> {len(repaired)} chars")
        if _blocked_cuts:
            # 可见失败: 让模型/客户端看到"被截断未执行", 而不是拿着残缺参数继续。
            _blocked_names = ", ".join(_n for _n, _ in _blocked_cuts)
            _emit_text_delta(
                f"\n\n[proxy] 错误: 工具调用 {_blocked_names} 的参数在输出上限处被截断"
                f"(max_tokens={_eff_max}), 已阻止执行以免写入不完整内容。"
                f"请重试; 写大文件请拆分为多次较小的写入。\n"
            )

        # L-22(2026-09-12): 会话拯救——A1 工具协议漂移 / A3 首轮空转。
        # rescue 模式下文本从未向客户端发射(_pending_text 缓冲), 坏响应可
        # 在此整段拦截, 经微轮闭包追加纠错消息重派(客户端全透明, 预算共享
        # PROXY_PD_MICRO_TURN_MAX)。开关关闭/预算耗尽/无闭包 → 缓冲文本
        # 原样发射(fail-open, 会话不挂)。检测签名固定, 零误报源。
        # L-62: 正在为 ctx_recall 持有旁白时不补发(留给下面的微轮门槛)。
        if (_rescue_on and _pending_text and not _hold_text_for_micro_turn
                and (tool_calls_buffer or content_tools_pending)):
            _flush_pending_text()  # 正常 agent 轮(有工具): 补发缓冲文本
        _rescue_kind = (
            _classify_rescue_response(total_text, bool(tool_calls_buffer or content_tools_pending),
                                      thinking_chars=total_thinking_chars)
            if _rescue_on else None)
        if _rescue_kind:
            _dispatch = getattr(self, '_micro_recall_dispatch', None)
            if _dispatch is not None:
                self._micro_continuation = True
                try:
                    if _dispatch(_build_rescue_follow_up(_rescue_kind, total_text)):
                        log("  -> [RESCUE] %s response intercepted (%d chars), "
                            "re-dispatched with corrective follow-up (sid=%s)"
                            % (_rescue_kind, len(total_text),
                               getattr(_log_ctx, 'session_id', '?')))
                        return
                finally:
                    self._micro_continuation = False
            # 预算耗尽/无闭包: 缓冲文本照常发射(fail-open)
            _flush_pending_text()
        # 正常纯文本轮(任务总结等, 分类 None): 兜底发射缓冲
        # L-62: 持有中的旁白不在此处发射——先给下面的微轮门槛判定机会,
        # 判不通过时在发射前统一补发(见门槛后的 fail-open)。
        if _pending_text and not _hold_text_for_micro_turn:
            _flush_pending_text()

        # IFC-3 方案B(2026-08-30): 微轮重派——本响应尚未向客户端发出任何内容
        # 块(无文本、无内联工具)且工具调用全部为 ctx_recall 时, 代理在同一请求
        # 内自答并重新分发(append-only 尾部追加, prefix cache 增量友好), 客户端
        # 全透明。开关关闭/预算耗尽/构造失败 → 正常发射回落路径 A(次请求改写)。
        # 注: thinking 模型的 reasoning_content 会作为文本增量先发 →
        # text_block_started=True → 自动回落路径 A(生产配置 thinking off 不受影响)。
        # L-62(2026-09-30): 旁白经 _hold_text_for_micro_turn 持有后
        # text_block_started 保持 False, 门槛对"文本+ctx_recall"响应同样可过;
        # 持有的文本随 follow-up 的 assistant 消息交给模型(客户端不可见, 与
        # 工具调用本身同口径), 判不通过时在下面统一补发。
        # 2026-10-21: 已经发出 thinking 增量也算"已向客户端发射内容块"，
        # 微轮重派不得再触发（否则思考流会被 ctx_recall 的 follow-up 截断）
        # 修法②(2026-12-18, THINK 闭块重派): 上行 10-21 规则在 reasoning 独立
        # 成块后可以安全放开——思考块先干净收尾(signature_delta+stop, 客户端见
        # 「完整思考」而非截断)，二轮块索引经 _micro_next_block_idx 接续再重派。
        # 出典=生产 2026-12-18 OpenCode 会话(Qwen4 thinking 先发 ⇒ 本门槛关闭 ⇒
        # ctx_recall 漏给无此工具的客户端报 No such tool)；mock 三模式复现
        # (THINK=本路径精确签名/FRAG=旁白提前冲出的相邻缺陷/CLEAN=对照)。
        # flag 关 = 10-21 旧行为逐位不变(缺省关, 行为中立)。
        _think_redispatch_ok = bool(
            getattr(_ps, "PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED", False))
        if (not text_block_started
                and (_thinking_idx is None or _think_redispatch_ok)
                and not content_tools_pending
                and tool_calls_buffer
                and getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False)):
            if _thinking_idx is not None:
                # 思考块干净收尾再重派；块索引管道供递归层(二轮)接续——
                # 防二轮 content_block_start 与一轮思考块撞号。
                _close_thinking_block()
                self._micro_next_block_idx = _next_block_idx
            _dispatch = getattr(self, '_micro_recall_dispatch', None)
            if _dispatch is not None:
                _follow = None
                try:
                    import ctx_recall as _cr
                    _tcs = [tool_calls_buffer[i] for i in sorted(tool_calls_buffer)
                            if tool_calls_buffer[i].get("function", {}).get("name")]
                    # 0923 split: 混合批次(ctx_recall+其他)不再整单放弃——
                    # 抽 cr 子集自答，其余工具让模型重派轮重新发起。
                    _follow, _split = _cr.split_follow_up_messages(
                        getattr(_log_ctx, 'session_id', None) or '', _tcs)
                    if _follow is not None and _split and any(
                            (tc.get("function") or {}).get("name") != "ctx_recall"
                            for tc in _tcs):
                        log("  -> [MICRO_TURN] mixed batch split: ctx_recall "
                            "self-answered, other tools re-issued by model")
                except Exception as _e:
                    _warn_diag("micro_turn_build", _e)
                if _follow is not None:
                    # L-62: 持有中的旁白随 follow-up 交给模型(模型可见性保留,
                    # 客户端不可见); 重派失败/预算耗尽则不清缓冲, 走下面补发。
                    _held_text = "".join(_pending_text)
                    if _held_text:
                        if isinstance(_follow[0], dict):
                            _follow[0]["content"] = _held_text
                        log("  -> [MICRO_TURN] narration held (%d chars) — "
                            "self-answering text+call response" % len(_held_text))
                    # 标志先置 True 供递归入口消费; finally 兜底清除防重派异常
                    # 时泄漏到同连接的下一请求。
                    self._micro_continuation = True
                    try:
                        if _dispatch(_follow):
                            _pending_text.clear()
                            return
                    finally:
                        self._micro_continuation = False

        # L-62 fail-open: 未走成微轮(开关关闭/预算耗尽/构造失败/无重派钩子/
        # 混有非 cr 工具) → 持有的旁白在发射前统一补发, 块序与旧行为一致
        # (text index 0 → tools index 1+)。此前的降级完全静默, 判读只能翻
        # payload; 现将"旁白已发射 ⇒ ctx_recall 回落路径 A"提为可见日志。
        if _pending_text:
            _flush_pending_text()
        if (_hold_text_for_micro_turn and text_block_started
                and getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False)
                and any((tc["function"].get("name") or "") == "ctx_recall"
                        for tc in tool_calls_buffer.values())):
            log("  -> [MICRO_TURN] skipped: narration already streamed — "
                "ctx_recall falls back to path A (client-side no-such-tool risk)")

        # Send content_block_stop for text (only if text was output)
        if text_block_started:
            self.wfile.write(
                f'event: content_block_stop\ndata: {{"type":"content_block_stop","index":{_text_idx}}}\n\n'
                .encode("utf-8")
            )

        # Send tool_use blocks if any
        # 2026-10-21: thinking/text 块收尾后，tool_use 的索引用连续计数器
        # （旧实现固定从 1 起，无文本时索引 0 空缺，不符合 Anthropic 连续递增约定）
        _close_thinking_block()
        tool_call_idx = _next_block_idx
        for idx in sorted(tool_calls_buffer.keys()):
            tc = tool_calls_buffer[idx]
            if not tc["function"].get("name"):
                continue
            # Ensure tool_call id is present (some backends omit it in streaming)
            tc_id = tc.get("id", "") or f"call_{os.urandom(8).hex()}"
            tool_name = tc["function"].get("name", "")
            raw_args = tc["function"].get("arguments", "{}")
            input_data = parse_tool_arguments(raw_args, tool_name)

            # content_block_start for tool_use (Anthropic SDK expects input to start empty)
            event = {
                "type": "content_block_start",
                "index": tool_call_idx,
                "content_block": {
                    "type": "tool_use",
                    "id": tc_id,
                    "name": tool_name,
                    "input": {},
                }
            }
            self.wfile.write(f"event: content_block_start\ndata: {json.dumps(event)}\n\n".encode("utf-8"))

            # Send input_json_delta with the actual parameters
            input_json = json.dumps(input_data, ensure_ascii=False)
            event = {
                "type": "content_block_delta",
                "index": tool_call_idx,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": input_json,
                }
            }
            self.wfile.write(f"event: content_block_delta\ndata: {json.dumps(event)}\n\n".encode("utf-8"))

            # content_block_stop for tool_use
            event = {"type": "content_block_stop", "index": tool_call_idx}
            self.wfile.write(f"event: content_block_stop\ndata: {json.dumps(event)}\n\n".encode("utf-8"))
            tool_call_idx += 1

        # Determine stop_reason
        stop_reason = "end_turn"
        if stream_finish_reason == "tool_calls" or tool_calls_buffer:
            stop_reason = "tool_use"
        elif stream_finish_reason == "length":
            stop_reason = "max_tokens"
        # L-73(2026-10-07): 有被截断阻止的调用时, 本轮必须显式报告 max_tokens——
        # 被丢弃的调用不会出现在 tool_use 块里, 客户端据此把本轮当"输出被截断、
        # 应重试"处理(而不是正常 tool_use 轮静默丢掉一次写操作)。
        if _blocked_cuts:
            stop_reason = "max_tokens"

        # Send message_delta with usage (required by Anthropic SDK)
        # L-129/P2(2026-11-05): flag 开启时补缓存分量——input_tokens 改为
        # 未命中部分 + cache_read_input_tokens 命中部分（和为总 prompt）。
        # 默认关：开启会改变 CLI 的 costUSD（cache read 按 0.1× 计价）。
        _usage_event = {"output_tokens": output_tokens}
        if getattr(_ps, "PROXY_REPORT_CACHE_USAGE", False):
            _usage_event.update(_cache_usage_fields(_prompt_n, _cache_n))
        event = {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": _usage_event
        }
        try:
            self.wfile.write(f"event: message_delta\ndata: {json.dumps(event)}\n\n".encode("utf-8"))

            # R13 流式通道: SSE 注释行尾注——message_stop 之前(设计 D1)。
            # 注释行(: 前缀)被所有 SSE 解析器忽略(claude CLI/Anthropic SDK/OpenAI SDK)。
            if PROXY_DIAG_ENABLED and PROXY_DIAG_SSE_TAIL:
                try:
                    import diagnostics
                    self.wfile.write(diagnostics.sse_tail_line(
                        diagnostics.build_diag_payload()).encode("utf-8"))
                except (BrokenPipeError, ConnectionResetError):
                    pass  # client disconnected — response pointless
                except Exception as _e:
                    _warn_diag("sse_tail_anthropic", _e)

            # Send message_stop
            event = {"type": "message_stop"}
            self.wfile.write(f"event: message_stop\ndata: {json.dumps(event)}\n\n".encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # Client disconnected before stream end
        # S-17/BR-4 v1.1: 流式响应 materialization——由尾部既有聚合变量直接
        # 成形 Anthropic 基线(旁路 fail-open, 默认关; 不改任何已发事件序列)。
        # rescue 拦截早退不经此处 → 重派轮的尾部才记录(=客户端实际所见);
        # 微轮续流由 record_response 的 request_id 去重兜底。
        if PROXY_REQUEST_ARCHIVE_ENABLED:
            try:
                import request_archive
                request_archive.record_response(
                    getattr(self, '_request_id', ''),
                    request_archive.build_stream_body(
                        model=model_name, total_text=total_text,
                        tool_calls_buffer=tool_calls_buffer,
                        stop_reason=stop_reason, input_tokens=input_tokens,
                        output_tokens=output_tokens))
            except Exception:
                pass
        if _first_token_time is not None:
            mc = getattr(_metrics_ctx, 'mc', None)
            if mc:
                mc["ttft_ms"] = round((time.monotonic() - _first_token_time) * 1000, 1)
        _jsonl_output_map[self._last_jsonl_token] = len(total_text)
        log(f"  <- Streamed text={len(total_text)} chars, tools={len(tool_calls_buffer)}")
        # REQ_USAGE: 记录流式响应 usage 信息（归因=实际响应引擎模型码，TC04 契约）
        if input_tokens > 0 or output_tokens > 0:
            _attribution = (getattr(_log_ctx, "response_model_code", "")
                            or getattr(_log_ctx, "model", ""))
            log(f"  [REQ_USAGE] input={input_tokens} output={output_tokens} "
                f"model={_attribution}")
        # DEF-309/EXP-3 成本计量: 流式真实 usage 返回给 dispatch 调用方
        # (回填 self._input_tokens/_output_tokens → route_cost 日累计 +
        # proxy_metrics 落盘)。此前流式只进诊断通道, 计费字段一直是估算值。
        return {"input_tokens": input_tokens, "output_tokens": output_tokens}


    def _send_sse_stream_headers(self):
        """流式响应头段(200 + SSE + request-id + route/queue/diag 头)。
        B1 抽出: 预发路径(_begin_sse_stream)与常规路径共用, 保证头集合一致。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        if not getattr(self, "_request_id", None):
            self._request_id = f"req_{os.urandom(8).hex()}"
        self.send_header("request-id", self._request_id)
        route_headers = getattr(self, '_route_response_headers', None) or {}
        for hk, hv in route_headers.items():
            self.send_header(hk, str(hv))
        self._route_response_headers = None
        # 请求队列响应头（X-Queue-*），与 route headers 同机制
        queue_headers = getattr(self, '_queue_response_headers', None) or {}
        for hk, hv in queue_headers.items():
            self.send_header(hk, str(hv))
        self._queue_response_headers = None
        # R19 pin 响应头（X-Proxy-Pin-*），与 queue headers 同机制
        pin_headers = getattr(self, '_pin_response_headers', None) or {}
        for hk, hv in pin_headers.items():
            self.send_header(hk, str(hv))
        self._pin_response_headers = None
        # R13 诊断归因头
        self._send_diag_headers()
        self.end_headers()
        self._sse_head_sent = True


    def _heartbeat_lines(self, resp):
        """#51-B1(v4, select 心跳): 大 payload 流式中继期间, 用 select 等待
        后端数据、超时即向客户端发 SSE 心跳注释行——覆盖冷 prefill 的整个
        静默窗口(后端首 chunk 立即到、真 token 要等 prefill 完成, 实测
        300KB→225s), 防 CLI idle 断连(实测 184.6s)。

        迭代教训(2026-08-29, 两项实测):
        · v2 线程版: 主线程阻塞在 resp.readline() 期间心跳线程 216s 不被
          调度(GIL 饥饿), 并发线程方案在该形态下不可用;
        · v3 settimeout 版: sock.settimeout(3) 后 readline 仍阻塞 225s
          ——settimeout 对 urlopen 响应的 BufferedReader 读取链不生效
          (同因疑使 _timed_stream_lines 的 idle 看门狗在 prefill 场景
          从未生效)。select 为纯 OS 层等待, 无上述两层依赖。

        心跳写失败(BrokenPipe)=客户端已断: 关闭 resp 取消后端在途生成
        (联动 2026-08-27 修复#1)。
        idle 看门狗语义保留: 首行之后连续 PROXY_STREAM_IDLE_TIMEOUT_S 无
        后端数据 → StreamIdleTimeout(与心跳并存: 心跳只维持字节流, 不
        影响 stall 判定)。
        dispatcher 按 payload(≥PROXY_SSE_HEARTBEAT_BYTES) 置
        _sse_heartbeat_wanted; 未置/False/sock 不可提取时零行为差异。"""
        wanted = bool(getattr(self, '_sse_heartbeat_wanted', False))
        if not wanted:
            for line in _timed_stream_lines(resp):
                yield line
            return
        sock = None
        try:
            sock = getattr(getattr(getattr(resp, "fp", None), "raw", None),
                           "_sock", None)
        except Exception:
            sock = None
        if sock is None:
            for line in _timed_stream_lines(resp):
                yield line
            return
        import select as _select
        interval = max(0.01, float(
            getattr(_ps, "PROXY_SSE_HEARTBEAT_S", 15)))
        idle_limit = max(interval, float(
            getattr(_ps, "PROXY_STREAM_IDLE_TIMEOUT_S", 30)))
        beats = 0
        got_first = False
        idle_started = None
        while True:
            try:
                r, _, _ = _select.select([sock], [], [], interval)
            except (OSError, ValueError):
                for line in _timed_stream_lines(resp):
                    yield line
                return
            if not r:
                if got_first and idle_started is None:
                    idle_started = time.monotonic()
                elif (got_first and idle_started is not None
                        and time.monotonic() - idle_started >= idle_limit):
                    raise StreamIdleTimeout(
                        f"backend stream idle > {idle_limit}s after first line "
                        f"(heartbeat kept client alive: {beats} beats)")
                try:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    beats += 1
                except (BrokenPipeError, ConnectionResetError, OSError):
                    log("  <- [sse-heartbeat] client gone (%d beats) — "
                        "backend request cancelled" % beats, level="WARN")
                    self._client_disconnected = True
                    try:
                        resp.close()
                    except Exception:
                        pass
                    return
                continue
            idle_started = None
            line = resp.readline()
            if not line:
                if beats:
                    log(f"  -> [sse-heartbeat] kept client alive: "
                        f"{beats} beats during prefill/relay")
                return
            got_first = True
            yield line

    def _handle_openai_streaming_response(self, resp):
        """Relay OpenAI SSE and proxy-answer ctx_recall tool calls."""
        if not getattr(self, "_openai_stream_headers_sent", False):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            if not getattr(self, "_request_id", None):
                self._request_id = f"req_{os.urandom(8).hex()}"
            self.send_header("request-id", self._request_id)
            route_headers = getattr(self, '_route_response_headers', None) or {}
            for hk, hv in route_headers.items():
                self.send_header(hk, str(hv))
            self._route_response_headers = None
            queue_headers = getattr(self, '_queue_response_headers', None) or {}
            for hk, hv in queue_headers.items():
                self.send_header(hk, str(hv))
            self._queue_response_headers = None
            pin_headers = getattr(self, '_pin_response_headers', None) or {}
            for hk, hv in pin_headers.items():
                self.send_header(hk, str(hv))
            self._pin_response_headers = None
            self._send_diag_headers()
            self.end_headers()
            self._openai_stream_headers_sent = True

        total_text = ""
        pending_lines = []
        tool_calls = {}
        has_text = False
        passthrough = False

        def _emit_line(line):
            nonlocal total_text
            try:
                decoded = line.decode("utf-8").strip() if isinstance(line, bytes) else str(line).strip()
            except Exception:
                decoded = ""
            if decoded == "data: [DONE]" and PROXY_DIAG_ENABLED and PROXY_DIAG_SSE_TAIL:
                try:
                    import diagnostics
                    self.wfile.write(diagnostics.sse_tail_line(
                        diagnostics.build_diag_payload()).encode("utf-8"))
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as _e:
                    _warn_diag("sse_tail_done", _e)
            self.wfile.write(line)
            if decoded.startswith("data: "):
                data_str = decoded[6:].strip()
                if data_str and data_str != "[DONE]":
                    try:
                        chunk = json.loads(data_str)
                        _choices = chunk.get("choices") or []
                        delta = _choices[0].get("delta", {}) if _choices else {}
                        total_text += delta.get("content", "") or ""
                        if PROXY_DIAG_ENABLED:
                            try:
                                import diagnostics
                                _t = chunk.get("timings")
                                if diagnostics.probe_timings(_t):
                                    # L-129: prompt_n 是总 prompt，processed=prompt_n−cache_n
                                    diagnostics.set_prompt_tokens_from_timings(_t)
                                _u = chunk.get("usage")
                                if _u:
                                    # L-72 口径修正: cached_tokens(命中量)
                                    # → processed = prompt−cached(fill-if-missing,
                                    # timings 先到不覆盖)
                                    diagnostics.set_prompt_tokens_from_usage(_u)
                            except Exception as _e:
                                _warn_diag("passthrough_diag", _e)
                    except Exception:
                        pass

        def _flush_pending():
            while pending_lines:
                _emit_line(pending_lines.pop(0))

        try:
            for line in self._heartbeat_lines(resp):
                try:
                    decoded = line.decode("utf-8").strip() if isinstance(line, bytes) else str(line).strip()
                    data_str = decoded[6:].strip() if decoded.startswith("data: ") else ""
                    chunk = json.loads(data_str) if data_str and data_str != "[DONE]" else {}
                except Exception:
                    decoded, data_str, chunk = "", "", {}
                if decoded.startswith(":"):
                    self.wfile.write(line)
                    continue
                choices = chunk.get("choices") or []
                delta = choices[0].get("delta", {}) if choices else {}
                content = delta.get("content") or ""
                chunk_has_tool_call = False
                for part in delta.get("tool_calls") or []:
                    try:
                        index = int(part.get("index", 0))
                        tc = tool_calls.setdefault(index, {
                            "id": "", "type": part.get("type") or "function",
                            "function": {"name": "", "arguments": ""},
                        })
                        if part.get("id"):
                            tc["id"] = part["id"]
                        if part.get("type"):
                            tc["type"] = part["type"]
                        fn = part.get("function") or {}
                        if fn.get("name"):
                            tc["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            tc["function"]["arguments"] += fn["arguments"]
                        chunk_has_tool_call = True
                    except (TypeError, ValueError):
                        continue

                if chunk_has_tool_call and not passthrough:
                    pending_lines.append(line)
                elif pending_lines and not passthrough:
                    pending_lines.append(line)
                else:
                    _emit_line(line)

                if content:
                    has_text = True
                if has_text and pending_lines:
                    _flush_pending()
                    passthrough = True
                if has_text and chunk_has_tool_call:
                    passthrough = True

            if (pending_lines and not has_text and tool_calls
                    and any((tc.get("function") or {}).get("name") == "ctx_recall"
                            for tc in tool_calls.values())
                    and getattr(_ps, "PROXY_PD_ENABLED", False)
                    and getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False)):
                _dispatch = getattr(self, "_micro_recall_dispatch", None)
                if _dispatch is not None:
                    try:
                        import ctx_recall as _cr
                        _tcs = [tool_calls[i] for i in sorted(tool_calls)]
                        _follow, _split = _cr.split_follow_up_messages(
                            getattr(_log_ctx, "session_id", None) or "", _tcs)
                    except Exception as _e:
                        _warn_diag("openai_micro_turn_build", _e)
                        _follow, _split = None, False
                    if _follow is not None and _split:
                        self.wfile.flush()
                        self._micro_continuation = True
                        try:
                            if _dispatch(_follow):
                                log("  -> [MICRO_TURN] OpenAI ctx_recall self-answered; "
                                    "re-dispatched (mixed=%s)" % any(
                                        (tc.get("function") or {}).get("name") != "ctx_recall"
                                        for tc in _tcs))
                                return
                        finally:
                            self._micro_continuation = False
            _flush_pending()
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # 2026-08-27: propagate disconnect so the dispatcher cancels generation.
            raise
        _jsonl_output_map[self._last_jsonl_token] = len(total_text)
        log(f"  <- Streamed OpenAI mode text={len(total_text)} chars")

    def _handle_admin_route_force(self, parsed, target):
        """Handle POST /admin/route/force-local|force-cloud — force route target for a session."""
        session_id = parsed.get("session_id", "")
        if not session_id:
            self._respond_json({"error": {"message": "Missing session_id"}}, 400)
            return
        with _ps._state_lock:
            _ps._SESSION_ROUTE_MAP[session_id] = "local_forced" if target == "local" else "cloud"
            _ps._SESSION_ROUTE_FORCE_SOURCE[session_id] = "user_manual"
            # Clear any existing cooldown/failure state
            _ps._cloud_cooldown_start.pop(session_id, None)
            _ps._cloud_fail_count.pop(session_id, None)
        log(f"  -> [admin] Session {session_id} route forced to {target} (user_manual)")
        self._respond_json({"ok": True, "session_id": session_id, "route_target": target})

    def _handle_task_context(self):
        """R18: POST /api/task-context — 任务描述 → 上下文证据包（契约 §3.3 冻结版）。

        语义封装原则（review §3.6）: 暴露能力不暴露机制——recall/manifest/orig
        降 admin/debug 面。无命中 → 200 空 items（契约: 不 404）；存储故障 →
        503 + Retry-After（fail-open）。
        """
        try:
            import ctx_recall as _cr
            raw = getattr(self, "_post_body", "") or "{}"
            body = json.loads(raw) if raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            descriptor = body.get("task_descriptor")
            session_key = body.get("session_key")
            session_key = session_key[:64] if isinstance(session_key, str) and session_key else None
            bundle = _cr.build_task_context_bundle(
                descriptor if isinstance(descriptor, dict) else {},
                session_key=session_key,
                budget_chars=body.get("budget_chars") or 6000)
            self._respond_json(bundle)
        except (ValueError, json.JSONDecodeError) as e:
            self._respond_json(
                {"error": {"type": "bad_request", "message": str(e)[:200]}}, 400)
        except Exception as e:
            log(f"  <- [task-context] failed: {e}", level="ERROR")
            self._respond_json(
                {"error": {"type": "storage_fault", "message": str(e)[:200]}},
                503, extra_headers={"Retry-After": "5"})

    def _handle_admin_inject(self):
        """ADR-013 T1: POST /admin/inject — 按 session_key 排队注入块
        （admin-inject-primitive-design-20260909，机制面无任务语义）。

        200=入队（投递凭证以 X-Proxy-Feedback-Injected 头/R16 落盘为准, §5）。
        鉴权（§4）: PROXY_ADMIN_TOKEN 非空时要求 Bearer/X-Admin-Token 匹配,
        默认空 = 与既有 admin 端点对齐（localhost-only）。fail-open（§2）:
        会话未知 404; text 超 PROXY_INJECT_MAX_CHARS 413（不截断——截断的
        处方比没有更危险）; 单会话队列满 429; 全局会话数超上限 FIFO 驱逐最老。
        """
        # §4 鉴权
        token = _ps.PROXY_ADMIN_TOKEN
        if token:
            auth = self.headers.get("Authorization", "") or ""
            x_tok = self.headers.get("X-Admin-Token", "") or ""
            if auth != "Bearer " + token and x_tok != token:
                self._respond_json({"error": {"type": "unauthorized",
                                              "message": "admin token required"}},
                                   401)
                return
        try:
            raw = getattr(self, "_post_body", "") or "{}"
            body = json.loads(raw) if raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except (ValueError, json.JSONDecodeError) as e:
            self._respond_json({"error": {"type": "bad_request",
                                          "message": str(e)[:200]}}, 400)
            return
        session_key = body.get("session_key")
        tag = body.get("tag")
        text = body.get("text")
        once = body.get("once", True)
        if not isinstance(session_key, str) or not session_key:
            self._respond_json({"error": {"type": "bad_request",
                                          "message": "session_key must be a non-empty string"}}, 400)
            return
        if not isinstance(tag, str) or not _INJECT_TAG_RE.fullmatch(tag):
            self._respond_json({"error": {"type": "bad_request",
                                          "message": "tag must match ^[a-z][a-z0-9-]{1,31}$"}}, 400)
            return
        if not isinstance(text, str) or not text:
            self._respond_json({"error": {"type": "bad_request",
                                          "message": "text must be a non-empty string"}}, 400)
            return
        if once is not True:
            # v1 唯一支持 once=true（设计 §2）
            self._respond_json({"error": {"type": "bad_request",
                                          "message": "only once=true is supported in v1"}}, 400)
            return
        max_chars = int(getattr(_ps, "PROXY_INJECT_MAX_CHARS", 4000))
        if len(text) > max_chars:
            # §2/§6: 拒绝不截断, 调用方重发精简版
            self._respond_json({"error": {"type": "payload_too_large",
                                          "message": "text exceeds PROXY_INJECT_MAX_CHARS",
                                          "max_chars": max_chars}}, 413)
            return
        # §2 会话存在性: 引擎/台账(含档案)/请求计数任一认识该 key
        if not _inject_session_known(session_key):
            self._respond_json({"error": {"type": "not_found",
                                          "message": "unknown session_key"}}, 404)
            return
        with _ps._ADMIN_INJECT_LOCK:
            queue = _ps._ADMIN_INJECT_QUEUE
            if session_key not in queue \
                    and len(queue) >= _ps._ADMIN_INJECT_MAX_SESSIONS:
                queue.pop(next(iter(queue)), None)  # §3.5: FIFO 驱逐最老
            items = queue.setdefault(session_key, [])
            if len(items) >= _ps._ADMIN_INJECT_PER_SESSION_MAX:
                self._respond_json({"error": {"type": "rate_limited",
                                              "message": "inject queue full for session"}},
                                   429)
                return
            items.append({"tag": tag, "text": text, "once": True,
                          "queued_at": time.time()})
            queued = len(items)
        log("  -> [admin/inject] queued tag=%s chars=%d session=%s (pending=%d)"
            % (tag, len(text), session_key, queued))
        self._respond_json({"ok": True, "queued": queued,
                            "session_key": session_key})

    # ------------------------------------------------------------------
    # R-CM-1: 跨会话记忆端点（/api/memory, /admin/memory）
    # ------------------------------------------------------------------
    def _admin_authorized(self):
        """与 /admin/inject 同款鉴权（PROXY_ADMIN_TOKEN 空=localhost-only）。"""
        token = getattr(_ps, "PROXY_ADMIN_TOKEN", "")
        if not token:
            return True
        auth = self.headers.get("Authorization", "") or ""
        x_tok = self.headers.get("X-Admin-Token", "") or ""
        return auth == "Bearer " + token or x_tok == token

    def _handle_get_memory(self):
        from urllib.parse import parse_qs, urlparse
        params = parse_qs(urlparse(self.path).query)
        project = params.get("project", [""])[0] or _ps.PROXY_MEMORY_DEFAULT_PROJECT
        q = params.get("q", [""])[0]
        mode = (params.get("mode", ["list"])[0] or "list").lower()
        try:
            limit = int(params.get("limit", ["100"])[0])
        except (TypeError, ValueError):
            limit = 100
        try:
            import memory_store
            if mode == "stats":
                self._respond_json(memory_store.MEMORY.stats())
            elif mode == "search" or q:
                rows = memory_store.MEMORY.search(q, project=project, top_k=limit)
                self._respond_json({"project": project, "query": q, "results": rows})
            else:
                rows = memory_store.MEMORY.list(project=project, limit=limit)
                self._respond_json({"project": project, "results": rows,
                                    "enabled": memory_store.enabled()})
        except Exception as e:
            self._respond_json({"error": {"type": "storage_fault",
                                          "message": str(e)[:200]}}, 503)

    def _handle_admin_memory(self, parsed):
        if not self._admin_authorized():
            self._respond_json({"error": {"type": "unauthorized",
                                          "message": "admin token required"}}, 401)
            return
        try:
            text = parsed.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("text must be a non-empty string")
            kind = parsed.get("kind") or "note"
            project = parsed.get("project") or _ps.PROXY_MEMORY_DEFAULT_PROJECT
            source = parsed.get("source") or "admin"
            session_key = parsed.get("session_key") or ""
            try:
                confidence = float(parsed.get("confidence", 0.7))
            except (TypeError, ValueError):
                confidence = 0.7
            import memory_store
            mid = memory_store.MEMORY.add(
                text, kind=kind, project=project, source=source,
                session_key=session_key, confidence=confidence)
            if mid is None:
                self._respond_json({"error": {"type": "storage_fault",
                                              "message": "memory write failed"}}, 503)
                return
            self._respond_json({"ok": True, "id": mid, "project": project})
        except (ValueError, json.JSONDecodeError) as e:
            self._respond_json({"error": {"type": "bad_request",
                                          "message": str(e)[:200]}}, 400)

    def _handle_delete_memory(self, mem_id):
        if not self._admin_authorized():
            self._respond_json({"error": {"type": "unauthorized",
                                          "message": "admin token required"}}, 401)
            return
        try:
            import memory_store
            ok = memory_store.MEMORY.forget(mem_id)
            self._respond_json({"ok": bool(ok), "id": mem_id})
        except Exception as e:
            self._respond_json({"error": {"type": "storage_fault",
                                          "message": str(e)[:200]}}, 503)

    # ------------------------------------------------------------------
    # R-CM-2: 自动交接端点（/api/handoff, /admin/handoff）
    # ------------------------------------------------------------------
    def _handle_get_handoff(self):
        from urllib.parse import parse_qs, urlparse
        params = parse_qs(urlparse(self.path).query)
        session_key = params.get("session", [""])[0]
        if not session_key:
            self._respond_json({"error": {"type": "bad_request",
                                          "message": "session query param required"}}, 400)
            return
        try:
            import handoff
            rec = handoff.latest(session_key)
            if not rec:
                self._respond_json({"error": {"type": "not_found",
                                              "message": "no handoff for session"}}, 404)
                return
            if params.get("render", ["0"])[0] in ("1", "true"):
                rec = dict(rec)
                rec["_block"] = handoff.render_block(rec)
            self._respond_json(rec)
        except Exception as e:
            self._respond_json({"error": {"type": "storage_fault",
                                          "message": str(e)[:200]}}, 503)

    def _handle_admin_handoff(self, parsed):
        if not self._admin_authorized():
            self._respond_json({"error": {"type": "unauthorized",
                                          "message": "admin token required"}}, 401)
            return
        try:
            session_key = parsed.get("session_key")
            if not isinstance(session_key, str) or not session_key:
                raise ValueError("session_key must be a non-empty string")
            import handoff
            h = handoff.build(session_key, goal=parsed.get("goal", ""))
            handoff.apply_overrides(
                h,
                decisions=parsed.get("decisions"),
                open_questions=parsed.get("open_questions"),
                next_steps=parsed.get("next_steps"))
            if parsed.get("project"):
                h["project"] = str(parsed["project"])[:128]
            stored = handoff.store(h)
            distilled = 0
            if parsed.get("distill"):
                distilled = handoff.distill_memory(h)
            self._respond_json({"ok": True, "stored": bool(stored),
                                "distilled": distilled, "handoff": h})
        except (ValueError, json.JSONDecodeError) as e:
            self._respond_json({"error": {"type": "bad_request",
                                          "message": str(e)[:200]}}, 400)

    def _handle_admin_reload(self):
        """R12: POST /admin/reload — HTTP equivalent of `manage.sh reload` (SIGHUP).

        Idempotent; serialized against SIGHUP by the same _RELOAD_LOCK inside
        reload_config. Also reloads the model catalog (configs/models.json).
        """
        log("  -> [admin/reload] HTTP hot-reload triggered")
        ok, err = True, ""
        try:
            _reload_config()
        except Exception as e:
            ok, err = False, str(e)
            log(f"  <- [admin/reload] failed: {e}", level="ERROR")
        payload = {
            "api_version": PROXY_STATUS_API_VERSION,
            "reloaded": ok,
            "active_profile": _current_active_profile(),
        }
        if err:
            payload["error"] = err
        self._respond_json(payload, 200 if ok else 500)

    def _send_common_headers(self, content_type):
        """Shared response header block: CORS + request-id + R8 route headers."""
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        if not getattr(self, "_request_id", None):
            self._request_id = f"req_{os.urandom(8).hex()}"
        self.send_header("request-id", self._request_id)
        route_headers = getattr(self, '_route_response_headers', None) or {}
        for hk, hv in route_headers.items():
            self.send_header(hk, str(hv))
        self._route_response_headers = None
        # 请求队列响应头（X-Queue-*），与 route headers 同机制
        queue_headers = getattr(self, '_queue_response_headers', None) or {}
        for hk, hv in queue_headers.items():
            self.send_header(hk, str(hv))
        self._queue_response_headers = None
        # R19 pin 响应头（X-Proxy-Pin-*），与 queue headers 同机制
        pin_headers = getattr(self, '_pin_response_headers', None) or {}
        for hk, hv in pin_headers.items():
            self.send_header(hk, str(hv))
        self._pin_response_headers = None
        # R13 诊断归因头（X-Proxy-Diag-*），与 route headers 同机制
        self._send_diag_headers()

    def _send_diag_headers(self):
        """R13: 发送暂存的 X-Proxy-Diag-* 响应头（发后清空，仿 _route_response_headers）。

        值未知（如后端无 timings）的字段从不出现——时序诚实原则（设计 P1）。
        """
        diag_headers = getattr(self, '_diag_response_headers', None) or {}
        for hk, hv in diag_headers.items():
            self.send_header(hk, str(hv))
        try:
            import trace_context
            trace = trace_context.current()
            if trace:
                self.send_header("X-Proxy-Trace-Id", trace["trace_id"])
                self.send_header("X-Proxy-Span-Id", trace["root_span_id"])
        except Exception:
            pass
        self._diag_response_headers = None

    def _handle_anthropic_stream_passthrough(self, resp, anthropic_body):
        """Relay an Anthropic-protocol SSE stream to the client unchanged (Phase D).

        The upstream (anthropic-protocol cloud backend) already emits the exact
        event protocol the client speaks — no conversion, just relay + TTFT.
        """
        self.send_response(200)
        self.send_header("Cache-Control", "no-cache")
        self._send_common_headers("text/event-stream")
        self.end_headers()
        _first_token_time = None
        _tail_written = False
        _ping_pending = False
        usage_acc = {"input_tokens": 0, "output_tokens": 0}
        try:
            for raw in self._heartbeat_lines(resp):
                if not isinstance(raw, bytes):
                    raw = raw.encode("utf-8")
                # 客户端兼容性（2026-12-05 opencode/AI-SDK 打包版实证）：部分客户端
                # 的流校验器不认 `event: ping`（Anthropic 官方会发，纯 keepalive），
                # 整条流直接报 "Invalid <provider>/messages stream event"。ping 对
                # 客户端零信息量（本代理已有 SSE 注释心跳），整帧丢弃。
                # 只作用于 anthropic-protocol 云端直通；本地路径本就不发 ping。
                _norm = raw.strip().replace(b" ", b"")
                if _norm == b"event:ping":
                    _ping_pending = True
                    continue
                if _ping_pending:
                    _ping_pending = False
                    if _norm == b'data:{"type":"ping"}':
                        continue          # 丢弃 ping 的 data 行
                    self.wfile.write(b"event: ping\n")   # 非 ping 帧，补回 event 行
                if _first_token_time is None and raw.strip() and not raw.startswith(b":"):
                    _first_token_time = time.monotonic()
                # R13 流式通道: 尾注必须在 message_stop 之前(设计 D1——解析器
                # 收到终止事件后停止读取,流尾追加会被静默丢弃)。
                # DEF-309/EXP-3: 顺带解析 anthropic SSE 的 usage(message_start
                # 带 input_tokens, message_delta 带 output_tokens)——此前该路径
                # 不解析, zhipu 流式 run 的 token 账本是零(200126 实证)。
                _parse_anthropic_sse_usage(raw, usage_acc)
                # L-23b(2026-09-16, seq139 实证): 云端直通同样回填 usage——
                # bigmodel 的 message_start 若 input_tokens=0/缺失, CLI compact
                # 在云端路径同样失明(seq139 云端会话 55 轮撞 32MB 死亡, 与本地
                # A4 同病理)。拦截 message_start 原文注入估算(与本地路径同源
                # _estimate_prompt_tokens); 云端真实值若已回填则不动。
                if b'"message_start"' in raw and anthropic_body is not None:
                    try:
                        _ms = json.loads(raw[raw.find(b"{"):].decode(
                            "utf-8", "replace"))
                        _u = ((_ms.get("message") or {}).get("usage") or {})
                        if not _u.get("input_tokens"):
                            _u["input_tokens"] = _estimate_prompt_tokens(
                                anthropic_body)
                            raw = raw[:raw.find(b"{")] + json.dumps(
                                _ms, ensure_ascii=False).encode("utf-8")
                            log("  -> [L-23b] passthrough message_start "
                                "usage 回填: %d tokens(est)"
                                % _u["input_tokens"])
                    except Exception as _e:
                        _warn_diag("l23b_passthrough", _e)
                if (PROXY_DIAG_ENABLED and PROXY_DIAG_SSE_TAIL
                        and not _tail_written and b"message_stop" in raw):
                    _tail_written = self._write_diag_sse_tail()
                self.wfile.write(raw)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # 2026-08-27 修复: 原为 `pass`——断连后读循环继续消费后端流, 改为
            # 上抛给 backend_dispatcher 取消在途生成(同 _emit_text_delta 注释)。
            raise
        # 兜底: 流异常截断(未收到 message_stop)时在结尾追加,保证诊断仍可达
        if PROXY_DIAG_ENABLED and PROXY_DIAG_SSE_TAIL and not _tail_written:
            self._write_diag_sse_tail()
        if _first_token_time is not None:
            mc = getattr(_metrics_ctx, 'mc', None)
            if mc:
                mc["ttft_ms"] = round((time.monotonic() - _first_token_time) * 1000, 1)
        # DEF-309/EXP-3: 解析到的真实 usage 返回给 dispatch 调用方(计费回填)
        # 缓存命中时 input_tokens 可能为 0 但 cache_read 非零——一并判定。
        if (usage_acc["input_tokens"] or usage_acc["output_tokens"]
                or usage_acc.get("cache_read_input_tokens")
                or usage_acc.get("cache_creation_input_tokens")):
            return usage_acc
        return None

    def _write_diag_sse_tail(self):
        """Write the R13 SSE tail line; returns True if written. Never raises."""
        try:
            import diagnostics
            self.wfile.write(diagnostics.sse_tail_line(
                diagnostics.build_diag_payload()).encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False  # client disconnected
        except Exception as _e:
            _warn_diag("sse_tail_passthrough", _e)
            return False

    def _handle_anthropic_response(self, status, body_bytes, ctx):
        """Return a non-streaming Anthropic-protocol response unchanged (Phase D)."""
        self.send_response(status)
        self._send_common_headers("application/json")
        self.end_headers()
        try:
            self.wfile.write(body_bytes if isinstance(body_bytes, bytes)
                             else body_bytes.encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _respond_json(self, data, status=200, extra_headers=None):
        # When serving an OpenAI-format client, shape error responses in the
        # OpenAI style {error: {message, type, param, code}}.
        if getattr(self, '_openai_mode', False) and status != 200 and isinstance(data, dict) and 'error' in data:
            err = data['error']
            data = {
                "error": {
                    "message": err.get("message", ""),
                    "type": err.get("type", "invalid_request_error"),
                    "param": err.get("param"),
                    "code": err.get("code", status),
                }
            }
        raw = json.dumps(data, ensure_ascii=False)
        raw_bytes = raw.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw_bytes)))
        self.send_header("Access-Control-Allow-Origin", "*")
        if not getattr(self, "_request_id", None):
            self._request_id = f"req_{os.urandom(8).hex()}"
        self.send_header("request-id", self._request_id)
        route_headers = getattr(self, '_route_response_headers', None) or {}
        for hk, hv in route_headers.items():
            self.send_header(hk, str(hv))
        self._route_response_headers = None
        # 请求队列响应头（X-Queue-*），与 route headers 同机制
        queue_headers = getattr(self, '_queue_response_headers', None) or {}
        for hk, hv in queue_headers.items():
            self.send_header(hk, str(hv))
        self._queue_response_headers = None
        # R19 pin 响应头（X-Proxy-Pin-*），与 queue headers 同机制
        pin_headers = getattr(self, '_pin_response_headers', None) or {}
        for hk, hv in pin_headers.items():
            self.send_header(hk, str(hv))
        self._pin_response_headers = None
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        # R13 诊断归因头（非流式路径含响应期回填的 Processed-N）
        self._send_diag_headers()
        self.end_headers()
        log(f"  <- Response body: {raw[:500]}")
        self.wfile.write(raw_bytes)

    def _handle_metrics_endpoint(self):
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        last_n = int(params.get("n", ["100"])[0])
        metrics_dir = os.environ.get("PROXY_METRICS_DIR", "logs")
        metrics_path = os.path.join(metrics_dir, "proxy_metrics.jsonl")
        records = []
        try:
            # errors="replace" 同 DEF-309: 实时写入文件可能含截断非法字节
            with open(metrics_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            for line in lines[-last_n:]:
                try:
                    records.append(json.loads(line.strip()))
                except (json.JSONDecodeError, ValueError):
                    pass
        except (FileNotFoundError, OSError):
            pass
        total = len(records)
        if total == 0:
            self._respond_json({"schema": "v2", "total": 0})
            return
        status_counts = {}
        quality_flag_counts = {}
        tool_usage = {}
        loop_triggered = 0
        blocker_triggered = 0
        truncation_triggered = 0
        memory_rejected = 0
        snapshot_written = 0
        dynamic_concurrent_events = 0
        input_chars_all = []
        ttft_all = []
        for r in records:
            s = r.get("status", "unknown")
            status_counts[s] = status_counts.get(s, 0) + 1
            for qf in r.get("quality_flags", []):
                quality_flag_counts[qf] = quality_flag_counts.get(qf, 0) + 1
            pipeline = r.get("pipeline", {})
            if pipeline.get("loop_detect", {}).get("max_run", 0) >= PROXY_LOOP_THRESHOLD:
                loop_triggered += 1
            if pipeline.get("blocker_detect", {}).get("triggered"):
                blocker_triggered += 1
            if pipeline.get("truncate", {}).get("triggered"):
                truncation_triggered += 1
            for t in r.get("tools") or []:
                tool_usage[t] = tool_usage.get(t, 0) + 1
            if r.get("memory_rejected"):
                memory_rejected += 1
            if r.get("snapshot_written"):
                snapshot_written += 1
            dc = r.get("dynamic_concurrent", {})
            if isinstance(dc, dict) and dc.get("adjusted"):
                dynamic_concurrent_events += 1
            ic = r.get("input_chars", 0)
            if isinstance(ic, (int, float)) and ic > 0:
                input_chars_all.append(ic)
            ttft = r.get("ttft_ms", 0)
            if isinstance(ttft, (int, float)) and ttft > 0:
                ttft_all.append(ttft)
        top_tools = sorted(tool_usage.items(), key=lambda x: -x[1])[:10]

        def _percentile(vals, p):
            if not vals:
                return 0
            s = sorted(vals)
            k = (len(s) - 1) * p
            f = int(k)
            c = min(f + 1, len(s) - 1)
            if f == c:
                return float(s[f])
            return s[f] + (s[c] - s[f]) * (k - f)

        session_size = {}
        if input_chars_all:
            session_size = {
                "p50": int(_percentile(input_chars_all, 0.50)),
                "p95": int(_percentile(input_chars_all, 0.95)),
                "p99": int(_percentile(input_chars_all, 0.99)),
                "max": max(input_chars_all),
                "avg": int(sum(input_chars_all) / len(input_chars_all)),
            }
        ttft_stats = {}
        if ttft_all:
            ttft_stats = {
                "p50_ms": round(_percentile(ttft_all, 0.50), 1),
                "p95_ms": round(_percentile(ttft_all, 0.95), 1),
                "p99_ms": round(_percentile(ttft_all, 0.99), 1),
                "max_ms": round(max(ttft_all), 1),
                "avg_ms": round(sum(ttft_all) / len(ttft_all), 1),
            }

        self._respond_json({
            "schema": "v2",
            "total": total,
            "status": status_counts,
            "quality_flags": quality_flag_counts,
            "loop_triggered": loop_triggered,
            "blocker_triggered": blocker_triggered,
            "truncation_triggered": truncation_triggered,
            "memory_rejected": memory_rejected,
            "snapshot_written": snapshot_written,
            "dynamic_concurrent_events": dynamic_concurrent_events,
            "top_tools": [{"name": n, "count": c} for n, c in top_tools],
            "session_size": session_size,
            "ttft": ttft_stats,
            "last_n": last_n,
        })

    def _handle_metrics_history_endpoint(self):
        from collections import defaultdict
        from urllib.parse import parse_qs, urlparse
        metrics_dir = os.environ.get("PROXY_METRICS_DIR", "logs")
        metrics_path = os.path.join(metrics_dir, "proxy_metrics.jsonl")
        # R16: ?session=<key> 过滤(会话维度历史,与 sessions.jsonl 互补)
        sess_filter = (parse_qs(urlparse(self.path).query).get("session", [""])[0] or "").strip()
        records = []
        try:
            # errors="replace": EXP-2R 实时写入中, 文件截断行可能含非法字节
            # (0xb8)——裸 decode 会让整个 /metrics/history 500 (DEF-309)。
            # 逐行容错: 坏行丢弃, 好行照常聚合。
            with open(metrics_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        rec = json.loads(line.strip())
                    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                        continue
                    if sess_filter and rec.get("session_id") != sess_filter:
                        continue
                    records.append(rec)
        except (FileNotFoundError, OSError):
            pass
        if not records:
            self._respond_json({"schema": "v2", "buckets": []})
            return

        hourly = defaultdict(lambda: {
            "count": 0, "status_200": 0, "status_500": 0, "status_503": 0, "status_499": 0,
            "latencies": [], "input_chars": [], "output_chars": [],
            "loop_injected": 0, "blocker_injected": 0, "high_drop_ratio": 0,
            "truncation_triggered": 0, "memory_rejected": 0,
        })
        for r in records:
            ts_str = r.get("ts", "")
            if not ts_str:
                continue
            try:
                dt = datetime.fromisoformat(ts_str)
                bucket = dt.strftime("%Y-%m-%d %H:00")
            except ValueError:
                continue
            b = hourly[bucket]
            b["count"] += 1
            status = r.get("status", 0)
            if status == 200:
                b["status_200"] += 1
            elif status == 500:
                b["status_500"] += 1
            elif status == 503:
                b["status_503"] += 1
            elif status == 499:
                b["status_499"] += 1
            dur = r.get("duration_ms", 0)
            if isinstance(dur, (int, float)) and dur > 0:
                b["latencies"].append(dur)
            ic = r.get("input_chars", 0)
            if isinstance(ic, (int, float)) and ic > 0:
                b["input_chars"].append(ic)
            oc = r.get("output_chars", 0)
            if isinstance(oc, (int, float)) and oc > 0:
                b["output_chars"].append(oc)
            for qf in r.get("quality_flags", []):
                if qf == "loop_injected":
                    b["loop_injected"] += 1
                elif qf == "blocker_injected":
                    b["blocker_injected"] += 1
                elif qf == "high_drop_ratio":
                    b["high_drop_ratio"] += 1
            pipeline = r.get("pipeline", {})
            if pipeline.get("truncate", {}).get("triggered"):
                b["truncation_triggered"] += 1
            if r.get("memory_rejected"):
                b["memory_rejected"] += 1

        def _p50(vals):
            if not vals:
                return 0
            s = sorted(vals)
            return s[len(s) // 2]

        def _p95(vals):
            if not vals:
                return 0
            s = sorted(vals)
            k = int(len(s) * 0.95)
            return s[min(k, len(s) - 1)]

        buckets = []
        for bucket_key in sorted(hourly.keys()):
            b = hourly[bucket_key]
            buckets.append({
                "ts": bucket_key,
                "count": b["count"],
                "status_200": b["status_200"],
                "status_500": b["status_500"],
                "status_503": b["status_503"],
                "status_499": b["status_499"],
                "success_rate": round(b["status_200"] / max(b["count"], 1) * 100, 1),
                "latency_p50_ms": round(_p50(b["latencies"]), 1),
                "latency_p95_ms": round(_p95(b["latencies"]), 1),
                "avg_input_chars": round(sum(b["input_chars"]) / max(len(b["input_chars"]), 1), 0) if b["input_chars"] else 0,
                "avg_output_chars": round(sum(b["output_chars"]) / max(len(b["output_chars"]), 1), 0) if b["output_chars"] else 0,
                "loop_injected": b["loop_injected"],
                "blocker_injected": b["blocker_injected"],
                "high_drop_ratio": b["high_drop_ratio"],
                "truncation_triggered": b["truncation_triggered"],
                "memory_rejected": b["memory_rejected"],
            })
        self._respond_json({"schema": "v2", "buckets": buckets})

    # ------------------------------------------------------------------
    # R13-R16 诊断数据面端点（docs/02-architecture-design/
    # diagnostics-dataplane-design-20260819.md §4）
    # ------------------------------------------------------------------
    def _handle_diag_session_endpoint(self):
        """R14/R15/R16/R17: /api/session/<key>/{ledger,archive,metrics,hbe,signals} 分发。

        错误语义（集成契约 §4 fail-open）：未知 key → 404 JSON；已驱逐 → 410 +
        evicted_at；canonical 视图 Phase 1 前未启用 → 501。
        """
        from urllib.parse import parse_qs, urlparse, unquote
        parts = [p for p in self.path.split("?")[0].split("/") if p]
        if len(parts) < 4 or parts[0] != "api" or parts[1] != "session":
            return False
        key = unquote(parts[2])[:64]
        tail = parts[3]
        params = parse_qs(urlparse(self.path).query)

        def _q(name, default=None, cast=str):
            vals = params.get(name, [])
            if not vals:
                return default
            try:
                return cast(vals[0])
            except (TypeError, ValueError):
                return default

        import session_ledger
        import diagnostics

        # G-D(DEF-309 重写): 查询 key → 存储 key 统一解析——精确 → 前缀唯一
        # (消费方持 sid[:8] 查全量 key 会话) → 旧 8 字符存量(截断时代) → 原样。
        # 取代原先单向的 full→short 归并；歧义 fail-closed(resolve 内注释)。
        key = session_ledger.resolve_session_key(key)

        if tail == "ledger":
            ledger = session_ledger.LEDGER.build_ledger_json(
                key, limit_turns=_q("limit_turns", None, int))
            if ledger is None:
                evicted = session_ledger.LEDGER.evicted_at(key)
                if evicted:
                    self._respond_json(
                        {"error": {"type": "session_evicted", "evicted_at": evicted}}, 410)
                else:
                    self._respond_json({"error": {"type": "session_not_found"}}, 404)
                return True
            self._respond_json(ledger)
            return True

        if tail == "archive":
            view = _q("view", "sent")
            if view != "sent":
                self._respond_json({
                    "error": {
                        "type": "view_not_enabled",
                        "supported": False,
                        "message": "only view=sent is available; canonical lands with "
                                   "context-engineering Phase 1; client transcript is the "
                                   "client's own record (perspective mismatch, design D7).",
                    }}, 501)
                return True
            result, err = session_ledger.ARCHIVE.read(
                key, turn=_q("turn", None, int),
                limit=_q("limit", 50, int), offset=_q("offset", 0, int),
                include_payload=_q("include_payload", "false") in ("true", "1"))
            if err == "not_found":
                self._respond_json({"error": {"type": "session_not_found"}}, 404)
                return True
            self._respond_json({"session_key": key, "view": "sent", **result})
            return True

        if tail == "metrics":
            records = diagnostics.read_session_metrics(key)
            # #60(2026-08-29): ?since=ISO 前缀过滤。sid 设计为重跑同任务同 key
            # 稳定(断点续跑 key 稳定), sessions.jsonl 按 key 聚合会跨批次串扰——
            # 实测 s38a5c10 聚合了 8/21-26 六天 490 条记录, 8/22 引擎开启时代的
            # 40 个 epoch_turn 混入 8/26 引擎关闭批次的读数(误判"幽灵注入")。
            # since 传 ISO 时间戳/日期前缀, 只保留 ts >= since 的记录。
            since = _q("since", "")
            if since:
                records = [r for r in records
                           if str(r.get("ts", "")) >= since]
            if not records and not session_ledger.LEDGER.session_alive(key):
                self._respond_json({"error": {"type": "session_not_found"}}, 404)
                return True
            self._respond_json(_build_session_metrics_json(key, records))
            return True

        if tail == "hbe":
            # R17: H_BE shadow 探针记录（hbe_probe.py 落盘，schema v2 起含
            # completion_budget/answer_truncated/h_max_token_idx）。消费方
            # agent_go diag.py 只读不算——熵/D_ledger 计算永不跨侧重写。
            records = diagnostics.read_session_hbe(key)
            since = _q("since", "")
            if since:
                records = [r for r in records
                           if str(r.get("ts", "")) >= since]
            if not records and not session_ledger.LEDGER.session_alive(key):
                self._respond_json({"error": {"type": "session_not_found"}}, 404)
                return True
            self._respond_json({
                "session_key": key,
                "count": len(records),
                "records": records,
            })
            return True

        if tail == "signals":
            # R17: 会话信号快照（SignalSnapshot 契约 v1，集成契约 §3.3 冻结版）。
            # 全字段 Optional fail-open；会话已知但无诊断记录 → 全 null 快照。
            records = diagnostics.read_session_metrics(key)
            hbe_records = diagnostics.read_session_hbe(key)
            if not records and not hbe_records:
                evicted = session_ledger.LEDGER.evicted_at(key)
                if evicted:
                    self._respond_json(
                        {"error": {"type": "session_evicted", "evicted_at": evicted}}, 410)
                    return True
                if not session_ledger.LEDGER.session_alive(key):
                    self._respond_json({"error": {"type": "session_not_found"}}, 404)
                    return True
            self._respond_json(
                diagnostics.build_session_signals(key, records, hbe_records))
            return True

        return False

    def _handle_backend_props_endpoint(self, which):
        """llama-server 原生 /props、/slots 只读反代（R16 附表透传）。

        后端不支持（rapid-mlx / cloud）→ 501 + {"supported": false}，
        agent_go fail-open（设计 D9）。LLAMA_BASE 形如 http://host:port/v1，
        原生端点挂在根路径。
        """
        if _ps.IS_CLOUD:
            self._respond_json(
                {"supported": False, "error": "cloud backend has no local slots/props"}, 501)
            return
        base = _ps.LLAMA_BASE.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        url = f"{base}/{which}"
        try:
            import urllib.request as _ur
            req = _ur.Request(url, method="GET")
            with _ur.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self._respond_json({"supported": True, "source": url, "data": data})
        except Exception as e:
            self._respond_json(
                {"supported": False, "error": str(e)[:200], "source": url}, 501)


lifecycle._get_system_memory = _get_system_memory


admin_server._log = log

proxy_logging._log = log

truncation._log = log
def main():
    port = int(os.environ.get("PORT", "4000"))
    host = os.environ.get("HOST", "127.0.0.1")
    log(f"=== Starting Anthropic proxy on http://{host}:{port} ===")
    log(f"Backend type: {BACKEND_TYPE}")
    log(f"Forwarding to: {LLAMA_BASE}")
    log(f"Model: {MODEL_NAME}")
    log(f"Concurrency: {PROXY_MAX_CONCURRENT}")
    log(f"Tool clearing: {'enabled (threshold=' + str(PROXY_CLEAR_THRESHOLD) + ', keep=' + str(PROXY_TOOL_KEEP) + ')' if PROXY_CLEAR_ENABLED else 'disabled (' + BACKEND_TYPE + ' backend)'}")
    log(f"Blocker tracker: {'enabled (threshold=' + str(PROXY_BLOCKER_THRESHOLD) + ' consecutive)' if PROXY_BLOCKER_ENABLED else 'disabled (' + BACKEND_TYPE + ' backend)'}")
    _trunc_info = f"strategy={PROXY_CTX_TRUNCATE_STRATEGY}"
    if PROXY_CTX_TRUNCATE_STRATEGY == "rounds":
        _trunc_info += f", rounds={PROXY_CTX_KEEP_ROUNDS}, budget={PROXY_CTX_TOKEN_BUDGET}"
    elif PROXY_CTX_TRUNCATE_STRATEGY == "fifo":
        _trunc_info += f", keep_messages={PROXY_CTX_KEEP_MESSAGES}"
    elif PROXY_CTX_TRUNCATE_STRATEGY == "smart":
        _trunc_info += f", budget_chars={PROXY_CHARS_EXPANSION}"
    else:
        _trunc_info += f", limit={PROXY_CTX_CHARS_LIMIT}"
    log(f"Context limit: {'enabled (' + _trunc_info + ')' if PROXY_CTX_LIMIT_ENABLED else 'disabled (' + BACKEND_TYPE + ' backend)'}")
    log(f"Backend timeout: {PROXY_BACKEND_TIMEOUT}s, output token limit: {PROXY_OUTPUT_TOKEN_LIMIT_RATIO}x max_tokens, max_tokens override: {PROXY_MAX_TOKENS_OVERRIDE}")
    log(f"Dynamic token ratio: chinese={PROXY_TOKEN_RATIO_CHINESE}, english={PROXY_TOKEN_RATIO_ENGLISH}, code={PROXY_TOKEN_RATIO_CODE}")
    log(f"Memory reject threshold: {PROXY_MEMORY_REJECT_THRESHOLD}%")
    # ctx_recall 能力配对自检（2026-10-29）：注入要 PD_ENABLED，代答要 MICRO_TURN_ENABLED。
    # 两者不一致时 `_inject_ctx_recall` 会按「不能应答就不广告」自动不注入——
    # 在启动日志里**明说**，避免运维以为召回能力在线却毫无症状地缺失。
    if bool(getattr(_ps, "PROXY_PD_ENABLED", True)) and not bool(
            getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False)):
        log("[WARN] ctx_recall 不注入：PROXY_PD_MICRO_TURN_ENABLED=false（代答未开）"
            "——模型将看不到 ctx_recall，折叠/清除过的历史内容无法召回；"
            "需要该能力请置 true 并 reload（该旗标在 _RELOAD_SPEC 内，SIGHUP 热生效，无需重启代理）",
            level="WARN")
    else:
        log(f"ctx_recall: {'injected (micro-turn on)' if bool(getattr(_ps, 'PROXY_PD_MICRO_TURN_ENABLED', False)) else 'disabled'}")
    log(f"Dynamic max_tokens: {'enabled' if PROXY_DYNAMIC_MAX_TOKENS_ENABLED else 'disabled'}")
    log(f"Dynamic concurrency: {'enabled' if PROXY_DYNAMIC_CONCURRENT_ENABLED else 'disabled'} (min={PROXY_DYNAMIC_CONCURRENT_MIN}, max={PROXY_DYNAMIC_CONCURRENT_MAX})")
    log(f"Failure snapshots: {'enabled' if PROXY_SNAPSHOT_ENABLED else 'disabled'}")
    if IS_CLOUD:
        log(f"Cloud API mode — no local backend required")

    # 配置启动校验（配置统一阶段一：仅警告，不退出）
    config_errors = proxy_config.validate_startup(
        env=os.environ,
        active_conf_path=getattr(_ps, "RELOAD_CONFIG_PATH", "configs/active.conf"),
        backend_type="cloud" if IS_CLOUD else "local",
        strict=False,
    )
    if config_errors:
        for err in config_errors:
            log(f"[CONFIG WARNING] {err}")

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True

    ReusableThreadingHTTPServer((host, port), Handler).serve_forever()

if __name__ == "__main__":
    main()
