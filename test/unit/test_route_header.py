#!/usr/bin/env python3
"""Unit tests for the X-Proxy-Route-To request header contract (hub 1213-2 ⏸2).

Verifies that:
  - local / cloud are accepted case-insensitively, surrounding whitespace ignored;
  - an absent or blank header means "no override";
  - any other value is rejected with 400 invalid_route_header at the entry point,
    before the pipeline runs. It used to be silently dropped, so a mistyped
    "local-only" fell back to automatic routing — which can reach cloud;
  - the OpenAI-format endpoint gets the same treatment;
  - RequestParser stays lenient for internal callers.

Run directly:
    python3 test/unit/test_route_header.py
Or via the unified runner:
    bash test/run_tests.sh --unit
"""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import anthropic_proxy as proxy
import pipeline
import proxy_state

_UNSET = object()


def _body(marker):
    """A valid /v1/messages body, unique per marker (the dedup window keys on the body)."""
    return json.dumps({
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": f"route header probe {marker}"}],
        "max_tokens": 16,
    }).encode("utf-8")


class TestNormalizeRouteHeader(unittest.TestCase):
    def test_canonical_values_pass_through(self):
        self.assertEqual(pipeline.normalize_route_header("local"), "local")
        self.assertEqual(pipeline.normalize_route_header("cloud"), "cloud")

    def test_case_and_whitespace_are_normalized(self):
        for raw, want in (("Local", "local"), ("LOCAL", "local"), (" local ", "local"),
                          ("Cloud", "cloud"), ("\tCLOUD\n", "cloud")):
            with self.subTest(raw=raw):
                self.assertEqual(pipeline.normalize_route_header(raw), want)

    def test_absent_or_blank_means_no_override(self):
        for raw in ("", "   ", None):
            with self.subTest(raw=raw):
                self.assertEqual(pipeline.normalize_route_header(raw), "")

    def test_other_values_raise(self):
        for raw in ("local-only", "auto", "1", "true", "local,cloud", "cloudy", "locol"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as cm:
                    pipeline.normalize_route_header(raw)
                self.assertIn("local", str(cm.exception))
                self.assertIn("cloud", str(cm.exception))


class TestRequestParserRouteOverride(unittest.TestCase):
    """RequestParser：入口已归一化；内部调用方传非法值仍只忽略（原行为）。"""

    def _ctx(self, value):
        body = {"model": "claude-sonnet-4-6", "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
                "_x_proxy_route_to": value}
        proxy_state._log_ctx.session_key = None
        return pipeline.RequestParser().process(pipeline.PipelineContext(body=body))

    def test_canonical(self):
        self.assertEqual(self._ctx("local")._route_header_override, "local")
        self.assertEqual(self._ctx("cloud")._route_header_override, "cloud")

    def test_case_variant_is_normalized(self):
        self.assertEqual(self._ctx(" Local ")._route_header_override, "local")

    def test_invalid_from_internal_caller_is_ignored(self):
        self.assertEqual(self._ctx("local-only")._route_header_override, "")


class TestRouteHeaderAtEntryPoint(unittest.TestCase):
    """Handler.do_POST：非法值在进管线之前就 400，合法的大小写变体被归一化。"""

    def setUp(self):
        # 与 test_payload_limit 同款隔离：诊断落盘重定向到 tmp、关 metrics、
        # 内存压力闸抬到 100%（DEF-326：宿主机内存高时会被抢先拦成 503）。
        self._tmp = tempfile.mkdtemp(prefix="rh_diag_")
        self._saved = (proxy_state._DIAG_DIR, proxy_state._DIAG_SESSIONS_PATH,
                       proxy_state._LIFECYCLE_EVENTS_PATH)
        proxy_state._DIAG_DIR = self._tmp
        proxy_state._DIAG_SESSIONS_PATH = os.path.join(self._tmp, "sessions.jsonl")
        proxy_state._LIFECYCLE_EVENTS_PATH = os.path.join(self._tmp, "lifecycle.jsonl")
        proxy_state._SESSION_ROUTE_MAP.clear()

    def tearDown(self):
        (proxy_state._DIAG_DIR, proxy_state._DIAG_SESSIONS_PATH,
         proxy_state._LIFECYCLE_EVENTS_PATH) = self._saved

    def _post(self, body, route_header=_UNSET, session="rh-test", path="/v1/messages"):
        """跑一遍 Handler.do_POST；管线入口换成捕获器（不派发、不碰任何后端）。"""
        h = proxy.Handler.__new__(proxy.Handler)
        h.path = path
        h.headers = {"Content-Length": str(len(body)),
                     "X-Claude-Code-Session-Id": session}
        if route_header is not _UNSET:
            h.headers["X-Proxy-Route-To"] = route_header
        h.rfile = io.BytesIO(body)
        h._request_id = "req_rh_test"
        h._responses = []
        h._openai_mode = False
        h._openai_model = None

        def fake_respond_json(data, status=200, extra_headers=None):
            h._responses.append({
                "data": data,
                "status": status,
                "extra_headers": extra_headers,
            })

        captured = {}

        def fake_handle_messages(_self, parsed):
            captured["body"] = parsed

        h._respond_json = fake_respond_json
        with patch.object(proxy.Handler, "_handle_messages", fake_handle_messages), \
             patch.object(proxy, "PROXY_METRICS_ENABLED", False), \
             patch.object(proxy_state, "PROXY_METRICS_ENABLED", False), \
             patch.object(proxy, "PROXY_MEMORY_REJECT_THRESHOLD", 100, create=True), \
             patch.object(proxy_state, "PROXY_MEMORY_REJECT_THRESHOLD", 100, create=True), \
             patch.object(proxy, "PROXY_QUEUE_ENABLED", False):
            proxy.Handler.do_POST(h)
        return h, captured

    def test_invalid_value_rejected_400_before_pipeline(self):
        for i, raw in enumerate(("local-only", "auto", "1", "Local,Cloud")):
            with self.subTest(raw=raw):
                h, captured = self._post(_body(f"bad{i}"), route_header=raw,
                                         session=f"rh-bad-{i}")
                self.assertEqual(captured, {}, "pipeline must not be entered")
                self.assertEqual(len(h._responses), 1, "should have exactly one response")
                resp = h._responses[0]
                self.assertEqual(resp["status"], 400)
                err = resp["data"]["error"]
                self.assertEqual(err["type"], "invalid_route_header")
                self.assertEqual(err["allowed"], ["local", "cloud"])
                self.assertIn("X-Proxy-Route-To", err["message"])

    def test_capitalized_local_reaches_pipeline_normalized(self):
        h, captured = self._post(_body("caplocal"), route_header="Local", session="rh-cap")
        self.assertEqual(captured["body"]["_x_proxy_route_to"], "local")
        self.assertEqual([r for r in h._responses if r["status"] >= 400], [])

    def test_whitespace_cloud_normalized(self):
        h, captured = self._post(_body("wscloud"), route_header=" cloud ", session="rh-ws")
        self.assertEqual(captured["body"]["_x_proxy_route_to"], "cloud")
        self.assertEqual([r for r in h._responses if r["status"] >= 400], [])

    def test_absent_header_means_no_override(self):
        h, captured = self._post(_body("absent"), session="rh-absent")
        self.assertEqual(captured["body"]["_x_proxy_route_to"], "")
        self.assertEqual([r for r in h._responses if r["status"] >= 400], [])

    def test_blank_header_means_no_override(self):
        h, captured = self._post(_body("blank"), route_header="   ", session="rh-blank")
        self.assertEqual(captured["body"]["_x_proxy_route_to"], "")
        self.assertEqual([r for r in h._responses if r["status"] >= 400], [])

    def test_openai_endpoint_invalid_value_rejected_400(self):
        body = json.dumps({
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "openai route header probe bad"}],
            "max_tokens": 16,
        }).encode("utf-8")
        h, captured = self._post(body, route_header="local-only", session="rh-oai-bad",
                                 path="/v1/chat/completions")
        self.assertEqual(captured, {}, "pipeline must not be entered")
        self.assertEqual(len(h._responses), 1)
        self.assertEqual(h._responses[0]["status"], 400)
        self.assertEqual(h._responses[0]["data"]["error"]["type"], "invalid_route_header")

    def test_openai_endpoint_capitalized_local_normalized(self):
        body = json.dumps({
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "openai route header probe cap"}],
            "max_tokens": 16,
        }).encode("utf-8")
        h, captured = self._post(body, route_header="LOCAL", session="rh-oai-cap",
                                 path="/v1/chat/completions")
        self.assertEqual(captured["body"]["_x_proxy_route_to"], "local")
        self.assertEqual([r for r in h._responses if r["status"] >= 400], [])


if __name__ == "__main__":
    unittest.main()
