#!/usr/bin/env python3
"""diagnostics.py — R13/R16 diagnostics recorder (stdlib only).

设计依据: docs/02-architecture-design/diagnostics-dataplane-design-20260819.md
  - D1: 流式携带通道 = SSE 注释行尾注(`: x-proxy-diag {...}`),规范保证所有
        解析器忽略;HTTP 头仅用于非流式 + 流式早期已知字段(Request-Id/注入标记)。
  - D2: Prompt-Processed-N 只在后端返回 timings 时才有,否则缺省不发假值(P1)。
  - D6: Feedback-Injected = 本请求代理向 prompt 注入的全部合成内容 kind;
        覆盖现有 6+ 处注入点,Phase 2 后增 negative_feedback/recitation。
  - D8: sessions.jsonl per-turn 深度记录,与 proxy_metrics.jsonl 经 request_id 关联。

线程模型: 每请求累积态放 _ps._diag_ctx(thread-local);进程级 timings 探测
        为模块全局;jsonl 写入经 _ps._diag_lock。
"""
import json
import hashlib
import os
import threading
import time
from datetime import datetime, timedelta

import proxy_state as _ps

DIAG_SCHEMA_VERSION = 1
JSONL_ROTATE_BYTES = 10 * 1024 * 1024  # 与 proxy_metrics.jsonl 同策略

# L-28(2026-10-26): sessions.jsonl 按日归档保留策略。当日写活文件(兼容现状),
# 日切把此前内容转存同目录 sessions-YYYYMMDD.jsonl;过期归档按
# PROXY_DIAG_SESSIONS_RETENTION_DAYS 清理。选同目录按日后缀而非 diag/archive/
# 子目录: 后者是 session_ledger 会话档案的家(_enforce_cap_locked 用 listdir
# 全量计 MB cap、ctx_recall 按会话名读取), 混入会污染 cap 计量甚至误驱逐
# 会话证据;而已知消费方全部按精确路径读 sessions.jsonl(无 glob), 同目录
# 后缀文件对它们零扰动。
_SESSIONS_ARCHIVE_PREFIX = "sessions-"     # 归档名: sessions-YYYYMMDD.jsonl
_RETENTION_CHECK_INTERVAL_S = 24 * 3600.0  # 过期清理检查节流(每至多 24h 一次)
# 节流时间戳初值 = now - interval: time.monotonic() 是进程相对时钟(Linux 上
# 自进程启动起算), 初值置 0 会把首次清理推迟到进程运行满 24h 之后;回拨一个
# interval 保证重启后首次写入即补查(回收停机期间过期的归档)。
_retention_state = {"last_check": time.monotonic() - _RETENTION_CHECK_INTERVAL_S}

# R9 实验前置①: 配置指纹——数据自带产生条件。信息域关键参数快照入每轮
# 记录,治疗分派变成可查询(config.keep_messages==12)而非依赖外部记忆;
# conf_hash 相等 = 同一信息域(队列识别)。缺参记 None(未注册本身是信息)。
# PD 两项(2026-09-01): 微轮重派改变模型可见面, 属信息域参数——下次重启生效。
_FINGERPRINT_KEYS = (
    ("truncate_strategy", "PROXY_CTX_TRUNCATE_STRATEGY"),
    ("keep_messages", "PROXY_CTX_KEEP_MESSAGES"),
    ("keep_head", "PROXY_CTX_KEEP_HEAD"),
    ("compress_profile", "PROXY_COMPRESSION_PROFILE"),
    ("compress_enabled", "PROXY_COMPRESS_ENABLED"),
    ("compress_mode", "PROXY_COMPRESS_MODE"),
    ("ctx_engine_enabled", "PROXY_CTX_ENGINE_ENABLED"),
    ("clear_enabled", "PROXY_CLEAR_ENABLED"),
    ("pd_enabled", "PROXY_PD_ENABLED"),
    ("pd_micro_turn", "PROXY_PD_MICRO_TURN_ENABLED"),
    ("hbe_enabled", "PROXY_HBE_ENABLED"),
    ("hbe_sample_every", "PROXY_HBE_SAMPLE_EVERY"),
    ("hbe_min_chars", "PROXY_HBE_MIN_CHARS"),
    ("hbe_completion_budget", "PROXY_HBE_MAX_TOKENS"),
)


def config_fingerprint():
    """信息域关键参数快照 + 10 位 hash（fail-open，异常 → (None, None)）。"""
    try:
        snap = {name: getattr(_ps, attr, None) for name, attr in _FINGERPRINT_KEYS}
        raw = json.dumps(snap, sort_keys=True, ensure_ascii=False, default=str)
        return snap, hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]
    except Exception:
        return None, None

# 进程级后端 timings 能力探测(None=未知,True/False=已探测,见 D2)
_timings_state = {"supported": None}
_timings_probe_lock = threading.Lock()

# 诊断层异常可见性: fail-open 不抛异常,但每挂点前 N 次异常记 WARN(防止静默故障)
_EXCEPTION_LOG_LIMIT = 3
_exception_log_counts = {}
_exception_log_lock = threading.Lock()


