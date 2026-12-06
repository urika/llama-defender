"""Auto-extracted tool_filter module."""
import hashlib
import os
import re
import proxy_state as _ps

# --- _filter_tools ---
def _inject_ctx_recall(tools_list):
    """P4 Recall(MVP): ctx_recall 工具注入——独立于任何过滤护栏。

    below_max / too_few_after_filter 早退分支同样注入（TC01/TC02 契约：
    注入不依赖裁剪是否发生）。幂等：已在列不重复。fail-open：ctx_recall
    不可导入时原样返回。

    **必须同时满足代答能力（2026-10-29 修复）**：ctx_recall 是**代理侧**工具，
    只有 `PROXY_PD_MICRO_TURN_ENABLED` 开时代答通道才会真正应答它
    （anthropic_proxy.py 的三处 MICRO_TURN 门）。此前注入只看 `PROXY_PD_ENABLED`
    （缺省 true）而代答缺省关 → 工具被广告给模型但永远无人应答：
    实测 claude-cli 会话（88845194）连回 4 次 `No such tool available`，
    模型「Context overflowed → 从 session store 恢复」的补救路径直接死掉并成环
    （代码内注释记有同型先例：38/38 次零开火、死环烧 38 轮）。
    ⇒ 不能应答就不广告：宁可模型看不见，也不要给一个必然失败的工具。
    """
    if not tools_list or not getattr(_ps, "PROXY_PD_ENABLED", True):
        return tools_list
    if not getattr(_ps, "PROXY_PD_MICRO_TURN_ENABLED", False):
        return tools_list
    try:
        from ctx_recall import TOOL_SCHEMA as _CTX_RECALL_TOOL
        if _CTX_RECALL_TOOL["name"] not in {t.get("name") for t in tools_list if isinstance(t, dict)}:
            return tools_list + [_CTX_RECALL_TOOL]
    except ImportError:
        pass
    return tools_list


def _apply_tool_denylist(tools):
    """L-26 纵深防御(2026-09-12): 按名字剥离工具定义——模型"看不见"即不会调用。

    PROXY_TOOLS_DENYLIST（reloadable, 逗号分隔, 默认空=不过滤）。
    背景: SW-2 闭网经 --disallowedTools 在 CLI 侧拦截, 但 CLI 版本/模式差异
    可致穿透(bypassPermissions 下"移出 allowedTools ≠ 禁用", EXP-6 实测
    17/47 runs 泄漏)。代理层剥 tools 定义是独立于 CLI 的第二道闸。
    只剥定义不动历史消息: 历史 tool_use 不在 tools 定义里是合法状态
    (tools 只约束新调用), 不碰消息对避免配对断裂。
    """
    # 2026-09-15 修正: proxy_state 对新 registry 项无手写物化行(属性不存在,
    # getattr 默认空串使 denylist 永远空转——seq47 MCP 泄漏实锤)。改为直读
    # env(CONFIG_REGISTRY 注册项的运行时值即 env, reload 场景由 conf 热载)。
    deny = os.environ.get("PROXY_TOOLS_DENYLIST", "") or getattr(
        _ps, "PROXY_TOOLS_DENYLIST", "") or ""
    names = {n.strip() for n in deny.split(",") if n.strip()}
    if not names or not tools:
        return tools, 0
    kept = [t for t in tools
            if not (isinstance(t, dict) and t.get("name", "") in names)]
    return kept, len(tools) - len(kept)


# --- DEF-313 P1: per-(session, tool-profile) freeze -----------------------
# Qwen renders the tools block at the head of the prompt, so any change to the
# emitted set/order invalidates the whole prefix cache (30-90 s cold prefill at
# 40-70K context). Dynamic keep-set churn (auto-promote growing, recent-window
# sliding) rewrote the set every few turns, leaving no stable cached entry.
#
# Freeze the FILTERED OUTPUT per (session_id, client tool-name set):
#   - the same profile always emits byte-identical tools -> one stable cache
#     entry per profile (splash keeps several, so 28-tool and 22-tool profiles
#     can both stay warm);
#   - different profiles (sub-agents with a restricted toolset) never bleed
#     into each other, so we never offer a child a tool its parent had.
# Snapshot is taken before ctx_recall injection; ctx_recall is re-appended on
# replay so its schema stays current.
_SESSION_TOOL_FREEZE = {}          # (session_id, profile) -> [tool dict]
_SESSION_TOOL_FREEZE_MAX = 512


def _tool_profile(tools):
    return tuple(sorted(
        t.get("name", "") for t in tools
        if isinstance(t, dict) and t.get("name")))


def _freeze_tools(session_id, profile, tools):
    if not session_id or not profile:
        return
    _SESSION_TOOL_FREEZE[(session_id, profile)] = [
        dict(t) for t in tools if isinstance(t, dict)]
    while len(_SESSION_TOOL_FREEZE) > _SESSION_TOOL_FREEZE_MAX:
        try:
            _SESSION_TOOL_FREEZE.pop(next(iter(_SESSION_TOOL_FREEZE)))
        except (StopIteration, KeyError):
            break


def _replay_frozen(session_id, profile, tools):
    """Frozen output for this profile, or None. Definitions are refreshed from
    the current request when the tool is still offered."""
    frozen = _SESSION_TOOL_FREEZE.get((session_id, profile))
    if not frozen:
        return None
    by_name = {t.get("name", ""): t for t in tools if isinstance(t, dict)}
    out = []
    for f in frozen:
        cur = by_name.get(f.get("name", ""))
        out.append(cur if cur is not None else dict(f))
    return out


