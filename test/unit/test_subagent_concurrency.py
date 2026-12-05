#!/usr/bin/env python3
"""2026-12-05 多 subagent 并发修复的回归测试。

覆盖六项修复：
  P0-1 会话身份：OpenCode 头解析（主 agent / 子代理各自独立，不再塌缩）
  P0-2 并发闸门与 KAPITSA_SLOTS 对齐（配置层，见 config 测试）
  P1-1 dedup key 带 session 维度（跨会话不再误杀 429）
  P1-2 rebuild_llama_lock 刷新消费副本（动态并发真正生效）
  P2-1 queue_wait_ms 指标（闸门等待与后端耗时分离）
  P2-2 RESCUE 分类感知 thinking（思考耗尽截断不再误判空转）
"""

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import proxy_state as _ps
import session_identity


class TestSessionIdentity(unittest.TestCase):
    """P0-1：会话身份解析。"""

    def test_claude_code_header_has_priority(self):
        key, src = session_identity.resolve_session_key({
            "X-Claude-Code-Session-Id": "cc-01",
            "x-opencode-session-id": "ses_child",
            "x-session-id": "ses_parent",
        })
        self.assertEqual(key, "cc-01")
        self.assertEqual(src, session_identity.SOURCE_HEADER)

    def test_opencode_session_id_is_used(self):
        key, src = session_identity.resolve_session_key({
            "x-opencode-session-id": "ses_dbc6f2e6fffdf3yRTYGVLtFLwN",
        })
        self.assertEqual(key, "ses_dbc6f2e6fffdf3yRTYGVLtFLwN")
        self.assertEqual(src, session_identity.SOURCE_OPENCODE)

    def test_main_agent_and_subagent_get_distinct_keys(self):
        """核心回归：主 agent 与子代理不得塌缩成同一个 key。"""
        main = session_identity.resolve_session_key({
            "x-opencode-session-id": "ses_main",
            "x-session-id": "ses_main",
        })[0]
        sub = session_identity.resolve_session_key({
            "x-opencode-session-id": "ses_sub",
            "x-session-id": "ses_main",
            "x-parent-session-id": "ses_main",
        })[0]
        self.assertNotEqual(main, sub)

    def test_generic_session_id_fallback(self):
        key, src = session_identity.resolve_session_key({"x-session-id": "sess-99"})
        self.assertEqual(key, "sess-99")
        self.assertEqual(src, session_identity.SOURCE_GENERIC)

    def test_header_lookup_is_case_insensitive(self):
        key, src = session_identity.resolve_session_key({"X-OPENCODE-SESSION-ID": "ses_up"})
        self.assertEqual(key, "ses_up")
        self.assertEqual(src, session_identity.SOURCE_OPENCODE)

    def test_no_header_falls_back_to_daily_hash(self):
        """无头回退的**字面值**必须与历史一致（批跑 harness 依赖稳定性）。"""
        headers = {"User-Agent": "opencode/latest/2.4.4/cli"}
        k1, src1 = session_identity.resolve_session_key(headers, ("127.0.0.1", 5555))
        k2, _ = session_identity.resolve_session_key(headers, ("127.0.0.1", 6666))
        self.assertEqual(src1, session_identity.SOURCE_FALLBACK)
        self.assertTrue(k1.startswith("cli_"))
        self.assertEqual(k1, k2)  # 端口不参与 → 同 IP 同 UA 同日合并

    def test_fallback_matches_legacy_md5_formula(self):
        """与修复前的 md5(ip:ua:date) 逐字节一致。"""
        import hashlib
        from datetime import datetime
        headers = {"User-Agent": "probe/1.0"}
        addr = ("10.0.0.7", 1234)
        now = datetime(2026, 12, 5, 9, 30)
        key, _ = session_identity.resolve_session_key(headers, addr, now=now)
        legacy = "cli_" + hashlib.md5(
            f"{addr[0]}:{headers['User-Agent']}:{now.strftime('%Y-%m-%d')}".encode()
        ).hexdigest()[:8]
        self.assertEqual(key, legacy)

    def test_key_length_capped_at_64(self):
        key, _ = session_identity.resolve_session_key(
            {"x-opencode-session-id": "x" * 200})
        self.assertEqual(len(key), session_identity.SESSION_KEY_MAX_LEN)


class TestDedupSessionScoping(unittest.TestCase):
    """P1-1：dedup key 带 session 维度。"""

    def setUp(self):
        _ps._DEDUP_CACHE.clear()

    def tearDown(self):
        _ps._DEDUP_CACHE.clear()

    def test_same_session_duplicate_still_detected(self):
        """同会话重试仍必须被去重（这是 dedup 的本意）。"""
        import loop_detection
        body = '{"messages": [{"role": "user", "content": "hi"}]}'
        self.assertFalse(loop_detection._check_dedup(body, session_id="ses_a"))
        self.assertTrue(loop_detection._check_dedup(body, session_id="ses_a"))

    def test_cross_session_same_body_not_killed(self):
        """核心回归：两个子代理 body 相同不得互相吃 429。"""
        import loop_detection
        body = '{"messages": [{"role": "user", "content": "same task"}]}'
        self.assertFalse(loop_detection._check_dedup(body, session_id="ses_sub_a"))
        self.assertFalse(loop_detection._check_dedup(body, session_id="ses_sub_b"))

    def test_legacy_call_without_session_still_dedups(self):
        """不带 session 的旧调用语义不变（向后兼容）。"""
        import loop_detection
        body = '{"messages": []}'
        self.assertFalse(loop_detection._check_dedup(body))
        self.assertTrue(loop_detection._check_dedup(body))