# ============================================================================
# 纯函数(单元测试友好)
# ============================================================================

def compute_hit_ratio(processed, sent):
    """hit_ratio = 1 − processed/sent(上游设计 §10.2①)。任一缺失/非法 → None。"""
    if not isinstance(processed, (int, float)) or not isinstance(sent, (int, float)):
        return None
    if sent <= 0 or processed < 0:
        return None
    if processed > sent:  # 后端语义异常(实测保护),钳到 0 命中
        return 0.0
    return round(1.0 - processed / sent, 4)


def sse_tail_line(diag):
    """R13 流式通道: 序列化为 SSE 注释行(含结尾空行)。"""
    payload = json.dumps(diag, ensure_ascii=False, separators=(",", ":"))
    return ": x-proxy-diag " + payload + "\n\n"


def diag_headers(request_id, injections, prompt_processed_n=None):
    """R13 非流式头集合(值未知的字段不出现——时序诚实原则 P1)。"""
    headers = {}
    if request_id:
        headers["X-Proxy-Diag-Request-Id"] = request_id
    if injections:
        headers["X-Proxy-Feedback-Injected"] = ",".join(injections)
    if isinstance(prompt_processed_n, int) and prompt_processed_n >= 0:
        headers["X-Proxy-Prompt-Processed-N"] = str(prompt_processed_n)
    return headers


# ============================================================================
# per-request 累积(thread-local)
# ============================================================================

def begin_request(request_id, session_key, key_source="unknown"):
    """初始化本请求的诊断累积态(do_POST 入口调用)。"""
    if not _ps.PROXY_DIAG_ENABLED:
        return
    _ps._diag_ctx.request_id = request_id
    _ps._diag_ctx.session_key = session_key
    _ps._diag_ctx.key_source = key_source
    _ps._diag_ctx.injections = []
    _ps._diag_ctx.injection_details = {}  # DEF-310: 注入属性采集(kind→dict/列表)
    _ps._diag_ctx.route_target = None
    _ps._diag_ctx.actual_model = None
    _ps._diag_ctx.prompt_processed_tokens = None
    _ps._diag_ctx.prompt_sent_tokens = None
    _ps._diag_ctx.generation_tokens = None
    _ps._diag_ctx.prompt_eval_ms = None
    _ps._diag_ctx.gen_ms = None
    _ps._diag_ctx.canonical_mismatch = False
    _ps._diag_ctx.backend_timings_note = None
    _ps._diag_ctx.ifc_view = None  # R9.1: 本轮发送视图摘要(capture 时填充)
    _ps._diag_ctx.view_dropped = None  # L-71: 本轮视图流失 {reason:{msgs,tokens}}
    try:
        import trace_context
        trace = trace_context.current()
        _ps._diag_ctx.trace_id = trace.get("trace_id") if trace else None
        _ps._diag_ctx.root_span_id = trace.get("root_span_id") if trace else None
    except Exception:
        _ps._diag_ctx.trace_id = None
        _ps._diag_ctx.root_span_id = None


def record_injection(kind, detail=None):
    """登记一处代理合成内容注入(管线各注入点调用,设计 D6)。

    detail(可选, DEF-310): 注入属性字典(target/anchor/chars/source 等)
    ——R16 行追踪面此前只有 kind 计数, 严格版机制核验(如 H3"注入含
    epoch_collapse 来源")无字段可用, 2026-09-07 EXP-2R 复盘补采集。"""
    if not _ps.PROXY_DIAG_ENABLED or not kind:
        return
    injections = getattr(_ps._diag_ctx, "injections", None)
    if injections is None:
        injections = []
        _ps._diag_ctx.injections = injections
    if kind not in injections:
        injections.append(kind)
    if isinstance(detail, dict) and detail:
        details = getattr(_ps._diag_ctx, "injection_details", None)
        if details is None:
            details = {}
            _ps._diag_ctx.injection_details = details
        # 同 kind 本轮多次注入合并为列表(保序), 单次保持标量字典易读
        prev = details.get(kind)
        if prev is None:
            details[kind] = detail
        elif isinstance(prev, list):
            prev.append(detail)
        else:
            details[kind] = [prev, detail]


def peek_injections():
    """读取(不清除)本请求注入 kind 列表。"""
    return list(getattr(_ps._diag_ctx, "injections", None) or [])


def set_route(route_target, actual_model):
    """记录路由归因(dispatch 时调用,与 R8 头同源)。"""
    if not _ps.PROXY_DIAG_ENABLED:
        return
    _ps._diag_ctx.route_target = route_target
    _ps._diag_ctx.actual_model = actual_model


def mark_canonical_mismatch():
    """台账前缀失配时置位(上游设计 §4.7.4 监控项)。"""
    if _ps.PROXY_DIAG_ENABLED:
        _ps._diag_ctx.canonical_mismatch = True


def probe_timings(timings_obj):
    """后端 timings 能力探测: 首个含 timings 的响应置 supported=True(D2)。"""
    if not _ps.PROXY_DIAG_TIMINGS_SOURCE or _ps.PROXY_DIAG_TIMINGS_SOURCE == "off":
        return False
    if not isinstance(timings_obj, dict):
        return False
    with _timings_probe_lock:
        if _timings_state["supported"] is None:
            _timings_state["supported"] = True
    return True


