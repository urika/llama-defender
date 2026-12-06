"""F4-a 证据流注入（PROXY_FNF_EVIDENCE_ENABLED）离线夹具测试。

设计: swe-eval/docs/fnf-f4-design-20261030.md §一（v0.1.1 评审通过）
旗标缺省关 = 升级档与旧行为逐字节一致（「计数+禁令」fnf_guided），无新键。
沉默域（§七评审澄清）：仅限「同证据的升级档重复注入」；基线档（count<3）
与 suppress 路径按计数触发，不受证据缓存影响。
"""
import hashlib
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import proxy_state
import tool_filter as tf

ROOT = "/tmp/fnf-ut/src"
MISSED = f"{ROOT}/app.py"
ERR = f"File does not exist: {MISSED}"


def tu(i, name, inp):
    return {"role": "assistant",
            "content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}


def tr(i, content):
    return {"role": "user",
            "content": [{"type": "tool_result", "tool_use_id": i, "content": content}]}


def miss_pairs(n, tag="t"):
    """n 组同路径 fnf 失败对（tuid 各异，模拟逐次失败历史）。"""
    return [x for i in range(n) for x in
            (tu(f"{tag}{i}", "Read", {"file_path": MISSED}), tr(f"{tag}{i}", ERR))]


def proven_root_pairs(tag="ok"):
    """一次成功 Read（证明工作区根）＋ 父目录两个可读替代文件。"""
    os.makedirs(ROOT, exist_ok=True)
    for name in ("b.py", "ok.py"):
        with open(f"{ROOT}/{name}", "w") as f:
            f.write("x")
    return [tu(f"{tag}0", "Read", {"file_path": f"{ROOT}/ok.py"}),
            tr(f"{tag}0", "x")]


class FnfEvidenceInjectTest(unittest.TestCase):
    """注入点行为面：旗标关=旧行为；旗标开=三类证据/沉默/证据变化再注。"""

    def setUp(self):
        tf._FNF_SEEN.clear()
        tf._FNF_DIR_CACHE.clear()
        tf._FNF_SUPPRESS.clear()
        tf._FNF_TUID_PATH.clear()
        tf._FNF_EV_FP.clear()
        tf._FNF_BLOCK_SEEN.clear()
        tf._TEST_STATUS.clear()
        tf._TEST_STATUS_SEEN.clear()
        os.makedirs(ROOT, exist_ok=True)
        for name in ("b.py", "ok.py"):
            path = f"{ROOT}/{name}"
            if os.path.exists(path):
                os.remove(path)
        self.addCleanup(tf._FNF_EV_FP.clear)

    def test_flag_off_legacy_upgrade(self):
        """旗标关：升级分支输出与旧行为一致（第 N 次＋禁令＋fnf_guided），无新键。"""
        with patch.object(proxy_state, "PROXY_FNF_EVIDENCE_ENABLED", False), \
             patch.object(proxy_state, "PROXY_FNF_GUIDE_ENABLED", True):
            msgs = proven_root_pairs() + miss_pairs(3)
            out, cnt = tf._translate_tool_result_errors_ex(
                msgs, session_id="sA", profile="t")
        self.assertEqual(cnt["file_not_found"], 3)
        self.assertEqual(cnt["fnf_guided"], 1)
        self.assertNotIn("fnf_evidence", cnt)
        self.assertNotIn("fnf_ev_silent", cnt)
        h = out[-1]["content"][0]["content"]
        self.assertIn("第 3 次", h)
        self.assertIn("禁止再次读取", h)
        self.assertNotIn("循环证据", h)

    def test_flag_on_first_evidence_injection(self):
        """旗标开首注：三类证据节齐备、fnf_evidence=1、锚含该路径第 N 次失败。"""
        with patch.object(proxy_state, "PROXY_FNF_EVIDENCE_ENABLED", True), \
             patch.object(proxy_state, "PROXY_FNF_GUIDE_ENABLED", True):
            msgs = proven_root_pairs() + miss_pairs(3)
            out, cnt = tf._translate_tool_result_errors_ex(
                msgs, session_id="sB", profile="t")
        self.assertEqual(cnt["fnf_evidence"], 1)
        self.assertEqual(cnt["fnf_guided"], 0)
        self.assertNotIn("fnf_ev_silent", cnt)
        h = out[-1]["content"][0]["content"]
        # 确定性锚：该路径第 N 次失败
        self.assertIn(f"循环证据（该路径第 3 次失败）：{MISSED}", h)
        # 证据①已试路径清单（含计数与禁令）
        self.assertIn(f"本会话已失败路径：{MISSED}(×3)——禁止再试以上路径", h)
        # 证据②测试状态增量（无记录态）
        self.assertIn("测试状态：尚无测试运行记录", h)
        # 证据③未尝试方向（父目录 ls − 已试 − 当前：b.py、ok.py 均在）
        self.assertIn("父目录中尚未读取的相关文件：b.py、ok.py", h)
        # 尾部指令
        self.assertIn("请基于以上证据换一条未尝试的方向", h)
        self.assertIn("先说明该文件应从何而来", h)
        # 前两次命中仍走基线档（按计数触发，不受证据旗标影响）
        for m in (out[3], out[5]):
            base = m["content"][0]["content"]
            self.assertNotIn("循环证据", base)
            self.assertTrue(base.startswith("[System: 文件不存在："))

    def test_same_evidence_repeat_goes_silent(self):
        """证据未变再注：fnf_ev_silent=1、回退基线文案（不含「循环证据」锚）。

        账本语义沿文件内记载「每请求重算」：第二次请求前重置账本，重放后
        证据三节逐字节一致 ⇒ 指纹命中 ⇒ 升级档沉默。"""
        with patch.object(proxy_state, "PROXY_FNF_EVIDENCE_ENABLED", True), \
             patch.object(proxy_state, "PROXY_FNF_GUIDE_ENABLED", True):
            tf._translate_tool_result_errors_ex(
                proven_root_pairs() + miss_pairs(3, "r1"),
                session_id="sC", profile="t")
            self.assertEqual(len(tf._FNF_EV_FP), 1)
            # 第二次请求：账本重算（生产语义），同证据重放
            tf._FNF_SEEN.clear()
            out, cnt = tf._translate_tool_result_errors_ex(
                proven_root_pairs() + miss_pairs(3, "r2"),
                session_id="sC", profile="t")
        self.assertEqual(cnt["fnf_ev_silent"], 1)
        self.assertNotIn("fnf_evidence", cnt)
        self.assertEqual(cnt["fnf_guided"], 0)
        h = out[-1]["content"][0]["content"]
        self.assertNotIn("循环证据", h)
        self.assertTrue(h.startswith("[System: 文件不存在："))
        # 指纹缓存仍只此一键（沉默不重写）
        self.assertEqual(len(tf._FNF_EV_FP), 1)

    def test_changed_evidence_reinjects(self):
        """证据变化再注：新测试状态入账 ⇒ 新指纹 ⇒ 重新注入升级档。"""
        with patch.object(proxy_state, "PROXY_FNF_EVIDENCE_ENABLED", True), \
             patch.object(proxy_state, "PROXY_FNF_GUIDE_ENABLED", True), \
             patch.object(proxy_state, "PROXY_FNF_TEST_STATUS_ENABLED", True):
            tf._translate_tool_result_errors_ex(
                proven_root_pairs() + miss_pairs(3, "r1"),
                session_id="sD", profile="t")
            self.assertTrue(tf._fnf_record_test_status(
                "sD", "tnew", "2 failed, 3 passed in 0.1s"))
            tf._FNF_SEEN.clear()
            out, cnt = tf._translate_tool_result_errors_ex(
                proven_root_pairs() + miss_pairs(3, "r2"),
                session_id="sD", profile="t")
        self.assertEqual(cnt["fnf_evidence"], 1)
        self.assertNotIn("fnf_ev_silent", cnt)
        h = out[-1]["content"][0]["content"]
        self.assertIn("循环证据（该路径第 3 次失败）", h)
        self.assertIn("测试状态：最近测试：2 failed；先运行测试再修改", h)
        # 同键覆盖，缓存不膨胀
        self.assertEqual(len(tf._FNF_EV_FP), 1)
        self.assertIn(("sD", MISSED), tf._FNF_EV_FP)

    def test_production_replay_count_inflation_stays_silent(self):
        """生产重放沉默：历史块保留＋本轮新失败（计数膨胀、集合不变）⇒ 沉默。

        客户端全量重发历史：第二请求＝旧 3 块＋新 1 块 ⇒ 注入点账本计数
        膨胀到 4，但路径集合不变 ⇒ 指纹不变 ⇒ 升级档沉默（设计 §〇原则 1：
        纯计数重复不构成证据变化）。"""
        with patch.object(proxy_state, "PROXY_FNF_EVIDENCE_ENABLED", True), \
             patch.object(proxy_state, "PROXY_FNF_GUIDE_ENABLED", True):
            tf._translate_tool_result_errors_ex(
                proven_root_pairs() + miss_pairs(3, "r1"),
                session_id="sR", profile="t")
            out, cnt = tf._translate_tool_result_errors_ex(
                proven_root_pairs(tag="ok2") + miss_pairs(3, "r1")
                + miss_pairs(1, "r2"),
                session_id="sR", profile="t")
        # 账本跨请求持久 ⇒ 重放 4 块计数全部 ≥3，逐块走证据分支；指纹全部
        # 命中 ⇒ 全部沉默（修复前：计数入指纹 ⇒ 4 块全部再注入=沉默失效）
        self.assertEqual(cnt["fnf_ev_silent"], 4)
        self.assertNotIn("fnf_evidence", cnt)
        h = out[-1]["content"][0]["content"]
        self.assertNotIn("循环证据", h)

    def test_fnf_new_counts_only_first_seen_blocks(self):
        """fnf_new（E1 活性闸取数）：tuid 首现才计；历史块重放不计；双旗标关无键。"""
        with patch.object(proxy_state, "PROXY_FNF_ESCALATION_ENABLED", True), \
             patch.object(proxy_state, "PROXY_FNF_GUIDE_ENABLED", True):
            _, cnt1 = tf._translate_tool_result_errors_ex(
                proven_root_pairs() + miss_pairs(3, "r1"),
                session_id="sN", profile="t")
            self.assertEqual(cnt1["fnf_new"], 3)
            # 同历史重放：零新失败
            _, cnt2 = tf._translate_tool_result_errors_ex(
                proven_root_pairs(tag="ok2") + miss_pairs(3, "r1"),
                session_id="sN", profile="t")
            self.assertEqual(cnt2.get("fnf_new", 0), 0)
            # 新增一块 ⇒ 只计 1
            _, cnt3 = tf._translate_tool_result_errors_ex(
                proven_root_pairs(tag="ok3") + miss_pairs(3, "r1")
                + miss_pairs(1, "r2"),
                session_id="sN", profile="t")
            self.assertEqual(cnt3["fnf_new"], 1)
        # 双旗标全关 ⇒ 不记账不增键（批期安全红线）
        _, cnt_off = tf._translate_tool_result_errors_ex(
            proven_root_pairs(tag="ok4") + miss_pairs(1, "r9"),
            session_id="sN2", profile="t")
        self.assertNotIn("fnf_new", cnt_off)


class FnfEvidenceComposerTest(unittest.TestCase):
    """组合器/访问器单测：指纹不含 count、三态判读、untried 过滤与封顶。"""

    def setUp(self):
        tf._FNF_SEEN.clear()
        tf._TEST_STATUS.clear()
        tf._FNF_DIR_CACHE.clear()
        tf._FNF_EV_FP.clear()
        tf._FNF_BLOCK_SEEN.clear()

    def test_fingerprint_excludes_count_and_deterministic(self):
        """指纹不含 count 且**不含账本计数**（纯计数膨胀≠证据变化）、同输入同字节。

        指纹已试节取路径集合（sorted 排名连接）——_FNF_SEEN 每请求重算，
        历史块重 bump 使 ×N 逐请求膨胀；设计「纯计数重复不再注入升级档」。"""
        msgs = proven_root_pairs() + miss_pairs(3)
        tf._FNF_SEEN.setdefault(("sF", ""), {})[MISSED] = 3
        t1, fp1 = tf._fnf_evidence_text("sF", MISSED, 3, msgs)
        t2, fp2 = tf._fnf_evidence_text("sF", MISSED, 7, msgs)
        self.assertEqual(fp1, fp2)
        self.assertNotIn("第 7 次", t1)
        self.assertEqual(len(fp1), 16)
        # 逐节复算指纹契约（路径集合＋状态轨迹＋未尝试方向，0x1f 分隔）
        want = hashlib.sha256("\x1f".join(
            [MISSED, "尚无测试运行记录", "b.py、ok.py"]
        ).encode("utf-8")).hexdigest()[:16]
        self.assertEqual(fp1, want)
        # 计数膨胀（同集合）不改指纹；新路径入册（集合变化）改指纹
        tf._FNF_SEEN[("sF", "")][MISSED] = 99
        _, fp_same_set = tf._fnf_evidence_text("sF", MISSED, 99, msgs)
        self.assertEqual(fp1, fp_same_set)
        tf._FNF_SEEN[("sF", "")][f"{ROOT}/other.py"] = 1
        _, fp_grown = tf._fnf_evidence_text("sF", MISSED, 100, msgs)
        self.assertNotEqual(fp1, fp_grown)

    def test_evidence_text_empty_sections(self):
        """空账本写「（账本空）」不省节；根未证实时③写「（暂无…）」。"""
        text, _ = tf._fnf_evidence_text("sJ", MISSED, 3, miss_pairs(3))
        self.assertIn("本会话已失败路径：（账本空）——禁止再试以上路径", text)
        self.assertIn("测试状态：尚无测试运行记录", text)
        self.assertIn("（暂无——父目录无可选替代或工作区根未证实）", text)

    def test_test_status_delta_three_states(self):
        """增量三态：无记录 / 连续同 failed →「修改后无改善」/ 全绿。"""
        self.assertEqual(tf._fnf_test_status_delta("sG"), "尚无测试运行记录")
        tf._TEST_STATUS["sG"] = [
            {"failed": 5, "passed": 0, "raw": "5 failed"},
            {"failed": 5, "passed": 0, "raw": "5 failed"}]
        d = tf._fnf_test_status_delta("sG")
        self.assertIn("5 failed → 5 failed", d)
        self.assertIn("（修改后无改善）", d)
        tf._TEST_STATUS["sG"] = [{"failed": 0, "passed": 9, "raw": "9 passed"}]
        self.assertEqual(
            tf._fnf_test_status_delta("sG"), "最近测试：全绿（9 passed）")

    def test_untried_excludes_tried_and_current(self):
        """③过滤：已试 basename 与当前 basename 排除；根外文件不出现。"""
        msgs = proven_root_pairs() + miss_pairs(3)
        book = tf._FNF_SEEN.setdefault(("sH", ""), {})
        book[MISSED] = 3
        book[f"{ROOT}/b.py"] = 1
        got = tf._fnf_untried("sH", MISSED, msgs)
        self.assertEqual(got, "ok.py")

    def test_untried_cap_8(self):
        """③封顶：候选多于 8 截断至 8（保持 ls 行序）。"""
        fake = "\n".join(f"f{i}.py" for i in range(12))
        with patch.object(tf, "_fnf_candidates", lambda *a, **k: fake):
            got = tf._fnf_untried("sK", MISSED, [])
        self.assertEqual(got, "、".join(f"f{i}.py" for i in range(8)))

    def test_untried_empty_without_proven_root(self):
        """工作区根未证实（无成功 Read）⇒ 空串（组合器落「（暂无…）」）。"""
        self.assertEqual(tf._fnf_untried("sI", MISSED, miss_pairs(3)), "")


class FnfLedgerAccessorTest(unittest.TestCase):
    """共享访问器契约：并列取字典序最小、只读副本、会话隔离。"""

    def setUp(self):
        tf._FNF_SEEN.clear()

    def test_max_seen_path_tie_lexicographic(self):
        """失败最多路径并列时取字典序最小；空账本 (0, "")。"""
        book = tf._FNF_SEEN.setdefault(("sL", ""), {})
        book[f"{ROOT}/b.py"] = 2
        book[f"{ROOT}/a.py"] = 2
        book[f"{ROOT}/c.py"] = 5
        self.assertEqual(tf._fnf_max_seen_path("sL"), (5, f"{ROOT}/c.py"))
        del book[f"{ROOT}/c.py"]
        self.assertEqual(tf._fnf_max_seen_path("sL"), (2, f"{ROOT}/a.py"))
        self.assertEqual(tf._fnf_max_seen_path("sNone"), (0, ""))

    def test_seen_book_returns_copy(self):
        """只读副本：改副本不影响账本本体。"""
        tf._FNF_SEEN.setdefault(("sM", ""), {})["x.py"] = 1
        book = tf._fnf_seen_book("sM")
        book["y.py"] = 99
        book["x.py"] = 42
        self.assertEqual(tf._fnf_seen_book("sM"), {"x.py": 1})

    def test_session_isolation(self):
        """会话隔离：sid 不同账本互不可见，证据文本不泄漏他室路径。"""
        tf._FNF_SEEN.setdefault(("sX", ""), {})["/w/a.py"] = 3
        self.assertEqual(tf._fnf_seen_book("sY"), {})
        self.assertEqual(tf._fnf_max_seen_path("sY"), (0, ""))
        text, _ = tf._fnf_evidence_text("sY", "/w/a.py", 3, [])
        self.assertIn("（账本空）", text)
        self.assertNotIn("/w/a.py(×3)", text)


class FnfEvFpEvictionTest(unittest.TestCase):
    """指纹缓存 DEF-313 模式驱逐：超限弹最早插入项。"""

    def setUp(self):
        tf._FNF_EV_FP.clear()

    def test_fp_cache_evicts_earliest_at_512(self):
        for i in range(512):
            tf._FNF_EV_FP[(f"old{i}", "p")] = f"fp{i}"
        first_key = next(iter(tf._FNF_EV_FP))
        with patch.object(proxy_state, "PROXY_FNF_EVIDENCE_ENABLED", True), \
             patch.object(proxy_state, "PROXY_FNF_GUIDE_ENABLED", True):
            tf._translate_tool_result_errors_ex(
                proven_root_pairs() + miss_pairs(3, "ev"),
                session_id="sNew", profile="t")
        self.assertEqual(len(tf._FNF_EV_FP), 512)
        self.assertNotIn(first_key, tf._FNF_EV_FP)
        self.assertIn(("sNew", MISSED), tf._FNF_EV_FP)


class FnfFixRegressionTest(unittest.TestCase):
    """2026-11-01 code-review 修复回归：FIFO 驱逐保护刚写入键 + 相对路径短路。"""

    def setUp(self):
        tf._FNF_EV_FP.clear()
        tf._FNF_BLOCK_SEEN.clear()
        tf._FNF_SEEN.clear()
        tf._TEST_STATUS.clear()
        tf._FNF_DIR_CACHE.clear()

    def tearDown(self):
        tf._FNF_EV_FP.clear()
        tf._FNF_BLOCK_SEEN.clear()
        tf._FNF_SEEN.clear()
        tf._TEST_STATUS.clear()
        tf._FNF_DIR_CACHE.clear()

    def test_fifo_evict_protects_updated_head_key(self):
        """真实缺陷场景：待更新键恰是最早插入项（dict 更新不改变插入顺序），
        旧「先写再弹最早项」会把它自己弹掉 ⇒ 下一请求同证据重新注入。"""
        cache = {}
        key = ("sNew", MISSED)
        cache[key] = "stale"
        for i in range(511):
            cache[(f"old{i}", "p")] = f"fp{i}"
        self.assertEqual(len(cache), 512)
        cache[key] = "fresh"                      # 更新，不改变位置
        self.assertEqual(next(iter(cache)), key)  # 仍在首位
        cache[("newest", "p")] = "fp-new"         # 超限 1 项，触发驱逐
        self.assertEqual(len(cache), 513)
        tf._fnf_fifo_evict(cache, 512, protect_key=key)
        self.assertEqual(len(cache), 512)
        self.assertIn(key, cache)                    # 没有被自己弹掉
        self.assertEqual(cache[key], "fresh")
        self.assertIn(("newest", "p"), cache)        # 新键存活
        self.assertNotIn(("old0", "p"), cache)       # 弹的是次早项

    def test_fifo_evict_normal_fifo_without_protect(self):
        """无保护键 ⇒ 纯 FIFO：弹最早插入项。"""
        cache = {f"k{i}": i for i in range(5)}
        tf._fnf_fifo_evict(cache, 4)
        self.assertNotIn("k0", cache)
        self.assertEqual(list(cache), ["k1", "k2", "k3", "k4"])

    def test_fifo_evict_noop_when_under_cap(self):
        cache = {"a": 1, "b": 2}
        tf._fnf_fifo_evict(cache, 10)
        self.assertEqual(cache, {"a": 1, "b": 2})

    def test_fifo_evict_shrinks_to_cap(self):
        cache = {f"k{i}": i for i in range(10)}
        tf._fnf_fifo_evict(cache, 3)
        self.assertEqual(list(cache), ["k7", "k8", "k9"])

    def test_untried_relative_path_short_circuits(self):
        """相对路径（dirname 空）⇒ 直接空串，不把 CWD 的 ls 结果当证据。"""
        self.assertEqual(tf._fnf_untried("sRel", "file.py", []), "")
        self.assertEqual(tf._fnf_untried("sRel", "", []), "")

    def test_untried_relative_path_does_not_touch_dir_cache(self):
        """相对路径短路口不得污染 _FNF_DIR_CACHE。"""
        tf._fnf_untried("sRel2", "sub/file.py", proven_root_pairs())
        self.assertEqual(tf._FNF_DIR_CACHE, {})


if __name__ == "__main__":
    unittest.main()
