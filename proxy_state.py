#!/usr/bin/env python3
"""
proxy_state.py — single source of truth for all configuration constants,
mutable shared state, thread-local contexts, and config helper functions.

All PROXY_* / LLAMA_* constants, IS_CLOUD, MODEL_NAME, MODEL_ALIASES,
shared mutable dicts, thread-locals, and the _RELOAD_SPEC live here.
anthropic_proxy.py and proxy_config.py both import from this module.
"""

import collections
import os
import re
import subprocess
import threading
import time

import model_registry

# 配置统一阶段一：默认值唯一权威是 proxy_config.CONFIG_REGISTRY。
# proxy_config 对共享状态采用惰性 __getattr__ 转发，此处 import 不会形成循环依赖。
from proxy_config import get_default

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _run(cmd, timeout=3):
    """Run a shell command and return stripped stdout, or empty string on error."""
    try:
        return subprocess.check_output(cmd, shell=True, text=True, timeout=timeout).strip()
    except Exception:
        return ""


def _get_system_memory():
    """Return macOS system memory stats used by routing and status page.

    Uses `memory_pressure` (macOS native) instead of `vm_stat` for a more
    accurate system-wide memory pressure reading. The "free percentage" from
    memory_pressure accounts for page cache, purgeable pages, and compressor
    — not just wired+active pages — giving a better signal for Metal OOM risk.

    Keys: total_gb, used_gb, available_gb, used_pct (string like "85.3").
    """
    out = _run("memory_pressure")
    data = {}
    for line in out.splitlines():
        if "System-wide memory free percentage:" in line:
            free_pct = float(line.split(":")[1].strip().rstrip("%"))
            used_pct = 100.0 - free_pct
            total = 48.0
            data["total_gb"] = total
            data["used_gb"] = round(total * used_pct / 100, 1)
            data["available_gb"] = round(total * free_pct / 100, 1)
            data["used_pct"] = f"{used_pct:.1f}"
            return data
    data["total_gb"] = 48.0
    data["used_gb"] = 0.0
    data["available_gb"] = 48.0
    data["used_pct"] = "0.0"
    return data

# ---------------------------------------------------------------------------
# Backend routing
# ---------------------------------------------------------------------------
LLAMA_BASE = os.environ.get("LLAMA_BASE_URL", "http://127.0.0.1:8081/v1")
LLAMA_API_KEY = os.environ.get("LLAMA_API_KEY", "sk-1234")
# Backend type: "local" (llama-server/rapid-mlx) or "cloud" (DeepSeek/OpenAI)
BACKEND_TYPE = os.environ.get("BACKEND_TYPE", "")
if not BACKEND_TYPE:
    # Auto-detect from URL
    if "deepseek" in LLAMA_BASE.lower() or "openai" in LLAMA_BASE.lower() or "api." in LLAMA_BASE.lower():
        BACKEND_TYPE = "cloud"
    else:
        BACKEND_TYPE = "local"
IS_CLOUD = BACKEND_TYPE == "cloud"

from backend_strategy import BackendStrategy
_strategy = BackendStrategy.create(IS_CLOUD)

# ---------------------------------------------------------------------------
# Concurrency control: backend-aware request serialization
# ---------------------------------------------------------------------------

# Config default resolution: reads canonical defaults from proxy_config
# 注：保留用于向后兼容；新代码请直接使用顶部导入的 get_default()。
def _default(env_key, cloud_val, local_val):
    """Return the canonical default for env_key, falling back to hardcoded.
    Uses backend_strategy for IS_CLOUD-dependent defaults."""
    try:
        from proxy_config import resolve_default
        resolved = resolve_default(env_key, IS_CLOUD)
        if resolved is not None:
            return str(resolved)
    except (ImportError, Exception):
        pass
    return str(_strategy.get_default(env_key, local_val if not IS_CLOUD else cloud_val))

PROXY_MAX_CONCURRENT = int(os.environ.get("PROXY_MAX_CONCURRENT", _default("PROXY_MAX_CONCURRENT", "4", "1")))
_llama_lock = threading.Semaphore(PROXY_MAX_CONCURRENT)

# 2026-12-05: 并发闸门重建的**唯一入口**。
# 背景：`_llama_lock` 经 `from proxy_state import *` 被复制到消费模块的命名
# 空间（anthropic_proxy 等），因此在 proxy_state 里换新对象并不会更新那些
# 副本。此前 SIGHUP reload（reload_config）手动同步了两处，而
# admin_server._adjust_concurrency 只改了 proxy_state 一处 → 动态并发调整
# 对真实闸门**不生效**（metrics 却会显示新值 = 谎报）。
# 现在统一走 rebuild_llama_lock()：换新对象 + 刷新全部已登记副本。
_LLAMA_LOCK_CONSUMERS = []


def register_llama_lock_consumer(module):
    """登记持有 `_llama_lock` 副本的模块（`from proxy_state import *` 语义）。

    登记后 proxy_state.rebuild_llama_lock() 会同步刷新该模块的副本，
    使并发闸门热调整在所有消费点一致生效。
    """
    if module is None:
        return False
    for m in _LLAMA_LOCK_CONSUMERS:
        if m is module:
            return False
    _LLAMA_LOCK_CONSUMERS.append(module)
    return True


def rebuild_llama_lock(new_max, extra_targets=()):
    """重建本地并发闸门并刷新所有消费副本，返回新的 Semaphore。

    同步两处名字：`PROXY_MAX_CONCURRENT`（上限值，供 metrics/队列 worker 数
    读取）与 `_llama_lock`（真实闸门对象）。缺一不可 —— 上限值与真实对象
    不一致会造成"metrics 显示 2、实际闸门仍是 1"的谎报。

    Args:
        new_max: 新的并发上限（<=0 视为非法，忽略并返回当前对象）。
        extra_targets: 额外需要同步的模块（如 reload_config 的 target_module）。
    """
    global _llama_lock, PROXY_MAX_CONCURRENT
    try:
        new_max = int(new_max)
    except (TypeError, ValueError):
        return _llama_lock
    if new_max <= 0:
        return _llama_lock
    if new_max == PROXY_MAX_CONCURRENT:
        # 尺寸未变 → 保持原闸门对象（重建会打断在途等待者，且无收益）
        return _llama_lock
    PROXY_MAX_CONCURRENT = new_max
    _llama_lock = threading.Semaphore(new_max)
    for mod in list(_LLAMA_LOCK_CONSUMERS) + list(extra_targets or ()):
        try:
            setattr(mod, "_llama_lock", _llama_lock)
        except Exception:
            pass
        try:
            setattr(mod, "PROXY_MAX_CONCURRENT", new_max)
        except Exception:
            pass
    return _llama_lock

MODEL_NAME = os.environ.get("MODEL_NAME", _default("MODEL_NAME", "deepseek-v4-pro", "unsloth/Qwen3.6-35B-A3B-UD-MLX-4bit"))

# ---------------------------------------------------------------------------
# Tool-result clearing: proxy-side context management
# ---------------------------------------------------------------------------
PROXY_CLEAR_ENABLED = os.environ.get("PROXY_CLEAR_ENABLED", _default("PROXY_CLEAR_ENABLED", "false", "true")).lower() in ("1", "true", "yes")
PROXY_CLEAR_THRESHOLD = int(os.environ.get("PROXY_CLEAR_THRESHOLD", _default("PROXY_CLEAR_THRESHOLD", "30000", "15000")))
PROXY_TOOL_KEEP = int(os.environ.get("PROXY_TOOL_KEEP", _default("PROXY_TOOL_KEEP", "10", "2")))

# ---------------------------------------------------------------------------
# Frozen Zone
# ---------------------------------------------------------------------------
PROXY_FROZEN_HEAD = int(os.environ.get("PROXY_FROZEN_HEAD", _default("PROXY_FROZEN_HEAD", "0", "12")))

# ---------------------------------------------------------------------------
# Tail-first clearing
# ---------------------------------------------------------------------------
PROXY_CLEAR_TAIL_FIRST = os.environ.get("PROXY_CLEAR_TAIL_FIRST", "true").lower() in ("1", "true", "yes")

# ---------------------------------------------------------------------------
# Cache Aligner (Phase 1)
# ---------------------------------------------------------------------------
PROXY_CACHE_ALIGN_ENABLED = os.environ.get("PROXY_CACHE_ALIGN_ENABLED", _default("PROXY_CACHE_ALIGN_ENABLED", "false", "true")).lower() in ("1", "true", "yes")
PROXY_CACHE_ALIGN_HEAD = int(os.environ.get("PROXY_CACHE_ALIGN_HEAD", "4"))

# Per-session last messages for computing common_prefix_ratio.
_SESSION_LAST_MESSAGES = {}
_LOOP_SESSION_STATE = {}
# L-85②: 会话级注入预算计数（跨 blocker/session_loop/loop 各注入口累计；
# 旋钮 PROXY_LOOP_INJECT_BUDGET，0=不限=现行为）
_INJECT_BUDGET_STATE = {}

# Shared state for session tracking, dedup, and dynamic concurrency.
# Read-modify-write sequences on these dicts must acquire _state_lock.
_SESSION_REQUEST_COUNT = {}

# DEF-104: Per-session tool frequency counter for auto-promote.
# Maps session_id → {tool_name: count}. Updated by _filter_tools after each request.
_SESSION_TOOL_FREQ: dict[str, dict[str, int]] = {}

# ctx_recall 自闭环 auto-recall：会话 → {"count": 注入次数, "targets": {目标: 锚点}}。
# 有界：写入方（pipeline.AutoRecallStage）超 _AUTO_RECALL_STATE_MAX 会话时 FIFO 驱逐。
_AUTO_RECALL_STATE: dict[str, dict] = {}
_AUTO_RECALL_STATE_MAX = 128

# ADR-013 T1 admin 注入队列（admin-inject-primitive-design-20260909 §3.5）：
# 会话 → 待注入块列表 [{"tag", "text", "queued_at"}...]。治理模式同
# _AUTO_RECALL_STATE：会话数超 _ADMIN_INJECT_MAX_SESSIONS 时入队方 FIFO
# 驱逐最老；单会话队列达 _ADMIN_INJECT_PER_SESSION_MAX 入队方拒绝（429）。
# 内存态不持久化——代理重启队列静默清空（T0 契约已声明）。
_ADMIN_INJECT_QUEUE: dict[str, list] = {}
_ADMIN_INJECT_LOCK = threading.Lock()
_ADMIN_INJECT_MAX_SESSIONS = 128
_ADMIN_INJECT_PER_SESSION_MAX = 8

# ---------------------------------------------------------------------------
# Semantic content compression (Phase 2)
# ---------------------------------------------------------------------------
PROXY_COMPRESS_ENABLED = os.environ.get("PROXY_COMPRESS_ENABLED", _default("PROXY_COMPRESS_ENABLED", "false", "true")).lower() in ("1", "true", "yes")
PROXY_COMPRESS_THRESHOLD = int(os.environ.get("PROXY_COMPRESS_THRESHOLD", "4096"))
PROXY_COMPRESS_MODE = os.environ.get("PROXY_COMPRESS_MODE", "semantic")
# §3.2 可再生分档(skill-L4 借鉴, 2026-09-01): Read 类结果绕过 BM25 keep
# 直接降为再生命令指针; 同路径第二次丢弃自动保留原文(防重读死循环)
PROXY_TRUNCATE_REPLAYABLE_DROP = os.environ.get(
    "PROXY_TRUNCATE_REPLAYABLE_DROP", get_default("PROXY_TRUNCATE_REPLAYABLE_DROP")).lower() in ("1", "true", "yes")
# 同路径丢弃计数(进程内, dup 守卫状态)
_REPLAYABLE_DROP_COUNT = {}
# §3.5 前缀破碎计数(2026-09-01): fifo/紧急截断每发生一次, 该会话前缀
# 即整体失效(全量冷 prefill)——计数让 85-102s 冷峰在指标上可见
_PREFIX_BREAK_COUNT = {}
PROXY_SCRUB_ANSI = os.environ.get("PROXY_SCRUB_ANSI", "true").lower() in ("1", "true", "yes")
PROXY_SIEVE_JSON_MAX_ITEMS = int(os.environ.get("PROXY_SIEVE_JSON_MAX_ITEMS", "10"))
PROXY_SIEVE_JSON_MAX_STR_LEN = int(os.environ.get("PROXY_SIEVE_JSON_MAX_STR_LEN", "200"))
PROXY_SIEVE_JSON_MAX_DEPTH = int(os.environ.get("PROXY_SIEVE_JSON_MAX_DEPTH", "4"))
PROXY_LOG_DEDUPE = os.environ.get("PROXY_LOG_DEDUPE", "true").lower() in ("1", "true", "yes")
PROXY_DEDUPE_SCALARS = os.environ.get("PROXY_DEDUPE_SCALARS", "false").lower() in ("1", "true", "yes")
PROXY_COMPRESS_AUDIT = os.environ.get("PROXY_COMPRESS_AUDIT", "true").lower() in ("1", "true", "yes")
PROXY_COMPRESSION_PROFILE = os.environ.get("PROXY_COMPRESSION_PROFILE", "balanced")

# TS-1: BM25 relevance-driven compression (W3 d3-d5)
PROXY_BM25_ENABLED = os.environ.get("PROXY_BM25_ENABLED", _default("PROXY_BM25_ENABLED", "false", "true")).lower() in ("1", "true", "yes")
PROXY_BM25_K1 = float(os.environ.get("PROXY_BM25_K1", "1.5"))
PROXY_BM25_B = float(os.environ.get("PROXY_BM25_B", "0.75"))
PROXY_BM25_KEEP_THRESHOLD = float(os.environ.get("PROXY_BM25_KEEP_THRESHOLD", "3.5"))
# TS-4 (2026-08-18 日志分析): 全史 bm25_scores 中位数 0.00/p90 0.18,旧默认 0.5
# 使几乎所有 tool_result 落入 drop 分支被 30% 截断;降至 0.1 收窄误伤面
# (drop 分支同时已改为类型感知结构化压缩,见 content_compressor._structured_compress)。
PROXY_BM25_DROP_THRESHOLD = float(os.environ.get("PROXY_BM25_DROP_THRESHOLD", "0.1"))
# TS-4: BM25 drop 分支结构化压缩后的封顶比例 (相对原文长度)。
PROXY_BM25_DROP_TARGET_RATIO = float(os.environ.get("PROXY_BM25_DROP_TARGET_RATIO", "0.45"))
PROXY_BM25_MIN_PREFIX = int(os.environ.get("PROXY_BM25_MIN_PREFIX", "4"))
PROXY_BM25_IDF_LRU_MAX = int(os.environ.get("PROXY_BM25_IDF_LRU_MAX", "10000"))

CONTENT_TOOLS_FALLBACK_ENABLED = os.environ.get("PROXY_CONTENT_TOOLS_FALLBACK", "true").lower() in ("1", "true", "yes")

# ---------------------------------------------------------------------------
# Context-limit truncation
# ---------------------------------------------------------------------------
PROXY_CTX_LIMIT_ENABLED = os.environ.get("PROXY_CTX_LIMIT_ENABLED", _default("PROXY_CTX_LIMIT_ENABLED", "false", "true")).lower() in ("1", "true", "yes")
PROXY_CTX_CHARS_LIMIT = int(os.environ.get("PROXY_CTX_CHARS_LIMIT", _default("PROXY_CTX_CHARS_LIMIT", "500000", "180000")))
PROXY_CTX_KEEP_HEAD = int(os.environ.get("PROXY_CTX_KEEP_HEAD", "2"))
PROXY_CTX_KEEP_TAIL = int(os.environ.get("PROXY_CTX_KEEP_TAIL", "4"))
PROXY_CTX_TRUNCATE_STRATEGY = os.environ.get("PROXY_CTX_TRUNCATE_STRATEGY", "char")
PROXY_CTX_KEEP_ROUNDS = int(os.environ.get("PROXY_CTX_KEEP_ROUNDS", "10"))
PROXY_CTX_KEEP_MESSAGES = int(os.environ.get("PROXY_CTX_KEEP_MESSAGES", "40"))
PROXY_CTX_TOKEN_BUDGET = int(os.environ.get("PROXY_CTX_TOKEN_BUDGET", "30000"))
PROXY_CTX_TOKEN_RATIO = float(os.environ.get("PROXY_CTX_TOKEN_RATIO", "2.0"))

# ---------------------------------------------------------------------------
# Unified char-based lifecycle stage thresholds
# ---------------------------------------------------------------------------
PROXY_CHARS_GROWTH = int(os.environ.get("PROXY_CHARS_GROWTH", get_default("PROXY_CHARS_GROWTH")))
PROXY_CHARS_EXPANSION = int(os.environ.get("PROXY_CHARS_EXPANSION", get_default("PROXY_CHARS_EXPANSION")))
PROXY_CHARS_SATURATION = int(os.environ.get("PROXY_CHARS_SATURATION", get_default("PROXY_CHARS_SATURATION")))
PROXY_CHARS_OOM_DANGER = int(os.environ.get("PROXY_CHARS_OOM_DANGER", get_default("PROXY_CHARS_OOM_DANGER")))

# ---------------------------------------------------------------------------
# Output token control
# ---------------------------------------------------------------------------
PROXY_MAX_TOKENS_OVERRIDE = int(os.environ.get("PROXY_MAX_TOKENS_OVERRIDE", "0"))
PROXY_OUTPUT_TOKEN_LIMIT_RATIO = float(os.environ.get("PROXY_OUTPUT_TOKEN_LIMIT_RATIO", "2.0"))
PROXY_BACKEND_TIMEOUT = int(os.environ.get("PROXY_BACKEND_TIMEOUT", "600"))
# 2026-08-27: 主动超时余量——非流式请求在"客户端超时−余量"处主动返回 504,
# 保证错误送达客户端(而非 CRITICAL: failed to send error)。取客户端
# X-Stainless-Timeout 头,缺省(非 stainless 客户端)时退回 PROXY_BACKEND_TIMEOUT。
PROXY_TIMEOUT_MARGIN_S = int(os.environ.get("PROXY_TIMEOUT_MARGIN_S", "30"))
# 2026-08-27: 流式 chunk 空闲看门狗——首 token 后若无 chunk 超过该秒数即中止
# 中继并取消后端在途生成(prefill/首 token 不受限,仅限流中 stall)。
PROXY_STREAM_IDLE_TIMEOUT_S = int(os.environ.get("PROXY_STREAM_IDLE_TIMEOUT_S", "30"))
# 2026-08-29 #51-B1: 大 payload 流式请求预发 SSE 头 + 冷 prefill 期间心跳注释行。
PROXY_SSE_HEARTBEAT_BYTES = int(os.environ.get("PROXY_SSE_HEARTBEAT_BYTES", "100000"))
PROXY_SSE_HEARTBEAT_S = float(os.environ.get("PROXY_SSE_HEARTBEAT_S", "15"))