def timings_supported():
    """当前探测结果: None=未知(尚未收到带 timings 的响应)。"""
    if _ps.PROXY_DIAG_TIMINGS_SOURCE == "off":
        return False
    return _timings_state["supported"]


def reset_timings_probe():
    """SIGHUP 热重载时重置 timings 能力探测(后端可能切换 local↔cloud)。

    不重新探测——下一次带/不带 timings 的响应自然翻转状态;此处仅清除
    陈旧的真值,避免跨后端切换后 timings_supported() 语义失真(评审 P2)。
    """
    with _timings_probe_lock:
        _timings_state["supported"] = None


def warn_suppressed(site, exc):
    """记录一处被吞掉的诊断层异常(每挂点前 _EXCEPTION_LOG_LIMIT 次 WARN)。

    diagnostics 故障不得影响请求路径(fail-open),但也不能完全静默——
    前 N 次出现即 WARN,便于定位;之后自动降噪。
    """
    if exc is None:
        return
    with _exception_log_lock:
        n = _exception_log_counts.get(site, 0)
        if n >= _EXCEPTION_LOG_LIMIT:
            return
        _exception_log_counts[site] = n + 1
    try:
        from proxy_logging import log
        log(f"[diag:{site}] suppressed {type(exc).__name__}: {exc}", level="WARN")
    except Exception:
        pass


def set_prompt_tokens(processed_n=None, sent_n=None, generation_n=None,
                      prompt_eval_ms=None, gen_ms=None, force_processed=False):
    """流式/非流式响应路径回填 token 事实(值存在才写)。

    注意: 同一请求会多次调用(先 timings 后 usage),None 参数不得覆盖
    已写入的值——否则 usage 回填会把 timings 阶段的 gen_ms 清掉。
    L-72: processed_n 默认**fill-if-missing**（timings 先到先写; usage 补位）。
    L-129(2026-11-05): timings.cache_n 在场时 processed=prompt_n−cache_n；
    `force_processed=True` 允许 usage 的精确分量覆盖 timings 的粗值（旧后端
    无 cache_n 时 timings 把总 prompt 当 processed，会把命中率压成 0）。

    ⚠ processed_n 的语义恒为"实算 prefill 数"。usage 来源**不可直传**
    cached_tokens（那是命中量）——必须先换算, 走
    set_prompt_tokens_from_usage()。
    """
    if not _ps.PROXY_DIAG_ENABLED:
        return
    ctx = _ps._diag_ctx
    if ((force_processed or getattr(ctx, "prompt_processed_tokens", None) is None)
            and isinstance(processed_n, (int, float)) and processed_n >= 0):
        ctx.prompt_processed_tokens = int(processed_n)
        if isinstance(prompt_eval_ms, (int, float)):
            ctx.prompt_eval_ms = prompt_eval_ms
    if isinstance(sent_n, (int, float)) and sent_n >= 0:
        ctx.prompt_sent_tokens = int(sent_n)
    if isinstance(generation_n, (int, float)) and generation_n >= 0:
        ctx.generation_tokens = int(generation_n)
        if isinstance(gen_ms, (int, float)):
            ctx.gen_ms = gen_ms


def _backend_is_splash():
    """Splash 世代: timings.prompt_n 是总 prompt（含 cache_n）。

    rapid-mlx 两族: prompt_n 本身即实算 prefill，不得再减 cache_n（L-72
    既有契约）。无法判定（unknown/空）时按 rapid-mlx 旧语义处理——不改变
    既有行为，等 usage 的 cached 分量在 Splash 判定下修正。
    """
    return "splash" in (getattr(_ps, "PROXY_BACKEND_NAME", "") or "").lower()


def set_prompt_tokens_from_timings(timings):
    """后端 timings → token 事实（L-129，2026-11-05）。

    Splash 的 `prompt_n` 是**总 prompt**（含缓存命中），`cache_n` 是命中量；
    实算 prefill = prompt_n − cache_n。旧实现直接把 prompt_n 当 processed
    ⇒ hit_ratio = 1 − prompt_n/prompt_tokens ≡ 0（b3 实证：1274/1276 条
    记录 processed==sent）。rapid-mlx 的 prompt_n 已是实算 prefill，保持原
    语义（不减 cache_n）。无 cache_n 的旧 Splash 等 usage 的 cached_tokens
    到场后由 set_prompt_tokens_from_usage(force) 修正。
    """
    if not isinstance(timings, dict):
        return
    pn = timings.get("prompt_n")
    cn = timings.get("cache_n")
    _splash = _backend_is_splash()
    _has_cache = (isinstance(cn, (int, float)) and not isinstance(cn, bool)
                  and cn >= 0)
    processed = None
    if isinstance(pn, (int, float)) and not isinstance(pn, bool) and pn >= 0:
        if _splash and _has_cache:
            processed = max(int(pn) - int(cn), 0)
        else:
            processed = int(pn)
    set_prompt_tokens(processed_n=processed,
                      sent_n=pn,
                      generation_n=timings.get("predicted_n"),
                      prompt_eval_ms=timings.get("prompt_ms"),
                      gen_ms=timings.get("predicted_ms"),
                      force_processed=(_splash and _has_cache))


