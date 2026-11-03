"""会话缓存的 TTL / 容量退出机制（2026-11-04）。

背景（批期体检实测）
--------------------
代理有三张按 ``session_id`` 键的**进程内**表：

====================== ========================================== 写点
``_SESSION_LAST_MESSAGES`` 每会话一份**整份消息快照**（pipeline 阶段写） pipeline.py
``_LOOP_SESSION_STATE``   循环干预状态（level/triggers）          pipeline.py
``_SESSION_REQUEST_COUNT`` 会话请求计数（continuation 判定用）      lifecycle.py

原先的退出机制：

* ``_SESSION_LAST_MESSAGES`` 只有**条数**上限（1000，FIFO，pipeline.py 内联）——
  **没有时间维度**，也没有**体量**维度；而单条快照的大小随会话上下文线性增长
  （实测长会话单条可达 MB 级）⇒ "1000 条" 并不等于内存上限。
* ``_LOOP_SESSION_STATE`` / ``_SESSION_REQUEST_COUNT`` **既无 TTL 也无条数上限**
  ⇒ 每个新 session_id 永久占一条（批期实测 55 会话/天、代理连跑 74h）。

⇒ 代理 RSS 随批期长度单调增长，且没有任何自愈路径。

本模块提供统一的"退出"：

* :func:`touch_session_cache` —— 写路径调用，记录会话最近活跃时间；
* :func:`sweep_session_caches` —— TTL 过期淘汰 + 容量上限淘汰（条数 + **总字符**）；
* :func:`store_last_messages` —— ``_SESSION_LAST_MESSAGES`` 的**唯一**写入口
  （写快照 + 记体量 + 触达 + 立刻执行容量淘汰），取代原先内联的 FIFO。

设计约束

* **不改变任何现有调用方的读写语义**：三张表仍是普通 dict，值结构不变
  （``_SESSION_LAST_MESSAGES`` 仍是 ``list[dict]``，``_SESSION_REQUEST_COUNT`` 仍是 int）。
* 淘汰顺序：先 TTL 过期，再容量（总字符 → 条数），最旧的先走。
* sweep 自带节流（默认 60s 一次），避免每请求都扫全表。
* 阈值全部走 ``PROXY_SESSION_CACHE_*`` 旋钮（``proxy_config.CONFIG_REGISTRY`` 注册，
  可 SIGHUP 热生效）。
"""

import time

# sid -> 最近活跃时间戳
_TOUCH = {}
# sid -> 该会话快照的估算字符数（仅 _SESSION_LAST_MESSAGES）
_COST = {}
# 上次 sweep 的时间戳（节流）
_LAST_SWEEP = 0.0

# 默认值（proxy_state / CONFIG_REGISTRY 会覆盖；此处仅兜底）
_DEF_TTL_S = 3600
_DEF_MAX_ENTRIES = 1000
_DEF_MAX_CHARS = 32_000_000
_SWEEP_INTERVAL_S = 60


def _cfg(name, default):
    """读当前生效的旋钮值（热重载友好：每次取当前 proxy_state 属性）。"""
    try:
        import proxy_state as _ps
        val = getattr(_ps, name, None)
        if val is None:
            return default
        return int(val)
    except Exception:
        return default


def _state_lock():
    try:
        import proxy_state as _ps
        return getattr(_ps, "_state_lock", None)
    except Exception:
        return None


def _try_lock():
    """非阻塞地拿锁：拿不到就返回 False。

    ⚠️ 2026-11-04 事故：proxy_state._state_lock 是 **threading.Lock（非可重入）**。
    本模块的入口可能被**已持锁**的调用方调用（如 lifecycle 的
    `with _state_lock:` 内触达）——若这里再阻塞式 acquire ⇒ 同线程自死锁 ⇒
    代理整条管线挂死（实测：请求全超时，引擎收不到任何请求）。
    ⇒ 一律非阻塞；拿不到锁就"跳过本次清理/直接写"，绝不等待。
    """
    lock = _state_lock()
    if lock is None:
        return None
    try:
        if lock.acquire(blocking=False):
            return lock
    except TypeError:      # 极老 mock 锁无 blocking 参数
        try:
            if lock.acquire(False):
                return lock
        except Exception:
            return None
    except Exception:
        return None
    return None


def _estimate_chars(messages):
    """估算消息列表的字符数（复用 message_converter 的同一口径）。"""
    try:
        from message_converter import _estimate_message_chars
        return int(_estimate_message_chars(messages))
    except Exception:
        return 0


def touch_session_cache(session_id, now=None):
    """标记会话最近活跃；顺带按节流触发一次 sweep。"""
    if not session_id:
        return
    _TOUCH[session_id] = now if now is not None else time.time()
    sweep_session_caches()


