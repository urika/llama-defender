"""Unit tests for individual PipelineStage classes.

Each stage is tested in isolation by constructing a PipelineContext with
known inputs, running the stage, and asserting on the output context fields.
Existing functions (lifecycle.py, loop_detection.py, etc.) are called
through the stages — their own unit tests already cover edge cases.
"""
import io
import json
import os
import sys
import threading
import unittest
import urllib.error
from contextlib import ExitStack
from unittest.mock import patch, MagicMock

import proxy_state as _ps
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from test.lib import state_fixture
from pipeline import (
    PipelineContext,
    _parse_quota_reset_epoch,
    _fetch_kimi_usage_reset,
    RequestParser,
    LifecycleClassifier,
    DynamicMaxTokens,
    ErrorTranslator,
    BlockerDetector,
    SystemNormalizer,
    CacheAligner,
    ContentCompressor,
    _char_bucket,
    ToolLoopDetector,
    TextLoopDetector,
    SessionLoopState,
    LoopIntervention,
    FnfEscalationStage,
    RereadDetector,
    DateNormalizer,
    ContextTruncator,
    HighDropRatioNotice,
    MessageHashDebug,
    OOMSafetyFIFO,
    PrefixRatioComputer,
    ToolPairingRepair,
    FormatConverter,
    BackendDispatcher,
    MemoryInjectStage,
    HandoffInjectStage,
    _reformat_effort_for_reroute,
)


# ===========================================================================
# RequestParser — stage 0
# ===========================================================================

class TestRequestParser(unittest.TestCase):
    def setUp(self):
        self.body = {
            "model": "claude-sonnet-4-6",
            "stream": True,
            "max_tokens": 8192,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
            ],
            "tools": [
                {"name": "Read", "description": "Read files"},
                {"name": "Bash", "description": "Run commands"},
            ],
        }
        _ps._log_ctx.session_id = "sess_test_123"
        # DEF-309: session_key 优先级高于 session_id——清掉同线程先前
        # handler 级测试在线程本地里的残留,保证用例确定性
        _ps._log_ctx.session_key = None

    def test_extracts_basic_fields(self):
        ctx = RequestParser().process(PipelineContext(body=self.body))
        self.assertEqual(ctx.model, "claude-sonnet-4-6")
        self.assertTrue(ctx.is_stream)
        self.assertEqual(ctx.max_tokens_orig, 8192)

    def test_extracts_tools_list(self):
        ctx = RequestParser().process(PipelineContext(body=self.body))
        self.assertEqual(ctx.tools_list, ["Read", "Bash"])
        self.assertEqual(ctx.raw_tools_orig, self.body["tools"])

    def test_extracts_client_timeout_from_header(self):
        body = dict(self.body, _x_client_timeout_s="300")
        ctx = RequestParser().process(PipelineContext(body=body))
        self.assertEqual(ctx.client_timeout_s, 300.0)

    def test_client_timeout_defaults_zero(self):
        ctx = RequestParser().process(PipelineContext(body=self.body))
        self.assertEqual(ctx.client_timeout_s, 0.0)

    def test_client_timeout_bad_value_ignored(self):
        body = dict(self.body, _x_client_timeout_s="abc")
        ctx = RequestParser().process(PipelineContext(body=body))
        self.assertEqual(ctx.client_timeout_s, 0.0)

    def test_extracts_session_id(self):
        ctx = RequestParser().process(PipelineContext(body=self.body))
        self.assertEqual(ctx.session_id, "sess_test_123")

    def test_computes_total_chars(self):
        ctx = RequestParser().process(PipelineContext(body=self.body))
        self.assertGreater(ctx.total_chars, 0)

    def test_initializes_messages(self):
        ctx = RequestParser().process(PipelineContext(body=self.body))
        self.assertEqual(len(ctx.messages), 2)

    def test_no_tools(self):
        body = {"model": "x", "messages": [], "stream": False}
        ctx = RequestParser().process(PipelineContext(body=body))
        self.assertEqual(ctx.tools_list, [])
        self.assertFalse(ctx.is_stream)

    def test_defaults(self):
        ctx = RequestParser().process(PipelineContext(body={"messages": []}))
        self.assertEqual(ctx.model, "unknown")
        self.assertEqual(ctx.max_tokens_orig, 4096)
        self.assertFalse(ctx.is_stream)

    def test_output_metrics(self):
        ctx = RequestParser().process(PipelineContext(body=self.body))
        metrics = RequestParser().output_metrics(ctx)
        self.assertEqual(metrics["msg_count"], 2)
        self.assertEqual(metrics["tool_count"], 2)
        self.assertGreater(metrics["input_chars"], 0)
        self.assertEqual(metrics["is_stream"], 1)


# ===========================================================================
# LifecycleClassifier — stage 1
# ===========================================================================

class TestLifecycleClassifier(unittest.TestCase):
    def setUp(self):
        _ps._SESSION_REQUEST_COUNT.clear()

    def test_classifies_small_context_as_init(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages, session_id="s1")
        ctx = LifecycleClassifier().process(ctx)
        self.assertIsNotNone(ctx.stage_config)
        self.assertIn("stage", ctx.stage_config)
        self.assertIn("frozen_head", ctx.stage_config)
        self.assertIn("thinking_keep", ctx.stage_config)

    def test_increments_session_request_count(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages, session_id="s2")
        LifecycleClassifier().process(ctx)
        self.assertIn("s2", _ps._SESSION_REQUEST_COUNT)

    def test_output_metrics(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages, session_id="s3")
        ctx = LifecycleClassifier().process(ctx)
        with patch.object(_ps, "PROXY_METRICS_ENABLED", True):
            metrics = LifecycleClassifier().output_metrics(ctx)
        self.assertIsNotNone(metrics)
        self.assertIn("stage", metrics)


# ===========================================================================
# DynamicMaxTokens — stage 2
# ===========================================================================

class TestDynamicMaxTokens(unittest.TestCase):
    def setUp(self):
        self.stage = DynamicMaxTokens()
        self.stage_config = {"stage": "growth", "total_chars": 50000}

    @patch.object(_ps, "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", True)
    def test_should_run_when_enabled(self):
        self.assertTrue(self.stage.should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", False)
    @patch.object(_ps, "PROXY_MAX_TOKENS_OVERRIDE", 0)
    def test_should_not_run_when_disabled_and_no_override(self):
        self.assertFalse(self.stage.should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", False)
    @patch.object(_ps, "PROXY_MAX_TOKENS_OVERRIDE", 4096)
    def test_should_run_when_override_present(self):
        self.assertTrue(self.stage.should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_MAX_TOKENS_OVERRIDE", 100)
    def test_hard_override_applied(self):
        ctx = PipelineContext(
            body={"max_tokens": 8192},
            max_tokens_orig=8192,
            stage_config=self.stage_config,
        )
        with patch.object(_ps, "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", False):
            ctx = self.stage.process(ctx)
        self.assertEqual(ctx.body["max_tokens"], 100)

    def test_override_never_raises_above_dynamic_cap(self):
        """OVERRIDE is a ceiling, not a floor: after the dynamic cap tightens
        max_tokens, a large OVERRIDE must NOT pull it back up."""
        ctx = PipelineContext(
            body={"max_tokens": 16384},
            max_tokens_orig=16384,
            stage_config={"stage": "saturation"},
        )
        with patch.object(_ps, "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", True), \
             patch.object(_ps, "PROXY_DYNAMIC_MAX_TOKENS_SATURATION", 4096), \
             patch.object(_ps, "PROXY_MAX_TOKENS_OVERRIDE", 32768), \
             patch("pipeline._import_admin_server") as mock_admin:
            mock_admin.return_value._get_system_memory.return_value = {
                "available_gb": 40, "total_gb": 48}
            ctx = self.stage.process(ctx)
        self.assertEqual(ctx.body["max_tokens"], 4096)
        self.assertEqual(ctx.max_tokens_curr, 4096)


# ===========================================================================
# ErrorTranslator — stage 3
# ===========================================================================

class TestErrorTranslator(unittest.TestCase):
    def test_translates_wasted_call_error(self):
        messages = [{
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1",
                         "content": "Wasted call: file has not changed since last read"}]
        }]
        ctx = PipelineContext(messages=messages)
        ctx = ErrorTranslator().process(ctx)
        self.assertIsNotNone(ctx.error_count)
        self.assertGreater(ctx.error_count.get("wasted", 0), 0)

    def test_no_error_count_zero(self):
        messages = [{"role": "user", "content": [{"type": "text", "text": "ok"}]}]
        ctx = PipelineContext(messages=messages)
        ctx = ErrorTranslator().process(ctx)
        total = sum(ctx.error_count.values())
        self.assertEqual(total, 0)

    def test_output_metrics_with_errors(self):
        messages = [{
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1",
                         "content": "Wasted call: file has not changed since last read"}]
        }]
        ctx = PipelineContext(messages=messages)
        ctx = ErrorTranslator().process(ctx)
        metrics = ErrorTranslator().output_metrics(ctx)
        self.assertIsNotNone(metrics)
        self.assertGreater(metrics["count"], 0)

    def test_output_metrics_without_errors(self):
        messages = [{"role": "user", "content": [{"type": "text", "text": "ok"}]}]
        ctx = PipelineContext(messages=messages)
        ctx = ErrorTranslator().process(ctx)
        metrics = ErrorTranslator().output_metrics(ctx)
        # error_count is always a dict (keys: wasted, file_not_found, input_validation)
        self.assertIsNotNone(metrics)
        self.assertEqual(metrics["count"], 0)


# ===========================================================================
# BlockerDetector — stage 4
# ===========================================================================

class TestBlockerDetector(unittest.TestCase):
    def setUp(self):
        self.stage = BlockerDetector()

    @patch.object(_ps, "PROXY_BLOCKER_ENABLED", True)
    def test_should_run_when_enabled(self):
        self.assertTrue(self.stage.should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_BLOCKER_ENABLED", False)
    def test_should_not_run_when_disabled(self):
        self.assertFalse(self.stage.should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_BLOCKER_ENABLED", True)
    def test_no_blocker_on_normal_messages(self):
        messages = [{"role": "assistant", "content": [{"type": "text", "text": "ok"}]}]
        ctx = PipelineContext(messages=messages)
        ctx = self.stage.process(ctx)
        self.assertIsNotNone(ctx.blocker_info)
        self.assertFalse(ctx.blocker_info.get("triggered", False))

    @patch.object(_ps, "PROXY_BLOCKER_ENABLED", True)
    def test_detects_blocker_on_two_consecutive_same_errors(self):
        # Blocker detection runs AFTER error translation.  The error-translation
        # pass rewrites "File does not exist" → a Chinese system message, and
        # _detect_blocker_pattern checks markers in the *translated* content.
        # Simulate that by using the translated form directly.
        translated = "[System: 文件不存在。请先用 Bash ls 或 find 命令确认项目结构，然后使用正确的文件路径。]"
        messages = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "id": "t1", "input": {"file_path": "/f"}}
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": translated}
            ]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "id": "t2", "input": {"file_path": "/f"}}
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t2", "content": translated}
            ]},
        ]
        ctx = PipelineContext(messages=messages)
        ctx = self.stage.process(ctx)
        self.assertTrue(ctx.blocker_info.get("triggered"))
        self.assertTrue(any("BLOCKER" in str(m) for m in ctx.messages))


# ===========================================================================
# SystemNormalizer — stage 5
# ===========================================================================

class TestSystemNormalizer(unittest.TestCase):
    def test_converts_second_system_to_user(self):
        messages = [
            {"role": "system", "content": [{"type": "text", "text": "You are a helpful assistant"}]},
            {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            {"role": "system", "content": [{"type": "text", "text": "system reminder"}]},
        ]
        ctx = PipelineContext(messages=messages)
        ctx = SystemNormalizer().process(ctx)
        roles = [m["role"] for m in ctx.messages]
        self.assertEqual(roles[0], "system")
        self.assertEqual(roles[2], "user")


# ===========================================================================
# CacheAligner — stage 6
# ===========================================================================

class TestCacheAligner(unittest.TestCase):
    @patch.object(_ps, "PROXY_CACHE_ALIGN_ENABLED", True)
    @patch.object(_ps, "PROXY_CACHE_ALIGN_HEAD", 2)
    def test_splits_messages_at_align_head(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ]
        ctx = PipelineContext(messages=messages)
        ctx = CacheAligner().process(ctx)
        self.assertEqual(len(ctx._cache_prefix), 2)
        self.assertEqual(len(ctx._cache_dynamic), 2)
        self.assertEqual(ctx.messages, ctx._cache_dynamic)

    @patch.object(_ps, "PROXY_CACHE_ALIGN_ENABLED", False)
    def test_no_split_when_disabled(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages)
        ctx = CacheAligner().process(ctx)
        self.assertEqual(ctx._cache_prefix, [])
        self.assertEqual(ctx._cache_dynamic, messages)


# ===========================================================================
# ContentCompressor — stage 7
# ===========================================================================

class TestContentCompressor(unittest.TestCase):
    def test_reassembles_prefix_and_dynamic(self):
        prefix = [{"role": "system", "content": "sys"}]
        dynamic = [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        ]
        ctx = PipelineContext(
            messages=dynamic,
            _cache_prefix=prefix,
            _cache_dynamic=dynamic,
            stage_config={"stage": "init", "frozen_head": 0, "clear_zone_pct": None,
                          "thinking_keep": 0, "truncate_rounds": None, "oom_safety": False},
            tools_list=["Read"],
        )
        ctx = ContentCompressor().process(ctx)
        self.assertEqual(ctx.messages[0], prefix[0])

    def test_output_metrics(self):
        prefix = []
        dynamic = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
        ctx = PipelineContext(
            messages=dynamic, _cache_prefix=prefix, _cache_dynamic=dynamic,
            stage_config={"stage": "init", "frozen_head": 0, "clear_zone_pct": None,
                          "thinking_keep": 0, "truncate_rounds": None, "oom_safety": False},
        )
        ctx = ContentCompressor().process(ctx)
        with patch.object(_ps, "PROXY_METRICS_ENABLED", True):
            metrics = ContentCompressor().output_metrics(ctx)
        self.assertIsNotNone(metrics)
        self.assertIn("compression", metrics)
        comp = metrics["compression"]
        self.assertIn("strategy", comp)
        self.assertIn("ratio", comp)
        self.assertIn("dropped", comp)


# ===========================================================================
# ToolLoopDetector — stage 8
# ===========================================================================

class TestToolLoopDetector(unittest.TestCase):
    def test_no_loop_on_single_call(self):
        messages = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "id": "t1",
                 "input": {"file_path": "/f"}}
            ]}
        ]
        ctx = PipelineContext(messages=messages)
        ctx = ToolLoopDetector().process(ctx)
        self.assertLess(ctx.max_run, 2)

    def test_detects_repeated_tool_call(self):
        messages = []
        for i in range(5):
            messages.append({"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "id": f"t{i}",
                 "input": {"file_path": "/same_file"}}
            ]})
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "content": "content"}
            ]})
        ctx = PipelineContext(messages=messages)
        ctx = ToolLoopDetector().process(ctx)
        self.assertGreaterEqual(ctx.max_run, 5)
        self.assertTrue(any(k.startswith("Read:") for k in ctx.consecutive))

    def test_write_edit_uses_file_key(self):
        messages = []
        for i in range(3):
            messages.append({"role": "assistant", "content": [
                {"type": "tool_use", "name": "Write", "id": f"t{i}",
                 "input": {"file_path": "/same", "content": f"v{i}"}}
            ]})
        ctx = PipelineContext(messages=messages)
        ctx = ToolLoopDetector().process(ctx)
        self.assertGreaterEqual(ctx.max_run, 3)


# ===========================================================================
# TextLoopDetector — stage 9
# ===========================================================================