def _usage_cached_n(usage):
    """取 OpenAI usage 的 cached_tokens(读缓存命中数, **非**实算 prefill)。"""
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    if not isinstance(details, dict):
        return None
    cached = details.get("cached_tokens")
    if isinstance(cached, bool) or not isinstance(cached, (int, float)):
        return None
    return int(cached) if cached >= 0 else None


def set_prompt_tokens_from_usage(usage):
    """OpenAI 口径 usage → 诊断 token 事实(L-72 口径修正 2026-10-06)。

    processed(实算 prefill 数) = prompt_tokens − cached_tokens:
    prompt_tokens 是本轮发出的完整提示量(hit_ratio 分母), cached_tokens 是其
    中**读缓存命中、未实算**的部分, 二者相减才是真正 prefill 的部分——与
    timings.prompt_n 同义(pipeline.py:4696 注释: timings.prompt_n = 实算
    prefill 数(缓存未命中部分))。

    修正前的缺陷: 三处回退直接把 cached_tokens 当 processed_n 传入, 于是
    hit_ratio = 1 − cached/prompt = **未命中率**, 与真实命中率恰好互补。
    实测同一轮 engine 日志 `prompt=61910 cached=61728 hit=99.7%`, 而诊断
    series 记 prompt_processed_tokens=61728 → hit_ratio=0.0029(应为 0.9971)。
    另一佐证: message_converter.py:891 把同一字段映射为 Anthropic
    cache_read_input_tokens(读缓存=未实算), 两处语义必须一致。

    L-129(2026-11-05): cached_tokens 在场时 processed 走 `force_processed`
    ——usage 的精确分量覆盖 timings 的粗值（旧后端无 cache_n 时 timings
    把总 prompt 当 processed，命中率会被压成 0）。
    cached_tokens 缺失时不伪造 processed——宁可 hit_ratio 断链, 不可填错口径。
    """
    if not _ps.PROXY_DIAG_ENABLED or not isinstance(usage, dict):
        return
    sent = usage.get("prompt_tokens")
    cached = _usage_cached_n(usage)
    processed = None
    if (cached is not None and isinstance(sent, (int, float))
            and not isinstance(sent, bool) and sent >= 0):
        processed = max(int(sent) - cached, 0)
    set_prompt_tokens(processed_n=processed,
                      sent_n=sent,
                      generation_n=usage.get("completion_tokens"),
                      # L-129: 仅 Splash 允许 usage 的精确分量覆盖 timings 粗值；
                      # rapid-mlx 的 timings.prompt_n 已是实算 prefill（L-72 契约）。
                      force_processed=(cached is not None
                                       and _backend_is_splash()))


def build_diag_payload():
    """构建 SSE 尾注/头/落盘共用的诊断载荷(缺失字段不出现)。

    G-B: 恒含 session_key——metering 归因落会话无需自行实现 8 字符截断；
    fallback key 场景(无头客户端)亦可自省代理侧实际归并的 key。
    """
    ctx = _ps._diag_ctx
    diag = {}
    request_id = getattr(ctx, "request_id", None)
    if request_id:
        diag["request_id"] = request_id
    trace_id = getattr(ctx, "trace_id", None)
    root_span_id = getattr(ctx, "root_span_id", None)
    if trace_id:
        diag["trace_id"] = trace_id
    if root_span_id:
        diag["root_span_id"] = root_span_id
    session_key = getattr(ctx, "session_key", None)
    if session_key:
        diag["session_key"] = session_key
    processed = getattr(ctx, "prompt_processed_tokens", None)
    sent = getattr(ctx, "prompt_sent_tokens", None)
    if processed is not None:
        diag["prompt_processed_n"] = processed
    if sent is not None:
        diag["prompt_sent_n"] = sent
    ratio = compute_hit_ratio(processed, sent)
    if ratio is not None:
        diag["hit_ratio"] = ratio
    injections = peek_injections()
    if injections:
        diag["feedback_injected"] = injections
    # R13 契约: X-Proxy-Epoch-Count——上下文工程 Phase 1(引擎)开启且非零时出现
    if getattr(_ps, "PROXY_CTX_ENGINE_ENABLED", False) and session_key:
        try:
            import context_engine
            epoch_count = context_engine.ENGINE.epoch_count(session_key)
            if epoch_count:
                diag["epoch_count"] = epoch_count
        except Exception:
            pass
    return diag


# ============================================================================
# R15 sent_view 捕获(管线 dispatch 前调用)
# ============================================================================

