#!/usr/bin/env python3
"""扫描 bash 脚本里的「$VAR 紧跟非 ASCII 字符」隐患。

为什么需要它（2026-11-05 实测三次复发）
--------------------------------------
bash 的变量名解析会把紧跟其后的**多字节字符**一并吞进变量名：

```bash
set -u
x=1
echo "值（$x）"      # → bash: x?: unbound variable  ⇒ 脚本在这一行直接中止
echo "值（${x}）"    # → 正常
```

中文注释/中文标点（全角括号 `）`、全角分号 `；` 等）紧跟 `$VAR` 时就是这种形态。
三处真实事故：
1. `tools/reset-backend-cache.sh` —— `info "清理缓存: $dir（...）"` ⇒ 重置脚本当场中止；
2. `tools/batch-boundary-reset.sh` —— `$reason；` ⇒ **批界重置闸在"决定要重置"那一刻中止**
   ⇒ 批跑自动重置形同虚设（且 fail-open 把它藏住了）；
3. `tools/monitor_service.sh` —— `warn "触发自动重启（$_why）"` ⇒ 监控在**触发自动重启前**
   就被 set -euo pipefail 打死 ⇒ 自动重启路径实际是坏的。

本检查器把这些拦在提交前：
    python3 tools/lint_shell_cjk_vars.py            # 扫 tools/ 与仓库根 *.sh
    python3 tools/lint_shell_cjk_vars.py <file> ... # 指定文件
退出码：0 = 无隐患；1 = 有隐患（打印 文件:行号 与片段）。
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# $VAR 后面紧跟非 ASCII 字节 ⇒ bash 会把它吞进变量名
PATTERN = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)(?=[^\x00-\x7F])")


def scan(path):
    hits = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                for m in PATTERN.finditer(line):
                    hits.append((lineno, m.group(0), line.strip()[:120]))
    except OSError:
        return hits
    return hits


def main(argv):
    if len(argv) > 1:
        files = argv[1:]
    else:
        files = []
        for d in ("tools", "."):
            p = os.path.join(ROOT, d)
            if not os.path.isdir(p):
                continue
            for name in sorted(os.listdir(p)):
                if name.endswith(".sh") and os.path.isfile(os.path.join(p, name)):
                    files.append(os.path.join(p, name))
        files = sorted(set(os.path.abspath(f) for f in files))

    total = 0
    for f in files:
        for lineno, frag, line in scan(f):
            total += 1
            print(f"{os.path.relpath(f, ROOT)}:{lineno}: {frag!r}  ->  {line}")
            print("    修法: 改写成 ${VAR}（花括号封住变量名）")
    print(f"[lint-shell-cjk-vars] 扫了 {len(files)} 个脚本，隐患 {total} 处")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