class TestTextLoopDetector(unittest.TestCase):
    @patch.object(_ps, "PROXY_TEXT_LOOP_ENABLED", True)
    def test_merges_with_tool_loop_max(self):
        messages = [{"role": "assistant", "content": [{"type": "text", "text": "unique text"}]}]
        ctx = PipelineContext(messages=messages, max_run=5)
        ctx = TextLoopDetector().process(ctx)
        self.assertEqual(ctx.max_run, 5)

    @patch.object(_ps, "PROXY_TEXT_LOOP_ENABLED", False)
    def test_skips_when_disabled(self):
        self.assertFalse(TextLoopDetector().should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_TEXT_LOOP_ENABLED", True)
    def test_sets_text_loop_fields(self):
        messages = [{"role": "assistant", "content": [{"type": "text", "text": "a"}]}]
        ctx = PipelineContext(messages=messages)
        ctx = TextLoopDetector().process(ctx)
        self.assertIsInstance(ctx.is_text_loop, bool)
        self.assertIsInstance(ctx.text_loop_run, int)


# ===========================================================================
# SessionLoopState — stage 10
# ===========================================================================

class TestSessionLoopState(unittest.TestCase):
    def setUp(self):
        _ps._LOOP_SESSION_STATE.clear()

    def tearDown(self):
        _ps._LOOP_SESSION_STATE.clear()

    def test_no_injection_when_no_prior_loop(self):
        ctx = PipelineContext(messages=[], session_id="s_noloop", max_run=1)
        ctx = SessionLoopState().process(ctx)
        self.assertEqual(len(ctx.messages), 0)

    def test_injects_warning_when_prior_level2(self):
        _ps._LOOP_SESSION_STATE["s_wasloop"] = {"level": 2, "triggers": 3}
        ctx = PipelineContext(messages=[], session_id="s_wasloop", max_run=1)
        ctx = SessionLoopState().process(ctx)
        self.assertGreater(len(ctx.messages), 0)
        self.assertIn("previously looping", str(ctx.messages[0]))


# ===========================================================================
# LoopIntervention — stage 11
# ===========================================================================

class TestLoopIntervention(unittest.TestCase):
    def setUp(self):
        _ps._LOOP_SESSION_STATE.clear()

    def tearDown(self):
        _ps._LOOP_SESSION_STATE.clear()

    def test_no_intervention_below_threshold(self):
        ctx = PipelineContext(messages=[{"role": "user", "content": "hi"}], max_run=1,
                            consecutive={}, is_text_loop=False, text_loop_run=0)
        ctx = LoopIntervention().process(ctx)
        self.assertEqual(ctx.loop_level, 0)
        self.assertIsNone(ctx.loop_tool_name)

    @patch.object(_ps, "PROXY_LOOP_THRESHOLD", 3)
    def test_level1_hint_injected(self):
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "hi"}],
            body={"tools": []},
            max_run=4,
            consecutive={"Read:file=/f": 4},
            is_text_loop=False, text_loop_run=0, session_id="s1",
        )
        ctx = LoopIntervention().process(ctx)
        self.assertGreaterEqual(ctx.loop_level, 1)

    @patch.object(_ps, "PROXY_LOOP_THRESHOLD", 3)
    @patch.object(_ps, "PROXY_LOOP_LEVEL2", 6)
    def test_level2_tool_removed(self):
        tools = [{"name": "Read"}, {"name": "Bash"}]
        body = {"tools": tools}
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "hi"}],
            body=body, max_run=6,
            consecutive={"Read:file=/f": 6},
            is_text_loop=False, text_loop_run=0, session_id="s2",
        )
        ctx = LoopIntervention().process(ctx)
        self.assertGreaterEqual(ctx.loop_level, 2)
        self.assertLess(len(ctx.body.get("tools", [])), len(tools))

    @patch.object(_ps, "PROXY_LOOP_THRESHOLD", 3)
    @patch.object(_ps, "PROXY_LOOP_LEVEL2", 6)
    @patch.object(_ps, "PROXY_LOOP_LEVEL3", 9)
    def test_level3_all_tools_stripped(self):
        tools = [{"name": "Read"}, {"name": "Bash"}]
        body = {"tools": tools}
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "hi"}],
            body=body, max_run=9,
            consecutive={"Read:file=/f": 9},
            is_text_loop=False, text_loop_run=0, session_id="s3",
        )
        ctx = LoopIntervention().process(ctx)
        self.assertEqual(ctx.loop_level, 3)
        self.assertEqual(ctx.body.get("tools"), [])

    def test_output_metrics_always_returned(self):
        ctx = PipelineContext(messages=[], max_run=1)
        ctx = LoopIntervention().process(ctx)
        metrics = LoopIntervention().output_metrics(ctx)
        self.assertIsNotNone(metrics)
        self.assertIn("max_run", metrics)
        self.assertIn("level", metrics)


# ===========================================================================
# FnfEscalationStage — stage 11.4（F4-b 饱和升级动作；fnf-f4-design §二）
# ===========================================================================

class TestFnfEscalationStage(unittest.TestCase):
    def setUp(self):
        import loop_detection as ld
        import tool_filter as tf
        self._ld = ld
        self._tf = tf
        ld._LOOP_ESCALATED.clear()
        ld._LOOP_STICKY.clear()
        tf._FNF_SEEN.clear()
        tf._TEST_STATUS.clear()
        _ps._INJECT_BUDGET_STATE.clear()

    def tearDown(self):
        self._ld._LOOP_ESCALATED.clear()
        self._ld._LOOP_STICKY.clear()
        self._tf._FNF_SEEN.clear()
        self._tf._TEST_STATUS.clear()
        _ps._INJECT_BUDGET_STATE.clear()

    def _ctx(self, session_id="s1", error_count=None, tools=None, loop_level=0):
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "hi"}],
            body={"tools": tools if tools is not None else [{"name": "Read"}, {"name": "Bash"}]},
            session_id=session_id,
            error_count=error_count,
        )
        ctx.loop_level = loop_level
        return ctx

    def test_flag_off_zero_change(self):
        """旗标缺省关 ⇒ 零改动（消息/工具/标记都不变）。"""
        self._tf._FNF_SEEN[("s1", "")] = {"/a/b.py": 9}
        self._ld._LOOP_ESCALATED[("s1", "Read")] = 99
        ctx = self._ctx(session_id="s1", error_count={"file_not_found": 3})
        n_msgs = len(ctx.messages)
        ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(len(ctx.messages), n_msgs)
        self.assertEqual([t["name"] for t in ctx.body["tools"]], ["Read", "Bash"])
        self.assertFalse(hasattr(ctx, "fnf_escalation"))
        self.assertIsNone(FnfEscalationStage().output_metrics(ctx))

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    @patch.object(_ps, "PROXY_FNF_E1_PATH_THRESHOLD", 5)
    def test_e1_injects_verification_first(self):
        """E1：路径账本≥5 且本轮确有新 fnf 失败（fnf_new）⇒ 注入强制验证前置。"""
        self._tf._FNF_SEEN[("s1", "")] = {"/a/b.py": 5}
        ctx = self._ctx(session_id="s1", error_count={"fnf_new": 1})
        n_msgs = len(ctx.messages)
        ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(len(ctx.messages), n_msgs + 1)
        self.assertEqual(ctx.fnf_escalation, "e1")
        text = ctx.messages[-1]["content"][0]["text"]
        self.assertIn("禁止任何文件修改", text)
        self.assertIn("/a/b.py", text)
        m = FnfEscalationStage().output_metrics(ctx)
        self.assertTrue(m["e1"])
        self.assertFalse(m["e3"])
        self.assertEqual(m["max_path_count"], 5)

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    @patch.object(_ps, "PROXY_FNF_E1_PATH_THRESHOLD", 5)
    def test_e1_liveness_gate_no_fresh_fnf(self):
        """E1 活性闸：仅历史块重放（file_not_found>0 而 fnf_new 缺席）⇒ 不注入。

        客户端全量重发历史 ⇒ file_not_found 每请求重计历史块、恒 >0；
        活性闸必须只认 fnf_new（tuid 幂等的本轮首现失败块），否则已离开
        循环的会话会被账本计数漂移误触发。"""
        self._tf._FNF_SEEN[("s1", "")] = {"/a/b.py": 5}
        ctx = self._ctx(session_id="s1", error_count={"file_not_found": 3})
        n_msgs = len(ctx.messages)
        ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(len(ctx.messages), n_msgs)
        self.assertFalse(hasattr(ctx, "fnf_escalation"))

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    @patch.object(_ps, "PROXY_FNF_E1_PATH_THRESHOLD", 5)
    def test_e1_liveness_gate_zero_count(self):
        """E1 活性闸：fnf_new=0（即便 file_not_found>0）⇒ 不注入。"""
        self._tf._FNF_SEEN[("s1", "")] = {"/a/b.py": 5}
        ctx = self._ctx(session_id="s1", error_count={"fnf_new": 0, "file_not_found": 2})
        n_msgs = len(ctx.messages)
        ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(len(ctx.messages), n_msgs)

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    @patch.object(_ps, "PROXY_FNF_E3_SESSION_THRESHOLD", 16)
    def test_e3_hard_breaker_strips_tools_and_reports(self):
        """E3：会话干预账本达 16 ⇒ 全摘工具＋尾部账本报告（E3 优先于 E1）。"""
        self._ld._LOOP_ESCALATED[("sE3", "Read")] = 10
        self._ld._LOOP_ESCALATED[("sE3", "Bash")] = 6
        self._tf._FNF_SEEN[("sE3", "")] = {"/a/b.py": 5}
        ctx = self._ctx(session_id="sE3", error_count={"file_not_found": 1})
        n_msgs = len(ctx.messages)
        ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(ctx.body["tools"], [])
        self.assertEqual(len(ctx.messages), n_msgs + 1)
        self.assertEqual(ctx.fnf_escalation, "e3")
        text = ctx.messages[-1]["content"][0]["text"]
        self.assertIn("循环账本报告", text)
        self.assertIn("已试路径", text)
        m = FnfEscalationStage().output_metrics(ctx)
        self.assertTrue(m["e3"])
        self.assertEqual(m["session_total"], 16)

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    @patch.object(_ps, "PROXY_FNF_E3_SESSION_THRESHOLD", 16)
    def test_e3_skips_restrip_when_already_l3(self):
        """E3：本轮 L3 已全摘（loop_level≥3）⇒ 不重复摘，仅追加报告。"""
        self._ld._LOOP_ESCALATED[("sE3", "Read")] = 16
        tools = [{"name": "Read"}]
        ctx = self._ctx(session_id="sE3", tools=tools, loop_level=3)
        ctx.body["tools"] = []
        n_msgs = len(ctx.messages)
        ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(ctx.body["tools"], [])
        self.assertEqual(len(ctx.messages), n_msgs + 1)
        self.assertEqual(ctx.fnf_escalation, "e3")

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    def test_no_session_id_noop(self):
        """无 session_id ⇒ 原样返回。"""
        ctx = self._ctx(session_id="")
        n_msgs = len(ctx.messages)
        ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(len(ctx.messages), n_msgs)

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    @patch.object(_ps, "PROXY_FNF_E3_SESSION_THRESHOLD", 16)
    def test_e3_bypasses_inject_budget(self):
        """E3 刻意不受注入预算门约束（2026-11-01 review 修）。

        预算 `PROXY_LOOP_INJECT_BUDGET` 是「别对会话话太多」的软约束；若把硬
        断路也放进这道门，一旦预算 < E3 阈值，软约束就会系统性废掉最后安全阀
        ——最需要断路的会话反而收不到断路。此例把预算设成 1 并预先耗尽。
        """
        self._ld._LOOP_ESCALATED[("sE3b", "Read")] = 16
        ctx = self._ctx(session_id="sE3b")
        with patch.object(_ps, "PROXY_LOOP_INJECT_BUDGET", 1):
            _ps._INJECT_BUDGET_STATE["sE3b"] = 5   # 预算早已耗尽
            n_msgs = len(ctx.messages)
            ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(ctx.body["tools"], [])            # 硬断路仍然生效
        self.assertEqual(len(ctx.messages), n_msgs + 1)    # 报告仍然追加
        self.assertEqual(ctx.fnf_escalation, "e3")

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    @patch.object(_ps, "PROXY_FNF_E1_PATH_THRESHOLD", 5)
    def test_e1_still_respects_inject_budget(self):
        """E1（只是又一次劝说）保留预算门：预算耗尽 ⇒ 不注入。"""
        self._tf._FNF_SEEN[("sE1b", "")] = {"/a/b.py": 5}
        ctx = self._ctx(session_id="sE1b", error_count={"fnf_new": 1})
        with patch.object(_ps, "PROXY_LOOP_INJECT_BUDGET", 1):
            _ps._INJECT_BUDGET_STATE["sE1b"] = 5
            n_msgs = len(ctx.messages)
            ctx = FnfEscalationStage().process(ctx)
        self.assertEqual(len(ctx.messages), n_msgs)
        self.assertFalse(hasattr(ctx, "fnf_escalation"))

    @patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", True)
    def test_output_metrics_degrades_on_import_failure(self):
        """output_metrics 是旁路：读数异常必须降级为空指标，绝不抛出。"""
        ctx = self._ctx(session_id="sM")
        ctx.fnf_escalation = "e1"
        import sys as _sys
        _pl = _sys.modules["pipeline"]
        with patch.object(_pl, "_import_loop_detection",
                          side_effect=RuntimeError("boom")):
            m = FnfEscalationStage().output_metrics(ctx)
        self.assertTrue(m["e1"])
        self.assertFalse(m["e3"])
        self.assertEqual(m["metrics_error"], "RuntimeError")


# ===========================================================================
# RereadDetector — stage 12
# ===========================================================================

class TestRereadDetector(unittest.TestCase):
    def test_no_detection_without_cleared_files(self):
        ctx = PipelineContext(messages=[], cleared_files=[])
        ctx = RereadDetector().process(ctx)
        self.assertEqual(ctx.re_read_info["count"], 0)

    def test_detects_read_on_cleared_file(self):
        cleared = ["/tmp/old_file.txt"]
        messages = [{
            "role": "assistant",
            "content": [{"type": "tool_use", "name": "Read", "id": "t1",
                         "input": {"file_path": "/tmp/old_file.txt"}}]
        }]
        ctx = PipelineContext(messages=messages, cleared_files=cleared)
        ctx = RereadDetector().process(ctx)
        self.assertGreater(ctx.re_read_info["count"], 0)
        self.assertTrue(any("HARD BLOCK" in str(m) for m in ctx.messages))

    def test_no_detection_on_different_file(self):
        cleared = ["/tmp/old_file.txt"]
        messages = [{
            "role": "assistant",
            "content": [{"type": "tool_use", "name": "Read", "id": "t1",
                         "input": {"file_path": "/tmp/other.txt"}}]
        }]
        ctx = PipelineContext(messages=messages, cleared_files=cleared)
        ctx = RereadDetector().process(ctx)
        self.assertEqual(ctx.re_read_info["count"], 0)

    def test_no_detection_on_non_read_tool(self):
        cleared = ["/tmp/old_file.txt"]
        messages = [{
            "role": "assistant",
            "content": [{"type": "tool_use", "name": "Bash", "id": "t1",
                         "input": {"command": "cat /tmp/old_file.txt"}}]
        }]
        ctx = PipelineContext(messages=messages, cleared_files=cleared)
        ctx = RereadDetector().process(ctx)
        self.assertEqual(ctx.re_read_info["count"], 0)


# ===========================================================================
# DateNormalizer — stage 13
# ===========================================================================

class TestDateNormalizer(unittest.TestCase):
    def test_normalizes_date_in_list_content(self):
        messages = [{
            "role": "user",
            "content": [{"type": "text", "text": "Today's date is 2026/06/21. Do something."}]
        }]
        ctx = PipelineContext(messages=messages)
        ctx = DateNormalizer().process(ctx)
        text = ctx.messages[0]["content"][0]["text"]
        self.assertIn("DATE_PLACEHOLDER", text)
        self.assertNotIn("2026/06/21", text)

    def test_normalizes_date_in_string_content(self):
        messages = [{
            "role": "user",
            "content": "Today's date is 2026/01/15. Hello."
        }]
        ctx = PipelineContext(messages=messages)
        ctx = DateNormalizer().process(ctx)
        self.assertIn("DATE_PLACEHOLDER", ctx.messages[0]["content"])

    def test_no_change_when_no_date(self):
        messages = [{"role": "user", "content": [{"type": "text", "text": "Hello world."}]}]
        ctx = PipelineContext(messages=messages)
        ctx = DateNormalizer().process(ctx)
        self.assertEqual(ctx.messages[0]["content"][0]["text"], "Hello world.")

    def test_skips_non_user_first_message(self):
        messages = [{"role": "system", "content": "Today's date is 2026/06/21."}]
        ctx = PipelineContext(messages=messages)
        result = DateNormalizer().process(ctx)
        self.assertIn("2026/06/21", str(result.messages[0]))


# ===========================================================================
# ContextTruncator — stage 14
# ===========================================================================

class TestContextTruncator(unittest.TestCase):
    @patch.object(_ps, "PROXY_CTX_LIMIT_ENABLED", True)
    def test_should_run_when_enabled(self):
        self.assertTrue(ContextTruncator().should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_CTX_LIMIT_ENABLED", False)
    def test_should_not_run_when_disabled(self):
        self.assertFalse(ContextTruncator().should_run(PipelineContext()))

    @patch.object(_ps, "PROXY_CTX_LIMIT_ENABLED", True)
    def test_sets_trunc_stats(self):
        messages = [{"role": "user", "content": "hi"}] * 5
        ctx = PipelineContext(messages=messages, session_id="s1",
                            stage_config={"truncate_rounds": None})
        ctx = ContextTruncator().process(ctx)
        self.assertIsNotNone(ctx.trunc_stats)

    @patch.object(_ps, "PROXY_CTX_LIMIT_ENABLED", True)
    def test_output_metrics_when_not_truncated(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages, session_id="s1",
                            stage_config={"truncate_rounds": None})
        ctx = ContextTruncator().process(ctx)
        metrics = ContextTruncator().output_metrics(ctx)
        self.assertIsNotNone(metrics)


# ===========================================================================
# HighDropRatioNotice — stage 15
# ===========================================================================

class TestHighDropRatioNotice(unittest.TestCase):
    def test_injects_notice_when_high_drop_ratio(self):
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "kept"}],
            trunc_stats={"truncated": True, "dropped_messages": 90, "kept_messages": 5},
        )
        ctx = HighDropRatioNotice().process(ctx)
        self.assertTrue(ctx.high_drop_notice_injected)
        self.assertTrue(any("severely truncated" in str(m) for m in ctx.messages))

    def test_no_notice_when_low_drop_ratio(self):
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "kept"}],
            trunc_stats={"truncated": True, "dropped_messages": 1, "kept_messages": 10},
        )
        ctx = HighDropRatioNotice().process(ctx)
        self.assertFalse(ctx.high_drop_notice_injected)

    def test_no_notice_when_not_truncated(self):
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "kept"}],
            trunc_stats={"truncated": False},
        )
        ctx = HighDropRatioNotice().process(ctx)
        self.assertFalse(ctx.high_drop_notice_injected)


