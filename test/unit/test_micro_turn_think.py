#!/usr/bin/env python3
"""test_micro_turn_think.py — 修法②(2026-12-18): 思考闭块重派（THINK 门槛放开）。

出典(生产 2026-12-18, OpenCode 会话 ses_d76f…): Qwen4 thinking 先发
reasoning_content ⇒ 2026-10-21 规则(思考已发出即否决微轮)关门 ⇒ ctx_recall
漏给无此工具的客户端 ⇒ "No such tool available"。mock 三模式复现:
THINK=精确签名 / FRAG=旁白提前冲出的相邻缺陷 / CLEAN=对照。

旗标 PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED(缺省关=行为中立)。本组钉死:
  1) flag 关 = 10-21 旧行为逐位不变(思考流出 ⇒ 跳过; 思考块+旁白+调用全透传客户端);
  2) flag 开 + 思考已流出 ⇒ 思考块干净收尾(signature+stop)后重派自答:
     客户端不见调用, 旁白随 follow-up 交给模型;
  3) flag 开 ⇒ 块索引管道 _micro_next_block_idx = 思考块后续索引(防二轮撞号);
  4) flag 开 + 重派失败 ⇒ fail-open: 思考(闭)→旁白→调用, 块序与索引连续;
  5) flag 开 + 无思考(CLEAN 形态) ⇒ 与旧健康路径一致(索引管道不脏写)。
"""
import io
import json
import os
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import anthropic_proxy as proxy  # noqa: E402


NARRATION = "我准备查询折叠上下文。这就去召回。"
REASONING = "用户要我先旁白再调用工具。"


class _FakeWfile:
    def __init__(self):
        self.chunks = []

    def write(self, b):
        self.chunks.append(b)

    def flush(self):
        pass


class _FakeHandler:
    """只承载流式中继所需的状态面(与 test_micro_turn_narration 同形)。"""

    _sse_heartbeat_wanted = False

    def __init__(self, micro_dispatch=None):
        self._openai_mode = False
        self._request_id = "req_think"
        self._route_response_headers = None
        self._queue_response_headers = None
        self._diag_response_headers = {}
        self._last_jsonl_token = "think"
        self._micro_recall_dispatch = micro_dispatch
        self._micro_continuation = False
        self.wfile = _FakeWfile()

    def send_response(self, code):
        pass

    def send_header(self, k, v):
        pass

    def end_headers(self):
        pass

    def _send_diag_headers(self):
        pass

    def _send_sse_stream_headers(self):
        self._sse_head_sent = True

    def _heartbeat_lines(self, resp):
        return proxy.Handler._heartbeat_lines(self, resp)

    def client_text(self):
        return b"".join(self.wfile.chunks).decode("utf-8", "replace")