class StreamIdleTimeout(Exception):
    """流式后端 chunk 空闲超时(首 token 后无 chunk 超过 PROXY_STREAM_IDLE_TIMEOUT_S)。

    由 _timed_stream_lines 抛出,BackendDispatcher 捕获后中止中继并关闭到后端的
    连接以取消在途生成(防流中 stall 拖满后端唯一 sequence)。
    """

# DEF-001: hard ceiling for total payload size.
# Cloud backends (DeepSeek/OpenAI) support 1M+ tokens, so pre_truncate is
# effectively disabled (10M chars threshold). Local backends cap at 200K
# to prevent Metal OOM.
_default_oom = get_default("PROXY_OOM_SAFE_CHARS")
# Treat empty string like unset (manage.sh may pass PROXY_OOM_SAFE_CHARS=""
# when neither PROXY_OOM_SAFE_CHARS nor PROXY_PRE_TRUNCATE_CHARS is defined).
# `int("")` raises ValueError, so use `or` to fall through to the default.
PROXY_OOM_SAFE_CHARS = int(
    os.environ.get("PROXY_OOM_SAFE_CHARS")
    or os.environ.get("PROXY_PRE_TRUNCATE_CHARS")
    or _default_oom
)
PROXY_PRE_TRUNCATE_CHARS = PROXY_OOM_SAFE_CHARS  # Legacy alias

# P0: Hard limit on request body size
PROXY_MAX_REQUEST_BYTES = int(os.environ.get("PROXY_MAX_REQUEST_BYTES", str(500 * 1024)))
# Cloud path can accept larger payloads because cloud providers (DeepSeek/OpenAI)
# handle their own OOM scheduling; this avoids rejecting requests that SmartRouter
# would otherwise route to cloud.
PROXY_CLOUD_MAX_REQUEST_BYTES = int(os.environ.get("PROXY_CLOUD_MAX_REQUEST_BYTES", str(2 * 1024 * 1024)))

# DEF-005: estimated prompt token limit
PROXY_OOM_SAFE_TOKENS = int(os.environ.get("PROXY_OOM_SAFE_TOKENS", "60000"))

# DEF-001 retry
PROXY_RETRY_AFTER_SECONDS = int(os.environ.get("PROXY_RETRY_AFTER_SECONDS", "30"))

# ---------------------------------------------------------------------------
# Phase 3: dynamic token estimation by content type
# ---------------------------------------------------------------------------
PROXY_TOKEN_RATIO_CHINESE = float(os.environ.get("PROXY_TOKEN_RATIO_CHINESE", "1.5"))
PROXY_TOKEN_RATIO_ENGLISH = float(os.environ.get("PROXY_TOKEN_RATIO_ENGLISH", "4.0"))
PROXY_TOKEN_RATIO_CODE = float(os.environ.get("PROXY_TOKEN_RATIO_CODE", "3.0"))

# ---------------------------------------------------------------------------
# Phase 3: memory pressure active rejection
# ---------------------------------------------------------------------------
PROXY_MEMORY_REJECT_THRESHOLD = float(os.environ.get(
    "PROXY_MEMORY_REJECT_THRESHOLD", get_default("PROXY_MEMORY_REJECT_THRESHOLD")))

# ---------------------------------------------------------------------------
# Phase 3: dynamic max_tokens
# ---------------------------------------------------------------------------
PROXY_DYNAMIC_MAX_TOKENS_ENABLED = os.environ.get(
    "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", "true" if not IS_CLOUD else "false").lower() in ("1", "true", "yes")
PROXY_DYNAMIC_MAX_TOKENS_INIT = int(os.environ.get("PROXY_DYNAMIC_MAX_TOKENS_INIT", "4096"))
PROXY_DYNAMIC_MAX_TOKENS_GROWTH = int(os.environ.get("PROXY_DYNAMIC_MAX_TOKENS_GROWTH", "4096"))
PROXY_DYNAMIC_MAX_TOKENS_SATURATION = int(os.environ.get("PROXY_DYNAMIC_MAX_TOKENS_SATURATION", "2048"))
PROXY_DYNAMIC_MAX_TOKENS_OOM = int(os.environ.get("PROXY_DYNAMIC_MAX_TOKENS_OOM", "4096"))
PROXY_DYNAMIC_MAX_TOKENS_RAPID_MLX_RATIO = float(os.environ.get(
    "PROXY_DYNAMIC_MAX_TOKENS_RAPID_MLX_RATIO", "0.8"))
# L-73(2026-10-07) 截断事故修复(与上面两个开关配套):
#   1) FLOOR: 饱和期上限被压到 8192 时, Write 大文件的参数载荷在 23813 字符处
#      被切断, 代理再"修复"JSON 即让客户端把残缺文件当成功写入。下限兜底确保
#      单次工具调用的输出预算够放完载荷。
#   2) WRITE_NO_REDUCE: 含写文件工具的轮次干脆不降压(载荷长度不可预知)。
PROXY_DYNAMIC_MAX_TOKENS_FLOOR = int(os.environ.get(
    "PROXY_DYNAMIC_MAX_TOKENS_FLOOR", get_default("PROXY_DYNAMIC_MAX_TOKENS_FLOOR")))
PROXY_DYNAMIC_MAX_TOKENS_WRITE_NO_REDUCE = os.environ.get(
    "PROXY_DYNAMIC_MAX_TOKENS_WRITE_NO_REDUCE",
    get_default("PROXY_DYNAMIC_MAX_TOKENS_WRITE_NO_REDUCE")).lower() in ("1", "true", "yes")
# 触顶截断的工具调用: 阻止执行(丢弃 + 可见错误 + stop_reason=max_tokens)而非
# 静默补齐 JSON。等同于失败标记, 由客户端重试。
PROXY_BLOCK_CUT_TOOL_CALLS = os.environ.get(
    "PROXY_BLOCK_CUT_TOOL_CALLS",
    get_default("PROXY_BLOCK_CUT_TOOL_CALLS")).lower() in ("1", "true", "yes")

# ---------------------------------------------------------------------------
# Phase 3: request failure snapshots
# ---------------------------------------------------------------------------
PROXY_SNAPSHOT_ENABLED = os.environ.get("PROXY_SNAPSHOT_ENABLED", "true").lower() in ("1", "true", "yes")
PROXY_SNAPSHOT_MAX_FILES = int(os.environ.get("PROXY_SNAPSHOT_MAX_FILES", "50"))

# ---------------------------------------------------------------------------
# Phase 3: dynamic concurrency control
# ---------------------------------------------------------------------------
PROXY_DYNAMIC_CONCURRENT_ENABLED = os.environ.get(
    "PROXY_DYNAMIC_CONCURRENT_ENABLED", get_default("PROXY_DYNAMIC_CONCURRENT_ENABLED")).lower() in ("1", "true", "yes")
PROXY_DYNAMIC_CONCURRENT_MIN = int(os.environ.get("PROXY_DYNAMIC_CONCURRENT_MIN", "1"))
PROXY_DYNAMIC_CONCURRENT_MAX = int(os.environ.get(
    "PROXY_DYNAMIC_CONCURRENT_MAX", get_default("PROXY_DYNAMIC_CONCURRENT_MAX")))
PROXY_DYNAMIC_CONCURRENT_LATENCY_P95_MS = float(os.environ.get(
    "PROXY_DYNAMIC_CONCURRENT_LATENCY_P95_MS", "30000"))
PROXY_DYNAMIC_CONCURRENT_ERROR_RATE = float(os.environ.get(
    "PROXY_DYNAMIC_CONCURRENT_ERROR_RATE", "0.2"))

# ---------------------------------------------------------------------------
# 请求优先级队列（Phase 1：默认关闭，叠加在 _llama_lock 之上，不替代它）
# ---------------------------------------------------------------------------
PROXY_QUEUE_ENABLED = os.environ.get(
    "PROXY_QUEUE_ENABLED", get_default("PROXY_QUEUE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_QUEUE_TIMEOUT_SECONDS = int(os.environ.get(
    "PROXY_QUEUE_TIMEOUT_SECONDS", get_default("PROXY_QUEUE_TIMEOUT_SECONDS")))
PROXY_QUEUE_LARGE_THRESHOLD_CHARS = int(os.environ.get(
    "PROXY_QUEUE_LARGE_THRESHOLD_CHARS", get_default("PROXY_QUEUE_LARGE_THRESHOLD_CHARS")))
PROXY_QUEUE_HUGE_THRESHOLD_CHARS = int(os.environ.get(
    "PROXY_QUEUE_HUGE_THRESHOLD_CHARS", get_default("PROXY_QUEUE_HUGE_THRESHOLD_CHARS")))
PROXY_QUEUE_HUGE_ACTION = os.environ.get(
    "PROXY_QUEUE_HUGE_ACTION", get_default("PROXY_QUEUE_HUGE_ACTION"))

# ---------------------------------------------------------------------------
# Loop detection
# ---------------------------------------------------------------------------
PROXY_LOOP_THRESHOLD = int(os.environ.get("PROXY_LOOP_THRESHOLD", "3"))
PROXY_LOOP_LEVEL2 = int(os.environ.get("PROXY_LOOP_LEVEL2", str(PROXY_LOOP_THRESHOLD * 2)))
PROXY_LOOP_LEVEL3 = int(os.environ.get("PROXY_LOOP_LEVEL3", str(PROXY_LOOP_THRESHOLD * 3)))

# Text output loop detection
PROXY_TEXT_LOOP_ENABLED = os.environ.get("PROXY_TEXT_LOOP_ENABLED", "true").lower() in ("true", "1", "yes")
PROXY_TEXT_LOOP_THRESHOLD = int(os.environ.get("PROXY_TEXT_LOOP_THRESHOLD", "3"))
PROXY_TEXT_LOOP_MIN_CHARS = int(os.environ.get("PROXY_TEXT_LOOP_MIN_CHARS", "100"))
PROXY_TEXT_LOOP_SIMILARITY = float(os.environ.get("PROXY_TEXT_LOOP_SIMILARITY", "0.85"))

# DEF-109: Context-size-based loop tiers
PROXY_LOOP_CHARS_LONG = int(os.environ.get("PROXY_LOOP_CHARS_LONG", "50000"))
PROXY_LOOP_CHARS_VERY_LONG = int(os.environ.get("PROXY_LOOP_CHARS_VERY_LONG", "100000"))

# Phase 4 (建议4): Session-tier dynamic loop thresholds
PROXY_LOOP_SESSION_SHORT_BOUND = int(os.environ.get("PROXY_LOOP_SESSION_SHORT_BOUND", "10"))
PROXY_LOOP_SESSION_LONG_BOUND = int(os.environ.get("PROXY_LOOP_SESSION_LONG_BOUND", "25"))
PROXY_LOOP_THRESHOLD_LONG = int(os.environ.get("PROXY_LOOP_THRESHOLD_LONG", "4"))
PROXY_LOOP_THRESHOLD_VERY_LONG = int(os.environ.get("PROXY_LOOP_THRESHOLD_VERY_LONG", "5"))
PROXY_TEXT_LOOP_THRESHOLD_LONG = int(os.environ.get("PROXY_TEXT_LOOP_THRESHOLD_LONG", "4"))
PROXY_TEXT_LOOP_THRESHOLD_VERY_LONG = int(os.environ.get("PROXY_TEXT_LOOP_THRESHOLD_VERY_LONG", "5"))
PROXY_BLOCKER_THRESHOLD_LONG = int(os.environ.get("PROXY_BLOCKER_THRESHOLD_LONG", "3"))
PROXY_BLOCKER_THRESHOLD_VERY_LONG = int(os.environ.get("PROXY_BLOCKER_THRESHOLD_VERY_LONG", "3"))

# P0(ii) ctx_recall 复发-交错计数（2026-09-30，L-61 出典）
# 精确重复计数（consecutive，key=tool:args）对 ctx_recall 失效：模型换关键词
# 重试 ⇒ key 不同；交错的其它工具调用又会把早前失败挤出 15 条尾部窗 ⇒
# "检索空转"完全不计（081154 实测 38 次调用零触发）。此组按**结局**
# （命中/未命中/回退）数 ctx_recall 自身连败，交错的其它工具不打断。
PROXY_CTX_RECALL_STREAK_ENABLED = os.environ.get(
    "PROXY_CTX_RECALL_STREAK_ENABLED",
    get_default("PROXY_CTX_RECALL_STREAK_ENABLED")).lower() in ("1", "true", "yes")
PROXY_CTX_RECALL_STREAK_THRESHOLD = int(os.environ.get(
    "PROXY_CTX_RECALL_STREAK_THRESHOLD",
    get_default("PROXY_CTX_RECALL_STREAK_THRESHOLD")))
PROXY_CTX_RECALL_STREAK_STALE_TURNS = int(os.environ.get(
    "PROXY_CTX_RECALL_STREAK_STALE_TURNS",
    get_default("PROXY_CTX_RECALL_STREAK_STALE_TURNS")))

# Session continuation
# 2026-11-04: 代理侧会话缓存的 TTL / 容量退出（消费方 session_cache.py）
PROXY_SESSION_CACHE_TTL_S = int(os.environ.get(
    "PROXY_SESSION_CACHE_TTL_S", get_default("PROXY_SESSION_CACHE_TTL_S")))
PROXY_SESSION_CACHE_MAX_ENTRIES = int(os.environ.get(
    "PROXY_SESSION_CACHE_MAX_ENTRIES", get_default("PROXY_SESSION_CACHE_MAX_ENTRIES")))
PROXY_SESSION_CACHE_MAX_CHARS = int(os.environ.get(
    "PROXY_SESSION_CACHE_MAX_CHARS", get_default("PROXY_SESSION_CACHE_MAX_CHARS")))

PROXY_SESSION_CONTINUATION_ENABLED = os.environ.get(
    "PROXY_SESSION_CONTINUATION_ENABLED", "true").lower() in ("1", "true", "yes")
PROXY_SESSION_CONTINUATION_MIN_REQUESTS = int(os.environ.get(
    "PROXY_SESSION_CONTINUATION_MIN_REQUESTS", "2"))

# Dedup
PROXY_DEDUP_WINDOW = int(os.environ.get("PROXY_DEDUP_WINDOW", "2"))
_DEDUP_CACHE = {}

# Phase 3: sliding windows for dynamic concurrency control
_LATENCY_WINDOW = collections.deque(maxlen=50)
_ERROR_WINDOW = collections.deque(maxlen=50)
# Phase 3+ (建议3): per-backend latency deques — segmented p95 by route_target
_LATENCY_BY_TARGET = {}  # {'local': deque(maxlen=100), 'cloud': deque(maxlen=100)}

# Phase 3: metrics schema v1 fixed field set
_METRICS_V1_FIELDS = {
    "schema_version", "ts", "session_id", "input_msgs", "input_chars",
    "input_tools", "output_chars", "duration_ms", "status", "error_type",
    "error", "pipeline", "quality_flags", "compression_ratio", "token_ratio",
    "est_input_tokens", "est_output_tokens", "memory_rejected", "used_pct",
    "max_tokens_original", "max_tokens_dynamic", "snapshot_written",
    "dynamic_concurrent", "tools",
    "trace_id", "root_span_id", "span_count", "spans",
}

# ---------------------------------------------------------------------------
# Re-read prevention
# ---------------------------------------------------------------------------
PROXY_REREAD_PREVIEW_CHARS = int(os.environ.get("PROXY_REREAD_PREVIEW_CHARS", "200"))

# ---------------------------------------------------------------------------
# Blocker detection
# ---------------------------------------------------------------------------
PROXY_BLOCKER_ENABLED = os.environ.get("PROXY_BLOCKER_ENABLED", "true" if not IS_CLOUD else "false").lower() in ("1", "true", "yes")
PROXY_BLOCKER_THRESHOLD = int(os.environ.get("PROXY_BLOCKER_THRESHOLD", "2"))
# L-85②: 会话级注入预算（每会话累计注入口上限；0=不限=现行为。耗尽后
# blocker/session_loop/loop 各注入口对该会话停注，观测面（M2/塌陷）接手）
PROXY_LOOP_INJECT_BUDGET = int(os.environ.get("PROXY_LOOP_INJECT_BUDGET", "0"))

_BLOCKER_ERROR_MARKERS = (
    ("wasted",            ["该文件自上次读取后未发生变化", "wasted call"]),
    ("file_not_found",    ["文件不存在", "file does not exist", "no such file"]),
    ("input_validation",  ["工具调用参数错误", "inputvalidationerror"]),
)

# ---------------------------------------------------------------------------
# Dynamic tool definition filtering
# ---------------------------------------------------------------------------
PROXY_TOOL_FILTER_ENABLED = os.environ.get("PROXY_TOOL_FILTER_ENABLED", "true" if not IS_CLOUD else "false").lower() in ("1", "true", "yes")
PROXY_TOOL_FILTER_MAX = int(os.environ.get("PROXY_TOOL_FILTER_MAX", "20"))
PROXY_TOOL_FILTER_RECENT = int(os.environ.get("PROXY_TOOL_FILTER_RECENT", "5"))
PROXY_TOOL_AUTO_PROMOTE_THRESHOLD = int(os.environ.get("PROXY_TOOL_AUTO_PROMOTE_THRESHOLD", "3"))
# DEF-313 P1: per-session tool set freeze (tools block is the prefix head on Qwen)
PROXY_TOOLS_STABLE_SESSION = os.environ.get(
    "PROXY_TOOLS_STABLE_SESSION", get_default("PROXY_TOOLS_STABLE_SESSION")).lower() in ("1", "true", "yes")
TOOL_ALWAYS_KEEP = (
    "Read", "Write", "Edit", "Bash", "Glob", "Grep",
    "LS", "Task", "WebFetch", "WebSearch",
    "TodoRead", "TodoWrite",
    "Skill", "Agent", "NotebookEdit",
    "EnterPlanMode", "ExitPlanMode",
    "AskUserQuestion",
    "mcp__searxng__search",
    "mcp__serper__google_search",
    "mcp__wechat-search__search_wechat",
)

# ---------------------------------------------------------------------------
# Keyword index (BM25 MVP)
# ---------------------------------------------------------------------------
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
# LLM compression cache (used by truncation module)
_summary_cache = {}
_summary_cache_lock = threading.Lock()
_SUMMARY_CACHE_MAX_SESSIONS = 10
_SUMMARY_CACHE_MAX_CHARS = 3000