# ===========================================================================
# MessageHashDebug — stage 16
# ===========================================================================

class TestMessageHashDebug(unittest.TestCase):
    def test_hashes_messages_without_crashing(self):
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "world"}]},
        ]
        ctx = PipelineContext(messages=messages)
        result = MessageHashDebug().process(ctx)
        self.assertEqual(result.messages, messages)

    def test_empty_messages_no_crash(self):
        ctx = PipelineContext(messages=[])
        result = MessageHashDebug().process(ctx)
        self.assertEqual(result.messages, [])


# ===========================================================================
# OOMSafetyFIFO — stage 17
# ===========================================================================

class TestOOMSafetyFIFO(unittest.TestCase):
    @patch.object(_ps, "IS_CLOUD", False)
    @patch.object(_ps, "PROXY_CTX_TRUNCATE_STRATEGY", "char")
    def test_should_run_when_oom_safety_true(self):
        ctx = PipelineContext(stage_config={"oom_safety": True})
        self.assertTrue(OOMSafetyFIFO().should_run(ctx))

    @patch.object(_ps, "IS_CLOUD", True)
    def test_should_not_run_when_cloud(self):
        ctx = PipelineContext(stage_config={"oom_safety": True})
        self.assertFalse(OOMSafetyFIFO().should_run(ctx))

    def test_should_not_run_when_no_stage_config(self):
        ctx = PipelineContext()
        self.assertFalse(OOMSafetyFIFO().should_run(ctx))

    @patch.object(_ps, "IS_CLOUD", False)
    @patch.object(_ps, "PROXY_CTX_TRUNCATE_STRATEGY", "char")
    @patch.object(_ps, "PROXY_CHARS_OOM_DANGER", 100)
    @patch.object(_ps, "PROXY_OOM_SAFE_TOKENS", 10)
    @patch.object(_ps, "PROXY_CTX_KEEP_HEAD", 1)
    @patch.object(_ps, "PROXY_CTX_KEEP_TAIL", 1)
    @patch.object(_ps, "PROXY_CTX_TOKEN_RATIO", 3.5)
    def test_drops_messages_when_exceeding_limit(self):
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "x" * 200}] * 20,
            body={},
            stage_config={"oom_safety": True},
        )
        ctx = OOMSafetyFIFO().process(ctx)
        self.assertGreater(ctx.oom_iterations, 0)


# ===========================================================================
# PrefixRatioComputer — stage 18
# ===========================================================================

class TestPrefixRatioComputer(unittest.TestCase):
    def setUp(self):
        _ps._SESSION_LAST_MESSAGES.clear()

    def tearDown(self):
        _ps._SESSION_LAST_MESSAGES.clear()

    def test_computes_ratio(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages, session_id="s_ratio")
        ctx = PrefixRatioComputer().process(ctx)
        self.assertGreaterEqual(ctx.common_prefix_ratio, 0.0)
        self.assertLessEqual(ctx.common_prefix_ratio, 1.0)

    def test_stores_snapshot_for_next_request(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages, session_id="s_snap")
        ctx = PrefixRatioComputer().process(ctx)
        self.assertIn("s_snap", _ps._SESSION_LAST_MESSAGES)

    def test_output_metrics(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages, session_id="s_met")
        ctx = PrefixRatioComputer().process(ctx)
        with patch.object(_ps, "PROXY_METRICS_ENABLED", True):
            metrics = PrefixRatioComputer().output_metrics(ctx)
        self.assertIsNotNone(metrics)
        self.assertIn("ratio", metrics)


# ===========================================================================
# ToolPairingRepair — stage 19
# ===========================================================================

class TestToolPairingRepair(unittest.TestCase):
    def test_passes_messages_through(self):
        messages = [{"role": "user", "content": "hi"}]
        ctx = PipelineContext(messages=messages)
        ctx = ToolPairingRepair().process(ctx)
        self.assertIsInstance(ctx.messages, list)

    def test_removes_orphaned_tool_use(self):
        """An orphaned tool_use (no matching tool_result) should be removed."""
        messages = [{
            "role": "assistant",
            "content": [{"type": "tool_use", "name": "Read", "id": "orphan",
                         "input": {"file_path": "/f"}}]
        }]
        ctx = PipelineContext(messages=messages)
        ctx = ToolPairingRepair().process(ctx)
        # Orphaned tool_use message is removed entirely
        self.assertEqual(len(ctx.messages), 0)


# ===========================================================================
# FormatConverter — stage 20
# ===========================================================================

class TestFormatConverter(unittest.TestCase):
    def test_converts_messages_to_openai_format(self):
        messages = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
        body = {"max_tokens": 4096}
        ctx = PipelineContext(messages=messages, body=body, is_stream=False)
        ctx = FormatConverter().process(ctx)
        self.assertIsNotNone(ctx.openai_messages)
        self.assertIsNotNone(ctx.openai_body)
        self.assertIn("model", ctx.openai_body)

    def test_handles_system_prompt(self):
        messages = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
        body = {"max_tokens": 4096, "system": [{"type": "text", "text": "You are helpful"}]}
        ctx = PipelineContext(messages=messages, body=body, is_stream=False)
        ctx = FormatConverter().process(ctx)
        self.assertEqual(ctx.openai_messages[0]["role"], "system")

    def test_handles_top_p_and_stop(self):
        messages = [{"role": "user", "content": "hi"}]
        body = {"max_tokens": 100, "top_p": 0.9, "stop_sequences": ["END"]}
        ctx = PipelineContext(messages=messages, body=body, is_stream=True)
        ctx = FormatConverter().process(ctx)
        self.assertEqual(ctx.openai_body["top_p"], 0.9)
        self.assertEqual(ctx.openai_body["stop"], ["END"])

    @patch.object(_ps, "IS_CLOUD", True)
    @patch.object(_ps, "MODEL_NAME", "deepseek-v4-flash")
    def test_disables_thinking_for_flash_models(self):
        messages = [{"role": "user", "content": "hi"}]
        body = {"max_tokens": 100}
        ctx = PipelineContext(messages=messages, body=body, is_stream=False)
        ctx = FormatConverter().process(ctx)
        self.assertIn("thinking", ctx.openai_body)
        self.assertEqual(ctx.openai_body["thinking"]["type"], "disabled")

    def test_converts_tools(self):
        messages = [{"role": "user", "content": "hi"}]
        body = {
            "max_tokens": 100,
            "tools": [{"name": "Read", "description": "Read files",
                       "input_schema": {"type": "object", "properties": {}}}],
        }
        ctx = PipelineContext(messages=messages, body=body, is_stream=False)
        ctx = FormatConverter().process(ctx)
        self.assertIn("tools", ctx.openai_body)


# ===========================================================================
# Phase 3+ (建议3): _char_bucket() helper for latency long-tail analysis
# ===========================================================================

class TestCharBucket(unittest.TestCase):
    """The coarse size buckets used to group dispatch_latency_ms in metrics JSONL."""

    def test_xs_below_10k(self):
        self.assertEqual(_char_bucket(0), "xs")
        self.assertEqual(_char_bucket(5000), "xs")
        self.assertEqual(_char_bucket(9999), "xs")

    def test_sm_10k_to_50k(self):
        self.assertEqual(_char_bucket(10000), "sm")
        self.assertEqual(_char_bucket(49999), "sm")

    def test_md_50k_to_150k(self):
        self.assertEqual(_char_bucket(50000), "md")
        self.assertEqual(_char_bucket(149999), "md")

    def test_lg_150k_to_400k(self):
        self.assertEqual(_char_bucket(150000), "lg")
        self.assertEqual(_char_bucket(399999), "lg")

    def test_xl_400k_to_1m(self):
        self.assertEqual(_char_bucket(400000), "xl")
        self.assertEqual(_char_bucket(999999), "xl")

    def test_xxl_above_1m(self):
        self.assertEqual(_char_bucket(1_000_000), "xxl")
        self.assertEqual(_char_bucket(10_000_000), "xxl")

    def test_none_returns_unknown(self):
        self.assertEqual(_char_bucket(None), "unknown")

    def test_invalid_returns_unknown(self):
        self.assertEqual(_char_bucket("not a number"), "unknown")


# ===========================================================================
# BackendDispatcher — stage 21
# ===========================================================================