def capture_sent_view(ctx):
    """把实际发给后端的最终 payload 落入档案(design D7 sent_view)。

    在 BackendDispatcher 发请求前调用;payload 必须是完整 openai_body 拷贝
    (dispatch 路径可能改写 model 字段——调用点在改写之后即可)。
    """
    # S-17/BR-4 录制面挂点 2(旁路 fail-open; 默认关): R' 视图=改写定稿后的
    # Anthropic 形状 ctx.body——区别于本函数落库的 openai_body(mirror_replay
    # 重放目标是 anthropic messages 端点, 载荷须 Anthropic 形状)。
    if getattr(_ps, "PROXY_REQUEST_ARCHIVE_ENABLED", False):
        try:
            import request_archive
            request_archive.record_turn(
                getattr(_ps._diag_ctx, "request_id", "") or "",
                getattr(ctx, "session_id", "") or getattr(_ps._diag_ctx, "session_key", ""),
                getattr(ctx, "body", None),
            )
        except Exception as _e:
            warn_suppressed("request_archive_turn", _e)
    if not _ps.PROXY_DIAG_ENABLED:
        return
    # R9.1 IFC Tier-0: 视图摘要先于 archive 开关计算(差分基线不依赖档案)。
    # 格式双态: local 路径为 OpenAI 格式, cloud anthropic 协议路径为 Anthropic
    # 格式——ifc_metrics.unit_anchors 两种均覆盖。
    openai_body = getattr(ctx, "openai_body", None)
    if getattr(_ps, "PROXY_IFC_ENABLED", True) and isinstance(openai_body, dict):
        try:
            import ifc_metrics
            _ps._diag_ctx.ifc_view = ifc_metrics.view_summary(
                openai_body.get("messages") or [])
        except Exception as _e:
            warn_suppressed("ifc_view", _e)
    if not _ps.PROXY_DIAG_ARCHIVE_ENABLED:
        return
    session_key = getattr(ctx, "session_id", "") or getattr(_ps._diag_ctx, "session_key", "")
    if not session_key:
        return
    if not isinstance(openai_body, dict):
        return
    turn = _ps._SESSION_REQUEST_COUNT.get(session_key, 0) or 1
    import session_ledger
    session_ledger.ARCHIVE.append_turn(
        session_key, turn,
        payload=openai_body,
        injections=peek_injections(),
        meta={
            "model": openai_body.get("model"),
            "route_target": getattr(ctx, "_route_target", None),
            "messages": len(openai_body.get("messages", []) or []),
        },
    )


# ============================================================================
# R16 jsonl 落盘 + R7 lifecycle events
# ============================================================================

def _ensure_diag_dir():
    try:
        os.makedirs(_ps._DIAG_DIR, exist_ok=True)
        os.chmod(_ps._DIAG_DIR, 0o700)
    except OSError:
        pass


def _archive_file(src, dst):
    """src 并入 dst(dst 不存在则整体改名, 已存在则追加合并)后删除 src。

    纯 OSError 域: 局部失败 fail-open(最坏情形 = src 保留原状, 下次日切
    重试), 不向上抛。
    """
    import shutil
    try:
        if not os.path.exists(dst):
            shutil.move(src, dst)
            return
        with open(src, "rb") as fsrc, open(dst, "ab") as fdst:
            shutil.copyfileobj(fsrc, fdst)
        os.remove(src)
    except OSError:
        pass


def _day_cut_sessions_locked():
    """L-28 日切(调用方持 _diag_lock): 活文件内容写于此前日期时转存归档。

    无状态检测: 每次写入都 append+close, 活文件 mtime 即末次写入时刻——
    mtime 的本地日期 != 今天 ⟺ 文件全部内容属于此前某日。进程重启/停机
    跨天由下一次写入自然补切, 无需进程内记忆。10MB 溢出段 `.1` 与活文件
    同日(日内轮转先于日切发生), 一并并入同一归档保持该日完整;归档名冲突
    (同日多段)按追加合并, 不丢数据。日切先于 10MB 轮转执行(见
    log_session_diag), 保证轮转删除 `.1` 时它不会携带跨日内容。
    """
    base = _ps._DIAG_SESSIONS_PATH
    try:
        day = datetime.fromtimestamp(os.path.getmtime(base)).strftime("%Y%m%d")
    except (OSError, OverflowError, ValueError):
        return
    if day >= datetime.now().strftime("%Y%m%d"):
        return
    archive = os.path.join(os.path.dirname(base),
                           _SESSIONS_ARCHIVE_PREFIX + day + ".jsonl")
    bak = base + ".1"
    if os.path.exists(bak):
        _archive_file(bak, archive)
    _archive_file(base, archive)