def _filter_tools(tools, messages, recent_rounds=5, tool_choice_name=None, session_id=""):
    # L-26: denylist 先于一切早退分支(含 below_max)——黑名单剥离无条件生效
    tools, _denied = _apply_tool_denylist(tools)

    # DEF-313 P1: replay this profile's frozen set before any dynamic logic.
    _stable = getattr(_ps, "PROXY_TOOLS_STABLE_SESSION", False)
    _profile = _tool_profile(tools) if (_stable and session_id and tools) else ()
    if _profile:
        _frozen = _replay_frozen(session_id, _profile, tools)
        if _frozen is not None:
            # re-apply: PROXY_TOOLS_DENYLIST is reloadable and a frozen set may
            # predate the current denylist
            _frozen, _denied_frozen = _apply_tool_denylist(_frozen)
            _denied += _denied_frozen
            _out = _inject_ctx_recall(_frozen)
            return _out, {
                "filtered": False, "reason": "session_frozen", "denied": _denied,
                "frozen": True, "kept": len(_out), "original": len(tools),
                "always_keep": 0, "recent_only": 0, "recent_tools": [],
                "scanned_assistant": 0, "filtered_out": [], "auto_promoted": [],
            }

    if not tools or len(tools) <= _ps.PROXY_TOOL_FILTER_MAX:
        if _profile:
            _freeze_tools(session_id, _profile, tools)
        return _inject_ctx_recall(tools), {"filtered": False, "reason": "below_max",
                                           "denied": _denied}

    recent_tools = set()
    assistant_count = 0
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            assistant_count += 1
            content = msg.get("content", [])
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        recent_tools.add(b.get("name", ""))
            if assistant_count >= recent_rounds:
                break

    always_keep_set = set(_ps.TOOL_ALWAYS_KEEP)
    keep_set = always_keep_set | recent_tools
    if tool_choice_name:
        keep_set.add(tool_choice_name)

    # DEF-104: Auto-promote frequently used tools from session history.
    # Tools used >= PROXY_TOOL_AUTO_PROMOTE_THRESHOLD times in this session
    # are added to keep_set, preventing first-use filtering when Claude Code
    # introduces new tools.
    auto_promoted = set()
    if _ps.PROXY_TOOL_AUTO_PROMOTE_THRESHOLD > 0 and session_id:
        freq = _ps._SESSION_TOOL_FREQ.get(session_id, {})
        for tool_name, count in freq.items():
            if count >= _ps.PROXY_TOOL_AUTO_PROMOTE_THRESHOLD and tool_name not in always_keep_set:
                auto_promoted.add(tool_name)
                keep_set.add(tool_name)

    # Phase 1: sort kept tools by a stable order (always-keep first, then recent,
    # then alphabetical) so the prefix token sequence is identical across requests
    # when the same tools are available.
    def _tool_sort_key(t):
        name = t.get("name", "")
        if name in always_keep_set:
            # preserve the order defined in TOOL_ALWAYS_KEEP
            return (0, _ps.TOOL_ALWAYS_KEEP.index(name))
        if name in recent_tools:
            return (1, name)
        return (2, name)

    kept = sorted(
        [t for t in tools if isinstance(t, dict) and t.get("name", "") in keep_set],
        key=_tool_sort_key
    )

    # 2026-09-05(TC01): 移除 too_few_after_filter 早退——keep 集不足时
    # 原样放行会连 ctx_recall 注入一并放弃（零触发链第一环）；饥饿由
    # 下方 filler 补足到 MAX 解决，同序稳定性不受影响。

    kept_names = {t.get("name", "") for t in kept if isinstance(t, dict)}
    if len(kept) < _ps.PROXY_TOOL_FILTER_MAX:
        # DEF-203: Use canonical filler tools from TOOL_ALWAYS_KEEP instead of
        # client-dependent remaining tools. This ensures the tool definition
        # sequence is identical across sessions/requests, maximizing prefix cache hits.
        canonical_fillers = [t for t in tools if isinstance(t, dict) and t.get("name", "") in _ps.TOOL_ALWAYS_KEEP and t.get("name", "") not in kept_names]
        canonical_fillers.sort(key=lambda t: _ps.TOOL_ALWAYS_KEEP.index(t.get("name", "")))
        needed = _ps.PROXY_TOOL_FILTER_MAX - len(kept)
        kept.extend(canonical_fillers[:needed])
        # If still not enough, fall back to client tools (alphabetical)
        if len(kept) < _ps.PROXY_TOOL_FILTER_MAX:
            remaining = sorted(
                [t for t in tools if isinstance(t, dict) and t.get("name", "") not in kept_names],
                key=lambda t: t.get("name", "")
            )
            kept.extend(remaining[:_ps.PROXY_TOOL_FILTER_MAX - len(kept)])
        kept.sort(key=_tool_sort_key)
        kept_names = {t.get("name", "") for t in kept if isinstance(t, dict)}

    all_names = {t.get("name", "") for t in tools if isinstance(t, dict)}
    filtered_out = sorted(all_names - kept_names)

    # DEF-313 P1: freeze the filtered set for this profile (ctx_recall excluded)
    if _profile:
        _freeze_tools(session_id, _profile, kept)

    # P4 Recall(MVP): 注入 ctx_recall 工具——渐进披露的拉取接口。
    # 无论过滤与否都追加到列表末尾(不占 PROXY_TOOL_FILTER_MAX 名额)。
    kept = _inject_ctx_recall(kept)

    return kept, {
        "filtered": True,
        "original": len(tools),
        "kept": len(kept),
        "always_keep": len(always_keep_set & kept_names),
        "recent_only": len(recent_tools - always_keep_set),
        "recent_tools": sorted(recent_tools),
        "scanned_assistant": assistant_count,
        "filtered_out": filtered_out,
        "auto_promoted": sorted(auto_promoted) if auto_promoted else [],
    }