class TestBackendDispatcher(unittest.TestCase):
    """Comprehensive BackendDispatcher tests — local/cloud dispatch, fallback, headers."""

    def setUp(self):
        self._patches = []
        # L-63: 保存日成本累加器原值——本类 stream 用例的 mock usage 会流经
        # _accumulate_route_daily_cost 把该模块级全局覆写成 MagicMock。
        self._orig_route_daily_cost = getattr(_ps, "_route_daily_cost", None)
        self._mock_handler = MagicMock()
        self._mock_handler._handle_streaming_response = MagicMock()
        self._mock_handler._handle_non_streaming_response = MagicMock()
        self._mock_handler._respond_json = MagicMock()
        self._mock_handler._route_response_headers = None
        self._mock_lock = MagicMock()
        self._mock_lock.__enter__ = MagicMock(return_value=None)
        self._mock_lock.__exit__ = MagicMock(return_value=None)

    def tearDown(self):
        for p in self._patches:
            p.stop()
        _ps._cloud_fail_count.clear()
        _ps._cloud_cooldown_start.clear()
        # Phase B: per-provider breaker state must not leak between tests
        # (a tripped provider cooldown makes the cloud key-gate short-circuit
        #  every later test in this class into the local fallback path).
        _ps._PROVIDER_FAIL_COUNT.clear()
        _ps._PROVIDER_COOLDOWN_START.clear()
        # Also clear on exit: leftover breaker state leaks into later test
        # MODULES in the same discover process (e.g. test_payload_limit).
        _ps._PROVIDER_FAIL_COUNT.clear()
        _ps._PROVIDER_COOLDOWN_START.clear()
        _ps._SESSION_ROUTE_MAP.clear()
        # L-63: 复原累加器——否则 MagicMock 泄漏到同进程后续模块，任何对其
        # 做数值格式化的消费方（admin /status）集体爆炸（"unsupported format
        # string passed to MagicMock.__format__"）。注：本类原有两个
        # tearDown、后者覆盖前者致 self._patches 从未 stop——合并即修复。
        _ps._route_daily_cost = self._orig_route_daily_cost

    def _make_ctx(self, target="local", is_stream=False, total_chars=5000, session_id="s1"):
        ctx = PipelineContext(
            body={"model": "claude-sonnet-4-6", "max_tokens": 4096},
            is_stream=is_stream,
            total_chars=total_chars,
            session_id=session_id,
            openai_body={"model": "test-model", "messages": []},
        )
        ctx._route_target = target
        ctx._route_cloud_model = "deepseek-v4-flash"
        return ctx

    def _mock_urlopen(self, status=200, body=b'{"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":20}}'):
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.read.return_value = body
        return mock_resp

    def test_requires_constructor_args(self):
        stage = BackendDispatcher(llama_lock=None, handler=None)
        self.assertEqual(stage.name, "backend_dispatcher")

    def test_backend_status_initialized_none(self):
        stage = BackendDispatcher(llama_lock=None, handler=None)
        self.assertIsNone(stage._backend_status)

    def test_fallback_flags_initialized(self):
        stage = BackendDispatcher(llama_lock=None, handler=None)
        self.assertFalse(stage._route_fallback)
        self.assertFalse(stage._emergency_fallback)
        self.assertEqual(stage._fallback_reason, "")

    def test_local_dispatch_success(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="local")
        mock_resp = self._mock_urlopen(200)
        with patch("pipeline.urllib.request.urlopen", return_value=mock_resp) as mock_open:
            stage.process(ctx)
            mock_open.assert_called_once()
            self.assertIn(_ps.LLAMA_BASE, mock_open.call_args[0][0].full_url)

    def test_local_dispatch_http_error(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="local")
        http_err = urllib.error.HTTPError("http://x", 500, "Internal Error", {}, io.BytesIO(b"boom"))
        with patch("pipeline.urllib.request.urlopen", side_effect=http_err):
            stage.process(ctx)
        self._mock_handler._respond_json.assert_called_once()
        self.assertEqual(stage._backend_status, 500)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "")
    def test_cloud_without_api_key_falls_back_to_local(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud", total_chars=200000)
        mock_resp = self._mock_urlopen(200)
        with patch("pipeline.urllib.request.urlopen", return_value=mock_resp) as mock_open:
            stage.process(ctx)
            self.assertIn(_ps.LLAMA_BASE, mock_open.call_args[0][0].full_url)
        self.assertEqual(ctx._route_target, "local")
        self.assertEqual(ctx._route_reason, "cloud_no_api_key")
        # Regression: FormatConverter set openai_body["model"] to the cloud model
        # before the fallback; BackendDispatcher must rewrite it to the local
        # MODEL_NAME so the local backend doesn't 404 on a foreign model id.
        self.assertEqual(ctx.openai_body["model"], _ps.MODEL_NAME)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-real-key")
    def test_cloud_provider_cooldown_falls_back_to_local(self):
        """L-96(a): cooldown 态回落必须与 key 缺失分流（此前误标 cloud_no_api_key）。"""
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud", total_chars=200000)
        with patch.object(_ps, "_provider_cooldown_active", return_value=True), \
             patch.object(_ps, "_provider_cooldown_state",
                          return_value={"active": True, "remaining_s": 287,
                                        "source": "circuit_breaker",
                                        "cooldown_seconds": 300}), \
             patch("pipeline.urllib.request.urlopen", return_value=self._mock_urlopen(200)) as mock_open:
            stage.process(ctx)
            self.assertIn(_ps.LLAMA_BASE, mock_open.call_args[0][0].full_url)
        self.assertEqual(ctx._route_target, "local")
        self.assertEqual(ctx._route_reason, "cloud_provider_cooldown")
        self.assertEqual(ctx.openai_body["model"], _ps.MODEL_NAME)

    # ---- DEF-340：云端→本地改派后 effort/thinking 按本地目标重定 ----
    # 生产实测（2026-12-10，39h）：26 次回落里 14 次把云端路径写的 reasoning_effort
    # 原样带给了本地引擎——本地面不得被回落路径绕过。

    _LOCAL_ENTRY = {"provider": "local",
                    "capabilities": {"reasoning_effort_levels": ["none", "low", "high", "xhigh"]},
                    "request_quirks": {}}

    def _cloud_formatted_ctx(self, reasoning_effort="high", thinking=None, session_id="s_reroute"):
        """模拟 FormatConverter 按**云端目标**格式化后的请求体进入派发。"""
        ctx = self._make_ctx(target="cloud", total_chars=200000, session_id=session_id)
        ctx.body = {"model": "claude-sonnet-4-6", "max_tokens": 4096,
                    "output_config": {"effort": "high"}, "thinking": {"type": "adaptive"}}
        ctx.openai_body = {
            "model": "deepseek-flash", "messages": [],
            "thinking": thinking if thinking is not None else {"type": "disabled"},
            "reasoning_effort": reasoning_effort,
        }
        return ctx

    def _local_formatted_ctx(self, session_id, effort="high", reasoning_effort="none"):
        """模拟 FormatConverter 按**本地目标**格式化后的请求体（固定档 none）。"""
        ctx = self._make_ctx(target="local", session_id=session_id)
        ctx.body = {"model": "claude-sonnet-4-6", "max_tokens": 4096,
                    "output_config": {"effort": effort}, "thinking": {"type": "adaptive"}}
        ctx.openai_body = {"model": _ps.MODEL_NAME, "messages": [],
                           # 固定档 none ⇒ 关思考；其它固定档 ⇒ 客户端透传的 adaptive
                           "thinking": {"type": "disabled"} if reasoning_effort == "none"
                           else {"type": "adaptive"},
                           "reasoning_effort": reasoning_effort,
                           "reasoning_budget_tokens": 4096}
        return ctx

    @staticmethod
    def _sent_body(mock_open):
        """最后一次 urlopen 实际发出的请求体（改派后那一跳）。"""
        return json.loads(mock_open.call_args[0][0].data.decode("utf-8"))

    def _catalog(self, name, entry):
        """只替换一个目录条目，其余走真实目录（候选链解析不受影响）。"""
        import model_registry
        real = model_registry.get_model
        return patch.object(model_registry, "get_model",
                            side_effect=lambda n: json.loads(json.dumps(entry))
                            if n == name and entry is not None else real(n))

    def _reroute_cloud_to_local(self, ctx, pre_dispatch=True, **knobs):
        """跑一遍云端→本地回落；pre_dispatch＝无可用云端候选（改派点各不同）。"""
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock,
                                  handler=self._mock_handler)

        def side_effect(req, timeout):
            if "deepseek" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {},
                                             io.BytesIO(b"down"))
            return self._mock_urlopen(200)

        # 三旋钮显式钉缺省（不受 shell 环境影响），knobs 覆盖
        base = {"LOCAL_REASONING_EFFORT": "engine_default",
                "REASONING_EFFORT_OVERRIDE_ENABLED": False,
                "FNF_ESCALATION_ENABLED": False,
                "FNF_ESCALATION_LOCAL_ENABLED": False}
        base.update(knobs)
        patches = [self._catalog(_ps.MODEL_NAME, self._LOCAL_ENTRY)]
        patches += [patch.object(_ps, "PROXY_" + k, v) for k, v in base.items()]
        if pre_dispatch:
            patches.append(patch.object(_ps, "PROXY_CLOUD_API_KEY", ""))
            patches.append(patch("pipeline.urllib.request.urlopen",
                                 return_value=self._mock_urlopen(200)))
        else:
            patches.append(patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key"))
            patches.append(patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True))
            patches.append(patch("pipeline.urllib.request.urlopen", side_effect=side_effect))
        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in patches]
            stage.process(ctx)
        return self._sent_body(mocks[-1])       # urlopen 恒为最后一项

    def _reroute_local_to_cloud(self, ctx, session_id, cloud_entry, **knobs):
        """跑一遍本地→云端回落（本地引擎拒连）。"""
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock,
                                  handler=self._mock_handler)
        _ps._cloud_cooldown_start[session_id] = 0.0
        _ps._SESSION_ROUTE_MAP[session_id] = "local_forced"
        _ps._SESSION_ROUTE_FORCE_SOURCE[session_id] = "cloud_failures"

        def side_effect(req, timeout):
            if _ps.LLAMA_BASE in req.full_url:
                raise urllib.error.URLError("Connection refused")
            return self._mock_urlopen(200)

        patches = [self._catalog("deepseek-v4-flash", cloud_entry),
                   patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key"),
                   patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True),
                   patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", False),
                   patch.object(_ps, "PROXY_FNF_ESCALATION_LOCAL_ENABLED", False)]
        patches += [patch.object(_ps, "PROXY_" + k, v) for k, v in knobs.items()]
        patches.append(patch("pipeline.urllib.request.urlopen", side_effect=side_effect))
        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in patches]
            stage.process(ctx)
        return self._sent_body(mocks[-1])       # urlopen 恒为最后一项

    def test_reroute_cloud_to_local_strips_cloud_effort(self):
        """无可用云端候选 ⇒ 回落本地：云端决定的 high 不得落到本地引擎（缺省策略）。"""
        ctx = self._cloud_formatted_ctx()
        sent = self._reroute_cloud_to_local(ctx)
        self.assertEqual(ctx._route_reason, "cloud_no_api_key")
        self.assertNotIn("reasoning_effort", sent)
        # 云端 quirk/直答造成的 thinking:disabled 不带入本地——回到客户端透传基线
        self.assertEqual(sent["thinking"], {"type": "adaptive"})
        self.assertNotIn("X-Proxy-Effort-Applied", self._mock_handler._route_response_headers)

    def test_reroute_cloud_to_local_drops_cloud_only_thinking(self):
        """客户端没带 thinking：云端加的 thinking:disabled 回落本地后整键移除。"""
        ctx = self._cloud_formatted_ctx()
        del ctx.body["thinking"]
        sent = self._reroute_cloud_to_local(ctx)
        self.assertNotIn("thinking", sent)
        self.assertNotIn("reasoning_effort", sent)

    def test_reroute_cloud_to_local_applies_fixed_policy(self):
        """云端 503 ⇒ 异常回落：本地固定档生效，生效证据头随之刷新。"""
        ctx = self._cloud_formatted_ctx(reasoning_effort="xhigh")   # 例如被云端 E2 升过档
        sent = self._reroute_cloud_to_local(ctx, pre_dispatch=False,
                                               LOCAL_REASONING_EFFORT="low")
        self.assertEqual(ctx._route_target, "local_forced")
        self.assertEqual(sent["reasoning_effort"], "low")
        self.assertEqual(ctx._effort_source, "fixed")
        self.assertEqual(self._mock_handler._route_response_headers.get("X-Proxy-Effort-Applied"),
                         "low")

    def test_reroute_cloud_to_local_keeps_explicit_header(self):
        ctx = self._cloud_formatted_ctx()
        ctx._effort_header_override = "none"
        sent = self._reroute_cloud_to_local(ctx, REASONING_EFFORT_OVERRIDE_ENABLED=True)
        self.assertEqual(sent["reasoning_effort"], "none")
        self.assertEqual(sent["thinking"], {"type": "disabled"})
        self.assertEqual(self._mock_handler._route_response_headers.get("X-Proxy-Effort-Applied"),
                         "none")

    def test_reroute_cloud_to_local_restores_route_nothink(self):
        """路由级直答：云端路径把 none 改写成了客户端 high，回落本地须恢复 none。"""
        ctx = self._cloud_formatted_ctx(reasoning_effort="high", thinking={"type": "disabled"})
        ctx._route_thinking_disabled = True
        sent = self._reroute_cloud_to_local(ctx)
        self.assertEqual(sent["reasoning_effort"], "none")
        self.assertEqual(sent["thinking"], {"type": "disabled"})
        # 路由级直答不走「显式 effort 通道」——证据头面不变
        self.assertNotIn("X-Proxy-Effort-Applied", self._mock_handler._route_response_headers)

    def test_reroute_cloud_to_local_does_not_leak_cloud_e2(self):
        """云端 E2 升档值不得落到本地：本地 E2 缺省关 ⇒ 引擎缺省。"""
        ctx = self._cloud_formatted_ctx(reasoning_effort="xhigh")
        with patch("loop_detection._fnfb_session_total", return_value=99):
            sent = self._reroute_cloud_to_local(
                ctx, pre_dispatch=False, FNF_ESCALATION_ENABLED=True)
        self.assertNotIn("reasoning_effort", sent)

    def test_reroute_local_to_cloud_drops_local_pin(self):
        """本地固定档 none 不得发给档位不含 none 的云端模型；客户端 effort 按云端档位映射。"""
        entry = {"provider": "deepseek",
                 "capabilities": {"reasoning_effort_levels": ["low", "medium", "high"]},
                 "request_quirks": {}}
        ctx = self._local_formatted_ctx("s_lc_pin")
        sent = self._reroute_local_to_cloud(ctx, "s_lc_pin", entry)
        self.assertEqual(ctx._route_reason, "local_failure_fallback")
        self.assertEqual(sent["reasoning_effort"], "high")
        self.assertEqual(sent["thinking"], {"type": "adaptive"})
        self.assertNotIn("reasoning_budget_tokens", sent)      # 本地专属字段不外发
        self.assertEqual(ctx._effort_source, "")
        self.assertNotIn("X-Proxy-Effort-Applied", self._mock_handler._route_response_headers)

    def test_reroute_local_to_cloud_out_of_levels_sends_nothing(self):
        """客户端 effort=none 而云端档位不含 none ⇒ 不发（档位外的值会被云端拒收）。"""
        entry = {"provider": "deepseek",
                 "capabilities": {"reasoning_effort_levels": ["low", "medium", "high"]},
                 "request_quirks": {}}
        ctx = self._local_formatted_ctx("s_lc_none", effort="none")
        sent = self._reroute_local_to_cloud(ctx, "s_lc_none", entry)
        self.assertNotIn("reasoning_effort", sent)
        self.assertEqual(sent["thinking"], {"type": "adaptive"})

    def test_reroute_local_to_cloud_without_levels(self):
        """云端模型无档位（deepseek 系目录外）：不发 reasoning_effort。"""
        ctx = self._local_formatted_ctx("s_lc_nolevel")
        sent = self._reroute_local_to_cloud(ctx, "s_lc_nolevel", None)
        self.assertNotIn("reasoning_effort", sent)
        self.assertNotIn("reasoning_budget_tokens", sent)

    def test_reroute_local_to_cloud_applies_cloud_quirk(self):
        entry = {"provider": "deepseek", "capabilities": {},
                 "request_quirks": {"force_thinking_disabled": True}}
        ctx = self._local_formatted_ctx("s_lc_quirk", reasoning_effort="low")
        sent = self._reroute_local_to_cloud(ctx, "s_lc_quirk", entry)
        self.assertEqual(sent["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", sent)

    def test_reroute_local_to_cloud_keeps_cloud_e2(self):
        """回落到云端后 E2 仍是云端语义（饱和升档），本地证据面不出现。"""
        entry = {"provider": "deepseek",
                 "capabilities": {"reasoning_effort_levels": ["low", "medium", "high"]},
                 "request_quirks": {}}
        ctx = self._local_formatted_ctx("s_lc_e2", effort="low", reasoning_effort="low")
        with patch("loop_detection._fnfb_session_total", return_value=99):
            sent = self._reroute_local_to_cloud(ctx, "s_lc_e2", entry,
                                                FNF_ESCALATION_ENABLED=True)
        self.assertEqual(sent["reasoning_effort"], "medium")
        self.assertEqual(ctx._effort_source, "")

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-real-key")
    def test_cloud_dispatch_success(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud")
        mock_resp = self._mock_urlopen(200)
        with patch("pipeline.urllib.request.urlopen", return_value=mock_resp) as mock_open:
            stage.process(ctx)
            self.assertIn(_ps.PROXY_CLOUD_BASE_URL, mock_open.call_args[0][0].full_url)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    def test_cloud_httperror_fallback_to_local(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud", total_chars=5000, session_id="s_fb")
        call_count = [0]

        def side_effect(req, timeout):
            call_count[0] += 1
            if "deepseek" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b"down"))
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=side_effect):
            stage.process(ctx)
        self.assertEqual(call_count[0], 2)
        self.assertTrue(stage._route_fallback)
        self.assertEqual(ctx._route_target, "local_forced")
        # Regression: openai_body["model"] must be rewritten to local
        # MODEL_NAME when falling back from cloud so local backend recognises it.
        self.assertEqual(ctx.openai_body["model"], _ps.MODEL_NAME)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", False)
    def test_cloud_httperror_fallback_disabled_503(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud")
        http_err = urllib.error.HTTPError("http://x", 503, "Unavailable", {}, io.BytesIO(b"down"))
        with patch("pipeline.urllib.request.urlopen", side_effect=http_err):
            stage.process(ctx)
        self._mock_handler._respond_json.assert_called_once()

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    @patch.object(_ps, "PROXY_ROUTE_SENSITIVE_PATTERNS", ".env,.secret")
    def test_cloud_fallback_blocked_by_sensitive_path(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud", session_id="s_sens")
        ctx.messages = [{"role": "user", "content": [
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/app/.env"}}
        ]}]
        http_err = urllib.error.HTTPError("http://x", 503, "Unavailable", {}, io.BytesIO(b"err"))
        with patch("pipeline.urllib.request.urlopen", side_effect=http_err):
            stage.process(ctx)
        self._mock_handler._respond_json.assert_called_once()
        self.assertTrue(stage._sensitive_blocked)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    @patch.object(_ps, "PROXY_ROUTE_MAX_CLOUD_FAILS", 3)
    def test_cooldown_activated_after_max_failures(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)

        def side_effect(req, timeout):
            if "deepseek" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b"down"))
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=side_effect):
            for _ in range(3):
                ctx = self._make_ctx(target="cloud", session_id="s_cool")
                ctx.messages = []
                stage.process(ctx)

        with _ps._state_lock:
            # Failure count is reset when cooldown activates so the session can
            # recover after the cooldown period expires.
            self.assertEqual(_ps._cloud_fail_count.get("s_cool", 0), 0)
            self.assertIn("s_cool", _ps._cloud_cooldown_start)
            self.assertEqual(_ps._SESSION_ROUTE_MAP.get("s_cool"), "local_forced")

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    def test_non_retryable_cloud_error_does_not_cooldown(self):
        """4xx cloud errors do not trigger cooldown."""
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        http_err = urllib.error.HTTPError("http://deepseek", 401, "Unauthorized", {}, io.BytesIO(b"bad key"))

        def side_effect(req, timeout):
            if "deepseek" in req.full_url:
                raise http_err
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=side_effect):
            ctx = self._make_ctx(target="cloud", session_id="s_401")
            stage.process(ctx)
        self.assertNotIn("s_401", _ps._cloud_cooldown_start)
        self.assertNotIn("s_401", _ps._SESSION_ROUTE_MAP)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    def test_local_urLError_fallback_to_cloud(self):
        """Local backend connection failure clears cloud cooldown and retries cloud."""
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        _ps._cloud_cooldown_start["s_local_down"] = 0.0
        _ps._SESSION_ROUTE_MAP["s_local_down"] = "local_forced"
        _ps._SESSION_ROUTE_FORCE_SOURCE["s_local_down"] = "cloud_failures"

        def side_effect(req, timeout):
            if _ps.LLAMA_BASE in req.full_url:
                raise urllib.error.URLError("Connection refused")
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=side_effect):
            ctx = self._make_ctx(target="local", session_id="s_local_down")
            stage.process(ctx)
        self.assertEqual(ctx._route_target, "cloud")
        self.assertEqual(ctx._route_reason, "local_failure_fallback")
        self.assertTrue(stage._route_fallback)
        self.assertNotIn("s_local_down", _ps._cloud_cooldown_start)
        self.assertNotIn("s_local_down", _ps._SESSION_ROUTE_MAP)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    def test_local_manually_forced_does_not_fallback(self):
        """If user/admin forced local, backend failure does not fallback to cloud."""
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        _ps._SESSION_ROUTE_MAP["s_manual"] = "local_forced"
        _ps._SESSION_ROUTE_FORCE_SOURCE["s_manual"] = "user_manual"
        http_err = urllib.error.HTTPError("http://local", 503, "OOM", {}, io.BytesIO(b"oom"))
        with patch("pipeline.urllib.request.urlopen", side_effect=http_err):
            ctx = self._make_ctx(target="local", session_id="s_manual")
            ctx._route_reason = "session_force_local"
            stage.process(ctx)
        self.assertEqual(ctx._route_target, "local")
        self._mock_handler._respond_json.assert_called_once()
        self.assertFalse(stage._route_fallback)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    def test_emergency_truncation_triggers_after_fallback(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        msgs = [{"role": "user", "content": f"msg{i}"} for i in range(40)]
        for i in range(4):
            msgs.append({"role": "assistant", "content": f"resp{i}"})
        ctx = self._make_ctx(target="cloud", total_chars=300000, session_id="s_et")
        ctx.messages = list(msgs)
        ctx.stage_config = {"total_chars": 300000, "stage": "oom_danger"}
        msg_count_before = len(ctx.messages)

        def side_effect(req, timeout):
            if "deepseek" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b"down"))
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=side_effect):
            stage.process(ctx)
        self.assertLess(len(ctx.messages), msg_count_before)
        self.assertTrue(stage._emergency_fallback)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    def test_route_response_headers_set_on_handler(self):
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud")
        ctx._route_reason = "chars_exceed_threshold"
        mock_resp = self._mock_urlopen(200)
        with patch("pipeline.urllib.request.urlopen", return_value=mock_resp):
            stage.process(ctx)
        headers = self._mock_handler._route_response_headers
        self.assertIsNotNone(headers)
        # R8 contract names (llama-defender-integration-requirements.md §R8)
        self.assertEqual(headers["X-Proxy-Route-Target"], "cloud")
        self.assertEqual(headers["X-Proxy-Route-Reason"], "chars_exceed_threshold")
        self.assertIn("X-Proxy-Route-Actual-Model", headers)
        self.assertIn("X-Proxy-Route-Cost", headers)
        # Old pre-contract names must be gone (direct switch, no aliases).
        self.assertNotIn("X-Route-Target", headers)
        self.assertNotIn("X-Actual-Model", headers)

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-key")
    def test_route_headers_local_forced_display(self):
        """Forced-local reasons map the display target to local_forced (R8)."""
        stage = BackendDispatcher(llama_lock=self._mock_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="local")
        ctx._route_reason = "session_force_local"
        with patch("pipeline.urllib.request.urlopen", return_value=self._mock_urlopen(200)):
            stage.process(ctx)
        headers = self._mock_handler._route_response_headers
        self.assertEqual(headers["X-Proxy-Route-Target"], "local_forced")
        self.assertEqual(headers["X-Proxy-Route-Cost"], "0.000000")

    @patch.dict(_ps._provider_locks, clear=True)
    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-real-key")
    def test_cloud_concurrency_lock_held_during_dispatch(self):
        """Verify cloud backend dispatch holds concurrency lock.
        
        Regression guard: P0#1 — if code drops `with self._cloud_lock:`,
        this test blocks (second thread is not serialised) and eventually
        detects `urlopen` calls without lock protection.
        """
        real_lock = threading.Semaphore(1)
        real_lock.acquire()  # Pre-occupy the lock
        stage = BackendDispatcher(cloud_lock=real_lock, llama_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="cloud")
        call_count = [0]

        def blocking_urlopen(req, timeout=None):
            call_count[0] += 1
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=blocking_urlopen) as mock_open:
            t = threading.Thread(target=stage.process, args=(ctx,))
            t.start()
            import time
            time.sleep(0.05)
            mock_open.assert_not_called()  # Lock held → no urlopen yet
            real_lock.release()             # Release so dispatch can proceed
            t.join(timeout=2)
        self.assertEqual(call_count[0], 1)  # Exactly one dispatch

    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-real-key")
    def test_local_concurrency_lock_held_during_dispatch(self):
        """Verify local backend dispatch holds concurrency lock.
        
        Regression guard: same as test_cloud_concurrency_lock_held_during_dispatch
        but for the local backend path.
        """
        real_lock = threading.Semaphore(1)
        real_lock.acquire()  # Pre-occupy the lock
        stage = BackendDispatcher(llama_lock=real_lock, cloud_lock=self._mock_lock, handler=self._mock_handler)
        ctx = self._make_ctx(target="local")
        call_count = [0]

        def blocking_urlopen(req, timeout=None):
            call_count[0] += 1
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=blocking_urlopen) as mock_open:
            t = threading.Thread(target=stage.process, args=(ctx,))
            t.start()
            import time
            time.sleep(0.05)
            mock_open.assert_not_called()  # Lock held → blocked
            real_lock.release()
            t.join(timeout=2)
        self.assertEqual(call_count[0], 1)

    @patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True)
    @patch.object(_ps, "PROXY_CLOUD_API_KEY", "sk-real-key")
    def test_force_cloud_does_not_fallback_on_503(self):
        """Force mode cloud failure returns 503, does NOT fallback to local.
        
        Regression guard: force mode (model_forced_cloud reason) should never
        trigger auto-fallback to local backend. User should /model to switch.
        """
        ctx = self._make_ctx(target="cloud")
        ctx._route_reason = "model_forced_cloud(claude-opus-4-7)"
        stage = BackendDispatcher(llama_lock=MagicMock(), cloud_lock=self._mock_lock, handler=self._mock_handler)
        err_resp = MagicMock()
        err_resp.read.return_value = b'{"error":"cloud down"}'
        err_resp.code = 503

        with patch("pipeline.urllib.request.urlopen", side_effect=urllib.error.HTTPError(
            "http://cloud/api", 503, "Service Unavailable", {}, err_resp
        )):
            stage.process(ctx)

        self.assertEqual(stage._backend_status, 503)
        self.assertFalse(stage._route_fallback)
        # Handler should have received a 503 JSON response
        written = self._mock_handler._respond_json.call_args
        self.assertIsNotNone(written)
        self.assertEqual(written[0][1], 503)
        self.assertIn("cloud_unavailable", written[0][0].get("error", {}).get("type", ""))

    def test_output_metrics_structure(self):
        stage = BackendDispatcher(llama_lock=None, handler=None)
        ctx = PipelineContext(openai_body={"model": "test"}, is_stream=True)
        ctx._route_target = "cloud"
        ctx._route_cloud_model = "pro"
        metrics = stage.output_metrics(ctx)
        for k in ("backend_status", "stream", "route_target", "route_cloud_model",
                  "route_fallback", "emergency_fallback"):
            self.assertIn(k, metrics)
        self.assertEqual(metrics["route_target"], "cloud")

    def test_output_metrics_contains_latency_buckets(self):
        """Phase 3+ (建议3): output_metrics must include dispatch_latency_ms and input_chars_bucket."""
        stage = BackendDispatcher(llama_lock=None, handler=None)
        ctx = PipelineContext(openai_body={"model": "test"}, total_chars=75000)
        ctx._route_target = "cloud"
        ctx._route_cloud_model = "deepseek-v4-flash"
        metrics = stage.output_metrics(ctx)
        self.assertIn("dispatch_latency_ms", metrics)
        self.assertIsInstance(metrics["dispatch_latency_ms"], (int, float))
        self.assertIn("input_chars_bucket", metrics)
        self.assertEqual(metrics["input_chars_bucket"], "md")  # 75K is in md bucket (50K-150K)