def _sessions_retention_cleanup():
    """L-28: 删除超过保留期的 sessions-YYYYMMDD.jsonl 归档(旁路 fail-open)。

    进程内节流: 每至多 24h 真正扫描一次(_retention_state, monotonic,
    初值见模块头注释;节流时间戳先置位再扫描, 单次扫描失败最多静默一个
    窗口)。保留天数 = PROXY_DIAG_SESSIONS_RETENTION_DAYS(reloadable),
    0 = 无限保留(直接跳过)。只匹配 <prefix>YYYYMMDD.jsonl 形态, 活文件/
    `.1`/手工备份(bak-*)不受影响;定宽 YYYYMMDD 字符串字典序 = 时间序。
    恰好等于保留期边界(今天-days)的归档保留(≥N 天语义)。
    自守护 fail-open: 本函数任何异常只记 WARN(warn_suppressed), 不上抛。
    """
    try:
        now = time.monotonic()
        if now - _retention_state["last_check"] < _RETENTION_CHECK_INTERVAL_S:
            return
        _retention_state["last_check"] = now
        days = int(getattr(_ps, "PROXY_DIAG_SESSIONS_RETENTION_DAYS", 90) or 0)
        if days <= 0:
            return
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
        base_dir = os.path.dirname(_ps._DIAG_SESSIONS_PATH)
        for name in os.listdir(base_dir):
            if not (name.startswith(_SESSIONS_ARCHIVE_PREFIX)
                    and name.endswith(".jsonl")):
                continue
            date_part = name[len(_SESSIONS_ARCHIVE_PREFIX):-len(".jsonl")]
            if len(date_part) != 8 or not date_part.isdigit():
                continue
            if date_part < cutoff:
                try:
                    os.remove(os.path.join(base_dir, name))
                except OSError:
                    pass
    except Exception as _e:
        warn_suppressed("sessions_retention", _e)