# --- _extract_keywords ---
def _extract_keywords(messages):
    keywords = {}
    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "")
        text = ""
        files = []
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    text += b.get("text", "") + " "
                elif b.get("type") == "tool_use":
                    name = b.get("name", "")
                    inp = b.get("input", {})
                    if isinstance(inp, dict):
                        for k in ("file_path", "path", "directory"):
                            fp = inp.get(k, "")
                            if fp:
                                files.append(fp)
                    text += f"{name} "
                elif b.get("type") == "tool_result":
                    tc = b.get("content", "")
                    if isinstance(tc, str):
                        text += tc[:200] + " "
                    elif isinstance(tc, list):
                        for tb in tc:
                            if isinstance(tb, dict):
                                text += str(tb.get("text", ""))[:200] + " "
        summary = f"{role}: {text[:100].strip()}"
        for path in files:
            fname = path.split("/")[-1]
            keywords.setdefault(fname, []).append(summary)
        for err in re.findall(r'\b([A-Z]\w*(?:Error|Exception))\b', text):
            keywords.setdefault(err, []).append(summary)
        for func in re.findall(r'\b([a-z][a-zA-Z0-9_]{3,})\s*\(', text):
            keywords.setdefault(func, []).append(summary)
    return keywords
# --- _inject_keyword_context ---
def _inject_keyword_context(keywords, current_messages, top_k=5, max_chars=500):
    query_text = ""
    for msg in list(reversed(current_messages))[:3]:
        content = msg.get("content", "")
        if isinstance(content, str):
            query_text += content + " "
        elif isinstance(content, list):
            for b in content:
                if isinstance(b, dict):
                    query_text += b.get("text", "") + " "
    if not query_text.strip():
        return None
    matches = []
    seen = set()
    for kw, entries in keywords.items():
        if kw.lower() in query_text.lower():
            for entry in entries:
                if entry not in seen:
                    seen.add(entry)
                    matches.append(f"[{kw}]: {entry}")
    if not matches:
        return None
    matches = matches[:top_k]
    result = "[Relevant history context:]\n" + "\n".join(f"- {m}" for m in matches)
    if len(result) > max_chars:
        result = result[:max_chars] + "..."
    return result
# --- fnf 一期 F1/F2 会话账本（2026-10-25 方案定稿 §1；旗标缺省关=零行为变化）---
_FNF_SEEN = {}        # (session_id, profile) -> {path_norm: count}
_FNF_SEEN_MAX = 512   # 会话数上限，驱逐沿 _SESSION_TOOL_FREEZE
_FNF_DIR_CACHE = {}   # (session_id, dir) -> 截断的 ls 输出（每会话每目录至多一次）
_FNF_SUPPRESS = {}    # (session_id, profile) -> True（L 级注入轮次跳过升级提示）
_FNF_TUID_PATH = {}   # tool_use_id -> 路径（F3 计数键用，转译时记账）
_FNF_TUID_MAX = 1024

# Bash 错误行窄正则（§1.2：只取错误行自报的路径，不从命令串猜）
_FNF_BASH_RES = (
    re.compile(r"(\S+?): No such file or directory"),
    re.compile(r"File does not exist: (.+)"),
)