# ===========================================================================
# Pipeline Integration — multi-stage data flow
# ===========================================================================

class TestPipelineIntegration(unittest.TestCase):
    def setUp(self):
        self._diag_fix = state_fixture.isolated_diag(cleanup=True)
        self._diag_fix.__enter__()
        _ps._LOOP_SESSION_STATE.clear()
        _ps._SESSION_REQUEST_COUNT.clear()
        _ps._SESSION_LAST_MESSAGES.clear()
        _ps._log_ctx.session_id = "itest_sess"

    def tearDown(self):
        self._diag_fix.__exit__(None, None, None)
        _ps._LOOP_SESSION_STATE.clear()
        _ps._SESSION_REQUEST_COUNT.clear()
        _ps._SESSION_LAST_MESSAGES.clear()

    @patch.object(_ps, "PROXY_DYNAMIC_MAX_TOKENS_ENABLED", True)
    @patch.object(_ps, "PROXY_MAX_TOKENS_OVERRIDE", 0)
    @patch.object(_ps, "PROXY_BLOCKER_ENABLED", False)
    @patch.object(_ps, "PROXY_TEXT_LOOP_ENABLED", False)
    @patch.object(_ps, "PROXY_CACHE_ALIGN_ENABLED", True)
    @patch.object(_ps, "PROXY_CACHE_ALIGN_HEAD", 2)
    @patch.object(_ps, "PROXY_CTX_LIMIT_ENABLED", False)
    def test_stages_0_through_7_flow(self):
        body = {
            "model": "test-model",
            "stream": False,
            "max_tokens": 4096,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Read /tmp/f.txt"}]},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "name": "Read", "id": "t1",
                     "input": {"file_path": "/tmp/f.txt"}}
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t1",
                     "content": "file content here"}
                ]},
            ],
            "tools": [{"name": "Read", "description": "Read files"}],
        }
        ctx = RequestParser().process(PipelineContext(body=body))
        ctx = LifecycleClassifier().process(ctx)
        ctx = DynamicMaxTokens().process(ctx)
        ctx = ErrorTranslator().process(ctx)
        ctx = BlockerDetector().process(ctx)
        ctx = SystemNormalizer().process(ctx)
        ctx = CacheAligner().process(ctx)
        ctx = ContentCompressor().process(ctx)

        self.assertIsNotNone(ctx.stage_config)
        self.assertIsNotNone(ctx.compress_stats)
        self.assertIsNotNone(ctx.cleared_files)
        self.assertGreaterEqual(len(ctx._cache_prefix), 0)

    @patch.object(_ps, "PROXY_CTX_LIMIT_ENABLED", False)
    @patch.object(_ps, "IS_CLOUD", True)
    def test_truncation_chain(self):
        body = {
            "model": "test",
            "stream": False,
            "max_tokens": 100,
            "messages": [
                {"role": "user", "content": [{"type": "text",
                 "text": "Today's date is 2026/06/21. Hello."}]},
            ],
        }
        ctx = RequestParser().process(PipelineContext(body=body))
        ctx = LifecycleClassifier().process(ctx)
        ctx = DateNormalizer().process(ctx)
        ctx = ContextTruncator().process(ctx)
        ctx = HighDropRatioNotice().process(ctx)

        self.assertIsNotNone(ctx.stage_config)
        self.assertIsNotNone(ctx.trunc_stats)
        self.assertIn("DATE_PLACEHOLDER", str(ctx.messages[0]))


class TestBytesIOResponse(unittest.TestCase):
    """Wraps raw bytes into a file-like response for non-streaming dispatch."""

    def test_wraps_status_and_bytes(self):
        from pipeline import _BytesIOResponse
        body = b'{"key": "value"}'
        wrapped = _BytesIOResponse(200, body)
        self.assertEqual(wrapped.status, 200)
        self.assertEqual(wrapped.read(), body)

    def test_empty_body(self):
        from pipeline import _BytesIOResponse
        wrapped = _BytesIOResponse(503, b"")
        self.assertEqual(wrapped.status, 503)
        self.assertEqual(wrapped.read(), b"")


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# Phase B: multi-provider dispatch (model catalog)
# ===========================================================================

class TestMultiProviderDispatch(unittest.TestCase):
    """Catalog-driven dispatch: per-provider credentials/locks, fallback
    chains, isolated circuit breakers, cloud URLError fallback, R8 cost."""

    CATALOG = {
        "providers": {
            "p1": {"base_url": "https://p1.example/v1", "key_env": "P1_KEY", "concurrent": 1},
            "p2": {"base_url": "https://p2.example/v1", "key_env": "P2_KEY", "concurrent": 1},
            "local": {"base_url_env": "LLAMA_BASE_URL", "key_env": "LLAMA_API_KEY",
                      "concurrent_env": "PROXY_MAX_CONCURRENT"},
        },
        "models": {
            "m1": {"provider": "p1", "tier": "flagship",
                   "price": {"input": 1.0, "output": 2.0}},
            "m2": {"provider": "p2", "tier": "flagship",
                   "price": {"input": 3.0, "output": 6.0}},
            "local-default": {"provider": "local", "tier": "standard"},
        },
        "routes": {
            "claude-sonnet-4-6": {
                "route_bias": "auto", "cloud_model": ["m1", "m2"],
                "behavior": "prefer", "threshold_factor": 1.0, "memory_bias": 0,
            },
        },
        "defaults": {"cloud_model": "m1"},
    }

    def setUp(self):
        import os
        import tempfile
        import model_registry

        self._model_registry = model_registry
        self._tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self._tmp.name, "models.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.CATALOG, f)
        model_registry._reset()
        assert model_registry.load(
            path=path, env_cloud_model_getter=lambda: "m1")

        self._patches = [
            patch.object(_ps, "P1_KEY", "sk-p1", create=True),
            patch.object(_ps, "P2_KEY", "sk-p2", create=True),
            patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._restore)

        self._mock_handler = MagicMock()
        self._mock_handler._handle_streaming_response = MagicMock()
        self._mock_handler._handle_non_streaming_response = MagicMock()
        self._mock_handler._respond_json = MagicMock()
        self._mock_handler._route_response_headers = None
        _ps._cloud_fail_count.clear()
        _ps._cloud_cooldown_start.clear()
        _ps._PROVIDER_FAIL_COUNT.clear()
        _ps._PROVIDER_COOLDOWN_START.clear()

    def _restore(self):
        """Restore the real catalog + clean breaker state for later tests."""
        _ps._PROVIDER_FAIL_COUNT.clear()
        _ps._PROVIDER_COOLDOWN_START.clear()
        self._tmp.cleanup()
        self._model_registry._reset()
        self._model_registry.load(
            env_cloud_model_getter=lambda: _ps.PROXY_CLOUD_MODEL)

    def _make_ctx(self, target="cloud", model="m1", fallbacks=None):
        ctx = PipelineContext(
            body={"model": "claude-sonnet-4-6", "max_tokens": 4096},
            is_stream=False,
            total_chars=5000,
            session_id="s_multi",
            openai_body={"model": model, "messages": []},
        )
        ctx._route_target = target
        ctx._route_cloud_model = model
        ctx._route_fallback_models = list(fallbacks or [])
        return ctx

    def _mock_urlopen(self, status=200,
                      body=b'{"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":20}}'):
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.read.return_value = body
        return mock_resp

    def _stage(self):
        return BackendDispatcher(llama_lock=MagicMock(), cloud_lock=MagicMock(),
                                 handler=self._mock_handler)

    def test_provider_credentials_resolved_per_model(self):
        """Dispatch URL follows the model's catalog provider, not globals."""
        stage = self._stage()
        ctx = self._make_ctx(model="m2")
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen(200)) as mo:
            stage.process(ctx)
        url = str(mo.call_args[0][0].full_url)
        self.assertIn("p2.example", url)
        self.assertEqual(ctx._route_provider, "p2")

    def test_chain_falls_back_to_second_provider(self):
        """Primary provider 500 → next chain entry on another provider serves."""
        stage = self._stage()
        ctx = self._make_ctx(model="m1", fallbacks=["m2"])

        def side_effect(req, timeout=None):
            if "p1.example" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 500, "boom", {}, io.BytesIO(b"{}"))
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=side_effect) as mo:
            stage.process(ctx)
        urls = [str(c[0][0].full_url) for c in mo.call_args_list]
        self.assertTrue(any("p1.example" in u for u in urls))
        self.assertTrue(any("p2.example" in u for u in urls))
        self.assertEqual(ctx._route_cloud_model, "m2")
        self.assertEqual(ctx._route_provider, "p2")
        # Chain success is still a cloud success — no local route_fallback.
        self.assertFalse(stage._route_fallback)
        # Provider breaker counted the p1 failure (1 < MAX, not tripped).
        self.assertEqual(_ps._PROVIDER_FAIL_COUNT.get("p1", 0), 1)
        with _ps._state_lock:
            self.assertNotIn("p1", _ps._PROVIDER_COOLDOWN_START)

    def test_cooldown_provider_is_skipped(self):
        """A provider in cooldown is skipped in favour of the chain fallback."""
        import time
        stage = self._stage()
        with _ps._state_lock:
            _ps._PROVIDER_COOLDOWN_START["p1"] = time.monotonic()
        ctx = self._make_ctx(model="m1", fallbacks=["m2"])
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen(200)) as mo:
            stage.process(ctx)
        urls = [str(c[0][0].full_url) for c in mo.call_args_list]
        self.assertFalse([u for u in urls if "p1.example" in u])
        self.assertEqual(ctx._route_provider, "p2")

    def test_keyless_provider_is_skipped(self):
        """Missing provider key skips that chain entry instead of failing."""
        self._patches.append(patch.object(_ps, "P1_KEY", "", create=True))
        self._patches[-1].start()
        stage = self._stage()
        ctx = self._make_ctx(model="m1", fallbacks=["m2"])
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen(200)) as mo:
            stage.process(ctx)
        urls = [str(c[0][0].full_url) for c in mo.call_args_list]
        self.assertFalse([u for u in urls if "p1.example" in u])
        self.assertEqual(ctx._route_provider, "p2")

    def test_all_providers_unusable_falls_to_local(self):
        """Every candidate keyless → gate falls back to local (no 503 for prefer)."""
        self._patches.append(patch.object(_ps, "P1_KEY", "", create=True))
        self._patches.append(patch.object(_ps, "P2_KEY", "", create=True))
        for p in self._patches[-2:]:
            p.start()
        stage = self._stage()
        ctx = self._make_ctx(model="m1", fallbacks=["m2"])
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen(200)):
            stage.process(ctx)
        self.assertEqual(ctx._route_target, "local")
        self.assertEqual(ctx._route_reason, "cloud_no_api_key")

    def test_all_providers_in_cooldown_falls_to_local(self):
        """L-96(a): keyed providers all in cooldown → cloud_provider_cooldown,
        not the legacy keyless reason; no cloud dispatch attempted."""
        import time as _t
        with _ps._state_lock:
            _ps._PROVIDER_COOLDOWN_START["p1"] = _t.monotonic()
            _ps._PROVIDER_COOLDOWN_START["p2"] = _t.monotonic()
        stage = self._stage()
        ctx = self._make_ctx(model="m1", fallbacks=["m2"])
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen(200)) as mo:
            stage.process(ctx)
        self.assertEqual(ctx._route_target, "local")
        self.assertEqual(ctx._route_reason, "cloud_provider_cooldown")
        urls = [str(c[0][0].full_url) for c in mo.call_args_list]
        self.assertFalse([u for u in urls if "p1.example" in u or "p2.example" in u])

    def test_cloud_urlerror_falls_back_to_local(self):
        """Connection-level cloud failure (URLError) triggers local fallback."""
        stage = self._stage()
        ctx = self._make_ctx(model="m1")

        def side_effect(req, timeout=None):
            if "p1.example" in req.full_url:
                raise urllib.error.URLError("connection refused")
            return self._mock_urlopen(200)

        with patch("pipeline.urllib.request.urlopen", side_effect=side_effect):
            stage.process(ctx)
        self.assertEqual(ctx._route_target, "local_forced")
        self.assertTrue(stage._route_fallback)
        # ctx flag is set on every emergency fallback; the stage flag only
        # when truncation actually dropped messages (5K chars → nothing to drop).
        self.assertTrue(ctx._emergency_fallback)
        headers = self._mock_handler._route_response_headers
        self.assertEqual(headers["X-Proxy-Route-Target"], "local_forced")

    def test_r8_cost_header_present_for_cloud(self):
        """Cloud responses carry a positive estimated X-Proxy-Route-Cost."""
        stage = self._stage()
        ctx = self._make_ctx(model="m1")
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen(200)):
            stage.process(ctx)
        headers = self._mock_handler._route_response_headers
        self.assertGreater(float(headers["X-Proxy-Route-Cost"]), 0.0)
        self.assertEqual(headers["X-Proxy-Route-Actual-Model"], "m1")

    def test_r8_actual_model_reflects_local_model(self):
        """haiku→ornith-9b: local 目标 + 路由声明 local_model 时, Actual-Model
        必须回显声明引擎的目录 model_name, 而非默认 35B（2026-10-17 实测踩坑）。"""
        stage = self._stage()
        ctx = self._make_ctx(target="local")
        ctx._route_reason = "model_forced_local(claude-haiku-4-5)"
        ctx._route_local_model = "ornith-9b"
        with patch("pipeline.model_registry.get_model",
                   return_value={"model_name": "ornith-ai/Ornith-1.5-9B-MLX-4bit"}):
            stage._set_route_headers(ctx)
        headers = self._mock_handler._route_response_headers
        self.assertEqual(headers["X-Proxy-Route-Actual-Model"],
                         "ornith-ai/Ornith-1.5-9B-MLX-4bit")
        self.assertEqual(headers["X-Proxy-Route-Target"], "local")
        # 无 local_model 声明 → 维持 35B 默认口径
        ctx2 = self._make_ctx(target="local")
        ctx2._route_local_model = ""
        stage._set_route_headers(ctx2)
        self.assertEqual(self._mock_handler._route_response_headers[
            "X-Proxy-Route-Actual-Model"], _ps.MODEL_NAME)

    def test_provider_breaker_trips_after_max_failures(self):
        """MAX_CLOUD_FAILS provider failures trip only that provider's cooldown."""
        import time
        stage = self._stage()
        for _ in range(_ps.PROXY_ROUTE_MAX_CLOUD_FAILS):
            ctx = self._make_ctx(model="m1", fallbacks=[])
            def _raise_503(req, timeout=None):
                raise urllib.error.HTTPError(
                    req.full_url, 503, "down", {}, io.BytesIO(b"{}"))
            with patch("pipeline.urllib.request.urlopen", side_effect=_raise_503):
                with patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", False):
                    stage.process(ctx)
        with _ps._state_lock:
            self.assertIn("p1", _ps._PROVIDER_COOLDOWN_START)
            self.assertNotIn("p2", _ps._PROVIDER_COOLDOWN_START)