TOOL_RESULT_HIGH_VALUE_PATTERNS = [
    (re.compile(r'(function |class |def |import |from |\{\s*"[a-z]|\#include)', re.IGNORECASE), 3),
    (re.compile(r'(total \d+|drwx|\.py$|\.js$|\.ts$)', re.IGNORECASE), 1),
    (re.compile(r'(error|traceback|exception)', re.IGNORECASE), 2),
    (re.compile(r'Wasted call', re.IGNORECASE), 0),
]

# ---------------------------------------------------------------------------
# Incremental summary cache (used by truncation.py)
# ---------------------------------------------------------------------------
_summary_cache = {}
_summary_cache_lock = threading.Lock()
_SUMMARY_CACHE_MAX_SESSIONS = 10
_SUMMARY_CACHE_MAX_CHARS = 3000

# ---------------------------------------------------------------------------
# Structured request logging
# ---------------------------------------------------------------------------
_LOG_DIR = os.path.join(_SCRIPT_DIR, "logs")
_LOG_PATH = os.path.join(_LOG_DIR, "llama-server.log")
_JSONL_PATH = os.path.join(_LOG_DIR, "proxy_requests.jsonl")
_jsonl_lock = threading.Lock()
_jsonl_output_map = {}
_jsonl_counter = 0

# ---------------------------------------------------------------------------
# Status API / agent_go integration
# ---------------------------------------------------------------------------
# G-C (2026-08-19): "2" = R13-R16 诊断数据面已就绪(/api/sessions、
# /api/session/<key>/*、/api/backend/*、/api/status ctx_config 段、proxy_diag
# 体字段)。agent_go 存在性探测以版本区分新旧代理(集成契约 §4 fail-open 前提)。
PROXY_STATUS_API_VERSION = "2"
_ACTIVE_CONF_PATH = os.path.join(_SCRIPT_DIR, "configs", "active.conf")
_WATCHDOG_STATE_PATH = os.path.join(_LOG_DIR, "watchdog_state.json")
_LIFECYCLE_EVENTS_PATH = os.path.join(_LOG_DIR, "lifecycle_events.jsonl")

# ---------------------------------------------------------------------------
# R13-R16 diagnostics data plane (see docs/02-architecture-design/
# diagnostics-dataplane-design-20260819.md)
# ---------------------------------------------------------------------------
# Runtime backend name (startup axis, from LLAMA_BACKEND env set by configs/*.conf
# via manage.sh). "unknown" when not provided — runtime code must not rely on it
# for correctness, only for capability hints / display.
PROXY_BACKEND_NAME = os.environ.get("LLAMA_BACKEND", "") or "unknown"

PROXY_DIAG_ENABLED = os.environ.get(
    "PROXY_DIAG_ENABLED", get_default("PROXY_DIAG_ENABLED")).lower() in ("1", "true", "yes")
PROXY_DIAG_SSE_TAIL = os.environ.get(
    "PROXY_DIAG_SSE_TAIL", get_default("PROXY_DIAG_SSE_TAIL")).lower() in ("1", "true", "yes")
# L-129/P2(2026-11-05): 是否把本地缓存命中上报给 CLI（message_delta.usage 增
# input_tokens(未命中)+cache_read_input_tokens）。默认关——开启会改变 CLI 的
# costUSD 口径（cache read 按 0.1× 计价），与历史批次成本不可比。
PROXY_REPORT_CACHE_USAGE = os.environ.get(
    "PROXY_REPORT_CACHE_USAGE",
    get_default("PROXY_REPORT_CACHE_USAGE")).lower() in ("1", "true", "yes")
PROXY_DIAG_SESSION_TTL_MIN = int(os.environ.get(
    "PROXY_DIAG_SESSION_TTL_MIN", get_default("PROXY_DIAG_SESSION_TTL_MIN")))
PROXY_DIAG_SESSION_MAX = int(os.environ.get(
    "PROXY_DIAG_SESSION_MAX", get_default("PROXY_DIAG_SESSION_MAX")))
PROXY_DIAG_ARCHIVE_ENABLED = os.environ.get(
    "PROXY_DIAG_ARCHIVE_ENABLED", get_default("PROXY_DIAG_ARCHIVE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_DIAG_ARCHIVE_MAX_MB = int(os.environ.get(
    "PROXY_DIAG_ARCHIVE_MAX_MB", get_default("PROXY_DIAG_ARCHIVE_MAX_MB")))
PROXY_DIAG_TIMINGS_SOURCE = os.environ.get(
    "PROXY_DIAG_TIMINGS_SOURCE", get_default("PROXY_DIAG_TIMINGS_SOURCE"))
# A3 台账持久化(logging-trajectory-improvement-design-20260820 Phase A)：
# R14 台账增量落盘 logs/diag/ledger/<sid>.jsonl，端点内存优先、档案兜底——
# agent_go 轮级看门狗(集成契约 §3.2 / 上下文工程 §9 P1-4)跨重启不失忆。
PROXY_DIAG_LEDGER_ENABLED = os.environ.get(
    "PROXY_DIAG_LEDGER_ENABLED", get_default("PROXY_DIAG_LEDGER_ENABLED")).lower() in ("1", "true", "yes")
PROXY_DIAG_LEDGER_MAX_MB = int(os.environ.get(
    "PROXY_DIAG_LEDGER_MAX_MB", get_default("PROXY_DIAG_LEDGER_MAX_MB")))
# L-28(2026-10-26): sessions.jsonl 按日归档(sessions-YYYYMMDD.jsonl)保留天数。
# 0 = 无限保留;过期清理由 diagnostics 写入路径旁路执行(24h 节流)。
PROXY_DIAG_SESSIONS_RETENTION_DAYS = int(os.environ.get(
    "PROXY_DIAG_SESSIONS_RETENTION_DAYS",
    get_default("PROXY_DIAG_SESSIONS_RETENTION_DAYS")))