def _fnf_extract_paths(tool_name, tool_input, error_text):
    """§1.2 分工具路径提取：Read/Grep/Glob 直接取 input；Bash 只认错误行。"""
    paths = []
    if tool_name in ("Read", "Grep", "Glob") and isinstance(tool_input, dict):
        for k in ("file_path", "path", "pattern"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                paths.append(v.strip())
                break
    elif tool_name == "Bash":
        seen = set()
        for rx in _FNF_BASH_RES:
            for m in rx.finditer(error_text or ""):
                p = (m.group(1) or "").strip()
                if p and p not in seen:
                    seen.add(p)
                    paths.append(p)
    return paths


def _fnf_workspace_roots(messages):
    """§1.4 工作区根证明：同请求中「成功」Read 的 file_path 公共前缀（≥2 层目录）。

    无成功 Read ⇒ 空集（不取候选，防会话外路径信息泄漏——量测实证存在
    /tmp/config_copy.py 类会话外探测）。"""
    tool_inputs = {}
    results = {}
    for msg in messages:
        c = msg.get("content", "")
        if not isinstance(c, list):
            continue
        for b in c:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") == "Read":
                tool_inputs[b.get("id", "")] = b.get("input")
            elif b.get("type") == "tool_result":
                results[b.get("tool_use_id", "")] = str(b.get("content", ""))
    dirs = []
    for tid, inp in tool_inputs.items():
        rc = results.get(tid)
        if rc is None:
            continue
        if ("No such file" in rc or "File does not exist" in rc
                or rc.startswith("[System: 文件不存在")):
            continue  # 失败的 Read 不作数
        fp = (inp or {}).get("file_path") if isinstance(inp, dict) else None
        if isinstance(fp, str) and fp.strip():
            dirs.append(os.path.dirname(fp.strip()))
    if not dirs:
        return set()
    try:
        root = os.path.commonpath(dirs)
    except ValueError:
        return set()
    if root.count(os.sep) < 2:  # ≥2 层目录才算「根」
        return set()
    return {root}


def _fnf_candidates(session_id, parent, messages):
    """§1.4 候选填充器：ls 父目录（子进程 2s 超时、输出截断 512 chars）。

    安全边界（1025-1⑤）：parent 必须落在已证工作区根内，否则返回 ''。"""
    import subprocess
    roots = _fnf_workspace_roots(messages)
    if not roots:
        return ""
    if not any(parent == r or parent.startswith(r.rstrip("/") + os.sep)
               for r in roots):
        return ""
    key = (session_id, parent)
    if key in _FNF_DIR_CACHE:
        return _FNF_DIR_CACHE[key]
    try:
        out = subprocess.run(["ls", "-1", parent], timeout=2,
                             capture_output=True, text=True).stdout
    except Exception:
        out = ""
    cand = (out or "").strip()[:512]
    _FNF_DIR_CACHE[key] = cand
    return cand


def _fnf_hint(path, count, candidates):
    """§1.3 提示分级（确定性文本：同 (path,count) 同文本）。count==2 同 1 文案。"""
    cand_line = f"\n父目录实况：{candidates}" if candidates else ""
    if count >= 3:
        return (f"[System: 该路径已确认不存在（本会话第 {count} 次）：{path}。"
                f"禁止再次读取此路径。{cand_line}\n"
                f"请改用以上真实存在的文件；若确需该文件，先说明它应从何而来。]")
    tail = f"父目录实况：{candidates}。" if candidates else ""
    return (f"[System: 文件不存在：{path}。{tail}"
            f"请改用以上存在的文件，或先确认路径。]")


def _fnf_count(session_id, path_norm):
    key = (session_id, "")
    book = _FNF_SEEN.setdefault(key, {})
    while len(_FNF_SEEN) > _FNF_SEEN_MAX:
        try:
            _FNF_SEEN.pop(next(iter(_FNF_SEEN)))
        except (StopIteration, KeyError):
            break
    book[path_norm] = book.get(path_norm, 0) + 1
    return book[path_norm]


def _fnf_clear(session_id, path_norm):
    """§1.1 清零口：同路径后续成功读取 → 计数清零（文件后来被创建的逃逸口）。"""
    _FNF_SEEN.get((session_id, ""), {}).pop(path_norm, None)


def _fnf_bash_error_paths(error_text):
    """供 loop_detection F3 复用（§1.2 同款窄正则）。"""
    paths = []
    seen = set()
    for rx in _FNF_BASH_RES:
        for m in rx.finditer(error_text or ""):
            p = (m.group(1) or "").strip()
            if p and p not in seen:
                seen.add(p)
                paths.append(p)
    return paths


def _fnf_tuid_path(tool_use_id):
    """F3 计数键取路径：转译通道在 Bash fnf 命中时记账（与旗标无关）。"""
    return _FNF_TUID_PATH.get(tool_use_id, "")


# --- F4-a 测试状态账本（IFC-9；swe-eval docs/fnf-f4-design-20261030.md §一）---
# 纯采集零消息改写：Bash tool_result 中 pytest 摘要行（N failed/M passed）按会话
# 入 _TEST_STATUS（最近 N 次摘要），日志行 test_status= 暴露——消费方=swe-eval
# quality_metrics A4 首绿轮次 / A5 测试状态改善率（按 runs.jsonl session_id[:8]
# 切 [sess=] 行，run_agent.verify_proxy_traffic 同款切法）。
# 旗标 PROXY_FNF_TEST_STATUS_ENABLED 缺省关 = 零解析零日志零账本。
_FNF_TS_HIST_MAX = 32      # 每会话保留的最近摘要条数
_FNF_TS_SESSION_MAX = 512  # 会话数上限（驱逐沿 DEF-313：弹最早插入的会话）
_TEST_STATUS = {}          # session_id -> [{"failed","passed","raw"}, ...]（时间序）
_TEST_STATUS_SEEN = {}     # session_id -> set(tool_use_id)（已记账的摘要块）

# pytest 摘要行锚（窄正则：只认「counts in <秒>s」整行形态，正文数字不误触）：
#   "1 failed, 2137 passed, 3 xfailed in 12.34s" / "===== 5 passed in 0.12s ====="
_FNF_TS_SUMMARY_RE = re.compile(
    r"^[=\s]*((?:\d+ (?:failed|passed|errors?|xfailed|xpassed|skipped|warnings?)"
    r"(?:, )?)+) in \d+(?:\.\d+)?s[=\s]*$", re.M)


def _fnf_parse_pytest_summary(text):
    """pytest 摘要行 → (failed, passed, raw)；无摘要行返回 None。

    - 全绿行只有「N passed in Xs」（无 failed 记号）——记号缺席记 failed=0，
      这正是 A4 首绿信号，不能因记号缺席而漏记。
    - 收集错误（N errors）并入 failed：errors 同样是「非绿」状态，
      不得让「2 errors, 5 passed」冒充全绿。"""
    m = _FNF_TS_SUMMARY_RE.search(text or "")
    if not m:
        return None
    body = m.group(1)
    if not re.search(r"\d+ (?:failed|passed)", body):
        return None  # 纯 skip/warning 行无绿/红信号，不入账
    failed = (sum(int(x) for x in re.findall(r"(\d+) failed", body))
              + sum(int(x) for x in re.findall(r"(\d+) errors?", body)))
    passed = sum(int(x) for x in re.findall(r"(\d+) passed", body))
    return failed, passed, body[:80]


def _fnf_record_test_status(session_id, tool_use_id, text):
    """记账一条测试状态（旗标开且有会话时）；返回是否新记账。

    tuid 去重：客户端每请求全量重发历史，同一 tool_result 块在后续每个请求
    重现——账本是 append-only（与 _FNF_SEEN「每请求重算」语义不同），必须按
    块身份幂等，否则每请求重复膨胀。"""
    if not getattr(_ps, "PROXY_FNF_TEST_STATUS_ENABLED", False):
        return False
    if not session_id or not tool_use_id:
        return False
    parsed = _fnf_parse_pytest_summary(text)
    if parsed is None:
        return False
    if (len(_TEST_STATUS_SEEN) > _FNF_TS_SESSION_MAX
            or len(_TEST_STATUS) > _FNF_TS_SESSION_MAX):
        # 双账本同步驱逐（键集一致，异步弹会使老 tuid 复记）
        while len(_TEST_STATUS_SEEN) > _FNF_TS_SESSION_MAX:
            _TEST_STATUS_SEEN.pop(next(iter(_TEST_STATUS_SEEN)), None)
        while len(_TEST_STATUS) > _FNF_TS_SESSION_MAX:
            _TEST_STATUS.pop(next(iter(_TEST_STATUS)), None)
    seen = _TEST_STATUS_SEEN.setdefault(session_id, set())
    if tool_use_id in seen:
        return False
    seen.add(tool_use_id)
    failed, passed, raw = parsed
    hist = _TEST_STATUS.setdefault(session_id, [])
    hist.append({"failed": failed, "passed": passed, "raw": raw})
    if len(hist) > _FNF_TS_HIST_MAX:
        del hist[:len(hist) - _FNF_TS_HIST_MAX]
    from proxy_logging import log
    log(f"  -> test_status=failed={failed},passed={passed},hist={len(hist)}")
    return True


def _fnf_test_status_history(session_id):
    """F4-a 证据流注入（PROXY_FNF_EVIDENCE_ENABLED，未实现）的取数口；只读副本。"""
    return list(_TEST_STATUS.get(session_id, []))


# --- fnf 账本只读访问器（F4-a 证据组合与 F4-b 饱和升级共用的接缝面）---

def _fnf_seen_book(session_id):
    """会话 fnf 失败账本只读副本（path_norm -> count）。"""
    return dict(_FNF_SEEN.get((session_id, ""), {}))


def _fnf_max_seen_path(session_id):
    """会话内失败次数最多的路径 → (count, path)；空账本返回 (0, "")。

    并列取字典序最小路径（确定性：同账本同读数，供 E1 文本与判据复用）。"""
    book = _FNF_SEEN.get((session_id, ""), {})
    if not book:
        return 0, ""
    path = sorted(book.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    return book[path], path


def _fnf_tried_summary(book):
    """已试路径清单文本：「p1(×5)、p2(×2)」——按失败次数降序、路径升序，cap 8。"""
    items = sorted(book.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    return "、".join(f"{p}(×{n})" for p, n in items)


def _fnf_test_status_delta(session_id):
    """测试状态增量文本（fnf-f4-design §一②）：最近 ≤3 次摘要轨迹＋判读。

    - 无记录 → 「尚无测试运行记录」
    - 最近一次全绿 → 「最近测试：全绿（N passed）」
    - 最近两次 failed 相同且 >0 → 追加「（修改后无改善）」并缀「先运行测试再修改」
    确定性：同账本同文本。"""
    hist = _TEST_STATUS.get(session_id, [])
    if not hist:
        return "尚无测试运行记录"
    last = hist[-1]
    if last["failed"] == 0:
        return f"最近测试：全绿（{last['passed']} passed）"
    trail = hist[-3:]
    parts = []
    for h in trail:
        parts.append("全绿" if h["failed"] == 0 else f"{h['failed']} failed")
    out = "最近测试：" + " → ".join(parts)
    if len(trail) >= 2 and trail[-1]["failed"] == trail[-2]["failed"]:
        out += "（修改后无改善）"
    return out + "；先运行测试再修改"


# --- F4-a 证据流注入（fnf-f4-design-20261030.md §一，评审 v0.1.1 通过）---
# 升级档（count≥3）文本由「计数+禁令」替换为三类证据组合（已试路径清单 /
# 测试状态增量 / 未尝试方向）；注入按 (session_id, path) -> 证据指纹缓存，
# 同证据重复 ⇒ 升级档沉默（回退基线档文案，计数 fnf_ev_silent）。
# 沉默域（§七评审澄清）：仅限「同证据的升级档重复注入」——基线档
# （count==1/2）与 E 阶梯按计数触发、与证据变化无关，不受本缓存影响。
#
# ⚠️ 并发语义（代理是 ThreadingHTTPServer，多个请求线程共享本模块全局）：
# 下面两个账本的读写都是「检查-再操作」（len() 判上限后 pop），**不是原子
# 操作**；GIL 只保证单步 dict 操作原子，不保证 len+pop 复合操作。这里刻意
# 采用 **best-effort 驱逐**：并发下短期超出上限 1–N 项、或个别条目被提前
# 驱逐都是可接受代价（前者仅内存略高，后者仅致证据重新注入一次/会话重新
# 记账一次，均无数据正确性影响）。不要为此加锁——批期每 token 级路径上
# 加锁的代价远大于收益。
_FNF_EV_FP = {}         # (session_id, path) -> 证据指纹（hex16）
_FNF_EV_FP_MAX = 512    # DEF-313 模式驱逐：超限弹最早插入项（跳过刚写入键）
# fnf_new 账本（F4-b E1 活性闸取数）：session_id -> set(tool_use_id)（已记账的
# fnf 失败块）。客户端全量重发历史 ⇒ file_not_found 每请求重计历史块、恒 >0，
# 不能区分「本轮新失败」与「历史块重放」；tuid 幂等记账补这个区分。
_FNF_BLOCK_SEEN = {}
_FNF_BLOCK_SEEN_MAX = 512  # 会话数上限（沿 _TEST_STATUS_SEEN 同款驱逐）


def _fnf_fifo_evict(cache, max_items, protect_key=None):
    """best-effort FIFO 驱逐：超限时按插入序弹条目，**跳过本次刚写入的 key**。

    并发语义见上方账本注释（非原子、不加锁、多弹/少弹均可接受）。

    protect_key 不是并发保护，而是修一个确定性缺陷：更新**已存在**的 key
    不改变 dict 插入顺序，因此「先写再弹最早项」有可能把自己刚写的条目弹掉
    ——指纹缓存被弹 ⇒ 下一请求同证据重新注入（沉默失效）；tuid 账本被弹
    ⇒ 同批历史块重新计 fnf_new（E1 活性闸误开）。跳过自己即可避免。
    """
    if len(cache) <= max_items:
        return
    need = len(cache) - max_items
    for key in list(cache):
        if need <= 0:
            break
        if protect_key is not None and key == protect_key:
            continue
        cache.pop(key, None)
        need -= 1


def _fnf_untried(session_id, path, messages):
    """证据③未尝试方向：父目录 ls 输出 − 已试 basename − 当前 basename，cap 8。

    独立于 PROXY_FNF_CANDIDATES_ENABLED 直接调 _fnf_candidates（目录缓存
    使其廉价）——这是 F4-a 自己的证据面，不改基线提示行为。返回文件名串
    「x.py、y.py」；父目录取不到（工作区根未证实 / 无 ls 输出）⇒ ""
    （空节文案由组合器决定）。确定性：同账本同目录状态同输出。

    path 为相对路径（如 `file.py`）时 `dirname` 为空串：不拼也不 ls，直接
    返回 ""——`_fnf_candidates` 的空 parent 会落「不在已证工作区根内」分支，
    但显式短路更清楚，也避免把 CWD 的 ls 结果误当证据。"""
    if not path or not os.path.dirname(path):
        return ""
    out = _fnf_candidates(session_id, os.path.dirname(path), messages)
    if not out:
        return ""
    excluded = {os.path.basename(p) for p in _fnf_seen_book(session_id)}
    excluded.add(os.path.basename(path))
    names = []
    for line in out.splitlines():
        name = line.strip()
        if not name or name in excluded or name in names:
            continue
        names.append(name)
        if len(names) >= 8:
            break
    return "、".join(names)


def _fnf_evidence_text(session_id, path, count, messages):
    """三类证据合成升级档文本 → (text, fingerprint)（设计 §一证据表）。

    ① 已试路径清单（_FNF_SEEN 展开；空账本写「（账本空）」不省节）
    ② 测试状态增量（_TEST_STATUS 轨迹判读，前缀「测试状态：」）
    ③ 未尝试方向（父目录 ls − 已试 − 当前，cap 8；空节写「（暂无…）」）
    指纹 = sha256(三节以 0x1f 分隔连接)[:16]——**已试清单取路径集合**
    （sorted 排名连接，去 ×N 计数）：客户端全量重发历史 ⇒ _FNF_SEEN 每请求
    重算，旧失败块每轮重 bump 使计数逐请求膨胀；设计明文「纯计数重复不再
    注入升级档」（§〇原则 1），故清单成员变化（新路径入册）才算证据变化，
    同路径集合的计数膨胀不算。确定性：同输入同字节。"""
    book = _fnf_seen_book(session_id)
    tried_summary = _fnf_tried_summary(book)
    tried_set_fp = "|".join(sorted(book))
    if tried_summary:
        tried_line = f"本会话已失败路径：{tried_summary}——禁止再试以上路径"
    else:
        tried_line = "本会话已失败路径：（账本空）——禁止再试以上路径"
    status_delta = _fnf_test_status_delta(session_id)
    untried_str = _fnf_untried(session_id, path, messages)
    if untried_str:
        untried_line = f"父目录中尚未读取的相关文件：{untried_str}"
    else:
        untried_line = "（暂无——父目录无可选替代或工作区根未证实）"
    fingerprint = hashlib.sha256(
        "\x1f".join([tried_set_fp, status_delta, untried_str]).encode("utf-8")
    ).hexdigest()[:16]
    text = (
        f"[System: 循环证据（该路径第 {count} 次失败）：{path}\n"
        f"{tried_line}\n"
        f"测试状态：{status_delta}\n"
        f"{untried_line}\n"
        f"请基于以上证据换一条未尝试的方向；若均不可行，先说明该文件应从何而来。]"
    )
    return text, fingerprint


def _translate_tool_result_errors_ex(messages, session_id="", profile=""):
    """F1/F2 增强版转译：fnf 会话账本 + 分级升级提示 + 最近邻候选。

    旗标 PROXY_FNF_GUIDE_ENABLED / PROXY_FNF_CANDIDATES_ENABLED 缺省关
    ⇒ 行为与旧入口完全一致。账本/记账（_FNF_TUID_PATH）与旗标无关。
    F4-a（PROXY_FNF_EVIDENCE_ENABLED，缺省关）：升级档（count≥3）换三类
    证据文本，同指纹重复 ⇒ 升级档沉默（fnf_ev_silent）；旗标关 ⇒ 升级档
    与旧行为逐字节一致（fnf_guided），error_count 无新键。"""
    guide = bool(getattr(_ps, "PROXY_FNF_GUIDE_ENABLED", False))
    cand_flag = bool(getattr(_ps, "PROXY_FNF_CANDIDATES_ENABLED", False))
    # fnf_new 记账门（E1 活性闸取数）：F4 任一旗标开才记账增键；双关 ⇒
    # error_count 与旧行为逐键一致（批期安全红线）。
    _fnfb_any = (bool(getattr(_ps, "PROXY_FNF_EVIDENCE_ENABLED", False))
                 or bool(getattr(_ps, "PROXY_FNF_ESCALATION_ENABLED", False)))
    sid = session_id or ""
    pkey = (sid, profile or "")
    suppress = _FNF_SUPPRESS.pop(pkey, False) if sid else False
    # L 级互斥（方案 v0.1 §5「L 级注入轮跳过 F1 避免双注入」）：上一轮已触发
    # 循环干预（_LOOP_SESSION_STATE.level>0）⇒ 本轮 fnf 只给基础提示，不叠加
    # 「第 N 次＋禁止再试」升级文案（阶梯注入已承载会话级升级语言）。
    if not suppress and sid:
        try:
            _lp = getattr(_ps, "_LOOP_SESSION_STATE", {}).get(sid) or {}
            suppress = int(_lp.get("level") or 0) > 0
        except Exception:
            suppress = False

    error_count = {"wasted": 0, "file_not_found": 0, "input_validation": 0,
                   "fnf_guided": 0, "fnf_cand_hits": 0, "fnf_cand_misses": 0}

    # tool_use 索引：id -> (name, input)
    tu_by_id = {}
    for msg in messages:
        c = msg.get("content", "")
        if msg.get("role") == "assistant" and isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tu_by_id[b.get("id", "")] = (b.get("name", ""), b.get("input"))

    def _old_fnf_hint():
        return ("[System: 文件不存在。请先用 Bash ls 或 find 命令确认项目结构，"
                "然后使用正确的文件路径。]")

    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if not isinstance(content, list):
            continue
        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "tool_result"):
                continue
            bc = str(block.get("content", ""))
            # F4-a 采集（IFC-9）：Bash 结果顺带解析 pytest 摘要入测试状态账本，
            # 与错误转译正交（自有旗标，缺省关）；须在改写前用原始文本记账。
            if tu_by_id.get(block.get("tool_use_id", ""), ("", None))[0] == "Bash":
                _fnf_record_test_status(sid, block.get("tool_use_id", ""), bc)
            if "Wasted call" in bc:
                block["content"] = (
                    "[System: 该文件自上次读取后未发生变化，不要再使用 Read 工具反复读取。"
                    "先用 ctx_recall 工具查询（query=文件路径或关键词）取回此前内容；"
                    "ctx_recall 无结果再用 Bash cat 命令代替。]"
                )
                error_count["wasted"] += 1
            elif "File does not exist" in bc or "No such file" in bc:
                error_count["file_not_found"] += 1
                tid = block.get("tool_use_id", "")
                tname, tinput = tu_by_id.get(tid, ("", None))
                # fnf_new（本轮新失败）：tuid 首现才计——置于路径提取之前，
                # Bash 错误行提取失败也保活性闸不漏。无 tuid 视作新失败
                # （协议上罕见；E1 判据侧偏保守）。
                if _fnfb_any and sid:
                    seen_blocks = _FNF_BLOCK_SEEN.setdefault(sid, set())
                    _fnf_fifo_evict(_FNF_BLOCK_SEEN, _FNF_BLOCK_SEEN_MAX,
                                    protect_key=sid)
                    if (not tid) or (tid not in seen_blocks):
                        if tid:
                            seen_blocks.add(tid)
                        error_count["fnf_new"] = error_count.get("fnf_new", 0) + 1
                paths = _fnf_extract_paths(tname, tinput, bc)
                if not (guide and sid and paths):
                    block["content"] = _old_fnf_hint()
                    continue
                path = paths[0]
                n = _fnf_count(sid, path)
                if tname == "Bash":
                    _FNF_TUID_PATH[tid] = path
                    while len(_FNF_TUID_PATH) > _FNF_TUID_MAX:
                        _FNF_TUID_PATH.pop(next(iter(_FNF_TUID_PATH)))
                cand = ""
                if cand_flag:
                    cand = _fnf_candidates(sid, os.path.dirname(path), messages)
                    if cand:
                        error_count["fnf_cand_hits"] += 1
                    else:
                        error_count["fnf_cand_misses"] += 1
                if suppress or n < 3:
                    block["content"] = _fnf_hint(path, 1, cand)
                elif bool(getattr(_ps, "PROXY_FNF_EVIDENCE_ENABLED", False)):
                    # F4-a 证据流注入（fnf-f4-design §一，评审 v0.1.1）：升级档
                    # 由「计数+禁令」换为三类证据文本；证据指纹未变（同证据
                    # 重复注入）⇒ 升级档沉默：回退基线档文案（§七沉默域澄清：
                    # 沉默仅限升级档重复；基线档与 E 阶梯按计数触发不受影响）。
                    # 旗标读取沿 getattr 模式（proxy_state 未注册时安全回退关）。
                    ev_text, ev_fp = _fnf_evidence_text(sid, path, n, messages)
                    if ev_fp != _FNF_EV_FP.get((sid, path)):
                        # 新证据 → 缓存指纹（DEF-313 模式驱逐）并注入升级档
                        _ev_key = (sid, path)
                        _FNF_EV_FP[_ev_key] = ev_fp
                        _fnf_fifo_evict(_FNF_EV_FP, _FNF_EV_FP_MAX,
                                        protect_key=_ev_key)
                        block["content"] = ev_text
                        error_count["fnf_evidence"] = error_count.get("fnf_evidence", 0) + 1
                    else:
                        block["content"] = _fnf_hint(path, 1, "")
                        error_count["fnf_ev_silent"] = error_count.get("fnf_ev_silent", 0) + 1
                else:
                    block["content"] = _fnf_hint(path, n, cand)
                    error_count["fnf_guided"] += 1
            elif "InputValidationError" in bc or "invalid x" in bc.lower():
                block["content"] = (
                    "[System: 工具调用参数错误。请检查工具参数格式，"
                    "确保所有必填参数正确提供。]"
                )
                error_count["input_validation"] += 1
            else:
                # §1.1 清零口：同路径后续「成功」读取 → 计数清零（逃逸口）。
                # 已翻译/系统注入块以 "[System:" 开头，天然不误判为成功。
                if bc.startswith("[System:"):
                    continue
                tid = block.get("tool_use_id", "")
                tname, tinput = tu_by_id.get(tid, ("", None))
                if tname in ("Read", "Grep", "Glob") and isinstance(tinput, dict):
                    p = tinput.get("file_path") or tinput.get("path") or ""
                    if p:
                        _fnf_clear(sid, p.strip())
    return messages, error_count


# --- _translate_tool_result_errors ---
def _translate_tool_result_errors(messages):
    """Walk the user-side tool_result blocks and rewrite known backend
    error patterns into natural-language Chinese hints. Returns
    (messages, counts_dict) and mutates `messages` in place.

    Three patterns are recognised:
      - "Wasted call"     → "文件自上次读取后未发生变化"  (R5.1 wasted)
      - "File does not exist" / "No such file" → "文件不存在..."  (R5.1 file_not_found)
      - "InputValidationError" / "invalid x" → "工具调用参数错误..."  (R5.1 input_validation)

    Each replacement includes a solution hint (R5.2):
      - wasted: 用 Bash cat 代替
      - file_not_found: 用 Bash ls 或 find 确认项目结构
      - input_validation: 检查工具参数格式
    """
    error_count = {"wasted": 0, "file_not_found": 0, "input_validation": 0}
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") != "tool_result":
                continue
            bc = str(block.get("content", ""))
            if "Wasted call" in bc:
                # PDC-L2(2026-08-31): 提示改指向 ctx_recall——原"用 Bash cat
                # 代替"把模型推向环境重读; 该文件此前读过, 内容在折叠区可召回。
                block["content"] = (
                    "[System: 该文件自上次读取后未发生变化，不要再使用 Read 工具反复读取。"
                    "先用 ctx_recall 工具查询（query=文件路径或关键词）取回此前内容；"
                    "ctx_recall 无结果再用 Bash cat 命令代替。]"
                )
                error_count["wasted"] += 1
            elif "File does not exist" in bc or "No such file" in bc:
                block["content"] = (
                    "[System: 文件不存在。请先用 Bash ls 或 find 命令确认项目结构，"
                    "然后使用正确的文件路径。]"
                )
                error_count["file_not_found"] += 1
            elif "InputValidationError" in bc or "invalid x" in bc.lower():
                block["content"] = (
                    "[System: 工具调用参数错误。请检查工具参数格式，"
                    "确保所有必填参数正确提供。]"
                )
                error_count["input_validation"] += 1
    return messages, error_count

def _translate_tool_result_errors(messages):
    """兼容入口：转发到 F1/F2 增强版（旗标缺省关 ⇒ 行为不变）。"""
    return _translate_tool_result_errors_ex(messages)

__all__ = [
    "_filter_tools",
    "_extract_keywords",
    "_inject_keyword_context",
    "_translate_tool_result_errors",
    "_translate_tool_result_errors_ex",
]