class TestCatalogRequestQuirks(unittest.TestCase):
    """Catalog request_quirks applied by FormatConverter (Phase B/C)."""

    def _ctx(self, target, cloud_model):
        ctx = PipelineContext(
            messages=[{"role": "user", "content": "hi"}],
            body={"max_tokens": 64, "temperature": 0.7},
            is_stream=False)
        ctx._route_target = target
        ctx._route_cloud_model = cloud_model
        return ctx

    def test_kimi_thinking_only_forces_temperature_1(self):
        """kimi thinking-only models reject temperature != 1 (live 400 found)."""
        ctx = FormatConverter().process(self._ctx("cloud", "k3"))
        self.assertEqual(ctx.openai_body["model"], "k3")
        self.assertEqual(ctx.openai_body["temperature"], 1)

    def test_temperature_override_beats_client_value(self):
        ctx = FormatConverter().process(self._ctx("cloud", "kimi-for-coding"))
        self.assertEqual(ctx.openai_body["temperature"], 1)

    def test_non_quirk_model_keeps_temperature(self):
        ctx = FormatConverter().process(self._ctx("cloud", "deepseek-flash"))
        self.assertEqual(ctx.openai_body["temperature"], 0.7)
        self.assertEqual(ctx.openai_body["thinking"], {"type": "disabled"})


# ===========================================================================
# Phase D: anthropic-protocol cloud dispatch
# ===========================================================================

class TestAnthropicProtocolDispatch(unittest.TestCase):
    """provider.protocol=anthropic dispatch: URL/headers/body + client-protocol skip."""

    CATALOG = {
        "providers": {
            "zai": {
                "protocol": "anthropic",
                "base_url": "https://open.example/v4",          # openai pay-per-use (unused)
                "anthropic_base_url": "https://zai.example/api/anthropic",
                "anthropic_key_env": "ZAI_KEY",
                "key_env": "ZHIPU_KEY",                          # different key per system
                "anthropic_compatible": True,
                "concurrent": 1,
            },
            "p2": {"base_url": "https://p2.example/v1", "key_env": "P2_KEY", "concurrent": 1},
            "local": {"base_url_env": "LLAMA_BASE_URL", "key_env": "LLAMA_API_KEY",
                      "concurrent_env": "PROXY_MAX_CONCURRENT"},
        },
        "models": {
            "glm-x": {"provider": "zai", "tier": "flagship"},
            "m2": {"provider": "p2", "tier": "flagship"},
            "local-default": {"provider": "local", "tier": "standard"},
        },
        "routes": {
            "claude-sonnet-4-6": {"route_bias": "auto", "cloud_model": "glm-x",
                                  "behavior": "prefer", "threshold_factor": 1.0,
                                  "memory_bias": 0},
        },
        "defaults": {"cloud_model": "glm-x"},
    }

    def setUp(self):
        import os
        import tempfile
        import model_registry
        self._model_registry = model_registry
        self._tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self._tmp.name, "models.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.CATALOG, f)
        model_registry._reset()
        assert model_registry.load(path=path, env_cloud_model_getter=lambda: "glm-x")
        self._patches = [
            patch.object(_ps, "ZAI_KEY", "sk-zai", create=True),
            patch.object(_ps, "P2_KEY", "sk-p2", create=True),
            patch.object(_ps, "PROXY_ROUTE_FALLBACK_ENABLED", True),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._restore)
        # L-63: 本类 stream 用例的 mock usage 会流经
        # _accumulate_route_daily_cost 把模块级日成本覆写成 MagicMock
        # （泄漏到同进程后续模块 → admin /status 格式化爆炸）。
        self._orig_route_daily_cost = getattr(_ps, "_route_daily_cost", None)
        self._mock_handler = MagicMock()
        self._mock_handler._handle_streaming_response = MagicMock()
        self._mock_handler._handle_non_streaming_response = MagicMock()
        self._mock_handler._handle_anthropic_stream_passthrough = MagicMock()
        self._mock_handler._handle_anthropic_response = MagicMock()
        self._mock_handler._respond_json = MagicMock()
        self._mock_handler._route_response_headers = None
        self._mock_handler._openai_mode = False
        _ps._cloud_fail_count.clear()
        _ps._cloud_cooldown_start.clear()
        _ps._PROVIDER_FAIL_COUNT.clear()
        _ps._PROVIDER_COOLDOWN_START.clear()

    def _restore(self):
        _ps._PROVIDER_FAIL_COUNT.clear()
        _ps._PROVIDER_COOLDOWN_START.clear()
        # L-63: 复原日成本累加器（mock usage 污染，见 setUp 注）
        _ps._route_daily_cost = self._orig_route_daily_cost
        self._tmp.cleanup()
        self._model_registry._reset()
        self._model_registry.load(
            env_cloud_model_getter=lambda: _ps.PROXY_CLOUD_MODEL)

    def _make_ctx(self, target="cloud", model="glm-x", fallbacks=None, stream=False):
        ctx = PipelineContext(
            body={"model": "claude-sonnet-4-6", "max_tokens": 64,
                  "messages": [{"role": "user", "content": "hi"}]},
            messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            is_stream=stream, total_chars=100, session_id="s_anthropic",
            openai_body={"model": model, "messages": [{"role": "user", "content": "hi"}],
                         "max_tokens": 64, "stream": stream},
        )
        ctx._route_target = target
        ctx._route_cloud_model = model
        ctx._route_fallback_models = list(fallbacks or [])
        return ctx

    def _mock_urlopen(self):
        m = MagicMock()
        m.status = 200
        m.read.return_value = json.dumps({
            "id": "msg_x", "type": "message", "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }).encode("utf-8")
        return m

    def test_anthropic_dispatch_url_headers_body(self):
        stage = BackendDispatcher(llama_lock=MagicMock(), cloud_lock=MagicMock(),
                                  handler=self._mock_handler)
        ctx = self._make_ctx()
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen()) as mo:
            stage.process(ctx)
        req = mo.call_args[0][0]
        self.assertTrue(str(req.full_url).endswith("/v1/messages"), req.full_url)
        self.assertIn("zai.example", str(req.full_url))
        # urllib normalizes header names via .capitalize() → "X-api-key"
        self.assertEqual(req.headers.get("X-api-key"), "sk-zai")  # subscription key, not ZHIPU_KEY
        self.assertEqual(req.headers.get("Anthropic-version"), "2023-06-01")
        sent = json.loads(req.data.decode("utf-8"))
        self.assertEqual(sent["model"], "glm-x")
        # Anthropic-format messages (content blocks), produced via the tested
        # convert_openai_request_to_anthropic round-trip.
        self.assertEqual(sent["messages"][0]["role"], "user")
        self._mock_handler._handle_anthropic_response.assert_called_once()
        # proxy_route attribution injected into the relayed body
        relayed = json.loads(
            self._mock_handler._handle_anthropic_response.call_args[0][1])
        self.assertEqual(relayed["proxy_route"]["actual_model"], "glm-x")
        self.assertEqual(ctx._route_provider, "zai")

    def test_openai_mode_client_skips_anthropic_candidate(self):
        """OpenAI-protocol clients can't consume anthropic backends — chain falls through."""
        self._mock_handler._openai_mode = True
        stage = BackendDispatcher(llama_lock=MagicMock(), cloud_lock=MagicMock(),
                                  handler=self._mock_handler)
        ctx = self._make_ctx(model="glm-x", fallbacks=["m2"])
        with patch("pipeline.urllib.request.urlopen",
                   return_value=self._mock_urlopen()) as mo:
            stage.process(ctx)
        url = str(mo.call_args[0][0].full_url)
        self.assertIn("p2.example/v1/chat/completions", url)   # openai fallback served
        self.assertEqual(ctx._route_provider, "p2")

    def test_anthropic_stream_uses_passthrough(self):
        stage = BackendDispatcher(llama_lock=MagicMock(), cloud_lock=MagicMock(),
                                  handler=self._mock_handler)
        ctx = self._make_ctx(stream=True)
        with patch("pipeline.urllib.request.urlopen", return_value=self._mock_urlopen()):
            stage.process(ctx)
        self._mock_handler._handle_anthropic_stream_passthrough.assert_called_once()
        self._mock_handler._handle_anthropic_response.assert_not_called()


class TestReasoningEffortPassthrough(unittest.TestCase):
    """Effort 贯通: output_config.effort → 按模型 levels 映射 → openai_body.reasoning_effort."""

    def _ctx(self, body_extra, cloud_model="k3"):
        body = {"model": "claude-sonnet-4-6", "max_tokens": 64}
        body.update(body_extra)
        ctx = PipelineContext(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            body=body, is_stream=False)
        ctx._route_target = "cloud"
        ctx._route_cloud_model = cloud_model
        return ctx

    def test_map_effort_exact_and_step_up(self):
        from pipeline import _map_effort_to_levels
        kimi = ["low", "high", "max"]
        self.assertEqual(_map_effort_to_levels("low", kimi), "low")
        self.assertEqual(_map_effort_to_levels("high", kimi), "high")
        self.assertEqual(_map_effort_to_levels("max", kimi), "max")
        # medium/xhigh 不在 kimi 集合 → 就近向上取（质量保守）
        self.assertEqual(_map_effort_to_levels("medium", kimi), "high")
        self.assertEqual(_map_effort_to_levels("xhigh", kimi), "max")
        # 向下回退（后端只有更低档时）
        self.assertEqual(_map_effort_to_levels("xhigh", ["low", "medium"]), "medium")
        self.assertIsNone(_map_effort_to_levels("bogus", kimi))
        self.assertIsNone(_map_effort_to_levels("high", []))

    def test_kimi_model_gets_mapped_effort(self):
        ctx = FormatConverter().process(
            self._ctx({"output_config": {"effort": "xhigh"}}, cloud_model="k3"))
        self.assertEqual(ctx.openai_body["reasoning_effort"], "max")  # kimi: xhigh→max

    def test_openai_reasoning_effort_normalized(self):
        """OpenAI 协议顶层 reasoning_effort（经入口归一为 output_config）同样生效。"""
        ctx = FormatConverter().process(
            self._ctx({"reasoning_effort": "low"}, cloud_model="kimi-for-coding"))
        self.assertEqual(ctx.openai_body["reasoning_effort"], "low")

    def test_backend_without_levels_gets_nothing(self):
        ctx = FormatConverter().process(
            self._ctx({"output_config": {"effort": "high"}},
                      cloud_model="deepseek-v4-flash"))
        self.assertNotIn("reasoning_effort", ctx.openai_body)

    def test_no_client_value_no_injection(self):
        ctx = FormatConverter().process(self._ctx({}, cloud_model="k3"))
        self.assertNotIn("reasoning_effort", ctx.openai_body)

    def test_converter_openai_to_anthropic_effort_nested(self):
        from message_converter import convert_openai_request_to_anthropic
        out = convert_openai_request_to_anthropic(
            {"model": "k3", "max_tokens": 8, "reasoning_effort": "low",
             "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(out.get("output_config", {}).get("effort"), "low")
        self.assertNotIn("reasoning_effort", out)  # 顶层杂键不得进入 Anthropic 载荷


class TestLocalReasoningEffortPolicy(unittest.TestCase):
    """DEF-340：本地 reasoning effort 面（基线策略 / 显式 header 通道 / E2 本地开关）。

    缺省三旋钮＝补目录档位前的行为（代理不发 effort）；本地模型有目录档位时，
    客户端 effort（claude CLI 每轮带 high）不得被直接透传。
    """

    MODEL = "test/local-q4"
    LEVELS = ["none", "low", "high", "xhigh"]

    def _ctx(self, header="", body_extra=None, route_disabled=False, target="local"):
        body = {"model": "claude-sonnet-4-6", "max_tokens": 32000,
                "output_config": {"effort": "high"}, "thinking": {"type": "adaptive"}}
        body.update(body_extra or {})
        ctx = PipelineContext(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            body=body, is_stream=False)
        ctx._route_target = target
        ctx._effort_header_override = header
        ctx._route_thinking_disabled = route_disabled
        ctx.session_id = "sess_effort_test"
        return ctx

    def _run(self, ctx, levels=LEVELS, policy="engine_default", override=False,
             e2=False, e2_local=False, saturated=False, cloud_model="k3",
             real_catalog=False):
        import model_registry
        ctx._route_cloud_model = cloud_model
        entry = ({"provider": "local",
                  "capabilities": {"reasoning_effort_levels": list(levels)},
                  "request_quirks": {}} if levels is not None else None)

        def _get_model(name):
            if entry is not None and name == self.MODEL:
                return json.loads(json.dumps(entry))
            return None
        patches = [
            patch.object(_ps, "MODEL_NAME", self.MODEL),
            patch.object(_ps, "PROXY_LOCAL_REASONING_EFFORT", policy),
            patch.object(_ps, "PROXY_REASONING_EFFORT_OVERRIDE_ENABLED", override),
            patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", e2),
            patch.object(_ps, "PROXY_FNF_ESCALATION_LOCAL_ENABLED", e2_local),
            patch("loop_detection._fnfb_session_total",
                  return_value=99 if saturated else 0),
        ]
        if not real_catalog:
            patches.append(patch.object(model_registry, "get_model", side_effect=_get_model))
        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in patches]
            out = FormatConverter().process(ctx)
        out._e2_consulted = mocks[5].called
        return out

    # ---- 缺省＝今日行为 ----

    def test_default_policy_does_not_forward_client_high(self):
        """陷阱回归：本地模型有档位时，客户端 effort=high 不得被直接透传。"""
        ctx = self._run(self._ctx())
        self.assertNotIn("reasoning_effort", ctx.openai_body)
        self.assertEqual(ctx._effort_source, "")

    def test_default_policy_without_catalog_entry(self):
        ctx = self._run(self._ctx(), levels=None)
        self.assertNotIn("reasoning_effort", ctx.openai_body)
        self.assertEqual(ctx._effort_source, "")

    def test_e2_not_armed_locally_by_default(self):
        """补档位不得作为副作用解锁 E2：本地 E2 开关缺省关 ⇒ 饱和会话也不升档。"""
        ctx = self._run(self._ctx(), policy="client", e2=True, saturated=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "high")
        self.assertFalse(ctx._e2_consulted)

    # ---- 显式 header 通道 ----

    def test_header_ignored_when_channel_disabled(self):
        ctx = self._run(self._ctx(header="low"), override=False)
        self.assertNotIn("reasoning_effort", ctx.openai_body)
        self.assertEqual(ctx._effort_source, "")

    def test_header_none_disables_thinking(self):
        ctx = self._run(self._ctx(header="none"), override=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "none")
        self.assertEqual(ctx.openai_body.get("thinking"), {"type": "disabled"})
        self.assertEqual(ctx._effort_source, "header")

    def test_header_off_alias_normalized(self):
        ctx = self._run(self._ctx(header="Off"), override=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "none")

    def test_header_overrides_fixed_policy(self):
        ctx = self._run(self._ctx(header="xhigh"), policy="low", override=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "xhigh")
        self.assertEqual(ctx._effort_source, "header")

    def test_header_invalid_value_falls_back_to_policy(self):
        ctx = self._run(self._ctx(header="bogus"), policy="low", override=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "low")
        self.assertEqual(ctx._effort_source, "fixed")

    def test_header_without_levels_not_applied(self):
        ctx = self._run(self._ctx(header="low"), levels=None, override=True)
        self.assertNotIn("reasoning_effort", ctx.openai_body)
        self.assertEqual(ctx._effort_source, "")

    def test_header_never_touches_cloud_route(self):
        ctx = self._run(self._ctx(header="none", target="cloud"), override=True,
                        real_catalog=True)
        # 云端路径逐字不变：客户端 high 经 k3 档位映射
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "high")
        self.assertEqual(ctx._effort_source, "")

    # ---- 固定档 / client 策略 ----

    def test_fixed_policy_pins_level(self):
        ctx = self._run(self._ctx(), policy="low")
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "low")
        self.assertEqual(ctx._effort_source, "fixed")

    def test_fixed_policy_is_e2_proof(self):
        ctx = self._run(self._ctx(), policy="low", e2=True, e2_local=True, saturated=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "low")
        self.assertFalse(ctx._e2_consulted)

    def test_invalid_policy_falls_back_to_engine_default(self):
        ctx = self._run(self._ctx(), policy="bogus")
        self.assertNotIn("reasoning_effort", ctx.openai_body)

    def test_client_policy_forwards_client_effort(self):
        ctx = self._run(self._ctx(), policy="client")
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "high")
        self.assertEqual(ctx._effort_source, "client")

    def test_client_policy_maps_unsupported_level(self):
        """max 不在本地档位 ⇒ 就近向下取 xhigh（沿用 _map_effort_to_levels 口径）。"""
        ctx = self._run(self._ctx(body_extra={"output_config": {"effort": "max"}}),
                        policy="client")
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "xhigh")

    def test_client_policy_thinking_disabled_is_none(self):
        """SWE_CLI_MAX_THINKING_TOKENS=0 的 CLI 形态：thinking:disabled ⇒ effort none。"""
        ctx = self._run(self._ctx(body_extra={"thinking": {"type": "disabled"},
                                               "output_config": {}}), policy="client")
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "none")
        self.assertEqual(ctx.openai_body.get("thinking"), {"type": "disabled"})

    def test_client_policy_without_client_value_sends_nothing(self):
        ctx = self._run(self._ctx(body_extra={"output_config": {},
                                              "thinking": {"type": "adaptive"}}),
                        policy="client")
        self.assertNotIn("reasoning_effort", ctx.openai_body)

    def test_route_thinking_disabled_wins_over_everything(self):
        """haiku 档路由级直答优先：前段已发 effort none，策略与 header 都不覆盖。"""
        ctx = self._run(self._ctx(header="high", route_disabled=True),
                        policy="high", override=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "none")
        self.assertEqual(ctx._effort_source, "")

    # ---- E2 本地开关 ----

    def test_e2_bumps_locally_only_with_local_flag(self):
        ctx = self._run(self._ctx(), policy="client", e2=True, e2_local=True, saturated=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "xhigh")
        self.assertEqual(ctx._effort_source, "e2")

    def test_e2_never_overrides_route_thinking_disabled(self):
        """本地 E2 开启时也不得越过路由级直答（haiku 档必须保持 effort none）。"""
        ctx = self._run(self._ctx(route_disabled=True), e2=True, e2_local=True, saturated=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "none")
        self.assertFalse(ctx._e2_consulted)

    def test_e2_never_escalates_explicit_no_thinking(self):
        """显式关思考（客户端 thinking:disabled）不被 E2 升档——与路由级直答同口径。"""
        off = {"thinking": {"type": "disabled"}}
        out = self._run(self._ctx(body_extra=off), policy="client",
                        e2=True, e2_local=True, saturated=True)
        self.assertEqual(out.openai_body["reasoning_effort"], "none")
        self.assertEqual(out._effort_source, "client")
        out = self._run(self._ctx(body_extra=off), policy="engine_default",
                        e2=True, e2_local=True, saturated=True)
        self.assertNotIn("reasoning_effort", out.openai_body)
        self.assertEqual(out._effort_source, "")

    def test_e2_cloud_path_unchanged(self):
        """回归锚：云端 E2 行为逐字不变（k3 low→high），不受本地开关影响。"""
        ctx = self._run(self._ctx(target="cloud",
                                  body_extra={"output_config": {"effort": "low"}}),
                        e2=True, saturated=True, real_catalog=True)
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "high")

    # ---- 映射纯函数 ----

    def test_map_none_requires_backend_support(self):
        from pipeline import _map_effort_to_levels, _effort_normalized
        self.assertEqual(_map_effort_to_levels("none", ["none", "low"]), "none")
        self.assertIsNone(_map_effort_to_levels("none", ["low", "high"]))  # glm「无 disabled」
        self.assertEqual(_map_effort_to_levels("low", ["none", "low", "high"]), "low")
        self.assertEqual(_effort_normalized("off"), "none")
        self.assertEqual(_effort_normalized(" engine_default "), "")
        self.assertEqual(_effort_normalized("XHigh"), "xhigh")

    # ---- 入口留存与响应头 ----

    def test_request_parser_keeps_raw_header_value(self):
        body = {"model": "claude-sonnet-4-6", "max_tokens": 64, "messages": [],
                "_x_proxy_reasoning_effort": "  Low "}
        ctx = RequestParser().process(PipelineContext(body=body))
        self.assertEqual(ctx._effort_header_override, "Low")

    def test_request_parser_default_empty(self):
        ctx = RequestParser().process(PipelineContext(
            body={"model": "claude-sonnet-4-6", "max_tokens": 64, "messages": []}))
        self.assertEqual(ctx._effort_header_override, "")

    def test_response_header_only_when_explicit(self):
        stage = BackendDispatcher(llama_lock=MagicMock(), cloud_lock=MagicMock(),
                                  handler=MagicMock())
        applied = self._run(self._ctx(), policy="low")
        stage._set_route_headers(applied)
        self.assertEqual(stage._handler._route_response_headers.get("X-Proxy-Effort-Applied"), "low")

        stage2 = BackendDispatcher(llama_lock=MagicMock(), cloud_lock=MagicMock(),
                                   handler=MagicMock())
        plain = self._run(self._ctx())          # 缺省策略：响应头面零变化
        stage2._set_route_headers(plain)
        self.assertNotIn("X-Proxy-Effort-Applied", stage2._handler._route_response_headers)
        self.assertEqual(len(stage2._handler._route_response_headers), 4)

    def test_status_reports_process_truth(self):
        from admin_server import _reasoning_effort_status
        with patch.object(_ps, "MODEL_NAME", "local-default"), \
                patch.object(_ps, "PROXY_LOCAL_REASONING_EFFORT", "low"), \
                patch.object(_ps, "PROXY_REASONING_EFFORT_OVERRIDE_ENABLED", True):
            st = _reasoning_effort_status()
        self.assertEqual(st["policy"], "low")
        self.assertTrue(st["override_channel_enabled"])
        self.assertFalse(st["e2_local_enabled"])
        self.assertTrue(st["local_model_in_catalog"])
        # local-default 条目无 reasoning_effort_levels ⇒ None（任何策略都无法生效）
        self.assertIsNone(st["local_levels"])


