#!/usr/bin/env python3
"""stress_test_current.py —— 当前 qwen4-35b 配置的渐进式压测（标准库）

阶段：
  1) warmup   单请求预热（不计入统计）
  2) serial   5 × 短请求（256 tok）单并发基线
  3) c2       6 请求 / 并发 2（后端 --max-concurrent-requests 2）
  4) c4       8 请求 / 并发 4（超后端上限，观察排队/拒绝）
  5) longctx  4K / 16K / 64K prompt 的 prefill + decode

每请求记录：wall、首 token 延迟(TTFT 近似)、completion_tokens、有效 decode、错误。
全程采样：swap used、splash memory_pressure、denied_reservations、allocated_bytes。

用法：
    python3 tools/stress_test_current.py --base http://127.0.0.1:8081
    python3 tools/stress_test_current.py --base http://127.0.0.1:8081 --skip-longctx
结果写到 /tmp/stress_current_<ts>.json
"""
import argparse
import concurrent.futures
import json
import subprocess
import threading
import time
import urllib.request

BASE = ""
MODEL = "unsloth/Qwen4-35B-A3B-GGUF:UD-IQ4_XS"
PROMPT = "请用中文写一段约200字的秋天景色描写，要有具体的画面感。"
stop_monitor = threading.Event()
samples = []


def chat(prompt, max_tokens=256, timeout=180):
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens, "temperature": 0.7,
    }).encode()
    req = urllib.request.Request(BASE + "/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.load(r)
        dt = time.time() - t
        ct = d.get("usage", {}).get("completion_tokens", 0)
        return {"wall": round(dt, 2), "tokens": ct,
                "decode": round(ct / max(dt - 0.15, 0.1), 1),
                "error": None}
    except Exception as e:
        return {"wall": round(time.time() - t, 2), "tokens": 0,
                "decode": 0, "error": str(e)[:150]}


def sample_system():
    """后台采样系统/引擎状态（每秒）。"""
    while not stop_monitor.is_set():
        ts = round(time.time(), 1)
        rec = {"ts": ts}
        try:
            out = subprocess.check_output(["sysctl", "-n", "vm.swapusage"],
                                          text=True, timeout=3).strip()
            m = __import__("re").search(r"used\s*=\s*([\d.]+)M", out)
            rec["swap_used_M"] = float(m.group(1)) if m else None
        except Exception:
            pass
        try:
            with urllib.request.urlopen(BASE.replace(":8081", ":8081") + "/metrics",
                                        timeout=3) as r:
                txt = r.read().decode("utf-8", "replace")
            for line in txt.splitlines():
                # 只取值为 1 的 pressure 状态（实际激活态），忽略 {state="x"} 0 的行
                if line.startswith("splash_memory_pressure{state=") and line.endswith(" 1"):
                    rec["pressure"] = line.split('state="')[1].split('"')[0]
                if line.startswith("splash_memory_denied_reservations_total"):
                    rec["denied"] = int(line.split()[-1])
                if line.startswith("splash_memory_actual_bytes") and "current" in line:
                    rec["allocated_G"] = round(int(line.split()[-1]) / 1e9, 1)
        except Exception:
            pass
        samples.append(rec)
        stop_monitor.wait(1.0)


def run_batch(name, n, workers, prompt=PROMPT, max_tokens=256):
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lambda _: chat(prompt, max_tokens), range(n)))
    wall = round(time.time() - t0, 2)
    ok = [r for r in results if not r["error"]]
    print(f"\n[{name}] n={n} workers={workers} wall={wall}s "
          f"ok={len(ok)}/{n} "
          f"avg_decode={round(sum(r['decode'] for r in ok)/max(len(ok),1),1)} "
          f"avg_wall={round(sum(r['wall'] for r in ok)/max(len(ok),1),2)}s")
    for r in results:
        if r["error"]:
            print(f"  ERROR: {r['error']}")
    return {"name": name, "n": n, "workers": workers, "batch_wall": wall,
            "ok": len(ok), "results": results}


def make_long_prompt(tokens):
    """用重复短句构造近似长度 prompt（中文 ~1.5 chars/token）。"""
    unit = "秋天的景色很美，天空湛蓝，阳光温暖，树叶金黄。"  # ~24 chars ~16 tok
    reps = max(1, int(tokens / 16))
    return unit * reps


def main():
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8081")
    ap.add_argument("--skip-longctx", action="store_true")
    args = ap.parse_args()
    BASE = args.base.rstrip("/")

    mon = threading.Thread(target=sample_system, daemon=True)
    mon.start()
    out = {"base": BASE, "model": MODEL, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
           "stages": []}

    # 1. warmup
    print("=== warmup ===")
    r = chat(PROMPT, 64)
    print(f"  warmup: {r}")
    out["stages"].append(run_batch("warmup", 1, 1, max_tokens=64))

    # 2. serial baseline
    out["stages"].append(run_batch("serial", 5, 1))

    # 3. concurrency 2
    out["stages"].append(run_batch("c2", 6, 2))

    # 4. concurrency 4
    out["stages"].append(run_batch("c4", 8, 4))

    # 5. long context
    if not args.skip_longctx:
        for tk in (4096, 16384, 65536):
            p = make_long_prompt(tk)
            print(f"\n=== longctx ~{tk} tok (prompt {len(p)} chars) ===")
            r = chat(p, max_tokens=128, timeout=300)
            print(f"  {r}")
            out["stages"].append({"name": f"longctx_{tk}", "prompt_chars": len(p), **r})

    stop_monitor.set()
    mon.join(timeout=3)
    out["samples"] = samples
    out["summary"] = {
        "max_swap_used_M": max((s.get("swap_used_M") or 0) for s in samples),
        "pressure_values": sorted({s.get("pressure") for s in samples if s.get("pressure")}),
        "max_allocated_G": max((s.get("allocated_G") or 0) for s in samples),
        "max_denied": max((s.get("denied") or 0) for s in samples),
    }
    fn = f"/tmp/stress_current_{int(time.time())}.json"
    with open(fn, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"\n=== SUMMARY ===\n{json.dumps(out['summary'], ensure_ascii=False, indent=2)}")
    print(f"Saved: {fn}")


if __name__ == "__main__":
    main()