# S-17/BR-4 录制面（request_archive.py，2026-10-13）：逐请求档案 append-only，
# 默认关 = 任何重启行为中立（批界安全模式）。激活 = conf 置 true + 重启。
PROXY_REQUEST_ARCHIVE_ENABLED = os.environ.get(
    "PROXY_REQUEST_ARCHIVE_ENABLED", get_default("PROXY_REQUEST_ARCHIVE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_REQUEST_ARCHIVE_DIR = os.environ.get(
    "PROXY_REQUEST_ARCHIVE_DIR", get_default("PROXY_REQUEST_ARCHIVE_DIR"))
PROXY_REQUEST_ARCHIVE_MAX_MB = int(os.environ.get(
    "PROXY_REQUEST_ARCHIVE_MAX_MB", get_default("PROXY_REQUEST_ARCHIVE_MAX_MB")))
PROXY_REQUEST_ARCHIVE_RESPONSE_MAX_CHARS = int(os.environ.get(
    "PROXY_REQUEST_ARCHIVE_RESPONSE_MAX_CHARS",
    get_default("PROXY_REQUEST_ARCHIVE_RESPONSE_MAX_CHARS")))

# H_BE shadow 探针（hbe_probe.py，2026-08-29）：只测不动，默认关。
PROXY_HBE_ENABLED = os.environ.get(
    "PROXY_HBE_ENABLED", get_default("PROXY_HBE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_HBE_MIN_CHARS = int(os.environ.get(
    "PROXY_HBE_MIN_CHARS", get_default("PROXY_HBE_MIN_CHARS")))
PROXY_HBE_SAMPLE_EVERY = int(os.environ.get(
    "PROXY_HBE_SAMPLE_EVERY", get_default("PROXY_HBE_SAMPLE_EVERY")))
PROXY_HBE_TOP_LOGPROBS = int(os.environ.get(
    "PROXY_HBE_TOP_LOGPROBS", get_default("PROXY_HBE_TOP_LOGPROBS")))
PROXY_HBE_MAX_TOKENS = int(os.environ.get(
    "PROXY_HBE_MAX_TOKENS", get_default("PROXY_HBE_MAX_TOKENS")))
PROXY_HBE_LOCK_WAIT_S = float(os.environ.get(
    "PROXY_HBE_LOCK_WAIT_S", get_default("PROXY_HBE_LOCK_WAIT_S")))
PROXY_HBE_TIMEOUT_S = int(os.environ.get(
    "PROXY_HBE_TIMEOUT_S", get_default("PROXY_HBE_TIMEOUT_S")))

# PDC 渐进披露（ctx_recall.py；IFC-3 方案 B 2026-08-30 起正式注册）
PROXY_PD_ENABLED = os.environ.get(
    "PROXY_PD_ENABLED", get_default("PROXY_PD_ENABLED")).lower() in ("1", "true", "yes")
PROXY_PD_MICRO_TURN_ENABLED = os.environ.get(
    "PROXY_PD_MICRO_TURN_ENABLED", get_default("PROXY_PD_MICRO_TURN_ENABLED")).lower() in ("1", "true", "yes")
PROXY_PD_MICRO_TURN_MAX = int(os.environ.get(
    "PROXY_PD_MICRO_TURN_MAX", get_default("PROXY_PD_MICRO_TURN_MAX")))
PROXY_PD_MICRO_TURN_HOLD_TEXT = os.environ.get(
    "PROXY_PD_MICRO_TURN_HOLD_TEXT",
    get_default("PROXY_PD_MICRO_TURN_HOLD_TEXT")).lower() in ("1", "true", "yes")
# 修法②（2026-12-18，THINK 闭块重派）：思考已流出的响应也允许 ctx_recall 微轮
# 自答——思考块先干净收尾（signature+stop，非截断），二轮块索引经
# _micro_next_block_idx 接续。缺省关 = 2026-10-21 旧行为逐位不变。
PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED = os.environ.get(
    "PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED",
    get_default("PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED")).lower() in ("1", "true", "yes")

# R19 上下文钉扎（X-Proxy-Pin-Context，集成契约 §3.3 冻结版 2026-09-02）
PROXY_PIN_ENABLED = os.environ.get(
    "PROXY_PIN_ENABLED", get_default("PROXY_PIN_ENABLED")).lower() in ("1", "true", "yes")
PROXY_PIN_BUDGET_RATIO = float(os.environ.get(
    "PROXY_PIN_BUDGET_RATIO", get_default("PROXY_PIN_BUDGET_RATIO")) or 0.05)

# 加密折叠 dense fold（fifo A 路，2026-09-03）：31 轮→1 行提 dense 目录。
# 默认关 = 现有一行版；影子期只写日志不注入。fail-open。
PROXY_FOLD_DENSE_ENABLED = os.environ.get(
    "PROXY_FOLD_DENSE_ENABLED", get_default("PROXY_FOLD_DENSE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_FOLD_DENSE_MAX_FILES = int(os.environ.get(
    "PROXY_FOLD_DENSE_MAX_FILES", get_default("PROXY_FOLD_DENSE_MAX_FILES")))
PROXY_FOLD_DENSE_MAX_CHARS = int(os.environ.get(
    "PROXY_FOLD_DENSE_MAX_CHARS", get_default("PROXY_FOLD_DENSE_MAX_CHARS")))

# ctx_recall 自闭环 auto-recall（2026-09-05 设计，默认关，实验臂/灰度开）：
# 台账 dup 检测 + manifest 折叠确认 → ctx_recall 取回 → 尾部注入。
PROXY_AUTO_RECALL_ENABLED = os.environ.get(
    "PROXY_AUTO_RECALL_ENABLED", get_default("PROXY_AUTO_RECALL_ENABLED")).lower() in ("1", "true", "yes")
# K1 状态摘要 pin(2026-10-10, 分层契约 K1 首实现; SIGHUP 可热开)
PROXY_TEST_STATE_ENABLED = os.environ.get(
    "PROXY_TEST_STATE_ENABLED", get_default("PROXY_TEST_STATE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_SCAFFOLD_ROUTE_ENABLED = os.environ.get(
    "PROXY_SCAFFOLD_ROUTE_ENABLED", get_default("PROXY_SCAFFOLD_ROUTE_ENABLED")).lower() in ("1", "true", "yes")
_SESSION_SCAFFOLD_SEEN = set()  # S1: scaffold-route 已注入的 sid 集合
PROXY_EGRESS_FILTER_ENABLED = os.environ.get(
    "PROXY_EGRESS_FILTER_ENABLED", get_default("PROXY_EGRESS_FILTER_ENABLED")).lower() in ("1", "true", "yes")
PROXY_AUTO_RECALL_DUP_THRESHOLD = int(os.environ.get(
    "PROXY_AUTO_RECALL_DUP_THRESHOLD", get_default("PROXY_AUTO_RECALL_DUP_THRESHOLD")))
PROXY_AUTO_RECALL_MAX_CHARS = int(os.environ.get(
    "PROXY_AUTO_RECALL_MAX_CHARS", get_default("PROXY_AUTO_RECALL_MAX_CHARS")))
PROXY_AUTO_RECALL_STUCK_EXTRA = int(os.environ.get(
    "PROXY_AUTO_RECALL_STUCK_EXTRA", get_default("PROXY_AUTO_RECALL_STUCK_EXTRA")))
PROXY_AUTO_RECALL_PER_SESSION = int(os.environ.get(
    "PROXY_AUTO_RECALL_PER_SESSION", get_default("PROXY_AUTO_RECALL_PER_SESSION")))

# DEF-308 轨道①: 发送视图字节稳定化——engine absorb 跳过/剥离「已应答
# exchange 的客户端改写副本」(SDK 墓碑化), 视图只增不缩; 配合 stage 19
# keep-first(无旗标, 始终生效)消除已发送前缀的字节回写 → 后端 hybrid
# 整条匹配得以命中, 消除每轮 46K 全额冷 prefill。默认关, EXP-2R 批后开。
# DEF-310: aux 隔离强化——tools=0 即分域(不限 haiku tier)。WebSearch 子
# 请求(tools=0 非 haiku)漏网实证: 154B 系统+指令型污染被 absorb 进主
# canonical(EXP-2R seq4)。默认关=基线规则(haiku+tools=0)。
# DEF-309/EXP-3 前置③: 云端路由默认交代理做上下文管理(engine 写入期压缩/
# 召回), 提升 token 效率。false=云端透传(client 管理, 旧行为)。
# 时序注: 引擎在 stage 0.5, 豁免判定补看 _route_header_override(stage 0)。
PROXY_CLOUD_CM_ENABLED = os.environ.get(
    "PROXY_CLOUD_CM_ENABLED", get_default("PROXY_CLOUD_CM_ENABLED")).lower() in ("1", "true", "yes")

PROXY_AUX_ISOLATION_STRICT = os.environ.get(
    "PROXY_AUX_ISOLATION_STRICT", get_default("PROXY_AUX_ISOLATION_STRICT")).lower() in ("1", "true", "yes")

PROXY_CTX_VIEW_STABLE_ENABLED = os.environ.get(
    "PROXY_CTX_VIEW_STABLE_ENABLED", get_default("PROXY_CTX_VIEW_STABLE_ENABLED")).lower() in ("1", "true", "yes")

# 墓碑召回（2026-09-06：客户端历史改写把旧 tool_result 丢成悬空调用，
# 代理写入期压缩已寄存约四成——本开关把寄存内容接回模型视野：
# ①stage 20 墓碑追加 ctx_recall 取回提示（被动）；②AutoRecallStage
# 悬空调用→manifest 寄存→代答注入（主动）。默认关，与 dup 触发解耦。
PROXY_TOMBSTONE_RECALL_ENABLED = os.environ.get(
    "PROXY_TOMBSTONE_RECALL_ENABLED", get_default("PROXY_TOMBSTONE_RECALL_ENABLED")).lower() in ("1", "true", "yes")
PROXY_EMIT_THINKING_BLOCKS = os.environ.get(
    "PROXY_EMIT_THINKING_BLOCKS", get_default("PROXY_EMIT_THINKING_BLOCKS")).lower() in ("1", "true", "yes")
# 思考预算护栏（2026-10-29，社区标准机制：思考预算 + 强制 think-end）
# G1 分账：引擎级思考预算(llama.cpp reasoning_budget_tokens) + 答案保留预算
# G2 降级：非流式「有思考无正文且被预算截断」→ 关思考重试一次（仅本地后端，fail-open）
PROXY_THINKING_GUARD_ENABLED = os.environ.get(
    "PROXY_THINKING_GUARD_ENABLED", get_default("PROXY_THINKING_GUARD_ENABLED")).lower() in ("1", "true", "yes")
PROXY_THINKING_GUARD_MAX_RETRY = int(os.environ.get(
    "PROXY_THINKING_GUARD_MAX_RETRY", get_default("PROXY_THINKING_GUARD_MAX_RETRY")))
PROXY_THINKING_BUDGET_TOKENS = int(os.environ.get(
    "PROXY_THINKING_BUDGET_TOKENS", get_default("PROXY_THINKING_BUDGET_TOKENS")))
PROXY_THINKING_ANSWER_RESERVE = int(os.environ.get(
    "PROXY_THINKING_ANSWER_RESERVE", get_default("PROXY_THINKING_ANSWER_RESERVE")))
PROXY_FNF_GUIDE_ENABLED = os.environ.get(
    "PROXY_FNF_GUIDE_ENABLED", get_default("PROXY_FNF_GUIDE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_FNF_CANDIDATES_ENABLED = os.environ.get(
    "PROXY_FNF_CANDIDATES_ENABLED", get_default("PROXY_FNF_CANDIDATES_ENABLED")).lower() in ("1", "true", "yes")
# F4-a 测试状态账本（IFC-9，2026-10-30；缺省关=零解析零日志零账本）
PROXY_FNF_TEST_STATUS_ENABLED = os.environ.get(
    "PROXY_FNF_TEST_STATUS_ENABLED", get_default("PROXY_FNF_TEST_STATUS_ENABLED")).lower() in ("1", "true", "yes")
# F4-a 证据流注入 + F4-b 饱和升级动作（fnf-f4-design-20261030 v0.1.1；缺省关=零行为变化）
PROXY_FNF_EVIDENCE_ENABLED = os.environ.get(
    "PROXY_FNF_EVIDENCE_ENABLED", get_default("PROXY_FNF_EVIDENCE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_FNF_ESCALATION_ENABLED = os.environ.get(
    "PROXY_FNF_ESCALATION_ENABLED", get_default("PROXY_FNF_ESCALATION_ENABLED")).lower() in ("1", "true", "yes")
PROXY_FNF_E1_PATH_THRESHOLD = int(os.environ.get(
    "PROXY_FNF_E1_PATH_THRESHOLD", get_default("PROXY_FNF_E1_PATH_THRESHOLD")))
PROXY_FNF_E2_SESSION_THRESHOLD = int(os.environ.get(
    "PROXY_FNF_E2_SESSION_THRESHOLD", get_default("PROXY_FNF_E2_SESSION_THRESHOLD")))
PROXY_FNF_E3_SESSION_THRESHOLD = int(os.environ.get(
    "PROXY_FNF_E3_SESSION_THRESHOLD", get_default("PROXY_FNF_E3_SESSION_THRESHOLD")))
PROXY_LOOP_BASH_PATH_KEYS_ENABLED = os.environ.get(
    "PROXY_LOOP_BASH_PATH_KEYS_ENABLED", get_default("PROXY_LOOP_BASH_PATH_KEYS_ENABLED")).lower() in ("1", "true", "yes")
# DEF-340（2026-12-10）：本地 reasoning effort 面——基线策略 / 显式 header 通道 /
# E2 本地开关。三个缺省合起来＝补目录档位前的行为（代理不发 effort、E2 本地不可达、
# header 被忽略）；本地模型补目录档位必须与这三个旋钮同窗，否则 CLI 每轮带的
# output_config.effort 会被直接透传（生产从引擎缺省 low 翻到 high）。
PROXY_LOCAL_REASONING_EFFORT = os.environ.get(
    "PROXY_LOCAL_REASONING_EFFORT", get_default("PROXY_LOCAL_REASONING_EFFORT")).strip().lower() or "engine_default"
PROXY_REASONING_EFFORT_OVERRIDE_ENABLED = os.environ.get(
    "PROXY_REASONING_EFFORT_OVERRIDE_ENABLED", get_default("PROXY_REASONING_EFFORT_OVERRIDE_ENABLED")).lower() in ("1", "true", "yes")
PROXY_FNF_ESCALATION_LOCAL_ENABLED = os.environ.get(
    "PROXY_FNF_ESCALATION_LOCAL_ENABLED", get_default("PROXY_FNF_ESCALATION_LOCAL_ENABLED")).lower() in ("1", "true", "yes")
# F3' 会话级升级记忆（2026-10-26 方案 v0.1 §2；缺省关=零行为变化）
PROXY_LOOP_ESCALATION_MEMORY_ENABLED = os.environ.get(
    "PROXY_LOOP_ESCALATION_MEMORY_ENABLED", get_default("PROXY_LOOP_ESCALATION_MEMORY_ENABLED")).lower() in ("1", "true", "yes")
PROXY_LOOP_STICKY_TURNS = int(os.environ.get(
    "PROXY_LOOP_STICKY_TURNS", get_default("PROXY_LOOP_STICKY_TURNS")))

# R-CM-4 符号级检索增强（2026-10-08；默认关，ctx_recall.py 符号索引层）：
# query 命中符号名 → 在召回结果追加定义/引用位置（外部 grep/ctags via subprocess）。
PROXY_RECALL_SYMBOL_ENABLED = os.environ.get(
    "PROXY_RECALL_SYMBOL_ENABLED", get_default("PROXY_RECALL_SYMBOL_ENABLED")).lower() in ("1", "true", "yes")
PROXY_RECALL_SYMBOL_TOOL = os.environ.get(
    "PROXY_RECALL_SYMBOL_TOOL", get_default("PROXY_RECALL_SYMBOL_TOOL"))
PROXY_RECALL_SYMBOL_CMD = os.environ.get(
    "PROXY_RECALL_SYMBOL_CMD", get_default("PROXY_RECALL_SYMBOL_CMD"))
PROXY_RECALL_SYMBOL_MAX_REFS = int(os.environ.get(
    "PROXY_RECALL_SYMBOL_MAX_REFS", get_default("PROXY_RECALL_SYMBOL_MAX_REFS")))
PROXY_RECALL_SYMBOL_TIMEOUT_S = int(os.environ.get(
    "PROXY_RECALL_SYMBOL_TIMEOUT_S", get_default("PROXY_RECALL_SYMBOL_TIMEOUT_S")))
PROXY_RECALL_SYMBOL_ROOT = os.environ.get(
    "PROXY_RECALL_SYMBOL_ROOT", get_default("PROXY_RECALL_SYMBOL_ROOT"))

# R-CM-5 预取/推送披露（2026-10-08；默认关，pipeline.PrefetchStage）：
# 需求信号 → BM25 预取已折叠单元 → [System: PREFETCH] 尾部注入（每轮 ≤1）。
PROXY_PD_PREFETCH_ENABLED = os.environ.get(
    "PROXY_PD_PREFETCH_ENABLED", get_default("PROXY_PD_PREFETCH_ENABLED")).lower() in ("1", "true", "yes")
PROXY_PD_PREFETCH_TOP_K = int(os.environ.get(
    "PROXY_PD_PREFETCH_TOP_K", get_default("PROXY_PD_PREFETCH_TOP_K")))
PROXY_PD_PREFETCH_MAX_CHARS = int(os.environ.get(
    "PROXY_PD_PREFETCH_MAX_CHARS", get_default("PROXY_PD_PREFETCH_MAX_CHARS")))
PROXY_PD_PREFETCH_PER_SESSION = int(os.environ.get(
    "PROXY_PD_PREFETCH_PER_SESSION", get_default("PROXY_PD_PREFETCH_PER_SESSION")))
# 会话 → 已预取锚点集合（去重 + 计数；bounded FIFO）
_SESSION_PREFETCH_STATE: dict = {}

# ADR-013 T1 admin 注入原语（admin-inject-primitive-design-20260909 §4/§6）：
# PROXY_ADMIN_TOKEN 默认空 = 与既有 admin 端点对齐（localhost-only，行为
# 零变化）；配置后 /admin/inject 要求 Bearer/X-Admin-Token 匹配，否则 401。
# PROXY_INJECT_MAX_CHARS：注入 text 上限，超限 413 拒绝（不截断——截断的
# 处方比没有更危险）；保护 DEF-311 钉住预算（8000）不被单个巨段挤占。
PROXY_ADMIN_TOKEN = os.environ.get("PROXY_ADMIN_TOKEN", "")
PROXY_INJECT_MAX_CHARS = int(os.environ.get(
    "PROXY_INJECT_MAX_CHARS", get_default("PROXY_INJECT_MAX_CHARS")))

# R-CM-1 跨会话持久记忆（2026-10-08；默认关，memory_store.py）：
# 项目级 SQLite(+FTS5) 记忆库，会话首请求按相关性注入。
PROXY_MEMORY_ENABLED = os.environ.get(
    "PROXY_MEMORY_ENABLED", get_default("PROXY_MEMORY_ENABLED")).lower() in ("1", "true", "yes")
PROXY_MEMORY_DB_PATH = os.environ.get(
    "PROXY_MEMORY_DB_PATH", get_default("PROXY_MEMORY_DB_PATH"))
PROXY_MEMORY_DEFAULT_PROJECT = os.environ.get(
    "PROXY_MEMORY_DEFAULT_PROJECT", get_default("PROXY_MEMORY_DEFAULT_PROJECT"))
PROXY_MEMORY_INJECT_MAX_CHARS = int(os.environ.get(
    "PROXY_MEMORY_INJECT_MAX_CHARS", get_default("PROXY_MEMORY_INJECT_MAX_CHARS")))
PROXY_MEMORY_TOP_K = int(os.environ.get(
    "PROXY_MEMORY_TOP_K", get_default("PROXY_MEMORY_TOP_K")))
PROXY_MEMORY_TTL_DAYS = int(os.environ.get(
    "PROXY_MEMORY_TTL_DAYS", get_default("PROXY_MEMORY_TTL_DAYS")))

# R-CM-2 自动交接摘要（2026-10-08；默认关，handoff.py）：
# 规则化从台账生成结构化 handoff，落盘 + 新会话首请求注入。
PROXY_HANDOFF_ENABLED = os.environ.get(
    "PROXY_HANDOFF_ENABLED", get_default("PROXY_HANDOFF_ENABLED")).lower() in ("1", "true", "yes")
PROXY_HANDOFF_TRIGGER_CHARS = int(os.environ.get(
    "PROXY_HANDOFF_TRIGGER_CHARS", get_default("PROXY_HANDOFF_TRIGGER_CHARS")))
PROXY_HANDOFF_MAX_CHARS = int(os.environ.get(
    "PROXY_HANDOFF_MAX_CHARS", get_default("PROXY_HANDOFF_MAX_CHARS")))
PROXY_HANDOFF_DIR = os.environ.get(
    "PROXY_HANDOFF_DIR", get_default("PROXY_HANDOFF_DIR"))
# 会话键按 system 分叉（2026-10-09，默认关）：双 agent 共享静态会话头时按
# system 内容哈希派生独立 key（sid::sys<hash8>），各身份独立 canonical/缓存线。
PROXY_SESSION_KEY_SPLIT_BY_SYSTEM = os.environ.get(
    "PROXY_SESSION_KEY_SPLIT_BY_SYSTEM",
    get_default("PROXY_SESSION_KEY_SPLIT_BY_SYSTEM")).lower() in ("1", "true", "yes")
# 会话级"首请求已注入"守卫（防每轮重复注入破坏前缀；进程内 FIFO 有界）
_SESSION_MEMORY_SEEN: set = set()
_SESSION_HANDOFF_SEEN: set = set()
_SESSION_INJECT_SEEN_MAX = 4096

# ---------------------------------------------------------------------------
# 上下文工程引擎（R8.1-R8.3，context_engine.py；设计 llama-defender-context-
# engineering-design §4.3/§4.9，Phase 0 §12 结论已坐实击穿根因为每轮回溯改写）
# ---------------------------------------------------------------------------
PROXY_CTX_ENGINE_ENABLED = os.environ.get(
    "PROXY_CTX_ENGINE_ENABLED", get_default("PROXY_CTX_ENGINE_ENABLED")).lower() in ("1", "true", "yes")
# S: epoch 触发 token 预算; 0 = auto → min(65%×ctx_chars/4, 70K)（§12.4 35B 校准）
PROXY_CTX_EPOCH_TRIGGER_TOKENS = int(os.environ.get(
    "PROXY_CTX_EPOCH_TRIGGER_TOKENS", get_default("PROXY_CTX_EPOCH_TRIGGER_TOKENS")))
# K: epoch 重切保留最近轮数; 0 = auto → 24（§4.4）
PROXY_CTX_WINDOW_K = int(os.environ.get(
    "PROXY_CTX_WINDOW_K", get_default("PROXY_CTX_WINDOW_K")))
# R-CM-3(2026-10-08): 门控式 epoch 折叠（rubric）——默认关。
PROXY_CTX_EPOCH_RUBRIC_ENABLED = os.environ.get(
    "PROXY_CTX_EPOCH_RUBRIC_ENABLED",
    get_default("PROXY_CTX_EPOCH_RUBRIC_ENABLED")).lower() in ("1", "true", "yes")
PROXY_CTX_EPOCH_RUBRIC_STUCK_MAX = int(os.environ.get(
    "PROXY_CTX_EPOCH_RUBRIC_STUCK_MAX",
    get_default("PROXY_CTX_EPOCH_RUBRIC_STUCK_MAX")))

# L-9/DEF-313: 折叠后保留窗口的 token 预算; 0 = 旧口径(按 K 轮数保留)
PROXY_CTX_KEEP_TOKEN_BUDGET = int(os.environ.get(
    "PROXY_CTX_KEEP_TOKEN_BUDGET", get_default("PROXY_CTX_KEEP_TOKEN_BUDGET")))

_DIAG_DIR = os.path.join(_LOG_DIR, "diag")
_DIAG_SESSIONS_PATH = os.path.join(_DIAG_DIR, "sessions.jsonl")
_DIAG_ARCHIVE_DIR = os.path.join(_DIAG_DIR, "archive")
_DIAG_LEDGER_DIR = os.path.join(_DIAG_DIR, "ledger")
_diag_lock = threading.Lock()
_diag_ctx = threading.local()  # per-request diagnostics accumulation (see diagnostics.py)

# ---------------------------------------------------------------------------
# Intelligent model routing
# ---------------------------------------------------------------------------
PROXY_ROUTE_ENABLED = os.environ.get("PROXY_ROUTE_ENABLED", "false").lower() in ("1", "true", "yes")
PROXY_ROUTE_THRESHOLD_CHARS = int(os.environ.get("PROXY_ROUTE_THRESHOLD_CHARS", "90000"))
PROXY_CLOUD_BASE_URL = os.environ.get("PROXY_CLOUD_BASE_URL", "https://api.deepseek.com/v1")
PROXY_CLOUD_API_KEY = os.environ.get("PROXY_CLOUD_API_KEY", "")
PROXY_CLOUD_MODEL = os.environ.get("PROXY_CLOUD_MODEL", "deepseek-v4-flash")
PROXY_ROUTE_CLOUD_CONCURRENT = int(os.environ.get("PROXY_ROUTE_CLOUD_CONCURRENT", "2"))
PROXY_ROUTE_MEMORY_PCT = int(os.environ.get("PROXY_ROUTE_MEMORY_PCT", "90"))
PROXY_ROUTE_FALLBACK_ENABLED = os.environ.get("PROXY_ROUTE_FALLBACK_ENABLED", "true").lower() in ("1", "true", "yes")
PROXY_ROUTE_MAX_CLOUD_FAILS = int(os.environ.get("PROXY_ROUTE_MAX_CLOUD_FAILS", "3"))
PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS = int(os.environ.get("PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS", "300"))
PROXY_CLOUD_PRICE_INPUT = float(os.environ.get("PROXY_CLOUD_PRICE_INPUT", "0.5"))
PROXY_CLOUD_PRICE_OUTPUT = float(os.environ.get("PROXY_CLOUD_PRICE_OUTPUT", "1.5"))
PROXY_ROUTE_SENSITIVE_PATTERNS = os.environ.get("PROXY_ROUTE_SENSITIVE_PATTERNS", "")
PROXY_ROUTE_PROFILE = os.environ.get("PROXY_ROUTE_PROFILE", "")
PROXY_ROUTE_DAILY_BUDGET = float(os.environ.get("PROXY_ROUTE_DAILY_BUDGET", "0"))
# Optional hard-stop: when true, block new cloud requests once daily budget is reached.
# When false, cloud routing continues and /status still shows tiered budget alerts.
PROXY_ROUTE_DAILY_BUDGET_HARD_STOP = os.environ.get(
    "PROXY_ROUTE_DAILY_BUDGET_HARD_STOP", "true"
).lower() in ("1", "true", "yes")
# Tiered budget alert thresholds (percentage) shown on /status. Comma-separated.
PROXY_ROUTE_BUDGET_ALERT_TIERS = os.environ.get("PROXY_ROUTE_BUDGET_ALERT_TIERS", "50,80,100")
# --- Sticky session routing (建议1) ---
# When sticky=true (default), a session routed to cloud stays cloud forever.
# When sticky=false, allow a cloud session to return to local if context drops
# below threshold for PROXY_ROUTE_STICKY_RETURN_ROUNDS consecutive requests.
PROXY_ROUTE_STICKY = os.environ.get("PROXY_ROUTE_STICKY", "true").lower() in ("1", "true", "yes")
PROXY_ROUTE_STICKY_RETURN_ROUNDS = int(os.environ.get("PROXY_ROUTE_STICKY_RETURN_ROUNDS", "5"))
PROXY_ROUTE_STICKY_RETURN_RATIO = float(os.environ.get("PROXY_ROUTE_STICKY_RETURN_RATIO", "0.7"))
# Per-session counter of consecutive cloud requests that fell below the
# threshold (cleared when session returns to local or session_route changes).
_SESSION_BELOW_THRESHOLD: dict = {}  # {session_id: int count}

# Cached compiled regex for sensitive path detection.
# Rebuilt when PROXY_ROUTE_SENSITIVE_PATTERNS changes (via reload or init).
_SENSITIVE_PATTERNS_RE = None
_SENSITIVE_PATTERNS_SOURCE = ""


def _compile_sensitive_patterns():
    """Compile and cache sensitive path patterns regex.

    Returns a compiled regex object, or None if no patterns configured.
    Invalid patterns are logged and ignored.
    """
    global _SENSITIVE_PATTERNS_RE, _SENSITIVE_PATTERNS_SOURCE
    patterns_str = PROXY_ROUTE_SENSITIVE_PATTERNS
    if patterns_str == _SENSITIVE_PATTERNS_SOURCE and _SENSITIVE_PATTERNS_RE is not None:
        return _SENSITIVE_PATTERNS_RE

    _SENSITIVE_PATTERNS_SOURCE = patterns_str
    if not patterns_str:
        _SENSITIVE_PATTERNS_RE = None
        return None

    raw_patterns = [p.strip() for p in patterns_str.split(",") if p.strip()]
    if not raw_patterns:
        _SENSITIVE_PATTERNS_RE = None
        return None

    # Treat each configured fragment as a literal substring by default.
    # This avoids regex-injection surprises from user config.
    escaped = [re.escape(p) for p in raw_patterns]
    try:
        _SENSITIVE_PATTERNS_RE = re.compile("|".join(escaped), re.IGNORECASE)
    except re.error as e:
        # Should not happen after escaping, but keep fallback.
        print(f"[proxy_state] Invalid sensitive patterns: {e}")
        _SENSITIVE_PATTERNS_RE = None
    return _SENSITIVE_PATTERNS_RE


def invalidate_sensitive_patterns_cache():
    """Force recompilation of sensitive path regex (called on SIGHUP reload)."""
    global _SENSITIVE_PATTERNS_RE, _SENSITIVE_PATTERNS_SOURCE
    _SENSITIVE_PATTERNS_RE = None
    _SENSITIVE_PATTERNS_SOURCE = ""


def _detect_client_type(user_agent: str) -> str:
    """Normalize User-Agent header into a short client type label.

    Recognized clients:
      - opencode
      - claude-code / Claude
      - kimi
      - curl / wget / httpie
      - browser (Mozilla/AppleWebKit)
    Returns 'unknown' for empty/unrecognized agents.
    """
    if not user_agent:
        return "unknown"
    ua = user_agent.lower()
    if "opencode" in ua:
        return "opencode"
    if "claude-code" in ua or ua.startswith("claude/"):
        return "claude-code"
    if "kimi" in ua:
        return "kimi"
    if "curl" in ua:
        return "curl"
    if "wget" in ua:
        return "wget"
    if "httpie" in ua:
        return "httpie"
    if "mozilla" in ua or "applewebkit" in ua:
        return "browser"
    # Fallback to first token if it looks like a product name
    first = user_agent.split("/")[0].strip()
    if first and " " not in first and len(first) <= 30:
        return first
    return "unknown"


# Model ID → route preference mapping (preference only, safety always overrides).
# Derived from the model catalog via model_registry (configs/models.json); when
# that file is absent the registry synthesizes an equivalent catalog from the
# env defaults above, so behavior is identical to the former hardcode.
# Rebuilt on SIGHUP (reload_config.py) — "$env" references resolve against the
# live PROXY_CLOUD_MODEL, fixing the legacy import-time capture staleness.
_CATALOG_FROM_FILE = model_registry.load(
    env_cloud_model_getter=lambda: PROXY_CLOUD_MODEL,
    cloud_base_url=PROXY_CLOUD_BASE_URL,
    cloud_concurrent=PROXY_ROUTE_CLOUD_CONCURRENT,
)
MODEL_ROUTE_PREFERENCES = model_registry.build_route_preferences()


# ---------------------------------------------------------------------------
# Multi-provider cloud state (Phase B model catalog)
# ---------------------------------------------------------------------------
def _env_lookup(key, default=None):
    """Provider env resolver: hot-reloaded proxy_state attrs win over os.environ.

    Provider keys (ZHIPU_API_KEY / KIMI_API_KEY / ...) live either as proxy_state
    attrs (applied by reload_config from secret.local.conf on SIGHUP) or in the
    process environment (exported by manage.sh at startup).
    """
    v = globals().get(key)
    if isinstance(v, str) and v:
        return v
    v = os.environ.get(key)
    return v if v else default


def rebuild_provider_locks():
    """(Re)build per-provider semaphores from the catalog's `concurrent` fields.

    Rebuilt at startup and on SIGHUP. Dispatch looks up the selected model's
    provider; providers without a lock (or unknown models) fall back to the
    global _cloud_lock, preserving pre-catalog behavior.
    """
    global _provider_locks
    new_locks = {}
    for pname in model_registry.list_providers():
        if pname == "local":
            continue
        creds = model_registry.get_provider_credentials(pname, env_lookup=_env_lookup)
        if creds:
            new_locks[pname] = threading.Semaphore(max(1, creds["concurrent"]))
    _provider_locks = new_locks


_provider_locks = {}
rebuild_provider_locks()

# Per-provider circuit breaker + cost (all access under _state_lock)
_PROVIDER_FAIL_COUNT = {}       # provider → consecutive failure count
_PROVIDER_COOLDOWN_START = {}   # provider → monotonic timestamp
_PROVIDER_QUOTA_RESET = {}      # provider → epoch (wall-clock) when subscription quota resets
_route_provider_cost = {}       # provider → daily cost (¥, same date key as _route_daily_date)


def _cooldown_event(level, msg):
    """L-96(b) 熔断生命周期日志（进入/退出）。fail-open：日志设施不可用不影响状态机。"""
    try:
        from proxy_logging import log  # deferred: proxy_logging 顶层 import proxy_state
        log(msg, level=level)
    except Exception:
        pass


def _provider_cooldown_active(pname):
    """True while provider cooldown window is open; clears it once expired.

    Also honors a subscription quota reset deadline (方案 A): while the provider's
    quota reset epoch is in the future, the provider stays cold even if the
    fixed cooldown window (PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS) has elapsed. When
    the reset deadline passes, the quota state clears and the provider returns
    to service automatically.
    """
    if not pname:
        return False
    # Quota reset deadline (wall-clock) takes precedence — skip until reset.
    with _state_lock:
        qr = _PROVIDER_QUOTA_RESET.get(pname)
    if qr:
        if time.time() < qr:
            return True
        with _state_lock:
            _PROVIDER_QUOTA_RESET.pop(pname, None)
        _cooldown_event("INFO",
                        f"provider '{pname}' quota reset deadline passed — back in service")
    with _state_lock:
        ts = _PROVIDER_COOLDOWN_START.get(pname)
    if not ts:
        return False
    if time.monotonic() - ts < PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS:
        return True
    with _state_lock:
        _PROVIDER_COOLDOWN_START.pop(pname, None)
    _cooldown_event("INFO",
                    f"provider '{pname}' cooldown expired — back in service")
    return False


def _record_quota_exhausted(pname, reset_epoch):
    """Record a subscription quota-exhausted event with its reset deadline.

    The provider is held cold until `reset_epoch` (wall-clock). Parse the reset
    time from the provider's rate-limit error message (e.g. Z.ai 1308 "Your limit
    will reset at YYYY-MM-DD HH:MM:SS"); 0 disables the deadline (fixed-window
    cooldown only). Safe to call repeatedly — later deadlines win.
    """
    if not pname or not reset_epoch:
        return
    with _state_lock:
        cur = _PROVIDER_QUOTA_RESET.get(pname, 0)
        if reset_epoch > cur:
            _PROVIDER_QUOTA_RESET[pname] = reset_epoch
            _PROVIDER_COOLDOWN_START[pname] = time.monotonic()
            _PROVIDER_FAIL_COUNT[pname] = 0


def _provider_cooldown_state(pname):
    """L-96(b) 熔断可观测：provider 冷却态只读快照（无清除副作用，可安全轮询）。

    与 _provider_cooldown_active 同口径：配额重置窗与熔断冷却窗取更晚到期者。
    返回 {active, remaining_s, source, cooldown_seconds}；source ∈
    quota_reset | circuit_breaker | None（inactive 时 remaining_s=0/source=None）。
    """
    cooldown_s = PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS
    if not pname:
        return {"active": False, "remaining_s": 0, "source": None,
                "cooldown_seconds": cooldown_s}
    with _state_lock:
        qr = _PROVIDER_QUOTA_RESET.get(pname)
        ts = _PROVIDER_COOLDOWN_START.get(pname)
    quota_left = max(0.0, qr - time.time()) if qr else 0.0
    cb_left = max(0.0, ts + cooldown_s - time.monotonic()) if ts else 0.0
    remaining = max(quota_left, cb_left)
    if remaining <= 0:
        return {"active": False, "remaining_s": 0, "source": None,
                "cooldown_seconds": cooldown_s}
    source = "quota_reset" if quota_left >= cb_left else "circuit_breaker"
    return {"active": True, "remaining_s": int(remaining + 0.5), "source": source,
            "cooldown_seconds": cooldown_s}


def _provider_quota_state(pname):
    """Visibility: {exhausted, resets_at_epoch, resets_at_iso} for a provider."""
    with _state_lock:
        qr = _PROVIDER_QUOTA_RESET.get(pname)
    if not qr:
        return {"exhausted": False, "resets_at_epoch": None, "resets_at_iso": None}
    import datetime
    iso = datetime.datetime.fromtimestamp(qr).strftime("%Y-%m-%d %H:%M:%S")
    return {"exhausted": time.time() < qr, "resets_at_epoch": qr, "resets_at_iso": iso}


def _record_provider_failure(pname, retryable=True):
    """Count a provider failure; trip the cooldown after MAX_CLOUD_FAILS."""
    if not pname or not retryable:
        return
    with _state_lock:
        _PROVIDER_FAIL_COUNT[pname] = _PROVIDER_FAIL_COUNT.get(pname, 0) + 1
        n = _PROVIDER_FAIL_COUNT[pname]
        if n >= PROXY_ROUTE_MAX_CLOUD_FAILS:
            _PROVIDER_COOLDOWN_START[pname] = time.monotonic()
            _PROVIDER_FAIL_COUNT[pname] = 0
            # L-96(b): 熔断进入必须有独立打点——此前只有 key 缺失文案，
            # cooldown 态被误读成 key 未配置（联合文档 1013-1 (a)）。
            _cooldown_event(
                "WARN",
                f"provider '{pname}' entering cooldown "
                f"{PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS}s after {n} consecutive failures")


def _record_provider_success(pname):
    if not pname:
        return
    with _state_lock:
        _PROVIDER_FAIL_COUNT.pop(pname, None)


def _provider_budget_exceeded(pname):
    """True when the provider's per-provider daily budget cap is reached."""
    if not pname:
        return False
    budget = model_registry.get_provider_budget(pname)
    if budget is None or budget <= 0:
        return False
    today = time.strftime("%Y-%m-%d")
    with _state_lock:
        if _route_daily_date != today:
            return False
        spent = _route_provider_cost.get(pname, 0.0)
    return spent >= budget

# ---------------------------------------------------------------------------
# Structured metrics logging
# ---------------------------------------------------------------------------
PROXY_METRICS_ENABLED = os.environ.get("PROXY_METRICS_ENABLED", "true").lower() in ("1", "true", "yes")
PROXY_METRICS_DIR = os.environ.get("PROXY_METRICS_DIR", "logs")
_METRICS_PATH = os.path.join(_SCRIPT_DIR, PROXY_METRICS_DIR, "proxy_metrics.jsonl")
_metrics_lock = threading.Lock()
_state_lock = threading.Lock()

# ---------------------------------------------------------------------------
# 请求优先级队列：全局单例（惰性构建，worker 数 = 构建时的 PROXY_MAX_CONCURRENT）
# 注意：SIGHUP 热重载 PROXY_MAX_CONCURRENT / 阈值不会重建已存在的管理器实例；
# 分桶阈值在调用方（Handler）按当前值实时计算，不受此限制。
# ---------------------------------------------------------------------------
_QUEUE_MANAGER = None


def get_queue_manager():
    """返回全局 RequestQueueManager（双重检查锁惰性构建）。"""
    global _QUEUE_MANAGER
    if _QUEUE_MANAGER is None:
        with _state_lock:
            if _QUEUE_MANAGER is None:
                import queue_manager
                _QUEUE_MANAGER = queue_manager.RequestQueueManager(
                    max_workers=PROXY_MAX_CONCURRENT,
                    large_threshold=PROXY_QUEUE_LARGE_THRESHOLD_CHARS,
                    huge_threshold=PROXY_QUEUE_HUGE_THRESHOLD_CHARS,
                )
    return _QUEUE_MANAGER

# Cloud concurrency lock (rebuilt on SIGHUP if PROXY_ROUTE_CLOUD_CONCURRENT changes)
_cloud_lock = threading.Semaphore(PROXY_ROUTE_CLOUD_CONCURRENT)

# Session-level routing state (all access under _state_lock)
_SESSION_ROUTE_MAP: dict[str, str] = {}             # session_id → "local"|"cloud"|"local_forced"
_SESSION_ROUTE_FORCE_SOURCE: dict[str, str] = {}     # session_id → "cloud_failures"|"user_manual"
_cloud_fail_count: dict[str, int] = {}               # session_id → int
_cloud_cooldown_start: dict[str, float] = {}          # session_id → monotonic timestamp
_ROUTE_NOTIFIED_SESSIONS: set[str] = set()           # sessions already shown route switch notice

# Daily cloud cost tracking (all access under _state_lock)
_route_daily_cost: float = 0.0
_route_daily_date: str = ""   # YYYY-MM-DD, cross-day auto-reset


def _accumulate_route_daily_cost(input_tokens: int = 0, output_tokens: int = 0,
                                 model: str = "", provider: str = "") -> float:
    """Atomically add estimated cloud API cost and return new daily total.

    Tokens are estimated; output_tokens may be max_tokens upper-bound for streaming.
    Cost is in CNY. Cross-day reset is handled automatically.

    Phase B: per-model pricing from the catalog (models.<name>.price); models
    without a catalog price fall back to the global PROXY_CLOUD_PRICE_* pair.
    Per-provider totals accumulate alongside the global total for
    per_provider_budget caps (defaults.per_provider_budget).
    """
    global _route_daily_cost, _route_daily_date
    price_in, price_out = PROXY_CLOUD_PRICE_INPUT, PROXY_CLOUD_PRICE_OUTPUT
    if model:
        entry = model_registry.get_model(model)
        price = (entry or {}).get("price") or {}
        pi = price.get("input")
        po = price.get("output")
        if isinstance(pi, (int, float)) and not isinstance(pi, bool) and pi >= 0:
            price_in = pi
        if isinstance(po, (int, float)) and not isinstance(po, bool) and po >= 0:
            price_out = po
    today = time.strftime("%Y-%m-%d")
    with _state_lock:
        if _route_daily_date != today:
            _route_daily_date = today
            _route_daily_cost = 0.0
            _route_provider_cost.clear()
        input_cost = input_tokens * price_in / 1_000_000
        output_cost = output_tokens * price_out / 1_000_000
        _route_daily_cost += input_cost + output_cost
        if provider:
            _route_provider_cost[provider] = _route_provider_cost.get(provider, 0.0) + input_cost + output_cost
        return _route_daily_cost


def _parse_budget_alert_tiers() -> tuple:
    """Parse PROXY_ROUTE_BUDGET_ALERT_TIERS into sorted integer thresholds.

    Invalid values are ignored; default returns (50, 80, 100).
    """
    raw = PROXY_ROUTE_BUDGET_ALERT_TIERS
    if not raw:
        return (50, 80, 100)
    tiers = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            val = int(part)
            if 0 < val <= 10000:
                tiers.append(val)
        except ValueError:
            continue
    return tuple(sorted(set(tiers))) if tiers else (50, 80, 100)


def _get_budget_alert_level(used_pct: float) -> str:
    """Return alert level based on configured budget tiers.

    Levels: "" (none), "warning" (crossed first tier), "danger" (second tier),
    "critical" (third/highest tier).
    """
    tiers = _parse_budget_alert_tiers()
    if not tiers or used_pct <= 0:
        return ""
    if used_pct >= tiers[-1]:
        return "critical"
    if len(tiers) >= 2 and used_pct >= tiers[-2]:
        return "danger"
    if used_pct >= tiers[0]:
        return "warning"
    return ""


# Model aliases cache (rebuilt on SIGHUP via invalidate_model_aliases_cache())
_MODEL_ALIASES_CACHE = None


def get_model_aliases():
    """Return stable Agent-facing model aliases. Never exposes MODEL_NAME.
    Thread-safe: uses double-checked locking under _state_lock.
    """
    global _MODEL_ALIASES_CACHE
    if _MODEL_ALIASES_CACHE is not None:
        return _MODEL_ALIASES_CACHE
    with _state_lock:
        if _MODEL_ALIASES_CACHE is not None:
            return _MODEL_ALIASES_CACHE
        # Derived from the model catalog (model_registry.get_alias_list):
        # legacy surface (incl. always-exposed claude-opus-4-7 so existing
        # sessions never 404; without a cloud key the proxy falls back to
        # local gracefully) + extra route keys declared in configs/models.json.
        # Never exposes MODEL_NAME.
        aliases = model_registry.get_alias_list()
        _MODEL_ALIASES_CACHE = aliases
        return aliases


def invalidate_model_aliases_cache():
    """Invalidate the model aliases cache (called on SIGHUP reload)."""
    global _MODEL_ALIASES_CACHE
    _MODEL_ALIASES_CACHE = None


# Legacy static list — kept for backward compat in reload_config.py / tests.
# New code should call get_model_aliases().
MODEL_ALIASES = [
    "claude-3-5-sonnet-20241022",
    "claude-3-opus-20240229",
    "claude-3-5-haiku-20241022",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
    "claude-opus-4-7",
    "default",
    MODEL_NAME,
]

# Thread-local context for per-request logging
_log_ctx = threading.local()

# Thread-local context for per-request metrics collection
_metrics_ctx = threading.local()

# ---------------------------------------------------------------------------
# SIGHUP hot-reload infrastructure
# ---------------------------------------------------------------------------
_RELOAD_LOCK = threading.Lock()
RELOAD_CONFIG_PATH = os.environ.get(
    "PROXY_RELOAD_CONFIG",
    os.path.join(_SCRIPT_DIR, "configs", "active.conf"),
)
RELOAD_SECRET_PATH = os.environ.get(
    "PROXY_RELOAD_SECRET",
    os.path.join(_SCRIPT_DIR, "configs", "secret.local.conf"),
)

# Tier 1 scalars reloaded from conf. Format:
#   (env_key, python_attr_name, cast, cloud_default, local_default)
_RELOAD_SPEC = [
    # Clearing
    ("PROXY_CLEAR_ENABLED", "PROXY_CLEAR_ENABLED", "bool", "false", "true"),
    ("PROXY_CLEAR_THRESHOLD", "PROXY_CLEAR_THRESHOLD", "int", "30000", "15000"),
    ("PROXY_TOOL_KEEP", "PROXY_TOOL_KEEP", "int", "10", "2"),
    ("PROXY_FROZEN_HEAD", "PROXY_FROZEN_HEAD", "int", "0", "12"),
    ("PROXY_CLEAR_TAIL_FIRST", "PROXY_CLEAR_TAIL_FIRST", "bool", "true", "true"),
    ("PROXY_REREAD_PREVIEW_CHARS", "PROXY_REREAD_PREVIEW_CHARS", "int", "200", "200"),
    # Cache aligner
    ("PROXY_CACHE_ALIGN_ENABLED", "PROXY_CACHE_ALIGN_ENABLED", "bool", "false", "true"),
    ("PROXY_CACHE_ALIGN_HEAD", "PROXY_CACHE_ALIGN_HEAD", "int", "4", "4"),
    # Content tools fallback
    ("PROXY_CONTENT_TOOLS_FALLBACK", "CONTENT_TOOLS_FALLBACK_ENABLED", "bool", "true", "true"),
    # Semantic compression (Phase 2)
    ("PROXY_COMPRESS_ENABLED", "PROXY_COMPRESS_ENABLED", "bool", "false", "true"),
    ("PROXY_COMPRESS_THRESHOLD", "PROXY_COMPRESS_THRESHOLD", "int", "4096", "4096"),
    ("PROXY_TRUNCATE_REPLAYABLE_DROP", "PROXY_TRUNCATE_REPLAYABLE_DROP", "bool", "false", "false"),
    ("PROXY_COMPRESS_MODE", "PROXY_COMPRESS_MODE", "str", "semantic", "semantic"),
    ("PROXY_SCRUB_ANSI", "PROXY_SCRUB_ANSI", "bool", "true", "true"),
    ("PROXY_SIEVE_JSON_MAX_ITEMS", "PROXY_SIEVE_JSON_MAX_ITEMS", "int", "10", "10"),
    ("PROXY_SIEVE_JSON_MAX_STR_LEN", "PROXY_SIEVE_JSON_MAX_STR_LEN", "int", "200", "200"),
    ("PROXY_SIEVE_JSON_MAX_DEPTH", "PROXY_SIEVE_JSON_MAX_DEPTH", "int", "4", "4"),
    ("PROXY_DEDUPE_SCALARS", "PROXY_DEDUPE_SCALARS", "bool", "false", "false"),
    ("PROXY_LOG_DEDUPE", "PROXY_LOG_DEDUPE", "bool", "true", "true"),
    ("PROXY_COMPRESS_AUDIT", "PROXY_COMPRESS_AUDIT", "bool", "true", "true"),
    # TS-1 BM25 relevance-driven compression
    ("PROXY_BM25_ENABLED", "PROXY_BM25_ENABLED", "bool", "false", "true"),
    ("PROXY_BM25_K1", "PROXY_BM25_K1", "float", "1.5", "1.5"),
    ("PROXY_BM25_B", "PROXY_BM25_B", "float", "0.75", "0.75"),
    ("PROXY_BM25_KEEP_THRESHOLD", "PROXY_BM25_KEEP_THRESHOLD", "float", "3.5", "3.5"),
    ("PROXY_BM25_DROP_THRESHOLD", "PROXY_BM25_DROP_THRESHOLD", "float", "0.1", "0.1"),
    ("PROXY_BM25_DROP_TARGET_RATIO", "PROXY_BM25_DROP_TARGET_RATIO", "float", "0.45", "0.45"),
    ("PROXY_BM25_MIN_PREFIX", "PROXY_BM25_MIN_PREFIX", "int", "4", "4"),
    ("PROXY_BM25_IDF_LRU_MAX", "PROXY_BM25_IDF_LRU_MAX", "int", "10000", "10000"),
    # Context truncation
    ("PROXY_CTX_LIMIT_ENABLED", "PROXY_CTX_LIMIT_ENABLED", "bool", "false", "true"),
    ("PROXY_CTX_CHARS_LIMIT", "PROXY_CTX_CHARS_LIMIT", "int", "500000", "180000"),
    ("PROXY_CTX_KEEP_HEAD", "PROXY_CTX_KEEP_HEAD", "int", "2", "2"),
    ("PROXY_CTX_KEEP_TAIL", "PROXY_CTX_KEEP_TAIL", "int", "4", "4"),
    ("PROXY_CTX_TRUNCATE_STRATEGY", "PROXY_CTX_TRUNCATE_STRATEGY", "str", "char", "char"),
    ("PROXY_CTX_KEEP_ROUNDS", "PROXY_CTX_KEEP_ROUNDS", "int", "10", "10"),
    ("PROXY_CTX_KEEP_MESSAGES", "PROXY_CTX_KEEP_MESSAGES", "int", "40", "40"),
    ("PROXY_CTX_TOKEN_BUDGET", "PROXY_CTX_TOKEN_BUDGET", "int", "30000", "30000"),
    ("PROXY_CTX_TOKEN_RATIO", "PROXY_CTX_TOKEN_RATIO", "float", "2.0", "2.0"),
    # Lifecycle thresholds
    ("PROXY_CHARS_GROWTH", "PROXY_CHARS_GROWTH", "int", "80000", "40000"),
    ("PROXY_CHARS_EXPANSION", "PROXY_CHARS_EXPANSION", "int", "200000", "90000"),
    ("PROXY_CHARS_OOM_DANGER", "PROXY_CHARS_OOM_DANGER", "int", "1000000", "350000"),
    # Output control
    ("PROXY_MAX_TOKENS_OVERRIDE", "PROXY_MAX_TOKENS_OVERRIDE", "int", "0", "0"),
    ("PROXY_OUTPUT_TOKEN_LIMIT_RATIO", "PROXY_OUTPUT_TOKEN_LIMIT_RATIO", "float", "2.0", "2.0"),
    ("PROXY_BACKEND_TIMEOUT", "PROXY_BACKEND_TIMEOUT", "int", "600", "600"),
    ("PROXY_TIMEOUT_MARGIN_S", "PROXY_TIMEOUT_MARGIN_S", "int", "30", "30"),
    ("PROXY_STREAM_IDLE_TIMEOUT_S", "PROXY_STREAM_IDLE_TIMEOUT_S", "int", "30", "30"),
    ("PROXY_SSE_HEARTBEAT_BYTES", "PROXY_SSE_HEARTBEAT_BYTES", "int", "100000", "100000"),
    ("PROXY_SSE_HEARTBEAT_S", "PROXY_SSE_HEARTBEAT_S", "float", "15", "15"),
    ("PROXY_OOM_SAFE_TOKENS", "PROXY_OOM_SAFE_TOKENS", "int", "60000", "60000"),
    ("PROXY_RETRY_AFTER_SECONDS", "PROXY_RETRY_AFTER_SECONDS", "int", "30", "30"),
    ("PROXY_MAX_REQUEST_BYTES", "PROXY_MAX_REQUEST_BYTES", "int", str(500 * 1024), str(500 * 1024)),
    ("PROXY_CLOUD_MAX_REQUEST_BYTES", "PROXY_CLOUD_MAX_REQUEST_BYTES", "int", str(2 * 1024 * 1024), str(2 * 1024 * 1024)),
    # Loop detection
    ("PROXY_TEXT_LOOP_ENABLED", "PROXY_TEXT_LOOP_ENABLED", "bool", "true", "true"),
    ("PROXY_TEXT_LOOP_THRESHOLD", "PROXY_TEXT_LOOP_THRESHOLD", "int", "3", "3"),
    ("PROXY_TEXT_LOOP_MIN_CHARS", "PROXY_TEXT_LOOP_MIN_CHARS", "int", "100", "100"),
    ("PROXY_TEXT_LOOP_SIMILARITY", "PROXY_TEXT_LOOP_SIMILARITY", "float", "0.85", "0.85"),
    # DEF-109 context-size-based loop tiers
    ("PROXY_LOOP_CHARS_LONG", "PROXY_LOOP_CHARS_LONG", "int", "50000", "50000"),
    ("PROXY_LOOP_CHARS_VERY_LONG", "PROXY_LOOP_CHARS_VERY_LONG", "int", "100000", "100000"),
    # Phase 4 dynamic loop thresholds
    ("PROXY_LOOP_SESSION_SHORT_BOUND", "PROXY_LOOP_SESSION_SHORT_BOUND", "int", "10", "10"),
    ("PROXY_LOOP_SESSION_LONG_BOUND", "PROXY_LOOP_SESSION_LONG_BOUND", "int", "25", "25"),
    ("PROXY_LOOP_THRESHOLD_LONG", "PROXY_LOOP_THRESHOLD_LONG", "int", "4", "4"),
    ("PROXY_LOOP_THRESHOLD_VERY_LONG", "PROXY_LOOP_THRESHOLD_VERY_LONG", "int", "5", "5"),
    ("PROXY_TEXT_LOOP_THRESHOLD_LONG", "PROXY_TEXT_LOOP_THRESHOLD_LONG", "int", "4", "4"),
    ("PROXY_TEXT_LOOP_THRESHOLD_VERY_LONG", "PROXY_TEXT_LOOP_THRESHOLD_VERY_LONG", "int", "5", "5"),
    ("PROXY_BLOCKER_THRESHOLD_LONG", "PROXY_BLOCKER_THRESHOLD_LONG", "int", "3", "3"),
    ("PROXY_BLOCKER_THRESHOLD_VERY_LONG", "PROXY_BLOCKER_THRESHOLD_VERY_LONG", "int", "3", "3"),
    # Session continuation
    ("PROXY_SESSION_CONTINUATION_ENABLED", "PROXY_SESSION_CONTINUATION_ENABLED", "bool", "true", "true"),
    ("PROXY_SESSION_CONTINUATION_MIN_REQUESTS", "PROXY_SESSION_CONTINUATION_MIN_REQUESTS", "int", "2", "2"),
    # Dedup
    ("PROXY_DEDUP_WINDOW", "PROXY_DEDUP_WINDOW", "int", "2", "2"),
    # Blocker
    ("PROXY_BLOCKER_ENABLED", "PROXY_BLOCKER_ENABLED", "bool", "false", "true"),
    ("PROXY_BLOCKER_THRESHOLD", "PROXY_BLOCKER_THRESHOLD", "int", "2", "2"),
    ("PROXY_LOOP_INJECT_BUDGET", "PROXY_LOOP_INJECT_BUDGET", "int", "0", "0"),
    # Tool filter
    ("PROXY_TOOL_FILTER_ENABLED", "PROXY_TOOL_FILTER_ENABLED", "bool", "false", "true"),
    ("PROXY_TOOL_FILTER_MAX", "PROXY_TOOL_FILTER_MAX", "int", "20", "20"),
    ("PROXY_TOOL_FILTER_RECENT", "PROXY_TOOL_FILTER_RECENT", "int", "5", "5"),
    ("PROXY_TOOL_AUTO_PROMOTE_THRESHOLD", "PROXY_TOOL_AUTO_PROMOTE_THRESHOLD", "int", "3", "3"),
    ("PROXY_TOOLS_STABLE_SESSION", "PROXY_TOOLS_STABLE_SESSION", "bool", "false", "false"),
    # History index
    ("PROXY_HISTORY_INDEX", "PROXY_HISTORY_INDEX", "str", "rule", "rule"),
    ("PROXY_HISTORY_TOP_K", "PROXY_HISTORY_TOP_K", "int", "5", "5"),
    ("PROXY_HISTORY_MAX_CHARS", "PROXY_HISTORY_MAX_CHARS", "int", "500", "500"),
    # Metrics
    ("PROXY_METRICS_ENABLED", "PROXY_METRICS_ENABLED", "bool", "true", "true"),
    # Route
    ("PROXY_ROUTE_ENABLED", "PROXY_ROUTE_ENABLED", "bool", "false", "false"),
    ("PROXY_ROUTE_THRESHOLD_CHARS", "PROXY_ROUTE_THRESHOLD_CHARS", "int", "90000", "90000"),
    ("PROXY_CLOUD_BASE_URL", "PROXY_CLOUD_BASE_URL", "str", "https://api.deepseek.com/v1", "https://api.deepseek.com/v1"),
    ("PROXY_CLOUD_MODEL", "PROXY_CLOUD_MODEL", "str", "deepseek-v4-flash", "deepseek-v4-flash"),
    ("PROXY_CLOUD_API_KEY", "PROXY_CLOUD_API_KEY", "str", "", ""),
    ("PROXY_ROUTE_CLOUD_CONCURRENT", "PROXY_ROUTE_CLOUD_CONCURRENT", "int", "2", "2"),
    ("PROXY_ROUTE_MEMORY_PCT", "PROXY_ROUTE_MEMORY_PCT", "int", "90", "90"),
    ("PROXY_ROUTE_FALLBACK_ENABLED", "PROXY_ROUTE_FALLBACK_ENABLED", "bool", "true", "true"),
    ("PROXY_ROUTE_MAX_CLOUD_FAILS", "PROXY_ROUTE_MAX_CLOUD_FAILS", "int", "3", "3"),
    ("PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS", "PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS", "int", "300", "300"),
    ("PROXY_CLOUD_PRICE_INPUT", "PROXY_CLOUD_PRICE_INPUT", "float", "0.5", "0.5"),
    ("PROXY_CLOUD_PRICE_OUTPUT", "PROXY_CLOUD_PRICE_OUTPUT", "float", "1.5", "1.5"),
    ("PROXY_ROUTE_SENSITIVE_PATTERNS", "PROXY_ROUTE_SENSITIVE_PATTERNS", "str", "", ""),
    ("PROXY_ROUTE_DAILY_BUDGET", "PROXY_ROUTE_DAILY_BUDGET", "float", "0", "0"),
    ("PROXY_ROUTE_DAILY_BUDGET_HARD_STOP", "PROXY_ROUTE_DAILY_BUDGET_HARD_STOP", "bool", "true", "true"),
    ("PROXY_ROUTE_BUDGET_ALERT_TIERS", "PROXY_ROUTE_BUDGET_ALERT_TIERS", "str", "50,80,100", "50,80,100"),
    ("PROXY_ROUTE_PROFILE", "PROXY_ROUTE_PROFILE", "str", "", ""),
    ("PROXY_ROUTE_STICKY", "PROXY_ROUTE_STICKY", "bool", "true", "true"),
    ("PROXY_ROUTE_STICKY_RETURN_ROUNDS", "PROXY_ROUTE_STICKY_RETURN_ROUNDS", "int", "5", "5"),
    ("PROXY_ROUTE_STICKY_RETURN_RATIO", "PROXY_ROUTE_STICKY_RETURN_RATIO", "float", "0.7", "0.7"),
    # Dynamic max_tokens
    ("PROXY_DYNAMIC_MAX_TOKENS_ENABLED", "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", "bool", "false", "true"),
    ("PROXY_DYNAMIC_MAX_TOKENS_INIT", "PROXY_DYNAMIC_MAX_TOKENS_INIT", "int", "4096", "4096"),
    ("PROXY_DYNAMIC_MAX_TOKENS_GROWTH", "PROXY_DYNAMIC_MAX_TOKENS_GROWTH", "int", "4096", "4096"),
    ("PROXY_DYNAMIC_MAX_TOKENS_SATURATION", "PROXY_DYNAMIC_MAX_TOKENS_SATURATION", "int", "2048", "2048"),
    ("PROXY_DYNAMIC_MAX_TOKENS_OOM", "PROXY_DYNAMIC_MAX_TOKENS_OOM", "int", "4096", "4096"),
    ("PROXY_DYNAMIC_MAX_TOKENS_RAPID_MLX_RATIO", "PROXY_DYNAMIC_MAX_TOKENS_RAPID_MLX_RATIO", "float", "0.8", "0.8"),
    # L-73 / R-CM-6: 工具轮次输出下限兜底 + 长载荷工具不降压（reloadable）
    ("PROXY_DYNAMIC_MAX_TOKENS_FLOOR", "PROXY_DYNAMIC_MAX_TOKENS_FLOOR", "int", "32768", "32768"),
    ("PROXY_DYNAMIC_MAX_TOKENS_WRITE_NO_REDUCE", "PROXY_DYNAMIC_MAX_TOKENS_WRITE_NO_REDUCE", "bool", "true", "true"),
    # 动态并发（2026-10-21 DEF-316：CONFIG_REGISTRY 标 reloadable，但 _RELOAD_SPEC
    # 漏登记 → SIGHUP 无法关闭本地动态并发，_adjust_concurrency 仍可把 1 抬到 4。
    # 48GB 机器上这就是 AGENTS.md §8.1 红线被绕过：prefill 与 decode 抢同一块 GPU，
    # 实测 decode 52.9→23.2 tok/s、冷 48K TTFT 259s。补登记后 reload 生效。）
    ("PROXY_DYNAMIC_CONCURRENT_ENABLED", "PROXY_DYNAMIC_CONCURRENT_ENABLED", "bool", "false", "true"),
    ("PROXY_DYNAMIC_CONCURRENT_MIN", "PROXY_DYNAMIC_CONCURRENT_MIN", "int", "1", "1"),
    ("PROXY_DYNAMIC_CONCURRENT_MAX", "PROXY_DYNAMIC_CONCURRENT_MAX", "int", "8", "4"),
    ("PROXY_DYNAMIC_CONCURRENT_LATENCY_P95_MS", "PROXY_DYNAMIC_CONCURRENT_LATENCY_P95_MS", "float", "30000", "30000"),
    ("PROXY_DYNAMIC_CONCURRENT_ERROR_RATE", "PROXY_DYNAMIC_CONCURRENT_ERROR_RATE", "float", "0.2", "0.2"),
    # 请求优先级队列（Phase 1，默认关闭）
    ("PROXY_QUEUE_ENABLED", "PROXY_QUEUE_ENABLED", "bool", "false", "false"),
    ("PROXY_QUEUE_TIMEOUT_SECONDS", "PROXY_QUEUE_TIMEOUT_SECONDS", "int", "300", "300"),
    ("PROXY_QUEUE_LARGE_THRESHOLD_CHARS", "PROXY_QUEUE_LARGE_THRESHOLD_CHARS", "int", "80000", "80000"),
    ("PROXY_QUEUE_HUGE_THRESHOLD_CHARS", "PROXY_QUEUE_HUGE_THRESHOLD_CHARS", "int", "350000", "350000"),
    ("PROXY_QUEUE_HUGE_ACTION", "PROXY_QUEUE_HUGE_ACTION", "str", "cloud", "cloud"),
    # R13-R16 诊断数据面（reloadable 开关；路径类为 module 常量不热更）
    ("PROXY_DIAG_ENABLED", "PROXY_DIAG_ENABLED", "bool", "true", "true"),
    ("PROXY_DIAG_SSE_TAIL", "PROXY_DIAG_SSE_TAIL", "bool", "true", "true"),
    ("PROXY_DIAG_SESSION_TTL_MIN", "PROXY_DIAG_SESSION_TTL_MIN", "int", "180", "180"),
    ("PROXY_DIAG_SESSION_MAX", "PROXY_DIAG_SESSION_MAX", "int", "64", "64"),
    # L-129/P2(2026-11-05): 本地 cache 命中上报 CLI（默认关；reloadable）
    ("PROXY_REPORT_CACHE_USAGE", "PROXY_REPORT_CACHE_USAGE", "bool", "false", "false"),
    ("PROXY_DIAG_ARCHIVE_ENABLED", "PROXY_DIAG_ARCHIVE_ENABLED", "bool", "true", "true"),
    ("PROXY_DIAG_ARCHIVE_MAX_MB", "PROXY_DIAG_ARCHIVE_MAX_MB", "int", "200", "200"),
    ("PROXY_DIAG_LEDGER_ENABLED", "PROXY_DIAG_LEDGER_ENABLED", "bool", "true", "true"),
    ("PROXY_DIAG_LEDGER_MAX_MB", "PROXY_DIAG_LEDGER_MAX_MB", "int", "100", "100"),
    # L-28(2026-10-26): sessions.jsonl 日归档保留天数(0=无限,见 diagnostics.py)
    ("PROXY_DIAG_SESSIONS_RETENTION_DAYS", "PROXY_DIAG_SESSIONS_RETENTION_DAYS",
     "int", "90", "90"),
    # S-17/BR-4 录制面（默认关; reloadable——激活一行 conf + reload）
    ("PROXY_REQUEST_ARCHIVE_ENABLED", "PROXY_REQUEST_ARCHIVE_ENABLED", "bool", "false", "false"),
    ("PROXY_REQUEST_ARCHIVE_DIR", "PROXY_REQUEST_ARCHIVE_DIR", "str",
     "logs/diag/archive-req", "logs/diag/archive-req"),
    ("PROXY_REQUEST_ARCHIVE_MAX_MB", "PROXY_REQUEST_ARCHIVE_MAX_MB", "int", "2048", "2048"),
    ("PROXY_REQUEST_ARCHIVE_RESPONSE_MAX_CHARS", "PROXY_REQUEST_ARCHIVE_RESPONSE_MAX_CHARS",
     "int", "65536", "65536"),
    # H_BE shadow 探针（只测不动；默认关，SIGHUP 可热开）
    ("PROXY_HBE_ENABLED", "PROXY_HBE_ENABLED", "bool", "false", "false"),
    ("PROXY_HBE_MIN_CHARS", "PROXY_HBE_MIN_CHARS", "int", "20000", "20000"),
    ("PROXY_HBE_SAMPLE_EVERY", "PROXY_HBE_SAMPLE_EVERY", "int", "4", "4"),
    ("PROXY_HBE_TOP_LOGPROBS", "PROXY_HBE_TOP_LOGPROBS", "int", "20", "20"),
    ("PROXY_HBE_MAX_TOKENS", "PROXY_HBE_MAX_TOKENS", "int", "160", "160"),
    ("PROXY_HBE_LOCK_WAIT_S", "PROXY_HBE_LOCK_WAIT_S", "float", "5.0", "5.0"),
    ("PROXY_HBE_TIMEOUT_S", "PROXY_HBE_TIMEOUT_S", "int", "120", "120"),
    # PDC 渐进披露（MVP 起 PD_ENABLED 为 getattr 默认，2026-08-30 正式注册）
    ("PROXY_PD_ENABLED", "PROXY_PD_ENABLED", "bool", "true", "true"),
    ("PROXY_PD_MICRO_TURN_ENABLED", "PROXY_PD_MICRO_TURN_ENABLED", "bool", "false", "false"),
    ("PROXY_PD_MICRO_TURN_MAX", "PROXY_PD_MICRO_TURN_MAX", "int", "2", "2"),
    # L-62(2026-09-30): 旁白文本持有——微轮自答对"文本+ctx_recall"响应同样可用
    # （默认 false：代码落地行为中立；激活=conf true + reload）
    ("PROXY_PD_MICRO_TURN_HOLD_TEXT", "PROXY_PD_MICRO_TURN_HOLD_TEXT", "bool", "false", "false"),
    # 修法②(2026-12-18): 思考闭块重派——思考已流出不否决微轮（默认 false：行为中立；
    # 激活=conf true + reload）
    ("PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED", "PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED", "bool", "false", "false"),
    # P0(ii) ctx_recall 复发-交错计数（2026-09-30）
    ("PROXY_CTX_RECALL_STREAK_ENABLED", "PROXY_CTX_RECALL_STREAK_ENABLED", "bool", "true", "true"),
    ("PROXY_CTX_RECALL_STREAK_THRESHOLD", "PROXY_CTX_RECALL_STREAK_THRESHOLD", "int", "3", "3"),
    ("PROXY_CTX_RECALL_STREAK_STALE_TURNS", "PROXY_CTX_RECALL_STREAK_STALE_TURNS", "int", "2", "2"),
    ("PROXY_PIN_ENABLED", "PROXY_PIN_ENABLED", "bool", "false", "false"),
    ("PROXY_PIN_BUDGET_RATIO", "PROXY_PIN_BUDGET_RATIO", "float", "0.05", "0.05"),
    ("PROXY_FOLD_DENSE_ENABLED", "PROXY_FOLD_DENSE_ENABLED", "bool", "false", "false"),
    ("PROXY_FOLD_DENSE_MAX_FILES", "PROXY_FOLD_DENSE_MAX_FILES", "int", "10", "10"),
    ("PROXY_FOLD_DENSE_MAX_CHARS", "PROXY_FOLD_DENSE_MAX_CHARS", "int", "800", "800"),
    # ctx_recall 自闭环 auto-recall（默认关，实验臂/灰度开；SIGHUP 可热开）
    ("PROXY_AUTO_RECALL_ENABLED", "PROXY_AUTO_RECALL_ENABLED", "bool", "false", "false"),
    ("PROXY_AUTO_RECALL_DUP_THRESHOLD", "PROXY_AUTO_RECALL_DUP_THRESHOLD", "int", "3", "3"),
    ("PROXY_AUTO_RECALL_MAX_CHARS", "PROXY_AUTO_RECALL_MAX_CHARS", "int", "4000", "4000"),
    ("PROXY_AUTO_RECALL_PER_SESSION", "PROXY_AUTO_RECALL_PER_SESSION", "int", "5", "5"),
    ("PROXY_TOMBSTONE_RECALL_ENABLED", "PROXY_TOMBSTONE_RECALL_ENABLED", "bool", "false", "false"),
    ("PROXY_EMIT_THINKING_BLOCKS", "PROXY_EMIT_THINKING_BLOCKS", "bool", "true", "true"),
    # 思考预算护栏（2026-10-29）：G1 分账 + G2 降级重试
    ("PROXY_THINKING_GUARD_ENABLED", "PROXY_THINKING_GUARD_ENABLED", "bool", "true", "true"),
    ("PROXY_THINKING_GUARD_MAX_RETRY", "PROXY_THINKING_GUARD_MAX_RETRY", "int", "1", "1"),
    ("PROXY_THINKING_BUDGET_TOKENS", "PROXY_THINKING_BUDGET_TOKENS", "int", "0", "0"),
    ("PROXY_THINKING_ANSWER_RESERVE", "PROXY_THINKING_ANSWER_RESERVE", "int", "0", "0"),
    ("PROXY_FNF_GUIDE_ENABLED", "PROXY_FNF_GUIDE_ENABLED", "bool", "false", "false"),
    ("PROXY_FNF_CANDIDATES_ENABLED", "PROXY_FNF_CANDIDATES_ENABLED", "bool", "false", "false"),
    ("PROXY_FNF_TEST_STATUS_ENABLED", "PROXY_FNF_TEST_STATUS_ENABLED", "bool", "false", "false"),
    ("PROXY_FNF_EVIDENCE_ENABLED", "PROXY_FNF_EVIDENCE_ENABLED", "bool", "false", "false"),
    ("PROXY_FNF_ESCALATION_ENABLED", "PROXY_FNF_ESCALATION_ENABLED", "bool", "false", "false"),
    ("PROXY_FNF_E1_PATH_THRESHOLD", "PROXY_FNF_E1_PATH_THRESHOLD", "int", "5", "5"),
    ("PROXY_FNF_E2_SESSION_THRESHOLD", "PROXY_FNF_E2_SESSION_THRESHOLD", "int", "10", "10"),
    ("PROXY_FNF_E3_SESSION_THRESHOLD", "PROXY_FNF_E3_SESSION_THRESHOLD", "int", "16", "16"),
    ("PROXY_LOOP_BASH_PATH_KEYS_ENABLED", "PROXY_LOOP_BASH_PATH_KEYS_ENABLED", "bool", "false", "false"),
    ("PROXY_LOOP_ESCALATION_MEMORY_ENABLED", "PROXY_LOOP_ESCALATION_MEMORY_ENABLED", "bool", "false", "false"),
    ("PROXY_LOOP_STICKY_TURNS", "PROXY_LOOP_STICKY_TURNS", "int", "3", "3"),
    # DEF-340（2026-12-10）：本地 reasoning effort 面（缺省＝补目录档位前的行为）
    ("PROXY_LOCAL_REASONING_EFFORT", "PROXY_LOCAL_REASONING_EFFORT", "str", "engine_default", "engine_default"),
    ("PROXY_REASONING_EFFORT_OVERRIDE_ENABLED", "PROXY_REASONING_EFFORT_OVERRIDE_ENABLED", "bool", "false", "false"),
    ("PROXY_FNF_ESCALATION_LOCAL_ENABLED", "PROXY_FNF_ESCALATION_LOCAL_ENABLED", "bool", "false", "false"),
    # K1 状态摘要 pin(2026-10-10, 分层契约 context-layered-contract §3/§5; SIGHUP 可热开)
    ("PROXY_TEST_STATE_ENABLED", "PROXY_TEST_STATE_ENABLED", "bool", "false", "false"),
    # S1 脚手架路由(2026-10-10, multi-agent-architecture §五建议1; SIGHUP 可热开)
    ("PROXY_SCAFFOLD_ROUTE_ENABLED", "PROXY_SCAFFOLD_ROUTE_ENABLED", "bool", "false", "false"),
    # S2 出域过滤(2026-10-10, data-egress-tiering §4.2; SIGHUP 可热开)
    ("PROXY_EGRESS_FILTER_ENABLED", "PROXY_EGRESS_FILTER_ENABLED", "bool", "false", "false"),
    ("PROXY_CTX_VIEW_STABLE_ENABLED", "PROXY_CTX_VIEW_STABLE_ENABLED", "bool", "false", "false"),
    ("PROXY_AUX_ISOLATION_STRICT", "PROXY_AUX_ISOLATION_STRICT", "bool", "false", "false"),
    ("PROXY_CLOUD_CM_ENABLED", "PROXY_CLOUD_CM_ENABLED", "bool", "false", "false"),
    ("PROXY_CTX_ENGINE_ENABLED", "PROXY_CTX_ENGINE_ENABLED", "bool", "false", "false"),
    ("PROXY_CTX_EPOCH_TRIGGER_TOKENS", "PROXY_CTX_EPOCH_TRIGGER_TOKENS", "int", "0", "0"),
    ("PROXY_CTX_WINDOW_K", "PROXY_CTX_WINDOW_K", "int", "0", "0"),
    # R-CM-3 门控式 epoch 折叠（默认关；SIGHUP 可热开）
    ("PROXY_CTX_EPOCH_RUBRIC_ENABLED", "PROXY_CTX_EPOCH_RUBRIC_ENABLED", "bool", "false", "false"),
    ("PROXY_CTX_EPOCH_RUBRIC_STUCK_MAX", "PROXY_CTX_EPOCH_RUBRIC_STUCK_MAX", "int", "5", "5"),
    ("PROXY_DIAG_TIMINGS_SOURCE", "PROXY_DIAG_TIMINGS_SOURCE", "str", "auto", "auto"),
    # ADR-013 T1 admin 注入原语（reloadable；默认空 token=localhost-only）
    ("PROXY_ADMIN_TOKEN", "PROXY_ADMIN_TOKEN", "str", "", ""),
    ("PROXY_INJECT_MAX_CHARS", "PROXY_INJECT_MAX_CHARS", "int", "4000", "4000"),
    # R-CM-5 预取/推送披露（默认关；SIGHUP 可热开）
    ("PROXY_PD_PREFETCH_ENABLED", "PROXY_PD_PREFETCH_ENABLED", "bool", "false", "false"),
    ("PROXY_PD_PREFETCH_TOP_K", "PROXY_PD_PREFETCH_TOP_K", "int", "3", "3"),
    ("PROXY_PD_PREFETCH_MAX_CHARS", "PROXY_PD_PREFETCH_MAX_CHARS", "int", "2000", "2000"),
    ("PROXY_PD_PREFETCH_PER_SESSION", "PROXY_PD_PREFETCH_PER_SESSION", "int", "5", "5"),
    # R-CM-4 符号级检索增强（默认关；SIGHUP 可热开）
    ("PROXY_RECALL_SYMBOL_ENABLED", "PROXY_RECALL_SYMBOL_ENABLED", "bool", "false", "false"),
    ("PROXY_RECALL_SYMBOL_TOOL", "PROXY_RECALL_SYMBOL_TOOL", "str", "grep", "grep"),
    ("PROXY_RECALL_SYMBOL_CMD", "PROXY_RECALL_SYMBOL_CMD", "str", "", ""),
    ("PROXY_RECALL_SYMBOL_MAX_REFS", "PROXY_RECALL_SYMBOL_MAX_REFS", "int", "8", "8"),
    ("PROXY_RECALL_SYMBOL_TIMEOUT_S", "PROXY_RECALL_SYMBOL_TIMEOUT_S", "int", "3", "3"),
    ("PROXY_RECALL_SYMBOL_ROOT", "PROXY_RECALL_SYMBOL_ROOT", "str", "", ""),
    # R-CM-1 跨会话持久记忆（默认关；SIGHUP 可热开）
    ("PROXY_MEMORY_ENABLED", "PROXY_MEMORY_ENABLED", "bool", "false", "false"),
    ("PROXY_MEMORY_DB_PATH", "PROXY_MEMORY_DB_PATH", "str", "logs/memory/memory.db", "logs/memory/memory.db"),
    ("PROXY_MEMORY_DEFAULT_PROJECT", "PROXY_MEMORY_DEFAULT_PROJECT", "str", "default", "default"),
    ("PROXY_MEMORY_INJECT_MAX_CHARS", "PROXY_MEMORY_INJECT_MAX_CHARS", "int", "2000", "2000"),
    ("PROXY_MEMORY_TOP_K", "PROXY_MEMORY_TOP_K", "int", "5", "5"),
    ("PROXY_MEMORY_TTL_DAYS", "PROXY_MEMORY_TTL_DAYS", "int", "90", "90"),
    # R-CM-2 自动交接摘要（默认关；SIGHUP 可热开）
    ("PROXY_HANDOFF_ENABLED", "PROXY_HANDOFF_ENABLED", "bool", "false", "false"),
    ("PROXY_HANDOFF_TRIGGER_CHARS", "PROXY_HANDOFF_TRIGGER_CHARS", "int", "0", "0"),
    ("PROXY_HANDOFF_MAX_CHARS", "PROXY_HANDOFF_MAX_CHARS", "int", "3000", "3000"),
    ("PROXY_HANDOFF_DIR", "PROXY_HANDOFF_DIR", "str", "logs/diag/handoff", "logs/diag/handoff"),
    # 会话键按 system 分叉（默认关；锯齿缓存事故定案修复）
    ("PROXY_SESSION_KEY_SPLIT_BY_SYSTEM", "PROXY_SESSION_KEY_SPLIT_BY_SYSTEM", "bool", "false", "false"),
]


# ---------------------------------------------------------------------------
# Config helper functions
# ---------------------------------------------------------------------------

def _parse_conf_env(path):
    """Parse a bash-style KEY="value" config file into a dict.

    Handles double/single quotes, comments (#), and blank lines.
    Strips inline comments (space + #) after quoted values.
    Does NOT evaluate shell expansions.
    """
    result = {}
    if not path or not os.path.isfile(path):
        return result
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                # Strip bash export/declare prefixes so both
                #   export VAR="value"
                #   declare -x VAR="value"
                # are parsed correctly.
                if key.startswith("export "):
                    key = key[len("export "):].strip()
                elif key.startswith("declare -x "):
                    key = key[len("declare -x "):].strip()
                val = val.strip()
                if len(val) >= 2 and val[0] in ('"', "'"):
                    quote = val[0]
                    end = val.find(quote, 1)
                    if end != -1:
                        trailing = val[end + 1:].strip()
                        if trailing.startswith("#"):
                            val = val[:end + 1]
                else:
                    # 无引号值 + 行尾注释（2026-10-29 修）：bash 规则——`#` 前有
                    # 空白才算注释起始（`a#b` 属值本身）。此前只处理带引号的分支，
                    # 于是
                    #   export PROXY_COMPRESS_ENABLED=false   # 上下文工程引擎接管
                    # 被解析成 "false              # 上下文工程引擎接管" → reload 时
                    # bool/int 转型失败(保留旧值+WARN)、str 型则**静默写入垃圾值**；
                    # 进程 vs conf 漂移检测（tools/flag_drift_check.sh）首次运行时
                    # 正是被这一行误报出来。
                    m = re.search(r"\s+#", val)
                    if m:
                        val = val[:m.start()].rstrip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                if key:
                    result[key] = val
    except OSError:
        pass
    return result


def _cast_config_value(value, cast):
    if cast == "int":
        return int(value)
    if cast == "float":
        return float(value)
    if cast == "bool":
        return str(value).lower() in ("1", "true", "yes")
    return value

# ---------------------------------------------------------------------------
# Secrets: macOS login keychain (authoritative) with legacy conf fallback
# ---------------------------------------------------------------------------
# Secrets are stored in the login keychain as generic passwords:
#   service = $PROXY_KEYCHAIN_SERVICE (default "llama.cpp-proxy")
#   account = the variable name, e.g. "PROXY_CLOUD_API_KEY"
#
# Nothing is read from disk on the happy path. `configs/secret.local.conf`
# survives only as a migration fallback for names the keychain does not hold
# (non-macOS hosts, CI, fresh checkouts before `manage.sh secrets-import`).
#
# Manage entries with:
#   security add-generic-password -s llama.cpp-proxy -a NAME -w 'value' -U
#   security find-generic-password -s llama.cpp-proxy -a NAME -w
#   security delete-generic-password -s llama.cpp-proxy -a NAME
KEYCHAIN_SERVICE = os.environ.get("PROXY_KEYCHAIN_SERVICE", "llama.cpp-proxy")

# Canonical secret names. Extra names found in the legacy conf still load.
KEYCHAIN_SECRET_NAMES = (
    "LLAMA_API_KEY",
    "PROXY_CLOUD_API_KEY",
    "KIMI_API_KEY",
    "ZAI_API_KEY",
    "BIGMODEL_API_TOKEN",
)

# Per-process cache so hot paths never spawn `security` twice for one name.
_keychain_cache = {}


def keychain_get(name, account=None):
    """Read one secret from the macOS login keychain. Returns '' when absent.

    Never raises: a missing/locked keychain is indistinguishable from an
    unset secret, which degrades to the legacy conf fallback in
    load_secret_env(). Results are cached until clear_keychain_cache().
    """
    import sys as _sys
    if name in _keychain_cache:
        return _keychain_cache[name]
    value = ""
    # PROXY_KEYCHAIN_DISABLE=1 keeps tests / shadow runs from silently picking
    # up the developer's real production keys off the login keychain.
    if _sys.platform == "darwin" and not os.environ.get("PROXY_KEYCHAIN_DISABLE"):
        try:
            value = subprocess.check_output(
                ["security", "find-generic-password",
                 "-s", KEYCHAIN_SERVICE,
                 "-a", account or name,
                 "-w"],
                text=True, timeout=5, stderr=subprocess.DEVNULL,
            ).strip()
        except Exception:
            value = ""
    _keychain_cache[name] = value
    return value


def clear_keychain_cache():
    """Drop cached keychain reads. Called by reload_config on SIGHUP so a
    rotated keychain entry takes effect without a process restart."""
    _keychain_cache.clear()


def load_secret_env(legacy_path=None):
    """Resolve the full secret env mapping: keychain first, legacy conf second.

    Keychain wins per-name. The legacy file is consulted only for names the
    keychain does not provide, so a partial keychain migration keeps working
    while never letting stale plaintext shadow a rotated key.
    """
    result = {}
    for name in KEYCHAIN_SECRET_NAMES:
        value = keychain_get(name)
        if value:
            result[name] = value
    legacy = _parse_conf_env(
        legacy_path or RELOAD_SECRET_PATH
        or os.path.join(_SCRIPT_DIR, "configs", "secret.local.conf")
    )
    for key, value in legacy.items():
        result.setdefault(key, value)
    return result


# Populate PROXY_CLOUD_API_KEY plus every provider key_env at import time, so
# direct `python3 anthropic_proxy.py` works without `./manage.sh` exporting the
# environment first. Pre-existing env vars are never clobbered.
_secret_env = load_secret_env()
if not PROXY_CLOUD_API_KEY:
    PROXY_CLOUD_API_KEY = _secret_env.get("PROXY_CLOUD_API_KEY", "")
for _k, _v in _secret_env.items():
    if _v and not globals().get(_k):
        globals()[_k] = _v

# Also update anthropic_proxy module if already imported
import sys as _sys
if "anthropic_proxy" in _sys.modules:
    _sys.modules["anthropic_proxy"].PROXY_CLOUD_API_KEY = PROXY_CLOUD_API_KEY


# ---------------------------------------------------------------------------
# All public names exportable via `from proxy_state import *`
# ---------------------------------------------------------------------------
__all__ = [
    # Backend
    "LLAMA_BASE", "LLAMA_API_KEY", "BACKEND_TYPE", "IS_CLOUD", "_strategy", "_SCRIPT_DIR",
    # Status API / agent_go integration
    "PROXY_STATUS_API_VERSION", "_ACTIVE_CONF_PATH", "_WATCHDOG_STATE_PATH", "_LIFECYCLE_EVENTS_PATH",
    # R13-R16 diagnostics data plane
    "PROXY_BACKEND_NAME", "PROXY_DIAG_ENABLED", "PROXY_DIAG_SSE_TAIL",
    "PROXY_DIAG_SESSION_TTL_MIN", "PROXY_DIAG_SESSION_MAX", "PROXY_DIAG_ARCHIVE_ENABLED",
    "PROXY_DIAG_ARCHIVE_MAX_MB", "PROXY_DIAG_TIMINGS_SOURCE",
    "PROXY_DIAG_LEDGER_ENABLED", "PROXY_DIAG_LEDGER_MAX_MB",
    "PROXY_DIAG_SESSIONS_RETENTION_DAYS",
    "PROXY_REQUEST_ARCHIVE_ENABLED", "PROXY_REQUEST_ARCHIVE_DIR",
    "PROXY_REQUEST_ARCHIVE_MAX_MB", "PROXY_REQUEST_ARCHIVE_RESPONSE_MAX_CHARS",
    "PROXY_HBE_ENABLED", "PROXY_HBE_MIN_CHARS", "PROXY_HBE_SAMPLE_EVERY",
    "PROXY_HBE_TOP_LOGPROBS", "PROXY_HBE_MAX_TOKENS", "PROXY_HBE_LOCK_WAIT_S",
    "PROXY_HBE_TIMEOUT_S",
    "PROXY_CTX_ENGINE_ENABLED", "PROXY_CTX_EPOCH_TRIGGER_TOKENS", "PROXY_CTX_WINDOW_K",
    "PROXY_CTX_EPOCH_RUBRIC_ENABLED", "PROXY_CTX_EPOCH_RUBRIC_STUCK_MAX",
    # R-CM-5 预取/推送披露
    "PROXY_PD_PREFETCH_ENABLED", "PROXY_PD_PREFETCH_TOP_K",
    "PROXY_PD_PREFETCH_MAX_CHARS", "PROXY_PD_PREFETCH_PER_SESSION",
    "_SESSION_PREFETCH_STATE",
    # R-CM-4 符号级检索增强
    "PROXY_RECALL_SYMBOL_ENABLED", "PROXY_RECALL_SYMBOL_TOOL", "PROXY_RECALL_SYMBOL_CMD",
    "PROXY_RECALL_SYMBOL_MAX_REFS", "PROXY_RECALL_SYMBOL_TIMEOUT_S", "PROXY_RECALL_SYMBOL_ROOT",
    # R-CM-1/R-CM-2 跨会话记忆 + 自动交接
    "PROXY_MEMORY_ENABLED", "PROXY_MEMORY_DB_PATH", "PROXY_MEMORY_DEFAULT_PROJECT",
    "PROXY_MEMORY_INJECT_MAX_CHARS", "PROXY_MEMORY_TOP_K", "PROXY_MEMORY_TTL_DAYS",
    "PROXY_HANDOFF_ENABLED", "PROXY_HANDOFF_TRIGGER_CHARS", "PROXY_HANDOFF_MAX_CHARS",
    "PROXY_HANDOFF_DIR", "_SESSION_MEMORY_SEEN", "_SESSION_HANDOFF_SEEN",
    "_SESSION_INJECT_SEEN_MAX",
    "PROXY_SESSION_KEY_SPLIT_BY_SYSTEM",
    "_DIAG_DIR", "_DIAG_SESSIONS_PATH", "_DIAG_ARCHIVE_DIR", "_DIAG_LEDGER_DIR", "_diag_lock", "_diag_ctx",
    # Concurrency
    "PROXY_MAX_CONCURRENT", "_llama_lock", "MODEL_NAME",
    # Tool-result clearing
    "PROXY_CLEAR_ENABLED", "PROXY_CLEAR_THRESHOLD", "PROXY_TOOL_KEEP",
    "PROXY_FROZEN_HEAD", "PROXY_CLEAR_TAIL_FIRST",
    # Cache aligner
    "PROXY_CACHE_ALIGN_ENABLED", "PROXY_CACHE_ALIGN_HEAD",
    # Shared state
    "_SESSION_LAST_MESSAGES", "_LOOP_SESSION_STATE", "_SESSION_REQUEST_COUNT",
    "_SESSION_TOOL_FREQ",
    # Compression
    "PROXY_COMPRESS_ENABLED", "PROXY_COMPRESS_THRESHOLD", "PROXY_COMPRESS_MODE",
    "PROXY_SCRUB_ANSI", "PROXY_SIEVE_JSON_MAX_ITEMS", "PROXY_SIEVE_JSON_MAX_STR_LEN",
    "PROXY_SIEVE_JSON_MAX_DEPTH", "PROXY_LOG_DEDUPE", "PROXY_DEDUPE_SCALARS",
    "PROXY_COMPRESS_AUDIT", "PROXY_COMPRESSION_PROFILE", "CONTENT_TOOLS_FALLBACK_ENABLED",
    # TS-1 BM25
    "PROXY_BM25_ENABLED", "PROXY_BM25_K1", "PROXY_BM25_B",
    "PROXY_BM25_KEEP_THRESHOLD", "PROXY_BM25_DROP_THRESHOLD", "PROXY_BM25_DROP_TARGET_RATIO",
    "PROXY_BM25_MIN_PREFIX", "PROXY_BM25_IDF_LRU_MAX",
    # Context truncation
    "PROXY_CTX_LIMIT_ENABLED", "PROXY_CTX_CHARS_LIMIT", "PROXY_CTX_KEEP_HEAD",
    "PROXY_CTX_KEEP_TAIL", "PROXY_CTX_TRUNCATE_STRATEGY", "PROXY_CTX_KEEP_ROUNDS",
    "PROXY_CTX_KEEP_MESSAGES", "PROXY_CTX_TOKEN_BUDGET", "PROXY_CTX_TOKEN_RATIO",
    # Lifecycle thresholds
    "PROXY_CHARS_GROWTH", "PROXY_CHARS_EXPANSION", "PROXY_CHARS_SATURATION",
    "PROXY_CHARS_OOM_DANGER",
    # Output control
    "PROXY_MAX_TOKENS_OVERRIDE", "PROXY_OUTPUT_TOKEN_LIMIT_RATIO",
    "PROXY_BACKEND_TIMEOUT", "PROXY_OOM_SAFE_CHARS", "PROXY_PRE_TRUNCATE_CHARS",
    "PROXY_MAX_REQUEST_BYTES", "PROXY_OOM_SAFE_TOKENS", "PROXY_RETRY_AFTER_SECONDS", "PROXY_CLOUD_MAX_REQUEST_BYTES",
    "PROXY_TIMEOUT_MARGIN_S", "PROXY_STREAM_IDLE_TIMEOUT_S",
    "StreamIdleTimeout",
    # Token ratios
    "PROXY_TOKEN_RATIO_CHINESE", "PROXY_TOKEN_RATIO_ENGLISH", "PROXY_TOKEN_RATIO_CODE",
    # Memory
    "PROXY_MEMORY_REJECT_THRESHOLD",
    # Dynamic max_tokens
    "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", "PROXY_DYNAMIC_MAX_TOKENS_INIT",
    "PROXY_DYNAMIC_MAX_TOKENS_GROWTH", "PROXY_DYNAMIC_MAX_TOKENS_SATURATION",
    "PROXY_DYNAMIC_MAX_TOKENS_OOM", "PROXY_DYNAMIC_MAX_TOKENS_RAPID_MLX_RATIO",
    "PROXY_DYNAMIC_MAX_TOKENS_FLOOR", "PROXY_DYNAMIC_MAX_TOKENS_WRITE_NO_REDUCE",
    "PROXY_BLOCK_CUT_TOOL_CALLS",
    # Snapshots
    "PROXY_SNAPSHOT_ENABLED", "PROXY_SNAPSHOT_MAX_FILES",
    # Dynamic concurrency
    "PROXY_DYNAMIC_CONCURRENT_ENABLED", "PROXY_DYNAMIC_CONCURRENT_MIN",
    "PROXY_DYNAMIC_CONCURRENT_MAX", "PROXY_DYNAMIC_CONCURRENT_LATENCY_P95_MS",
    "PROXY_DYNAMIC_CONCURRENT_ERROR_RATE",
    # Loop detection
    "PROXY_LOOP_THRESHOLD", "PROXY_LOOP_LEVEL2", "PROXY_LOOP_LEVEL3",
    "PROXY_CTX_RECALL_STREAK_ENABLED", "PROXY_CTX_RECALL_STREAK_THRESHOLD",
    "PROXY_CTX_RECALL_STREAK_STALE_TURNS",
    "PROXY_LOOP_CHARS_LONG", "PROXY_LOOP_CHARS_VERY_LONG",
    "PROXY_LOOP_SESSION_SHORT_BOUND", "PROXY_LOOP_SESSION_LONG_BOUND",
    "PROXY_LOOP_THRESHOLD_LONG", "PROXY_LOOP_THRESHOLD_VERY_LONG",
    "PROXY_TEXT_LOOP_ENABLED", "PROXY_TEXT_LOOP_THRESHOLD", "PROXY_TEXT_LOOP_MIN_CHARS",
    "PROXY_TEXT_LOOP_SIMILARITY",
    "PROXY_TEXT_LOOP_THRESHOLD_LONG", "PROXY_TEXT_LOOP_THRESHOLD_VERY_LONG",
    # Session continuation
    "PROXY_SESSION_CONTINUATION_ENABLED", "PROXY_SESSION_CONTINUATION_MIN_REQUESTS",
    # Dedup
    "PROXY_DEDUP_WINDOW", "_DEDUP_CACHE",
    # Sliding windows
    "_LATENCY_WINDOW", "_ERROR_WINDOW", "_LATENCY_BY_TARGET", "_METRICS_V1_FIELDS",
    # Re-read
    "PROXY_REREAD_PREVIEW_CHARS",
    # Blocker
    "PROXY_BLOCKER_ENABLED", "PROXY_BLOCKER_THRESHOLD",
    "PROXY_BLOCKER_THRESHOLD_LONG", "PROXY_BLOCKER_THRESHOLD_VERY_LONG",
    "_BLOCKER_ERROR_MARKERS",
    # Tool filter
    "PROXY_TOOL_FILTER_ENABLED", "PROXY_TOOL_FILTER_MAX", "PROXY_TOOL_FILTER_RECENT",
    "PROXY_TOOL_AUTO_PROMOTE_THRESHOLD", "PROXY_TOOLS_STABLE_SESSION",
    "TOOL_ALWAYS_KEEP",
    # Fold dense (fifo A 路加密折叠)
    "PROXY_FOLD_DENSE_ENABLED", "PROXY_FOLD_DENSE_MAX_FILES", "PROXY_FOLD_DENSE_MAX_CHARS",
    # ctx_recall 自闭环 auto-recall
    "PROXY_AUTO_RECALL_ENABLED", "PROXY_AUTO_RECALL_DUP_THRESHOLD",
    "PROXY_AUTO_RECALL_MAX_CHARS", "PROXY_AUTO_RECALL_PER_SESSION",
    "PROXY_TOMBSTONE_RECALL_ENABLED",
    "PROXY_EMIT_THINKING_BLOCKS",
    # 思考预算护栏（2026-10-29）
    "PROXY_THINKING_GUARD_ENABLED", "PROXY_THINKING_GUARD_MAX_RETRY",
    "PROXY_THINKING_BUDGET_TOKENS", "PROXY_THINKING_ANSWER_RESERVE",
    "PROXY_FNF_GUIDE_ENABLED",
    "PROXY_FNF_CANDIDATES_ENABLED",
    "PROXY_FNF_TEST_STATUS_ENABLED",
    "PROXY_FNF_EVIDENCE_ENABLED",
    "PROXY_FNF_ESCALATION_ENABLED",
    "PROXY_FNF_E1_PATH_THRESHOLD",
    "PROXY_FNF_E2_SESSION_THRESHOLD",
    "PROXY_FNF_E3_SESSION_THRESHOLD",
    "PROXY_LOOP_BASH_PATH_KEYS_ENABLED",
    "PROXY_LOOP_ESCALATION_MEMORY_ENABLED",
    "PROXY_LOOP_STICKY_TURNS",
    # DEF-340：本地 reasoning effort 面
    "PROXY_LOCAL_REASONING_EFFORT",
    "PROXY_REASONING_EFFORT_OVERRIDE_ENABLED",
    "PROXY_FNF_ESCALATION_LOCAL_ENABLED",
    "PROXY_CTX_VIEW_STABLE_ENABLED",
    "PROXY_AUX_ISOLATION_STRICT",
    "PROXY_CLOUD_CM_ENABLED",
    # ADR-013 T1 admin 注入原语
    "PROXY_ADMIN_TOKEN", "PROXY_INJECT_MAX_CHARS",
    # Keyword index
    "PROXY_HISTORY_INDEX", "PROXY_HISTORY_TOP_K", "PROXY_HISTORY_MAX_CHARS",
    # Semantic priority
    "TOOL_SEMANTIC_PRIORITY", "TOOL_RESULT_HIGH_VALUE_PATTERNS",
    "_summary_cache", "_summary_cache_lock", "_SUMMARY_CACHE_MAX_SESSIONS", "_SUMMARY_CACHE_MAX_CHARS",
    # Logging
    "_LOG_DIR", "_LOG_PATH", "_JSONL_PATH", "_jsonl_lock", "_jsonl_output_map", "_jsonl_counter",
    "PROXY_METRICS_ENABLED", "PROXY_METRICS_DIR", "_METRICS_PATH", "_metrics_lock",
    "_state_lock", "MODEL_ALIASES", "_log_ctx", "_metrics_ctx",
    # Summary cache
    "_summary_cache", "_summary_cache_lock", "_SUMMARY_CACHE_MAX_SESSIONS", "_SUMMARY_CACHE_MAX_CHARS",
    # Reload
    "_RELOAD_LOCK", "RELOAD_CONFIG_PATH", "RELOAD_SECRET_PATH", "_RELOAD_SPEC",
    # Config helpers
    "_parse_conf_env", "_cast_config_value",
    # Secrets: login keychain (authoritative) + legacy plaintext conf fallback
    "KEYCHAIN_SERVICE", "KEYCHAIN_SECRET_NAMES", "_keychain_cache",
    "keychain_get", "clear_keychain_cache", "load_secret_env",
    # Intelligent model routing
    "PROXY_ROUTE_ENABLED", "PROXY_ROUTE_THRESHOLD_CHARS",
    "PROXY_CLOUD_BASE_URL", "PROXY_CLOUD_API_KEY", "PROXY_CLOUD_MODEL",
    "PROXY_ROUTE_CLOUD_CONCURRENT", "PROXY_ROUTE_MEMORY_PCT",
    "PROXY_ROUTE_FALLBACK_ENABLED", "PROXY_ROUTE_MAX_CLOUD_FAILS",
    "PROXY_ROUTE_CLOUD_COOLDOWN_SECONDS", "PROXY_CLOUD_PRICE_INPUT",
    "PROXY_CLOUD_PRICE_OUTPUT", "PROXY_ROUTE_SENSITIVE_PATTERNS",
    "PROXY_ROUTE_PROFILE", "PROXY_ROUTE_DAILY_BUDGET",
    "PROXY_ROUTE_DAILY_BUDGET_HARD_STOP", "PROXY_ROUTE_BUDGET_ALERT_TIERS",
    "PROXY_ROUTE_STICKY", "PROXY_ROUTE_STICKY_RETURN_ROUNDS",
    "PROXY_ROUTE_STICKY_RETURN_RATIO",
    "MODEL_ROUTE_PREFERENCES",
    "_cloud_lock", "_SESSION_ROUTE_MAP", "_SESSION_ROUTE_FORCE_SOURCE",
    "_cloud_fail_count", "_cloud_cooldown_start", "_ROUTE_NOTIFIED_SESSIONS",
    "_route_daily_cost", "_route_daily_date", "_SESSION_BELOW_THRESHOLD",
    "_MODEL_ALIASES_CACHE", "_SENSITIVE_PATTERNS_RE", "_SENSITIVE_PATTERNS_SOURCE",
    "get_model_aliases", "invalidate_model_aliases_cache",
    "_compile_sensitive_patterns", "invalidate_sensitive_patterns_cache",
    "_detect_client_type",
    "_accumulate_route_daily_cost",
    "_parse_budget_alert_tiers", "_get_budget_alert_level",
    # 请求优先级队列
    "PROXY_QUEUE_ENABLED", "PROXY_QUEUE_TIMEOUT_SECONDS",
    "PROXY_QUEUE_LARGE_THRESHOLD_CHARS", "PROXY_QUEUE_HUGE_THRESHOLD_CHARS",
    "PROXY_QUEUE_HUGE_ACTION", "get_queue_manager",
]