class TestEffortRerouteReformat(unittest.TestCase):
    """DEF-340：改派（云端↔本地回落）后 thinking/effort 按新目标重定（纯函数）。

    FormatConverter 只按请求进入时的目标定这两字段；BackendDispatcher 改派只换
    model。重定＝回到透传基线 → 新目标的 thinking 前置规则 → 同一个 effort 决策。
    """

    MODEL = "test/local-q4"
    LOCAL = {"provider": "local",
             "capabilities": {"reasoning_effort_levels": ["none", "low", "high", "xhigh"]},
             "request_quirks": {}}
    CLOUD = {"provider": "deepseek",
             "capabilities": {"reasoning_effort_levels": ["low", "medium", "high"]},
             "request_quirks": {}}

    def _reformat(self, body_fields, entry, is_local, client=None, header="",
                  route_nothink=False, **knobs):
        """client 里取值为 None 的键＝客户端没带该字段。E2 饱和计数恒打桩为 99。"""
        client_body = {"model": "claude-sonnet-4-6", "max_tokens": 32000,
                       "output_config": {"effort": "high"}, "thinking": {"type": "adaptive"}}
        for k, v in (client or {}).items():
            if v is None:
                client_body.pop(k, None)
            else:
                client_body[k] = v
        ctx = PipelineContext(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            body=client_body, is_stream=False)
        ctx._route_target = "local" if is_local else "cloud"
        ctx._effort_header_override = header
        ctx._route_thinking_disabled = route_nothink
        ctx.session_id = "sess_reroute"
        body = {"model": self.MODEL if is_local else "deepseek-flash", "messages": [],
                **body_fields}
        base = {"LOCAL_REASONING_EFFORT": "engine_default",
                "REASONING_EFFORT_OVERRIDE_ENABLED": False,
                "FNF_ESCALATION_ENABLED": False,
                "FNF_ESCALATION_LOCAL_ENABLED": False}
        base.update(knobs)
        with ExitStack() as stack:
            for k, v in base.items():
                stack.enter_context(patch.object(_ps, "PROXY_" + k, v))
            stack.enter_context(patch("loop_detection._fnfb_session_total", return_value=99))
            _reformat_effort_for_reroute(ctx, body, entry, is_local)
        return ctx, body

    # ---- 云端 → 本地 ----

    def test_to_local_default_policy_strips_cloud_effort(self):
        ctx, body = self._reformat(
            {"thinking": {"type": "disabled"}, "reasoning_effort": "high"}, self.LOCAL, True)
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertEqual(ctx._effort_source, "")

    def test_to_local_without_catalog_entry(self):
        """本地模型无目录档位：策略无法落档 ⇒ 引擎缺省（WARN 不静默）。"""
        ctx, body = self._reformat(
            {"thinking": {"type": "disabled"}, "reasoning_effort": "high"}, None, True,
            LOCAL_REASONING_EFFORT="high")
        self.assertNotIn("reasoning_effort", body)

    def test_to_local_client_policy_forwards_client_effort(self):
        ctx, body = self._reformat({"reasoning_effort": "max"}, self.LOCAL, True,
                                   LOCAL_REASONING_EFFORT="client")
        self.assertEqual(body["reasoning_effort"], "high")      # 按本地档位映射
        self.assertEqual(ctx._effort_source, "client")

    def test_to_local_fixed_policy(self):
        ctx, body = self._reformat({"reasoning_effort": "high"}, self.LOCAL, True,
                                   LOCAL_REASONING_EFFORT="low")
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(ctx._effort_source, "fixed")

    def test_to_local_header_wins(self):
        ctx, body = self._reformat({"reasoning_effort": "high"}, self.LOCAL, True,
                                   header="none", REASONING_EFFORT_OVERRIDE_ENABLED=True,
                                   LOCAL_REASONING_EFFORT="low")
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(ctx._effort_source, "header")

    def test_to_local_header_ignored_when_channel_off(self):
        ctx, body = self._reformat({"reasoning_effort": "high"}, self.LOCAL, True,
                                   header="none", LOCAL_REASONING_EFFORT="low")
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(ctx._effort_source, "fixed")

    def test_to_local_no_client_thinking_drops_cloud_only_disabled(self):
        """客户端没带 thinking：云端加的 thinking:disabled 不带入本地（整键移除）。"""
        ctx, body = self._reformat({"thinking": {"type": "disabled"},
                                    "reasoning_effort": "high"}, self.LOCAL, True,
                                   client={"thinking": None})
        self.assertNotIn("thinking", body)
        self.assertNotIn("reasoning_effort", body)

    def test_to_local_route_nothink_kept(self):
        """路由级直答：云端路径把 none 改写成了客户端 high，回落本地须恢复 none。"""
        ctx, body = self._reformat({"reasoning_effort": "high"}, self.LOCAL, True,
                                   route_nothink=True)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(ctx._effort_source, "")

    def test_to_local_strips_cloud_e2_value(self):
        """本地面 E2 缺省关：云端带来的升档值被剥离后不得在本地被重新升档。"""
        ctx, body = self._reformat({"reasoning_effort": "xhigh"}, self.LOCAL, True,
                                   FNF_ESCALATION_ENABLED=True)
        self.assertNotIn("reasoning_effort", body)

    def test_to_local_e2_only_with_local_flag(self):
        ctx, body = self._reformat({"reasoning_effort": "xhigh"}, self.LOCAL, True,
                                   FNF_ESCALATION_ENABLED=True,
                                   FNF_ESCALATION_LOCAL_ENABLED=True)
        self.assertEqual(body["reasoning_effort"], "xhigh")     # 引擎缺省 + 饱和 ⇒ 最高档
        self.assertEqual(ctx._effort_source, "e2")

    # ---- 本地 → 云端 ----

    def _local_body(self):
        return {"thinking": {"type": "disabled"}, "reasoning_effort": "none",
                "reasoning_budget_tokens": 4096}

    def test_to_cloud_drops_local_pin(self):
        ctx, body = self._reformat(self._local_body(), self.CLOUD, False)
        self.assertEqual(body["reasoning_effort"], "high")      # 客户端 effort 按云端档位映射
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertNotIn("reasoning_budget_tokens", body)
        self.assertEqual(ctx._effort_source, "")

    def test_to_cloud_out_of_levels_sends_nothing(self):
        """客户端 effort=none 而云端档位不含 none ⇒ 不发（档位外的值会被云端拒收）。"""
        ctx, body = self._reformat(self._local_body(), self.CLOUD, False,
                                   client={"output_config": {"effort": "none"}})
        self.assertNotIn("reasoning_effort", body)

    def test_to_cloud_without_levels(self):
        ctx, body = self._reformat(self._local_body(), None, False)
        self.assertNotIn("reasoning_effort", body)
        self.assertNotIn("reasoning_budget_tokens", body)

    def test_to_cloud_applies_cloud_quirk(self):
        entry = dict(self.CLOUD, request_quirks={"force_thinking_disabled": True})
        # 本地固定档 low（未关思考）作预置态——云端 quirk 的 disabled 才可区分
        ctx, body = self._reformat({"thinking": {"type": "adaptive"}, "reasoning_effort": "low"},
                                   entry, False)
        self.assertEqual(body["thinking"], {"type": "disabled"})

    def test_to_cloud_keeps_client_passthrough_thinking(self):
        ctx, body = self._reformat({"reasoning_effort": "none"}, self.CLOUD, False,
                                   client={"thinking": {"type": "enabled", "budget_tokens": 2048}})
        self.assertEqual(body["thinking"], {"type": "enabled", "budget_tokens": 2048})

    def test_to_cloud_header_never_applies(self):
        """显式 header 通道仅作用本地：回落云端不受其影响。"""
        ctx, body = self._reformat({"reasoning_effort": "none"}, self.CLOUD, False,
                                   header="none", REASONING_EFFORT_OVERRIDE_ENABLED=True)
        self.assertEqual(body["reasoning_effort"], "high")

    def test_to_cloud_e2_is_cloud_semantics(self):
        ctx, body = self._reformat({"reasoning_effort": "low"}, self.CLOUD, False,
                                   client={"output_config": {"effort": "low"}},
                                   FNF_ESCALATION_ENABLED=True)
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertEqual(ctx._effort_source, "")

    def test_idempotent_across_candidates(self):
        """云端候选链逐个重定：每次都从透传基线出发（不沿用上一候选的值）。"""
        with patch.object(_ps, "PROXY_FNF_ESCALATION_ENABLED", False):
            ctx, body = self._reformat(self._local_body(), self.CLOUD, False)
            first_effort = body["reasoning_effort"]
            _reformat_effort_for_reroute(ctx, body, dict(self.CLOUD, request_quirks={
                "force_thinking_disabled": True}), False)
            self.assertEqual(body["reasoning_effort"], first_effort)
            self.assertEqual(body["thinking"], {"type": "disabled"})
            _reformat_effort_for_reroute(ctx, body, self.CLOUD, False)   # 再回到普通候选
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertNotIn("reasoning_budget_tokens", body)


class TestMinMaxTokensFloor(unittest.TestCase):
    """F1: thinking-only 模型 max_tokens 下限（GLM 空响应修复）."""

    def _convert(self, max_tokens, model="glm-5.2"):
        body = {"model": "claude-opus-4-7", "max_tokens": max_tokens}
        ctx = PipelineContext(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            body=body, is_stream=False)
        ctx._route_target = "cloud"
        ctx._route_cloud_model = model
        return FormatConverter().process(ctx)

    def test_small_max_tokens_floored(self):
        ctx = self._convert(1000)
        self.assertEqual(ctx.openai_body["max_tokens"], 8192)

    def test_large_max_tokens_untouched(self):
        ctx = self._convert(32000)
        self.assertEqual(ctx.openai_body["max_tokens"], 32000)

    def test_model_without_quirk_untouched(self):
        ctx = self._convert(1000, model="deepseek-v4-flash")
        self.assertEqual(ctx.openai_body["max_tokens"], 1000)

    def test_cloud_floor_does_not_sync_body(self):
        """云端口径不变：模型级下限只抬引擎上限，不动代理截断阈值（body.max_tokens）。"""
        ctx = self._convert(1000)
        self.assertEqual(ctx.openai_body["max_tokens"], 8192)
        self.assertEqual(ctx.body["max_tokens"], 1000)

    # ---- DEF-340：本地条目的模型级下限与代理截断阈值同步 ----

    LOCAL_MODEL = "test/local-q4"
    LOCAL_ENTRY = {"provider": "local", "request_quirks": {"min_max_tokens": 3000}}

    def _convert_local(self, max_tokens, route_floor=0, entry=LOCAL_ENTRY):
        """本地请求：entry＝现役本地模型的目录条目（None＝补条目之前）。"""
        import model_registry
        body = {"model": "claude-sonnet-4-6", "max_tokens": max_tokens}
        ctx = PipelineContext(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            body=body, is_stream=False)
        ctx._route_target = "local"
        ctx._route_min_max_tokens = route_floor
        real = model_registry.get_model
        with patch.object(_ps, "MODEL_NAME", self.LOCAL_MODEL), \
             patch.object(model_registry, "get_model", side_effect=lambda n: (
                 dict(entry) if n == self.LOCAL_MODEL and entry is not None else real(n))):
            return FormatConverter().process(ctx)

    def test_local_floor_syncs_truncation_threshold(self):
        """回归：模型级下限先于路由级触发时，body.max_tokens 仍须抬到下限。

        停在客户端原值 ⇒ 代理硬上限从 2×下限 掉到 2×原值，放宽后的输出会被代理截掉。
        """
        ctx = self._convert_local(1024, route_floor=3000)
        self.assertEqual(ctx.openai_body["max_tokens"], 3000)
        self.assertEqual(ctx.body["max_tokens"], 3000)

    def test_local_floor_without_route_floor_syncs_too(self):
        ctx = self._convert_local(8)
        self.assertEqual(ctx.openai_body["max_tokens"], 3000)
        self.assertEqual(ctx.body["max_tokens"], 3000)

    def test_local_large_max_tokens_untouched(self):
        ctx = self._convert_local(32000)
        self.assertEqual(ctx.openai_body["max_tokens"], 32000)
        self.assertEqual(ctx.body["max_tokens"], 32000)

    def test_local_without_entry_untouched(self):
        """补条目之前的行为：无模型级下限 ⇒ 引擎上限与截断阈值都按客户端原值。"""
        ctx = self._convert_local(1024, entry=None)
        self.assertEqual(ctx.openai_body["max_tokens"], 1024)
        self.assertEqual(ctx.body["max_tokens"], 1024)

    def test_route_floor_alone_still_syncs(self):
        """无模型级下限时路由级下限照旧同步（既有行为不变）。"""
        ctx = self._convert_local(1024, route_floor=3000, entry=None)
        self.assertEqual(ctx.openai_body["max_tokens"], 3000)
        self.assertEqual(ctx.body["max_tokens"], 3000)