def log_session_diag(record):
    """append 一条 per-turn 记录到 sessions.jsonl(10MB 轮转 + L-28 日切归档)。

    L-28(2026-10-26): 写入时无状态检测日期变更(活文件 mtime 本地日期
    != 今天), 把此前内容转存同目录 sessions-YYYYMMDD.jsonl;过期归档由
    PROXY_DIAG_SESSIONS_RETENTION_DAYS 控制清理(写入旁路 fail-open,
    24h 节流, 见 _sessions_retention_cleanup)。全链路 fail-open:
    日切/清理异常只记 WARN, 不得影响请求路径。
    """
    _ensure_diag_dir()
    line = json.dumps(record, ensure_ascii=False) + "\n"
    try:
        with _ps._diag_lock:
            try:
                _day_cut_sessions_locked()
            except Exception as _e:
                warn_suppressed("sessions_day_cut", _e)
            try:
                if os.path.getsize(_ps._DIAG_SESSIONS_PATH) > JSONL_ROTATE_BYTES:
                    import shutil
                    base = _ps._DIAG_SESSIONS_PATH
                    bak = base + ".1"
                    if os.path.exists(bak):
                        os.remove(bak)
                    shutil.move(base, bak)
            except OSError:
                pass
            with open(_ps._DIAG_SESSIONS_PATH, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        pass
    _sessions_retention_cleanup()  # L-28: 旁路清理(自守护 fail-open, 24h 节流)


def log_lifecycle_event(event, **detail):
    """激活 lifecycle_events.jsonl 死路径(集成契约 R7 顺带兑现)。"""
    entry = {"ts": datetime.now().isoformat(), "event": event}
    entry.update(detail)
    try:
        os.makedirs(os.path.dirname(_ps._LIFECYCLE_EVENTS_PATH), exist_ok=True)
        with _ps._diag_lock:
            with open(_ps._LIFECYCLE_EVENTS_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def record_view_drop(reason, msgs=0, tokens=0):
    """L-71 视图流失计量（fail-open）：各 drop 点调用，按 reason 分型累计。

    reason ∈ {epoch_collapse, keep_budget, fifo_window, oom_safety}（L-71
    分型口径）。per-request 累积（_diag_ctx），finalize_request 逐轮落
    view_dropped 段；/api/session/<key>/metrics 按轮求和=会话总量。
    """
    if not _ps.PROXY_DIAG_ENABLED:
        return
    try:
        ctx = _ps._diag_ctx
        vd = getattr(ctx, "view_dropped", None)
        if vd is None:
            vd = {}
            ctx.view_dropped = vd
        item = vd.setdefault(str(reason), {"msgs": 0, "tokens": 0})
        item["msgs"] += int(msgs or 0)
        item["tokens"] += int(tokens or 0)
    except Exception:
        pass


def _view_dropped_record(ctx):
    """L-71: 把 per-request 累计整理为 {msgs,tokens,by_reason}；无 drop → None。"""
    vd = getattr(ctx, "view_dropped", None)
    if not vd:
        return None
    msgs = sum(v.get("msgs", 0) for v in vd.values())
    tokens = sum(v.get("tokens", 0) for v in vd.values())
    return {"msgs": msgs, "tokens": tokens, "by_reason": dict(vd)}


def _rcm_record(ctx):
    """R-CM-7(2026-10-08): 本轮 R-CM 注入事实（记忆/交接/召回各 0/1）。

    取自 _diag_ctx.injection_details（record_injection 台账），归一化为稳定
    键，供 /api/session/<key>/metrics 的 rcm 聚合与 swe-eval 消费。fail-open。
    """
    try:
        inj = getattr(ctx, "injection_details", None) or {}
        return {
            "memory": 1 if "memory" in inj else 0,
            "handoff": 1 if "handoff" in inj else 0,
            "recall": 1 if "auto_recall" in inj else 0,
        }
    except Exception:
        return {"memory": 0, "handoff": 0, "recall": 0}


def finalize_request(mc):
    """请求成功完成时落盘 R16 记录(与 log_metrics 同点调用)。

    mc: 现有 metrics dict(取 session_id/ttft_ms/duration_ms/status);诊断
        专属字段来自 _diag_ctx。返回记录 dict(测试用),未启用返回 None。
    """
    if not _ps.PROXY_DIAG_ENABLED:
        return None
    ctx = _ps._diag_ctx
    session_key = getattr(ctx, "session_key", None) or (mc or {}).get("session_id") or ""
    request_id = getattr(ctx, "request_id", None)
    if not session_key or not request_id:
        return None
    turn = _ps._SESSION_REQUEST_COUNT.get(session_key, 0)
    processed = getattr(ctx, "prompt_processed_tokens", None)
    sent = getattr(ctx, "prompt_sent_tokens", None)
    record = {
        "schema_version": DIAG_SCHEMA_VERSION,
        "ts": datetime.now().isoformat(),
        "request_id": request_id,
        "trace_id": getattr(ctx, "trace_id", None),
        "root_span_id": getattr(ctx, "root_span_id", None),
        "session_key": session_key,
        "key_source": getattr(ctx, "key_source", "unknown"),
        "turn": turn,
        "route_target": getattr(ctx, "route_target", None),
        "actual_model": getattr(ctx, "actual_model", None),
        "backend": {
            "type": _ps.BACKEND_TYPE or ("cloud" if _ps.IS_CLOUD else "local"),
            "name": _ps.PROXY_BACKEND_NAME,
            "timings_supported": timings_supported(),
        },
        "prompt_sent_tokens": sent,
        "prompt_processed_tokens": processed,
        "hit_ratio": compute_hit_ratio(processed, sent),
        "generation_tokens": getattr(ctx, "generation_tokens", None),
        "ttft_ms": (mc or {}).get("ttft_ms"),
        "duration_ms": (mc or {}).get("duration_ms"),
        "prompt_eval_ms": getattr(ctx, "prompt_eval_ms", None),
        "gen_ms": getattr(ctx, "gen_ms", None),
        # Phase 1(上下文工程)落地前为 null——字段名先定死,消费方可先行编码
        "epoch_count": None,
        "epoch_triggered": None,
        "is_epoch_turn": None,
        "feedback_injected": peek_injections(),
        # DEF-310: 注入属性(target/anchor/chars/source/session_count)——
        # 严格版机制核验(注入来源归因)数据面;无注入轮为 {}
        "injection_details": dict(getattr(ctx, "injection_details", None) or {}),
        # R-CM-7(2026-10-08): 记忆/交接/召回注入归一化事实（0/1/段）
        "rcm": _rcm_record(ctx),
        "prefix_ratio": ((mc or {}).get("pipeline", {})
                         .get("common_prefix_ratio", {}) or {}).get("ratio"),
        "canonical_mismatch": bool(getattr(ctx, "canonical_mismatch", False)),
        "compression": {
            "mode": ((mc or {}).get("pipeline", {}).get("truncate", {}) or {}).get("strategy"),
            "ratio": (mc or {}).get("compression_ratio"),
        },
        # P0(ii) 配套指标（2026-09-30）: 会话级"无效重复劳动"事实。
        # ctx_recall = 调用/查询词（客户端视图扫描，单调）+ 结局分型/连败
        # （代答台账，stage 20 刷新后）；reread = 同文件重读无编辑计数。
        # 消费方（/api/session/<key>/metrics → swe-eval mechanism_signals）
        # 逐键取 max：会话内单调，代理中途重启则退化为下界（口径诚实）。
        "ctx_recall": getattr(ctx, "ctx_recall_stats", None),
        "reread": getattr(ctx, "reread_stats", None),
        # L-71 视图流失（2026-10-06）: {msgs,tokens,by_reason{...}}，本轮
        # drop 点分型累计；无 drop 轮为 null。消费方（metrics 端点按轮求和
        # ＝会话总量；trajcore view_governance 曲线）。
        "view_dropped": _view_dropped_record(ctx),
        "trace": None,
        # ① 配置指纹: 数据自带产生条件(队列识别/实验归因)
        "config": None,
        "conf_hash": None,
    }
    snap, chash = config_fingerprint()
    if snap:
        record["config"] = snap
        record["conf_hash"] = chash
    # R8 上下文工程引擎开启时回填 epoch 事实(与 X-Proxy-Epoch-Count 头同源)
    if getattr(_ps, "PROXY_CTX_ENGINE_ENABLED", False) and session_key:
        try:
            import context_engine
            record["epoch_count"] = context_engine.ENGINE.epoch_count(session_key)
            record["is_epoch_turn"] = context_engine.ENGINE.is_epoch_turn(
                session_key, record["turn"])
            record["epoch_triggered"] = record["is_epoch_turn"]
        except Exception:
            pass
    # R9.1 IFC Tier-0: 视图差分 + 台账动作 → per-turn ifc 段(只写不读执行器,
    # 数据架构 §3.3 L2 层)。首见会话/基线缺失时 retention 为 null(口径诚实)。
    if getattr(_ps, "PROXY_IFC_ENABLED", True):
        try:
            import ifc_metrics
            import memory_stores
            import session_ledger
            prev = ifc_metrics.BASELINE.get(session_key)
            cur = getattr(ctx, "ifc_view", None)
            actions = session_ledger.LEDGER.snapshot_actions(session_key, 40)
            record["ifc"] = ifc_metrics.build_ifc_section(
                prev, cur, actions,
                manifest_lines=memory_stores.MANIFEST.count(session_key))
            ifc_metrics.BASELINE.update(session_key, cur)
        except Exception as _e:
            warn_suppressed("ifc_finalize", _e)
    try:
        import trace_context
        record["trace"] = trace_context.finish_request(
            status="ok" if (mc or {}).get("status", 200) == 200 else "error")
    except Exception as _e:
        warn_suppressed("trace_finalize", _e)
    log_session_diag(record)
    if record["canonical_mismatch"]:
        log_lifecycle_event("canonical_mismatch",
                            session_key=session_key, turn=turn, request_id=request_id)
    return record


def read_session_metrics(session_key, max_lines=50000):
    """从 sessions.jsonl 读取某会话的 per-turn 记录(R16 聚合端点数据源)。

    jsonl 是 source of truth(重启后仍可查);倒序读取提升长文件效率。
    """
    records = []
    try:
        with open(_ps._DIAG_SESSIONS_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except (FileNotFoundError, OSError):
        return records
    for line in reversed(lines[-max_lines:]):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if rec.get("session_key") == session_key:
            records.append(rec)
    records.reverse()
    return records


def read_session_hbe(session_key, max_lines=50000):
    """从 hbe.jsonl 读取某会话的 H_BE shadow 探针记录（R17 端点数据源）。

    与 read_session_metrics 同模式：jsonl 是 source of truth，倒序读取，
    坏行跳过。文件不存在（探针未启用时代）→ 空列表，由端点层决定 404 语义。
    """
    records = []
    path = os.path.join(_ps._DIAG_DIR, "hbe.jsonl")
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except (FileNotFoundError, OSError):
        return records
    for line in reversed(lines[-max_lines:]):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if rec.get("session_key") == session_key:
            records.append(rec)
    records.reverse()
    return records


def build_session_signals(session_key, records=None, hbe_records=None):
    """R17: 聚合某会话最新信号为 SignalSnapshot（契约 v1，集成契约 §3.3 冻结版）。

    records/hbe_records 可注入（单测/调用方已持有数据时免重读）；缺省内部
    读取。字段口径（全 Optional fail-open，信号缺失 → null）：
    - IFC 五指标取 sessions.jsonl 末轮 `ifc` 段；无记录时 reread_pressure 按
      契约默认 0、ile False、ile_kinds []，其余 null。
    - h_be = 末条成功探针 h_mean_bits；h_be_trend = 末两条成功探针之差
      （bits/turn，负值=熵降）；成功探针不足两条 → null。
    - d_ledger 恒 null：对账仅探针轮产生、未入 per-turn 记录（口径诚实）。
    - cognitive_load 契约默认 0.0（预留位，非测量值）。
    """
    if records is None:
        records = read_session_metrics(session_key)
    if hbe_records is None:
        hbe_records = read_session_hbe(session_key)
    last = records[-1] if records else {}
    ifc = last.get("ifc") or {}
    ok_hbe = [r for r in hbe_records
              if r.get("result") == "ok"
              and isinstance(r.get("h_mean_bits"), (int, float))]
    h_be = ok_hbe[-1].get("h_mean_bits") if ok_hbe else None
    trend = None
    if len(ok_hbe) >= 2:
        trend = round(ok_hbe[-1]["h_mean_bits"] - ok_hbe[-2]["h_mean_bits"], 4)
    import signal_types
    return signal_types.build_signal_snapshot(
        h_be=h_be,
        h_be_trend=trend,
        d_ledger=None,
        retention=ifc.get("retention"),
        rationale_ratio=ifc.get("rationale_ratio"),
        ile=bool(ifc.get("ile", False)),
        ile_kinds=list(ifc.get("ile_kinds") or []),
        view_reset=bool(ifc.get("view_reset", False)),
        reread_pressure=int(ifc.get("reread_pressure") or 0),
        action_diversity=ifc.get("action_div"),
        cognitive_load=0.0,
        config_fingerprint=str(last.get("conf_hash") or ""),
        session_key=session_key,
        turn=int(last.get("turn") or 0),
    )


__all__ = [
    "DIAG_SCHEMA_VERSION",
    "compute_hit_ratio", "sse_tail_line", "diag_headers",
    "begin_request", "record_injection", "peek_injections", "set_route",
    "mark_canonical_mismatch", "probe_timings", "timings_supported",
    "reset_timings_probe", "warn_suppressed",
    "set_prompt_tokens", "build_diag_payload", "capture_sent_view",
    "record_view_drop",
    "log_session_diag", "log_lifecycle_event", "finalize_request",
    "read_session_metrics", "read_session_hbe", "build_session_signals",
]
