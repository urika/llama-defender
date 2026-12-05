#!/usr/bin/env python3
"""会话身份解析：把一次客户端请求映射到稳定的代理会话 key。

背景（2026-12-05 实测，317 个 opencode 请求）
--------------------------------------------
OpenCode **不发** `X-Claude-Code-Session-Id`，只发自己的头。代理此前只认
`X-Claude-Code-Session-Id`，于是所有 opencode 请求落到无头回退
`md5(ip:ua:date)` —— 当天同 UA 的所有会话塌缩成**一个** key：

    主 agent + 全部子代理 → 同一个 key
      → _SESSION_LAST_MESSAGES / _SESSION_REQUEST_COUNT / _LOOP_SESSION_STATE
        全部混用（prefix 判定失真、req_count 合并、循环阈值跨会话抬高）
      → route-force 等会话级状态也跨会话生效

OpenCode 头语义（实测归纳）
--------------------------
    x-opencode-session-id : 本请求**归属**的会话（主 agent 与每个子代理各自独立）
    x-session-id          : 父/亲和会话（子代理 → 其父；主 agent → 自身）
    x-parent-session-id   : 主 agent 为空；子代理为其父
    x-session-affinity    : 与 x-session-id 同值

实测 9 个 `x-opencode-session-id` 对应 9 条独立会话（各自 msg 数单调增长），
而 `x-session-id` 只有 4 个 —— 因此**归属会话 = `x-opencode-session-id`**。

优先级（高 → 低）
------------------
1. ``X-Claude-Code-Session-Id`` —— Claude Code / 批跑 harness 显式契约（R14）
2. ``x-opencode-session-id``    —— OpenCode 归属会话（主/子代理各自独立）
3. ``x-session-id``             —— 其它客户端的会话标识兜底
4. ``md5(ip:ua:date)``          —— 无头回退：当天同 UA 全部合并（已知污染源）

契约不变：第 1 级优先级与 4 级回退的**字面值**与历史完全一致（批跑 harness
依赖 `X-Claude-Code-Session-Id`；无头回退 key 仍是 `cli_<md5[:8]>`），
只有 2/3 级是新增的客户端适配。
"""

import hashlib
from datetime import datetime

# 会话 key 上限（与 session_ledger.sanitize_session_key 的 64 对齐）
SESSION_KEY_MAX_LEN = 64

# 头名（小写存储；HTTP 头查找大小写不敏感，见 _get_header）
CLAUDE_CODE_SID_HEADER = "X-Claude-Code-Session-Id"
OPENCODE_SID_HEADER = "x-opencode-session-id"
GENERIC_SID_HEADER = "x-session-id"

# key 来源标签（写入诊断台账 /api/sessions 的 key_source 字段）
SOURCE_HEADER = "header"              # X-Claude-Code-Session-Id
SOURCE_OPENCODE = "opencode_header"   # x-opencode-session-id
SOURCE_GENERIC = "generic_header"     # x-session-id
SOURCE_FALLBACK = "fallback"          # md5(ip:ua:date) 无头回退

__all__ = [
    "SESSION_KEY_MAX_LEN",
    "CLAUDE_CODE_SID_HEADER",
    "OPENCODE_SID_HEADER",
    "GENERIC_SID_HEADER",
    "SOURCE_HEADER",
    "SOURCE_OPENCODE",
    "SOURCE_GENERIC",
    "SOURCE_FALLBACK",
    "resolve_session_key",
]


def _get_header(headers, name):
    """大小写不敏感取头（http.client 的 Message 已不敏感；测试用 dict 需兜底）。"""
    if not headers:
        return ""
    try:
        val = headers.get(name)
    except AttributeError:
        return ""
    if val:
        return val
    lowered = name.lower()
    try:
        items = headers.items()
    except AttributeError:
        return ""
    for k, v in items:
        if isinstance(k, str) and k.lower() == lowered:
            return v or ""
    return ""


def _clean(value):
    """去掉空白并截到上限（与 DEF-309 的全量 key 契约一致）。"""
    if not value:
        return ""
    return str(value).strip()[:SESSION_KEY_MAX_LEN]


def resolve_session_key(headers, client_addr=None, now=None):
    """解析请求的会话 key。

    Args:
        headers: 请求头映射（``self.headers``）。
        client_addr: ``(ip, port)``，仅无头回退时使用。
        now: 时间戳（仅无头回退时使用，默认取当前时间）。

    Returns:
        ``(session_key, key_source)``；session_key 永不为空。
    """
    # 1) Claude Code / 批跑 harness 显式契约（优先级最高，历史行为不变）
    sid = _clean(_get_header(headers, CLAUDE_CODE_SID_HEADER))
    if sid:
        return sid, SOURCE_HEADER

    # 2) OpenCode 归属会话：主 agent 与每个子代理各自独立
    sid = _clean(_get_header(headers, OPENCODE_SID_HEADER))
    if sid:
        return sid, SOURCE_OPENCODE

    # 3) 通用会话标识兜底（其它客户端）
    sid = _clean(_get_header(headers, GENERIC_SID_HEADER))
    if sid:
        return sid, SOURCE_GENERIC

    # 4) 无头回退：当天同 UA 全部合并（历史行为逐字保持）
    addr = (client_addr or ("127.0.0.1", 0))[0]
    ua = _get_header(headers, "User-Agent")
    day = (now or datetime.now()).strftime('%Y-%m-%d')
    client_key = f"{addr}:{ua}:{day}"
    sid = "cli_" + hashlib.md5(client_key.encode()).hexdigest()[:8]
    return sid, SOURCE_FALLBACK