def _chunk(delta=None, finish_reason=None):
    obj = {"id": "chatcmpl-think", "object": "chat.completion.chunk"}
    choice = {"index": 0, "delta": delta or {}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    obj["choices"] = [choice]
    return ("data: " + json.dumps(obj) + "\n\n").encode()


def _resp(*lines):
    return io.BytesIO(b"".join(lines))


def _reason_delta(t):
    return _chunk({"reasoning_content": t})


def _text_delta(t):
    return _chunk({"content": t})


def _tool_delta(name, args='{"query": "probe"}', idx=0, tc_id="call_a"):
    return _chunk({"tool_calls": [{"index": idx, "id": tc_id, "type": "function",
                                   "function": {"name": name, "arguments": args}}]})


DONE = b"data: [DONE]\n\n"


def _follow_up(content=""):
    return [{"role": "assistant", "content": content,
             "tool_calls": [{"id": "call_a", "type": "function",
                             "function": {"name": "ctx_recall",
                                          "arguments": '{"query": "probe"}'}}]},
            {"role": "tool", "tool_call_id": "call_a", "content": "ctx_recall: 命中 1 条"}]


def _think_stream():
    """THINK 形态: reasoning → 旁白 → ctx_recall（名首 chunk 即到）。"""
    return _resp(_reason_delta(REASONING), _reason_delta("先说一句话再调用。"),
                 _text_delta(NARRATION), _tool_delta("ctx_recall"),
                 _chunk({}, finish_reason="tool_calls"), DONE)


class _RelayCase(unittest.TestCase):
    """公共夹具: rescue 开、微轮开、旁白持有开、thinking 块发射开(生产在役形态)。"""

    def _run(self, handler, resp, *, think_flag=True, dispatch=None,
             emit_thinking=True, log_sink=None):
        if dispatch is not None:
            handler._micro_recall_dispatch = dispatch
        patches = [
            patch.object(proxy, "log", side_effect=(log_sink.append if log_sink is not None else lambda *a, **k: None)),
            patch.object(proxy, "PROXY_DIAG_ENABLED", False),
            patch.object(proxy._log_ctx, "session_id", "sid-think", create=True),
            patch.object(proxy._ps, "PROXY_RESCUE_ENABLED", True, create=True),
            patch.object(proxy._ps, "PROXY_PD_ENABLED", True),
            patch.object(proxy._ps, "PROXY_PD_MICRO_TURN_ENABLED", True),
            patch.object(proxy._ps, "PROXY_PD_MICRO_TURN_HOLD_TEXT", True),
            patch.object(proxy._ps, "PROXY_EMIT_THINKING_BLOCKS", emit_thinking),
            patch.object(proxy._ps, "PROXY_PD_MICRO_TURN_THINK_REDISPATCH_ENABLED",
                         think_flag),
        ]
        body = {"model": "claude-sonnet-4-6", "max_tokens": 4096}
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        proxy.Handler._handle_streaming_response(handler, resp, body)


class TestThinkRedispatch(_RelayCase):
    def test_flag_off_legacy_skip(self):
        """不变量①: flag 关 = 10-21 旧行为——跳过代答，思考/旁白/调用全透传。"""
        dispatched = []
        logs = []
        h = _FakeHandler(lambda msgs: dispatched.append(msgs) or True)
        with patch("ctx_recall.split_follow_up_messages",
                   return_value=(_follow_up(), True)):
            self._run(h, _think_stream(), think_flag=False,
                      log_sink=logs)
        self.assertEqual(dispatched, [], "flag 关不得重派")
        client = h.client_text()
        self.assertIn("thinking_delta", client)
        self.assertIn("tool_use", client)          # cr 调用漏给客户端(生产病灶)
        self.assertIn("signature_delta", client)   # 尾部正常闭块(tool 发射前)
        self.assertTrue(any("skipped: narration already streamed" in l for l in logs))

    def test_flag_on_self_answer_with_clean_thinking_close(self):
        """不变量②: flag 开 ⇒ 思考块干净收尾后重派; 客户端不见调用。"""
        dispatched = []
        logs = []
        h = _FakeHandler(lambda msgs: dispatched.append(msgs) or True)
        with patch("ctx_recall.split_follow_up_messages",
                   return_value=(_follow_up(), True)):
            self._run(h, _think_stream(), think_flag=True,
                      dispatch=h._micro_recall_dispatch, log_sink=logs)
        self.assertEqual(len(dispatched), 1, "flag 开应重派一次")
        self.assertIn(NARRATION, dispatched[0][0]["content"], "旁白随 follow-up 给模型")
        client = h.client_text()
        self.assertNotIn('"tool_use"', client, "调用不得透传客户端")
        self.assertIn("thinking_delta", client)                 # 思考仍流出(在线 UX 不回退)
        # 思考块干净收尾: signature_delta 先于 thinking 块的 content_block_stop
        self.assertIn("signature_delta", client)
        sig_pos = client.find("signature_delta")
        think_stop = client.find('"content_block_stop"', 0)
        self.assertLess(sig_pos, think_stop, "signature_delta 应在思考块 stop 之前")
        self.assertTrue(any("self-answering text+call response" in l for l in logs))

    def test_flag_on_index_continuation_plumbed(self):
        """不变量③: 重派前 _micro_next_block_idx = 思考块后续索引。"""
        h = _FakeHandler(lambda msgs: True)
        with patch("ctx_recall.split_follow_up_messages",
                   return_value=(_follow_up(), True)):
            self._run(h, _think_stream(), think_flag=True,
                      dispatch=h._micro_recall_dispatch)
        self.assertEqual(getattr(h, "_micro_next_block_idx", None), 1,
                         "思考块占 index 0，二轮应从 1 起连续递增")

    def test_flag_on_redispatch_fail_fail_open_block_order(self):
        """不变量④: 重派失败 ⇒ fail-open; 块序 thinking(0,闭)→text(1)→tool(2) 连续。"""
        dispatched = []
        logs = []
        h = _FakeHandler(lambda msgs: dispatched.append(msgs) or False)
        with patch("ctx_recall.split_follow_up_messages",
                   return_value=(_follow_up(), True)):
            self._run(h, _think_stream(), think_flag=True,
                      dispatch=h._micro_recall_dispatch, log_sink=logs)
        self.assertEqual(len(dispatched), 1, "重派被调用一次(返回 False=预算/构造面失败)")
        client = h.client_text()
        self.assertIn('"tool_use"', client)                    # 回落路径 A
        self.assertTrue(any("skipped: narration already streamed" in l for l in logs))
        # 块索引连续: 思考 0 / 文本 1 / 工具 2
        starts = [json.loads(m.group(1)) for m in
                  re.finditer(r'data: (\{[^\n]*content_block_start[^\n]*\})', client)]
        idxs = [e["index"] for e in starts]
        self.assertEqual(idxs, sorted(idxs), f"块索引须递增: {idxs}")
        types = [e["content_block"]["type"] for e in starts]
        self.assertEqual(types, ["thinking", "text", "tool_use"], f"块序异常: {types}")

    def test_flag_on_clean_shape_unchanged(self):
        """不变量⑤: 无思考(CLEAN 形态) + flag 开 ⇒ 健康路径，索引管道不脏写。"""
        h = _FakeHandler(lambda msgs: True)
        resp = _resp(_text_delta(NARRATION), _tool_delta("ctx_recall"),
                     _chunk({}, finish_reason="tool_calls"), DONE)
        with patch("ctx_recall.split_follow_up_messages",
                   return_value=(_follow_up(), True)):
            self._run(h, resp, think_flag=True, dispatch=h._micro_recall_dispatch)
        self.assertEqual(getattr(h, "_micro_next_block_idx", 0), 0,
                         "无思考块 ⇒ 不写索引管道")


if __name__ == "__main__":
    unittest.main()
