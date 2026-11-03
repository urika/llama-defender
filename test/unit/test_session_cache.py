#!/usr/bin/env python3
"""session_cache 的 TTL / 容量退出机制测试（2026-11-04）。

覆盖：
  - TTL 过期淘汰（三张表都退）；
  - _SESSION_LAST_MESSAGES 的【总字符】上限（单条快照随上下文增长，
    条数上限挡不住内存 ⇒ 必须有体量维度）；
  - 条数上限（_LOOP_SESSION_STATE / _SESSION_REQUEST_COUNT 此前完全无上限）；
  - sweep 节流（非 force 调用在窗口内不动作）；
  - 值结构不变（快照仍是 list[dict]，计数仍是 int）—— 调用方零改动。

跑法：
    python3 test/unit/test_session_cache.py
或：
    bash test/run_tests.sh --unit
"""
import os
import sys
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import proxy_state as _ps  # noqa: E402
import session_cache  # noqa: E402


def _msgs(n, size=10):
    return [{"role": "user", "content": "x" * size} for _ in range(n)]


class TestSessionCacheTTL(unittest.TestCase):
    def setUp(self):
        self._saved = {
            "ttl": _ps.PROXY_SESSION_CACHE_TTL_S,
            "entries": _ps.PROXY_SESSION_CACHE_MAX_ENTRIES,
            "chars": _ps.PROXY_SESSION_CACHE_MAX_CHARS,
        }
        _ps._SESSION_LAST_MESSAGES.clear()
        _ps._LOOP_SESSION_STATE.clear()
        _ps._SESSION_REQUEST_COUNT.clear()
        session_cache._TOUCH.clear()
        session_cache._COST.clear()
        session_cache._LAST_SWEEP = 0.0

    def tearDown(self):
        _ps.PROXY_SESSION_CACHE_TTL_S = self._saved["ttl"]
        _ps.PROXY_SESSION_CACHE_MAX_ENTRIES = self._saved["entries"]
        _ps.PROXY_SESSION_CACHE_MAX_CHARS = self._saved["chars"]
        _ps._SESSION_LAST_MESSAGES.clear()
        _ps._LOOP_SESSION_STATE.clear()
        _ps._SESSION_REQUEST_COUNT.clear()
        session_cache._TOUCH.clear()
        session_cache._COST.clear()
        session_cache._LAST_SWEEP = 0.0

    def test_ttl_expires_all_three_tables(self):
        _ps.PROXY_SESSION_CACHE_TTL_S = 60
        sid = "sess_ttl"
        session_cache.store_last_messages(sid, _msgs(3))
        session_cache.set_loop_state(sid, {"level": 1, "triggers": 2})
        _ps._SESSION_REQUEST_COUNT[sid] = 5
        session_cache.touch_session_cache(sid)
        self.assertEqual(len(_ps._SESSION_LAST_MESSAGES), 1)

        # 把触达时间推到 TTL 之外
        session_cache._TOUCH[sid] = 1000.0
        dropped = session_cache.sweep_session_caches(now=2000.0, force=True)
        self.assertGreaterEqual(dropped, 1)
        self.assertNotIn(sid, _ps._SESSION_LAST_MESSAGES)
        self.assertNotIn(sid, _ps._LOOP_SESSION_STATE)
        self.assertNotIn(sid, _ps._SESSION_REQUEST_COUNT)
        self.assertNotIn(sid, session_cache._TOUCH)

    def test_fresh_session_survives_sweep(self):
        _ps.PROXY_SESSION_CACHE_TTL_S = 3600
        sid = "sess_fresh"
        session_cache.store_last_messages(sid, _msgs(2))
        session_cache.touch_session_cache(sid)
        session_cache.sweep_session_caches(now=session_cache.time.time(), force=True)
        self.assertIn(sid, _ps._SESSION_LAST_MESSAGES)

    def test_ttl_zero_disables_expiry(self):
        _ps.PROXY_SESSION_CACHE_TTL_S = 0
        sid = "sess_no_ttl"
        session_cache.store_last_messages(sid, _msgs(1))
        session_cache._TOUCH[sid] = 1.0
        session_cache.sweep_session_caches(now=10_000.0, force=True)
        self.assertIn(sid, _ps._SESSION_LAST_MESSAGES)

    def test_sweep_is_throttled_without_force(self):
        _ps.PROXY_SESSION_CACHE_TTL_S = 1
        sid = "sess_throttle"
        session_cache.store_last_messages(sid, _msgs(1))
        session_cache._TOUCH[sid] = 1.0
        # 未 force 且在节流窗口内 → 不动作
        session_cache.sweep_session_caches(now=2.0, force=False)
        self.assertIn(sid, _ps._SESSION_LAST_MESSAGES)