def _drop_session(session_id):
    """从三张表里移除该会话的条目，返回实际删除条数。"""
    import proxy_state as _ps
    n = 0
    for table in (getattr(_ps, "_SESSION_LAST_MESSAGES", None),
                  getattr(_ps, "_LOOP_SESSION_STATE", None),
                  getattr(_ps, "_SESSION_REQUEST_COUNT", None)):
        if table is not None and session_id in table:
            table.pop(session_id, None)
            n += 1
    _COST.pop(session_id, None)
    _TOUCH.pop(session_id, None)
    return n


def set_loop_state(session_id, state):
    """``_LOOP_SESSION_STATE`` 的写入口：写入 + 触达（TTL 起点）。

    值结构不变（``{"level": int, "triggers": int}``），只多一次 touch。
    """
    if not session_id:
        return
    import proxy_state as _ps
    lock = _try_lock()
    try:
        _ps._LOOP_SESSION_STATE[session_id] = state
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass
    touch_session_cache(session_id)


def store_last_messages(session_id, messages):
    """``_SESSION_LAST_MESSAGES`` 的唯一写入口（快照 + 体量记账 + 容量淘汰）。

    取代原先 pipeline.py 内联的 "条数>1000 就 pop 最旧" —— 现在同时受
    **总字符上限**约束（单条快照随上下文线性增长，条数上限挡不住内存）。
    """
    if not session_id:
        return
    import proxy_state as _ps
    lock = _try_lock()
    try:
        table = _ps._SESSION_LAST_MESSAGES
        old_cost = _COST.get(session_id, 0)
        new_cost = _estimate_chars(messages)
        table[session_id] = [dict(m) for m in messages]
        _COST[session_id] = new_cost
        _TOUCH[session_id] = time.time()
        _enforce_capacity(table)
        # 体量记账：被替换掉的旧条目成本已体现在 _COST 覆盖上
        _ = old_cost
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass


def _enforce_capacity(table):
    """按总字符 + 条数两个上限淘汰最旧条目（调用方已持锁）。"""
    import proxy_state as _ps
    max_entries = _cfg("PROXY_SESSION_CACHE_MAX_ENTRIES", _DEF_MAX_ENTRIES)
    max_chars = _cfg("PROXY_SESSION_CACHE_MAX_CHARS", _DEF_MAX_CHARS)

    def total_chars():
        return sum(_COST.get(sid, 0) for sid in table)

    # 1) 总字符超限 → 逐出最旧（FIFO 序 = 插入序；写入时 touch 不改序，
    #    这里刻意用插入序，保证"最老先走"的确定性）
    while table and total_chars() > max_chars and len(table) > 1:
        oldest = next(iter(table))
        _drop_session(oldest)
    # 2) 条数超限 → 同样逐出最旧
    while len(table) > max_entries:
        oldest = next(iter(table))
        _drop_session(oldest)
    _ = _ps


def sweep_session_caches(now=None, force=False):
    """TTL 过期 + 容量淘汰，返回本次清掉的条目数。

    默认按 60s 节流；``force=True`` 忽略节流（测试/运维手动触发）。
    """
    global _LAST_SWEEP
    now = now if now is not None else time.time()
    if not force and (now - _LAST_SWEEP) < _SWEEP_INTERVAL_S:
        return 0
    _LAST_SWEEP = now

    ttl = _cfg("PROXY_SESSION_CACHE_TTL_S", _DEF_TTL_S)
    max_entries = _cfg("PROXY_SESSION_CACHE_MAX_ENTRIES", _DEF_MAX_ENTRIES)

    import proxy_state as _ps
    lock = _try_lock()
    if lock is None:
        # 锁被别人（或调用方自己）持着 → 本轮跳过清理，绝不等待
        return 0
    dropped = 0
    try:
        # 1) TTL 过期（只看被 touch 过的会话；未 touch 的按"从未活跃"处理）
        if ttl > 0:
            expired = [sid for sid, ts in list(_TOUCH.items()) if now - ts > ttl]
            for sid in expired:
                dropped += _drop_session(sid)
        # 2) 容量：_SESSION_LAST_MESSAGES 走体量+条数双上限
        _enforce_capacity(_ps._SESSION_LAST_MESSAGES)
        # 3) 其余两表：条数上限
        for table in (_ps._LOOP_SESSION_STATE, _ps._SESSION_REQUEST_COUNT):
            while len(table) > max_entries:
                oldest = next(iter(table))
                _drop_session(oldest)
                dropped += 1
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass
    return dropped


def session_cache_stats():
    """诊断用：三张表的条数 + 快照总字符 + touch 条数。"""
    import proxy_state as _ps
    return {
        "last_messages": len(_ps._SESSION_LAST_MESSAGES),
        "last_messages_chars": sum(_COST.values()),
        "loop_state": len(_ps._LOOP_SESSION_STATE),
        "request_count": len(_ps._SESSION_REQUEST_COUNT),
        "touched": len(_TOUCH),
        "last_sweep": _LAST_SWEEP,
    }


__all__ = [
    "touch_session_cache",
    "sweep_session_caches",
    "store_last_messages",
    "session_cache_stats",
]