class TestThinkingBudgetGuard(unittest.TestCase):
    """思考预算护栏（2026-10-29，社区标准：预算 + 强制 think-end）.

    G1 分账: 引擎级 reasoning_budget_tokens + max_tokens 抬到 budget+reserve
             （思考与答案不再共享一个池——共享池是「思考烧穿→正文空」根因）。
    G2 降级: 非流式「有 reasoning 无正文且 finish_reason=length」→ 关思考重试一次，
             失败/无改善 → 原样返回（fail-open）。
    """

    def _ctx(self, target="local", max_tokens=256):
        body = {"model": "claude-haiku-4-5", "max_tokens": max_tokens}
        ctx = PipelineContext(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            body=body, is_stream=False)
        ctx._route_target = target
        ctx.openai_body = {}
        return ctx

    # ---------------- G1 分账 ----------------

    def test_local_injects_budget_and_raises_max_tokens(self):
        ctx = self._ctx()
        with patch.object(_ps, "PROXY_THINKING_BUDGET_TOKENS", 1024), \
             patch.object(_ps, "PROXY_THINKING_ANSWER_RESERVE", 512):
            FormatConverter().process(ctx)
        self.assertEqual(ctx.openai_body.get("reasoning_budget_tokens"), 1024)
        self.assertEqual(ctx.openai_body.get("max_tokens"), 1536)  # 1024+512

    def test_cloud_route_not_injected(self):
        ctx = self._ctx(target="cloud")
        with patch.object(_ps, "PROXY_THINKING_BUDGET_TOKENS", 1024), \
             patch.object(_ps, "PROXY_THINKING_ANSWER_RESERVE", 512):
            FormatConverter().process(ctx)
        self.assertNotIn("reasoning_budget_tokens", ctx.openai_body)

    def test_zero_budget_no_change(self):
        ctx = self._ctx(max_tokens=256)
        with patch.object(_ps, "PROXY_THINKING_BUDGET_TOKENS", 0), \
             patch.object(_ps, "PROXY_THINKING_ANSWER_RESERVE", 0):
            FormatConverter().process(ctx)
        self.assertNotIn("reasoning_budget_tokens", ctx.openai_body)
        self.assertEqual(ctx.openai_body.get("max_tokens"), 256)

    def test_client_budget_not_lowered(self):
        ctx = self._ctx(max_tokens=8000)
        with patch.object(_ps, "PROXY_THINKING_BUDGET_TOKENS", 1024), \
             patch.object(_ps, "PROXY_THINKING_ANSWER_RESERVE", 512):
            FormatConverter().process(ctx)
        self.assertEqual(ctx.openai_body.get("max_tokens"), 8000)

    # ---------------- G2 降级重试 ----------------

    def _guard_ctx(self, target="local"):
        ctx = self._ctx(target=target)
        ctx.openai_body = {"model": "m", "messages": [], "max_tokens": 64}
        return ctx

    @staticmethod
    def _mock_resp(payload):
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        return resp

    @staticmethod
    def _empty_resp(finish="length", tool_calls=None, reasoning="思考中..."):
        msg = {"content": "", "reasoning_content": reasoning}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        return {"choices": [{"message": msg, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 64}}

    @staticmethod
    def _ok_resp():
        return {"choices": [{"message": {"content": "答案正文"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 8}}

    def _run_guard(self, ctx, resp, backend_resp=None, backend_exc=None):
        d = BackendDispatcher()
        patches = [
            patch.object(_ps, "PROXY_THINKING_GUARD_ENABLED", True),
            patch.object(_ps, "PROXY_THINKING_GUARD_MAX_RETRY", 1),
        ]
        if backend_exc is not None:
            patches.append(patch("pipeline.urllib.request.urlopen",
                                 side_effect=backend_exc))
        else:
            patches.append(patch("pipeline.urllib.request.urlopen",
                                 return_value=self._mock_resp(
                                     backend_resp or self._ok_resp())))
        with patches[0], patches[1], patches[2]:
            return d._thinking_guard_retry(ctx, resp, "http://x/v1", "k")

    def test_retries_and_uses_new_text(self):
        ctx = self._guard_ctx()
        out = self._run_guard(ctx, self._empty_resp())
        self.assertEqual(out["choices"][0]["message"]["content"], "答案正文")
        # 降级请求体必须关思考（社区三发）
        self.assertEqual(ctx.openai_body.get("thinking"), {"type": "disabled"})
        self.assertEqual(ctx.openai_body.get("reasoning_effort"), "none")
        self.assertEqual(ctx.openai_body.get("reasoning_budget_tokens"), 0)

    def test_effort_header_synced_to_none_on_retry(self):
        """DEF-340：降级重试实际以 none 运行——已登记的生效证据头同步；本来不带的不新增。"""
        for initial, expected in (({"X-Proxy-Effort-Applied": "low"}, "none"),
                                  ({"X-Proxy-Route-Target": "local"}, None)):
            ctx = self._ctx()
            handler = MagicMock()
            handler._route_response_headers = dict(initial)
            d = BackendDispatcher(handler=handler)
            with patch.object(_ps, "PROXY_THINKING_GUARD_ENABLED", True), \
                 patch.object(_ps, "PROXY_THINKING_GUARD_MAX_RETRY", 1), \
                 patch("pipeline.urllib.request.urlopen",
                       return_value=self._mock_resp(self._ok_resp())):
                d._thinking_guard_retry(ctx, self._empty_resp(), "http://x/v1", "k")
            self.assertEqual(handler._route_response_headers.get("X-Proxy-Effort-Applied"),
                             expected)
            self.assertEqual(len(handler._route_response_headers), len(initial))

    def test_no_retry_when_tool_calls_present(self):
        ctx = self._guard_ctx()
        resp = self._empty_resp(tool_calls=[{"id": "c1", "type": "function",
                                             "function": {"name": "f", "arguments": "{}"}}])
        out = self._run_guard(ctx, resp)
        self.assertIs(out, resp)  # 原样返回（工具调用即有效输出）

    def test_no_retry_when_finish_reason_stop(self):
        ctx = self._guard_ctx()
        resp = self._empty_resp(finish="stop")
        out = self._run_guard(ctx, resp)
        self.assertIs(out, resp)

    def test_no_retry_when_content_present(self):
        ctx = self._guard_ctx()
        resp = {"choices": [{"message": {"content": "有正文",
                                         "reasoning_content": "思考"},
                             "finish_reason": "length"}]}
        out = self._run_guard(ctx, resp)
        self.assertIs(out, resp)

    def test_cloud_route_not_retried(self):
        ctx = self._guard_ctx(target="cloud")
        resp = self._empty_resp()
        out = self._run_guard(ctx, resp)
        self.assertIs(out, resp)

    def test_fail_open_keeps_original_on_backend_error(self):
        ctx = self._guard_ctx()
        resp = self._empty_resp()
        out = self._run_guard(ctx, resp, backend_exc=RuntimeError("boom"))
        self.assertIs(out, resp)  # fail-open：原响应保留


class TestBackendDispatcherEffectiveTimeout(unittest.TestCase):
    """proactive 非流式超时钳制 (客户端超时−margin) 与流式宽松超时."""

    def setUp(self):
        self.dispatcher = BackendDispatcher()

    def _ctx(self, ct):
        return PipelineContext(client_timeout_s=ct)

    def test_proactive_clamps_below_client_timeout(self):
        with patch.object(_ps, "PROXY_BACKEND_TIMEOUT", 600), \
             patch.object(_ps, "PROXY_TIMEOUT_MARGIN_S", 30):
            t = self.dispatcher._effective_backend_timeout(self._ctx(300), proactive=True)
            self.assertEqual(t, 270)

    def test_proactive_never_exceeds_backend_timeout(self):
        with patch.object(_ps, "PROXY_BACKEND_TIMEOUT", 600), \
             patch.object(_ps, "PROXY_TIMEOUT_MARGIN_S", 30):
            t = self.dispatcher._effective_backend_timeout(self._ctx(900), proactive=True)
            self.assertEqual(t, 600)

    def test_proactive_unknown_client_timeout_uses_backend(self):
        with patch.object(_ps, "PROXY_BACKEND_TIMEOUT", 600), \
             patch.object(_ps, "PROXY_TIMEOUT_MARGIN_S", 30):
            t = self.dispatcher._effective_backend_timeout(self._ctx(0), proactive=True)
            self.assertEqual(t, 600)

    def test_streaming_keeps_generous_timeout(self):
        # 流式: prefill/首 token 不受限, stall 由流式空闲看门狗接管
        with patch.object(_ps, "PROXY_BACKEND_TIMEOUT", 600), \
             patch.object(_ps, "PROXY_TIMEOUT_MARGIN_S", 30):
            t = self.dispatcher._effective_backend_timeout(self._ctx(300), proactive=False)
            self.assertEqual(t, 600)

    def test_tiny_client_timeout_falls_back(self):
        with patch.object(_ps, "PROXY_BACKEND_TIMEOUT", 600), \
             patch.object(_ps, "PROXY_TIMEOUT_MARGIN_S", 30):
            t = self.dispatcher._effective_backend_timeout(self._ctx(20), proactive=True)
            self.assertEqual(t, 600)  # eff = -10 → 回退


class TestParseQuotaReset(unittest.TestCase):
    """方案 A: 从 provider rate-limit 错误消息解析配额重置时间 (UTC+8)."""

    def test_zai_1308_format(self):
        from datetime import timezone, timedelta
        import datetime as _dt
        msg = "Usage limit reached for 5 hour. Your limit will reset at 2026-08-29 13:04:56"
        ep = _parse_quota_reset_epoch(msg)
        expect = _dt.datetime(2026, 8, 29, 13, 4, 56,
                              tzinfo=timezone(timedelta(hours=8))).timestamp()
        self.assertEqual(ep, expect)

    def test_reset_with_seconds_optional(self):
        ep = _parse_quota_reset_epoch("limit reset at 2026-08-29 13:04:56")
        self.assertGreater(ep, 0)

    def test_bare_datetime(self):
        ep = _parse_quota_reset_epoch("quota resets 2026-08-29T13:04:56Z elsewhere")
        self.assertGreater(ep, 0)

    def test_no_reset_returns_zero(self):
        self.assertEqual(_parse_quota_reset_epoch("rate limit exceeded, retry later"), 0)
        self.assertEqual(_parse_quota_reset_epoch(""), 0)
        self.assertEqual(_parse_quota_reset_epoch(None), 0)


class TestParseQuotaResetExtended(unittest.TestCase):
    """方案 A 扩展: ISO(Z/offset)/epoch + Kimi /usages resetTime."""

    def test_iso_z_utc(self):
        from datetime import timezone
        import datetime as _dt
        msg = '{"usage": {"resetTime": "2026-03-08T09:20:45.248979Z"}}'
        ep = _parse_quota_reset_epoch(msg)
        expect = _dt.datetime(2026, 3, 8, 9, 20, 45, 248979, tzinfo=timezone.utc).timestamp()
        self.assertEqual(ep, expect)

    def test_iso_offset_eight(self):
        from datetime import timezone, timedelta
        import datetime as _dt
        msg = "quota will reset at 2026-08-29T13:04:56+08:00"
        ep = _parse_quota_reset_epoch(msg)
        expect = _dt.datetime(2026, 8, 29, 13, 4, 56,
                              tzinfo=timezone(timedelta(hours=8))).timestamp()
        self.assertEqual(ep, expect)

    def test_epoch_near_reset_keyword(self):
        ep = _parse_quota_reset_epoch('"resetTime": 1787979896')
        self.assertEqual(ep, 1787979896.0)

    def test_kimi_message_has_no_timestamp(self):
        # Kimi 403 消息不含具体重置时刻 → 解析返回 0(由 /usages 兜底)
        msg = ("You've reached your 5-hour usage limit. Your quota will reset "
               "when the current 5-hour window ends.")
        self.assertEqual(_parse_quota_reset_epoch(msg), 0)


class TestFetchKimiUsageReset(unittest.TestCase):
    """方案 A: Kimi /usages 端点查询配额 resetTime."""

    def test_returns_reset_epoch(self):
        from unittest.mock import patch
        from datetime import timezone
        import datetime as _dt
        fake = type("R", (), {
            "read": lambda self: b'{"usage": {"resetTime": "2026-03-08T09:20:45.248979Z"}}',
            "__enter__": lambda self: self,
            "__exit__": lambda self, *a: None})()
        with patch("urllib.request.urlopen", return_value=fake):
            ep = _fetch_kimi_usage_reset("sk-test")
        self.assertEqual(ep, _dt.datetime(2026, 3, 8, 9, 20, 45, 248979,
                                          tzinfo=timezone.utc).timestamp())

    def test_error_returns_zero(self):
        from unittest.mock import patch
        import urllib.error
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            self.assertEqual(_fetch_kimi_usage_reset("sk-test"), 0)

    def test_empty_key_returns_zero(self):
        self.assertEqual(_fetch_kimi_usage_reset(""), 0)


# ===========================================================================
# R-CM-1/R-CM-2 记忆/交接注入 stage（2026-10-08）
# ===========================================================================

class TestMemoryHandoffInjectStages(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.mkdtemp(prefix="rcm_stage_")
        self._saved = {k: getattr(_ps, k, None) for k in (
            "PROXY_MEMORY_ENABLED", "PROXY_MEMORY_DB_PATH", "PROXY_MEMORY_TOP_K",
            "PROXY_MEMORY_INJECT_MAX_CHARS", "PROXY_MEMORY_DEFAULT_PROJECT",
            "PROXY_HANDOFF_ENABLED", "PROXY_HANDOFF_DIR",
            "PROXY_HANDOFF_MAX_CHARS", "PROXY_CTX_ENGINE_ENABLED")}
        _ps.PROXY_MEMORY_DB_PATH = os.path.join(self._tmp, "m.db")
        _ps.PROXY_HANDOFF_DIR = os.path.join(self._tmp, "ho")
        _ps.PROXY_CTX_ENGINE_ENABLED = False
        import memory_store as _ms
        _ms.MEMORY.reset()
        with _ps._state_lock:
            _ps._SESSION_MEMORY_SEEN.clear()
            _ps._SESSION_HANDOFF_SEEN.clear()

    def tearDown(self):
        for k, v in self._saved.items():
            if v is not None:
                setattr(_ps, k, v)
        import memory_store as _ms
        _ms.MEMORY.reset()
        with _ps._state_lock:
            _ps._SESSION_MEMORY_SEEN.clear()
            _ps._SESSION_HANDOFF_SEEN.clear()

    def test_memory_disabled_should_not_run(self):
        _ps.PROXY_MEMORY_ENABLED = False
        self.assertFalse(MemoryInjectStage().should_run(
            PipelineContext(session_id="s1")))

    def test_memory_aux_skipped(self):
        _ps.PROXY_MEMORY_ENABLED = True
        self.assertFalse(MemoryInjectStage().should_run(
            PipelineContext(session_id="s1::aux-haiku")))

    def test_memory_inject_then_guard(self):
        _ps.PROXY_MEMORY_ENABLED = True
        import memory_store as _ms
        _ms.MEMORY.add("关键决策: 采用 Drizzle ORM", kind="decision",
                       project=_ps.PROXY_MEMORY_DEFAULT_PROJECT)
        st = MemoryInjectStage()
        ctx = PipelineContext(session_id="s1", messages=[
            {"role": "user", "content": "Drizzle 怎么配置"}])
        self.assertTrue(st.should_run(ctx))
        ctx = st.process(ctx)
        self.assertEqual(ctx.memory_inject_info["injected"], 1)
        # 守卫：同会话第二次不再注入（防每轮重复破坏前缀）
        self.assertFalse(st.should_run(PipelineContext(session_id="s1")))

    def test_handoff_inject_then_guard(self):
        _ps.PROXY_HANDOFF_ENABLED = True
        import handoff as _ho
        _ho.store(_ho.build("s1", goal="目标G"))
        st = HandoffInjectStage()
        ctx = PipelineContext(session_id="s1", messages=[
            {"role": "user", "content": "继续"}])
        self.assertTrue(st.should_run(ctx))
        ctx = st.process(ctx)
        self.assertEqual(ctx.handoff_inject_info["injected"], 1)
        self.assertFalse(st.should_run(PipelineContext(session_id="s1")))

    def test_handoff_disabled_should_not_run(self):
        _ps.PROXY_HANDOFF_ENABLED = False
        self.assertFalse(HandoffInjectStage().should_run(
            PipelineContext(session_id="s1")))
