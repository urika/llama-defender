"""F4-b 饱和升级动作（E1/E2/E3）离线夹具测试。

设计: swe-eval/docs/fnf-f4-design-20261030.md §二（F4-b）+ §G-3 + §七评审前置门
旗标 PROXY_FNF_ESCALATION_ENABLED 缺省关 = 零行为变化；本文件逐态验证行为面：
账本门重排三态（双关/仅 F4-b/仅 F3'）、E1/E3 确定性文本、E2 effort 纯函数。
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import proxy_state
import loop_detection as ld
import tool_filter as tf
import pipeline


def _apply(f3p_flag, fnfb_flag, max_run, session_id="sG",
           threshold=3, level2_threshold=6, level3_threshold=9):
    """以固定夹具跑一遍 _apply_loop_intervention（两旗标可独立开关）。"""
    consecutive = {"Read:{\"file_path\": \"a.py\"}": max_run}
    tools = [{"name": "Read"}, {"name": "Bash"}]
    with patch.object(proxy_state, "PROXY_LOOP_ESCALATION_MEMORY_ENABLED", f3p_flag), \
         patch.object(proxy_state, "PROXY_FNF_ESCALATION_ENABLED", fnfb_flag):
        return ld._apply_loop_intervention(
            [{"role": "user", "content": "x"}], tools,
            max_run, consecutive,
            threshold=threshold, level2_threshold=level2_threshold,
            level3_threshold=level3_threshold,
            session_id=session_id, total_chars=1000)


def _tail_text(messages):
    return messages[-1]["content"][0]["text"]


class FnfbHelperTest(unittest.TestCase):
    """_fnfb_enabled / _fnfb_session_total（E2/E3 饱和判据读数）。"""

    def setUp(self):
        ld._LOOP_ESCALATED.clear()
        ld._LOOP_STICKY.clear()
        tf._FNF_SEEN.clear()

    def tearDown(self):
        ld._LOOP_ESCALATED.clear()
        ld._LOOP_STICKY.clear()
        tf._FNF_SEEN.clear()

    def test_enabled_default_off(self):
        """旗标缺省关。"""
        self.assertFalse(ld._fnfb_enabled())

    def test_enabled_reads_flag(self):
        with patch.object(proxy_state, "PROXY_FNF_ESCALATION_ENABLED", True):
            self.assertTrue(ld._fnfb_enabled())

    def test_session_total_sums_across_tools(self):
        """跨工具求和：同会话多工具计数相加。"""
        ld._LOOP_ESCALATED[("s1", "Read")] = 3
        ld._LOOP_ESCALATED[("s1", "Bash")] = 4
        self.assertEqual(ld._fnfb_session_total("s1"), 7)

    def test_session_total_isolated_per_session(self):
        """他 session 不串账。"""
        ld._LOOP_ESCALATED[("s1", "Read")] = 3
        ld._LOOP_ESCALATED[("s2", "Read")] = 9
        self.assertEqual(ld._fnfb_session_total("s1"), 3)
        self.assertEqual(ld._fnfb_session_total("s2"), 9)
        self.assertEqual(ld._fnfb_session_total("missing"), 0)

    def test_session_total_empty_ledger(self):
        self.assertEqual(ld._fnfb_session_total("sX"), 0)


class GateRearrangementTest(unittest.TestCase):
    """账本门重排三态：双关=零变化；仅 F4-b=只记账（消息/sticky 零变化）；
    仅 F3'=现状回归（账本+消息都有）。"""

    def setUp(self):
        ld._LOOP_ESCALATED.clear()
        ld._LOOP_STICKY.clear()

    def tearDown(self):
        ld._LOOP_ESCALATED.clear()
        ld._LOOP_STICKY.clear()

    def test_both_off_ledger_untouched(self):
        """两旗标全关 ⇒ 逐行为零变化（批期安全红线）：账本不增、消息无升级语言。"""
        for run in (4, 7, 10):  # L1 / L2 / L3 三个分支都过一遍
            msgs, tools, level, _tool = _apply(False, False, run)
            self.assertGreaterEqual(level, 1)
            self.assertEqual(ld._LOOP_ESCALATED, {}, f"level={level} 不应记账")
            self.assertNotIn("System escalation memory", _tail_text(msgs))
            self.assertEqual(ld._LOOP_STICKY, {})

    def test_fnfb_only_ledger_bumps_no_message_no_sticky_l1(self):
        """仅 F4-b 开（L1 分支）：账本增；消息不含升级记忆；sticky 不增。"""
        msgs, tools, level, _tool = _apply(False, True, 4)
        self.assertEqual(level, 1)                       # 行为等级不变
        self.assertEqual([t["name"] for t in tools], ["Read", "Bash"])  # 不摘工具
        self.assertEqual(ld._LOOP_ESCALATED, {("sG", "Read"): 1})       # 只记账
        self.assertEqual(ld._LOOP_STICKY, {})            # sticky 零变化
        self.assertNotIn("System escalation memory", _tail_text(msgs))

    def test_fnfb_only_ledger_bumps_no_message_no_sticky_l2(self):
        """仅 F4-b 开（L2 分支）：账本增；sticky_set 不执行；消息不含升级记忆。"""
        msgs, tools, level, _tool = _apply(False, True, 7)
        self.assertEqual(level, 2)
        self.assertEqual([t["name"] for t in tools], ["Bash"])  # L2 摘除仍在（非 F3' 行为）
        self.assertEqual(ld._LOOP_ESCALATED, {("sG", "Read"): 1})
        self.assertEqual(ld._LOOP_STICKY, {})            # sticky 不记
        self.assertNotIn("System escalation memory", _tail_text(msgs))

    def test_f3p_only_regression(self):
        """仅 F3' 开：账本增且消息含升级记忆文本（现状回归）。"""
        msgs, _tools, level, _tool = _apply(True, False, 4)
        self.assertEqual(level, 1)
        self.assertEqual(ld._LOOP_ESCALATED, {("sG", "Read"): 1})
        self.assertIn("System escalation memory", _tail_text(msgs))
        self.assertIn("本会话第 1 次", _tail_text(msgs))

    def test_both_on_ledger_bumps_once_with_message(self):
        """双开：账本仍只 bump 一次，消息含升级记忆（F3' 行为面完整）。"""
        msgs, _tools, level, _tool = _apply(True, True, 4)
        self.assertEqual(level, 1)
        self.assertEqual(ld._LOOP_ESCALATED, {("sG", "Read"): 1})
        self.assertIn("System escalation memory", _tail_text(msgs))