class TestSessionCacheCapacity(unittest.TestCase):
    def setUp(self):
        self._saved = {
            "ttl": _ps.PROXY_SESSION_CACHE_TTL_S,
            "entries": _ps.PROXY_SESSION_CACHE_MAX_ENTRIES,
            "chars": _ps.PROXY_SESSION_CACHE_MAX_CHARS,
        }
        _ps._SESSION_LAST_MESSAGES.clear()
        _ps._LOOP_SESSION_STATE.clear()
        _ps._SESSION_REQUEST_COUNT.clear()
        session_cache._TOUCH.clear()
        session_cache._COST.clear()
        session_cache._LAST_SWEEP = 0.0

    def tearDown(self):
        _ps.PROXY_SESSION_CACHE_TTL_S = self._saved["ttl"]
        _ps.PROXY_SESSION_CACHE_MAX_ENTRIES = self._saved["entries"]
        _ps.PROXY_SESSION_CACHE_MAX_CHARS = self._saved["chars"]
        _ps._SESSION_LAST_MESSAGES.clear()
        _ps._LOOP_SESSION_STATE.clear()
        _ps._SESSION_REQUEST_COUNT.clear()
        session_cache._TOUCH.clear()
        session_cache._COST.clear()
        session_cache._LAST_SWEEP = 0.0

    def test_char_budget_evicts_oldest_snapshots(self):
        # 体量上限远小于单条快照 ⇒ 写第二条就必须把第一条挤掉
        _ps.PROXY_SESSION_CACHE_MAX_CHARS = 1000
        _ps.PROXY_SESSION_CACHE_MAX_ENTRIES = 1000
        session_cache.store_last_messages("old", _msgs(5, size=500))   # ≈2500 chars
        session_cache.store_last_messages("new", _msgs(5, size=500))
        self.assertNotIn("old", _ps._SESSION_LAST_MESSAGES)
        self.assertIn("new", _ps._SESSION_LAST_MESSAGES)

    def test_entry_cap_applies_to_loop_state_and_counter(self):
        _ps.PROXY_SESSION_CACHE_MAX_ENTRIES = 3
        for i in range(6):
            session_cache.set_loop_state(f"loop{i}", {"level": 0, "triggers": i})
            _ps._SESSION_REQUEST_COUNT[f"cnt{i}"] = i
            session_cache.touch_session_cache(f"cnt{i}")
        session_cache.sweep_session_caches(force=True)
        self.assertLessEqual(len(_ps._LOOP_SESSION_STATE), 3)
        self.assertLessEqual(len(_ps._SESSION_REQUEST_COUNT), 3)

    def test_value_shapes_unchanged(self):
        """调用方零改动：快照仍是 list[dict]，循环态仍是 dict，计数仍是 int。"""
        session_cache.store_last_messages("shape", _msgs(2, size=5))
        snap = _ps._SESSION_LAST_MESSAGES["shape"]
        self.assertIsInstance(snap, list)
        self.assertIsInstance(snap[0], dict)
        session_cache.set_loop_state("shape", {"level": 2, "triggers": 3})
        self.assertIsInstance(_ps._LOOP_SESSION_STATE["shape"], dict)
        self.assertEqual(_ps._LOOP_SESSION_STATE["shape"]["level"], 2)
        _ps._SESSION_REQUEST_COUNT["shape"] = 7
        self.assertIsInstance(_ps._SESSION_REQUEST_COUNT["shape"], int)

    def test_no_deadlock_when_caller_holds_state_lock(self):
        """回归（2026-11-04 事故）：proxy_state._state_lock 是**非可重入** Lock。

        本模块的入口可能被"已持锁"的调用方调用（lifecycle 的计数自增块内触达）。
        若内部再阻塞式 acquire ⇒ 同线程自死锁 ⇒ 代理整条管线挂死
        （实测：请求全部超时、引擎收不到任何请求、ctx-case 门 socket 超时）。
        ⇒ 持锁状态下 touch 不得阻塞；锁被占用时 sweep 必须立即返回。
        """
        import threading
        import time

        done = threading.Event()

        def _in_lock():
            with _ps._state_lock:
                session_cache.touch_session_cache("dl_probe")
            done.set()

        th = threading.Thread(target=_in_lock, daemon=True)
        th.start()
        self.assertTrue(done.wait(2.0),
                        "持锁状态下 touch_session_cache 阻塞 ⇒ 非可重入锁自死锁")

        hold = threading.Event()

        def _holder():
            with _ps._state_lock:
                hold.wait(2.0)

        th2 = threading.Thread(target=_holder, daemon=True)
        th2.start()
        time.sleep(0.2)
        t0 = time.time()
        session_cache.sweep_session_caches(force=True)
        elapsed = time.time() - t0
        hold.set()
        th2.join(timeout=2.0)
        self.assertLess(elapsed, 0.5,
                        f"锁被占用时 sweep 阻塞了 {elapsed:.2f}s（应立即返回）")

    def test_stats_report(self):
        session_cache.store_last_messages("stat", _msgs(3, size=100))
        st = session_cache.session_cache_stats()
        self.assertEqual(st["last_messages"], 1)
        self.assertGreater(st["last_messages_chars"], 0)
        self.assertEqual(st["loop_state"], 0)


if __name__ == "__main__":
    unittest.main()