class TestRebuildLlamaLock(unittest.TestCase):
    """P1-2：并发闸门重建必须刷新所有消费副本。"""

    def test_consumer_copy_is_refreshed(self):
        class _FakeModule:
            _llama_lock = None
            PROXY_MAX_CONCURRENT = 0

        mod = _FakeModule()
        old_max = _ps.PROXY_MAX_CONCURRENT
        old_lock = _ps._llama_lock
        try:
            _ps.register_llama_lock_consumer(mod)
            _ps.rebuild_llama_lock(old_max + 1)
            self.assertIs(mod._llama_lock, _ps._llama_lock)
            self.assertEqual(mod.PROXY_MAX_CONCURRENT, _ps.PROXY_MAX_CONCURRENT)
            self.assertEqual(_ps.PROXY_MAX_CONCURRENT, old_max + 1)
        finally:
            _ps._llama_lock = old_lock
            _ps.PROXY_MAX_CONCURRENT = old_max
            if mod in _ps._LLAMA_LOCK_CONSUMERS:
                _ps._LLAMA_LOCK_CONSUMERS.remove(mod)

    def test_extra_target_is_refreshed(self):
        class _Extra:
            _llama_lock = None

        ex = _Extra()
        old_max = _ps.PROXY_MAX_CONCURRENT
        old_lock = _ps._llama_lock
        try:
            _ps.rebuild_llama_lock(old_max + 1, extra_targets=[ex])
            self.assertIs(ex._llama_lock, _ps._llama_lock)
        finally:
            _ps._llama_lock = old_lock
            _ps.PROXY_MAX_CONCURRENT = old_max

    def test_invalid_value_is_rejected(self):
        old_lock = _ps._llama_lock
        _ps.rebuild_llama_lock(0)
        _ps.rebuild_llama_lock(-1)
        _ps.rebuild_llama_lock("not-an-int")
        self.assertIs(_ps._llama_lock, old_lock)

    def test_rebuild_is_idempotent_for_same_size(self):
        """同尺寸重建不应改变闸门对象（避免无谓的并发中断）。"""
        old_lock = _ps._llama_lock
        _ps.rebuild_llama_lock(_ps.PROXY_MAX_CONCURRENT)
        self.assertIs(_ps._llama_lock, old_lock)


class TestRescueThinkingAware(unittest.TestCase):
    """P2-2：RESCUE 分类感知 thinking。"""

    def setUp(self):
        from anthropic_proxy import _classify_rescue_response
        self.cls = _classify_rescue_response

    def test_empty_text_without_thinking_is_idle(self):
        self.assertEqual(self.cls("", False), "idle")
        self.assertEqual(self.cls("  \n ", False), "idle")
        self.assertEqual(self.cls(".", False), "idle")

    def test_empty_text_with_thinking_is_not_idle(self):
        """思考耗尽被截断 ≠ 空转 → 不重派（避免闸门持有时间翻倍）。"""
        self.assertIsNone(self.cls("", False, thinking_chars=1200))
        self.assertIsNone(self.cls("", False, thinking_chars=1))

    def test_idle_phrase_still_detected_with_thinking(self):
        """模板空转短语是固定签名，有思考也要拦。"""
        self.assertEqual(
            self.cls("No response requested.", False, thinking_chars=500), "idle")

    def test_tool_use_response_not_classified(self):
        self.assertIsNone(self.cls("", True, thinking_chars=100))

    def test_normal_text_not_classified(self):
        self.assertIsNone(self.cls("已完成修复，详见下述改动。", False))

    def test_raw_xml_still_detected(self):
        self.assertEqual(
            self.cls("</tool_call>", False), "raw_xml")


class TestQueueWaitMetric(unittest.TestCase):
    """P2-1：闸门等待时长必须与后端耗时分离计量。"""

    def _make_dispatcher(self):
        from pipeline import BackendDispatcher
        return BackendDispatcher(llama_lock=threading.Semaphore(1),
                                 cloud_lock=threading.Semaphore(1),
                                 handler=None)

    def test_gate_records_wait_time(self):
        d = self._make_dispatcher()
        lock = threading.Semaphore(1)
        lock.acquire()          # 占住闸门 → 下一个必须等
        holder = []

        def _holder():
            time.sleep(0.25)
            lock.release()
            holder.append(True)

        t = threading.Thread(target=_holder)
        t.start()
        t0 = time.monotonic()
        with d._gate(lock):
            elapsed_ms = (time.monotonic() - t0) * 1000
        t.join()
        self.assertGreater(elapsed_ms, 150)
        self.assertGreater(d._queue_wait_ms, 150)

    def test_gate_releases_on_exception(self):
        d = self._make_dispatcher()
        lock = threading.Semaphore(1)
        with self.assertRaises(ValueError):
            with d._gate(lock):
                raise ValueError("boom")
        # 闸门必须已释放
        self.assertTrue(lock.acquire(blocking=False))
        lock.release()

    def test_metrics_include_queue_wait_ms(self):
        d = self._make_dispatcher()
        d._queue_wait_ms = 1234.5
        metrics = d.output_metrics(_FakeCtx())
        self.assertIn("queue_wait_ms", metrics)
        self.assertEqual(metrics["queue_wait_ms"], 1234.5)


class _FakeCtx:
    """最小 PipelineContext 替身（output_metrics 只读这几个字段）。"""

    total_chars = 100
    client_type = "test"
    session_id = "ses_test"
    is_stream = True


if __name__ == "__main__":
    unittest.main(verbosity=2)