class EscalationMessageTest(unittest.TestCase):
    """E1/E3 注入文本构造器：确定性（同入参同文本）＋内容锚。"""

    def setUp(self):
        tf._FNF_SEEN.clear()
        tf._TEST_STATUS.clear()

    def tearDown(self):
        tf._FNF_SEEN.clear()
        tf._TEST_STATUS.clear()

    def test_e1_deterministic(self):
        m1 = ld._fnfb_e1_message("/a/b.py", 5)
        m2 = ld._fnfb_e1_message("/a/b.py", 5)
        self.assertEqual(m1, m2)

    def test_e1_structure_and_anchors(self):
        m = ld._fnfb_e1_message("/a/b.py", 5)
        self.assertEqual(m["role"], "user")
        self.assertEqual(m["content"][0]["type"], "text")
        text = m["content"][0]["text"]
        self.assertIn("禁止任何文件修改", text)
        self.assertIn("/a/b.py", text)
        self.assertIn("5", text)
        self.assertIn("failed/passed", text)

    def test_e3_deterministic(self):
        tf._FNF_SEEN[("sH", "")] = {"/a/b.py": 5, "/a/c.py": 2}
        m1 = ld._fnfb_e3_message("sH", 16, "/a/b.py", 5)
        m2 = ld._fnfb_e3_message("sH", 16, "/a/b.py", 5)
        self.assertEqual(m1, m2)

    def test_e3_anchors_and_ledger_report(self):
        tf._FNF_SEEN[("sH", "")] = {"/a/b.py": 5, "/a/c.py": 2}
        m = ld._fnfb_e3_message("sH", 16, "/a/b.py", 5)
        self.assertEqual(m["role"], "user")
        text = m["content"][0]["text"]
        self.assertIn("循环账本报告", text)
        self.assertIn("已试路径", text)
        self.assertIn("测试状态", text)
        self.assertIn("/a/b.py(×5)", text)      # _fnf_tried_summary 展开
        self.assertIn("失败最多路径：/a/b.py(×5)", text)
        self.assertIn("16", text)

    def test_e3_empty_ledger_fallback(self):
        """空路径账本 ⇒ 「（无记录）」占位（确定性）。"""
        m1 = ld._fnfb_e3_message("sEmpty", 16, "", 0)
        m2 = ld._fnfb_e3_message("sEmpty", 16, "", 0)
        self.assertEqual(m1, m2)
        self.assertIn("（无记录）", m1["content"][0]["text"])


class E2EffortTest(unittest.TestCase):
    """_fnfb_e2_effort 纯函数：旗标/账本/档位三轴。"""

    def setUp(self):
        ld._LOOP_ESCALATED.clear()

    def tearDown(self):
        ld._LOOP_ESCALATED.clear()

    def _run(self, total, mapped, levels, flag=True, session="sI"):
        ld._LOOP_ESCALATED[(session, "Read")] = total
        with patch.object(proxy_state, "PROXY_FNF_ESCALATION_ENABLED", flag):
            return pipeline._fnfb_e2_effort(session, mapped, levels)

    def test_flag_off_none(self):
        self.assertIsNone(self._run(20, "medium", ["low", "medium", "high"], flag=False))

    def test_below_threshold_none(self):
        self.assertIsNone(self._run(9, "medium", ["low", "medium", "high"]))

    def test_mapped_up_one_level(self):
        """medium 在可用档中 ⇒ 上移一档到 high。"""
        self.assertEqual(self._run(10, "medium", ["low", "medium", "high"]), "high")

    def test_mapped_at_top_none(self):
        """已在最高可用档 ⇒ None（无处可升）。"""
        self.assertIsNone(self._run(10, "high", ["low", "medium", "high"]))

    def test_mapped_none_gives_top(self):
        """mapped=None（后端缺省档）⇒ 取可用档最高。"""
        self.assertEqual(self._run(10, None, ["low", "medium", "high"]), "high")

    def test_mapped_not_in_levels_gives_top(self):
        """mapped 不在后端可用档 ⇒ 取可用档最高。"""
        self.assertEqual(self._run(10, "xhigh", ["low", "medium", "high"]), "high")

    def test_empty_levels_none(self):
        self.assertIsNone(self._run(10, "medium", []))

    def test_no_session_none(self):
        with patch.object(proxy_state, "PROXY_FNF_ESCALATION_ENABLED", True):
            self.assertIsNone(pipeline._fnfb_e2_effort("", "medium", ["low", "high"]))


if __name__ == "__main__":
    unittest.main()
