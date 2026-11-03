#!/usr/bin/env python3
"""config_sentinel.py — 配置恢复哨兵(进程内包装 unittest discover)。

用法(替代直接调 unittest discover):
    python3 test/lib/config_sentinel.py <unit_dir>

流程: 导入 proxy_state 捕获基线 → unittest discover 跑全部用例 →
对比基线断言零漂移。漂移 = 某个测试改了全局配置属性未恢复(跨测试
串扰源), 以退出码 1 + 漂移清单上报。

基线时点 = proxy_state 导入完成后、任何测试模块执行前——即模块级
默认值是"干净态"。

【第二道哨兵: live-backend guard(2026-11-04, DEF-331)】
test/run_tests.sh 的分层说明写明 unit 层是 "pure logic, no network",
但 truncation 的 LLM 压缩助手(_compress_middle_with_llm /
_merge_summaries_with_llm)在未 mock 时会按 proxy_state 默认值真连
http://127.0.0.1:8081/v1 —— 那就是**在跑的生产后端**; 且带的是
proxy_state 默认 MODEL_NAME(生产后端并不服务的模型码) ⇒ 后端每次
单测都刷一堆 model_not_found 错误日志, 请求也真打到了在跑的引擎上。
本哨兵拦截所有回环地址的 urlopen: 就地抛错(助手会退回规则压缩,
用例语义不变) + 记录肇事调用点; 套件结束时报出并**让整层失败**,
把"单测不得触网"从注释约定变成硬门。
"""

import sys
import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

import proxy_state as _ps  # noqa: E402  基线在测试模块执行前捕获
from test.lib.config_fixture import ConfigRestoreSentinel  # noqa: E402


class LiveBackendGuard:
    """拦截单测里任何指向回环地址(本地真实服务)的 urlopen 调用。"""

    LOOPBACK = {"127.0.0.1", "localhost", "::1", "0.0.0.0", "[::1]"}

    def __init__(self):
        self.hits = []
        self._orig = None

    @staticmethod
    def _host_of(url):
        try:
            from urllib.parse import urlparse
            return (urlparse(str(url)).hostname or "").lower()
        except Exception:
            return ""

    def install(self):
        import urllib.request
        self._orig = urllib.request.urlopen
        guard = self

        def _guarded(req, *args, **kwargs):
            url = getattr(req, "full_url", None) or (req if isinstance(req, str) else "")
            host = self._host_of(url)
            if host in self.LOOPBACK:
                culprit = self._culprit()
                guard.hits.append((str(url)[:120], culprit))
                raise RuntimeError(
                    f"[UNIT-GUARD] 单测禁止触达回环地址: {url}（肇事点 {culprit}）。"
                    " 需要该调用的用例请显式 mock（参考 test_proxy_fallback.py 的 "
                    "_compress_middle_with_llm patch）。"
                )
            return guard._orig(req, *args, **kwargs)

        urllib.request.urlopen = _guarded

    @staticmethod
    def _culprit():
        """取调用栈里最靠近的单测文件行号（定位肇事用例）。"""
        try:
            import traceback
            frames = traceback.extract_stack()[:-1]
            for f in reversed(frames):
                if "/test/unit/" in f.filename:
                    return f"{os.path.basename(f.filename)}:{f.lineno}"
            for f in reversed(frames):
                if f.filename.endswith(".py") and "/test/lib/" not in f.filename:
                    return f"{os.path.basename(f.filename)}:{f.lineno}"
        except Exception:
            pass
        return "<unknown>"

    def report(self):
        if not self.hits:
            return True
        print("\n[UNIT-GUARD][FAIL] 单测触达了回环地址(真实后端), 请求已就地拦截:")
        seen = {}
        for url, culprit in self.hits:
            seen.setdefault((url, culprit), 0)
            seen[(url, culprit)] += 1
        for (url, culprit), n in sorted(seen.items(), key=lambda kv: -kv[1]):
            print(f"  {culprit} × {n}  {url}")
        print("  修复: 对该调用点显式 mock(或用 test/lib/config_fixture.patch_config 改基址), "
              "禁止靠'连真后端必然失败'来短路。")
        return False


def main():
    unit_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(REPO, "test", "unit")
    sentinel = ConfigRestoreSentinel().capture()

    guard = LiveBackendGuard()
    guard.install()

    suite = unittest.defaultTestLoader.discover(unit_dir, pattern="test_*.py")
    # verbosity=2: 逐用例行(test_x .. ok)——run_tests.sh run_unit 据此 grep 计数
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    drifted = sentinel.verify()
    if drifted:
        print("\n[CONFIG SENTINEL][FAIL] proxy_state 配置漂移(测试改全局属性未恢复):")
        for attr, (captured, now) in sorted(drifted.items()):
            print(f"  {attr}: 基线={captured!r} → 现值={now!r}")
        print("  修复: 测试内用 test.lib.config_fixture.patch_config() 替代裸赋值")
        return 1
    guard_ok = guard.report()
    if result.failures or result.errors:
        # 用例本身失败时仍以用例结果为主, 但提示排查配置面
        pass
    print("[CONFIG SENTINEL] 零漂移 ✓")
    if not guard_ok:
        return 1
    return 0 if (result.wasSuccessful()) else 1


if __name__ == "__main__":
    sys.exit(main())
