#!/usr/bin/env python3
"""Flint@Splash 吞吐探针（runbook §28.9 同口径：散文/代码 decode + 16K/32K ladder）

用法:
  python3 tools/flint_thpt_probe.py --base http://127.0.0.1:8000/v1 --model flint-4bit --out logs/baselines/flint-udq4xl-splash15-<date>.json

口径（对照 logs/baselines/splash-35b-a3b-20260923.json）:
  - prose_decode: 散文续写 prompt×3，decode tok/s = completion_tokens / (wall - ttft)
  - code_decode : 代码任务 prompt×2
  - ladder      : 16K/32K 上下文填充，cold TTFT / warm TTFT / prefill tok/s
  - thinking 关闭（chat_template_kwargs.enable_thinking=false，与质量门 v3 同款）；
    temperature=0。DFlash2 接受证据另从引擎 /metrics 的 splash_accepted_draft_tokens_total
    前后差读取（本脚本 --metrics-url 可选）。
"""
import argparse, json, time, urllib.request, sys

PROSE = (
    "请以「城市清晨」为题写一篇八百字左右的散文，要求画面具体、节奏舒缓，"
    "从天色、声音、气味写到人的活动，结尾回到晨光。直接给出正文，不要解释。"
)
CODE = (
    "用 Python 实现一个 LRU 缓存类 LRUCache，要求 get/put 均 O(1)，"
    "支持容量构造参数与 `capacity` 属性，附简要注释与示例用法。直接给代码，不要解释。"
)

def fill_prompt(target_tokens):
    unit = "《山乡纪事》第{0}段：溪水绕过青石，竹林在风里翻出银色的背面，" \
           "晒谷场上的孩子追着一只芦花鸡跑远，炊烟从木屋后头笔直升起。".format
    units = []
    n = 0
    while n < target_tokens:
        units.append(unit(n))
        n += 28  # 每条约 28 token（经验值，按 usage.prompt_tokens 校准）
    return "".join(units)

def request(base, model, prompt, max_tokens, stream, timeout):
    obj = {"model": model, "temperature": 0, "max_tokens": max_tokens,
           "chat_template_kwargs": {"enable_thinking": False},
           "messages": [{"role": "user", "content": prompt}],
           "stream": stream}
    if stream:
        obj["stream_options"] = {"include_usage": True}
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(base.rstrip("/") + "/chat/completions", data=data,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    if not stream:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read())
        u = d.get("usage", {})
        return {"wall": time.time() - t0, "prompt_tokens": u.get("prompt_tokens"),
                "completion_tokens": u.get("completion_tokens")}
    ttft = None
    usage = None
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for line in r:
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                break
            o = json.loads(payload)
            if o.get("usage"):
                usage = o["usage"]
            for ch in o.get("choices", []):
                delta = ch.get("delta", {})
                if ttft is None and (delta.get("content") or delta.get("reasoning_content")):
                    ttft = time.time() - t0
    return {"wall": time.time() - t0, "ttft": ttft,
            "prompt_tokens": (usage or {}).get("prompt_tokens"),
            "completion_tokens": (usage or {}).get("completion_tokens")}

def decode_rate(r):
    if not r.get("completion_tokens") or r.get("ttft") is None:
        return None
    dt = r["wall"] - r["ttft"]
    return round(r["completion_tokens"] / dt, 1) if dt > 0 else None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000/v1")
    ap.add_argument("--model", default="flint-4bit")
    ap.add_argument("--metrics-url", default="http://127.0.0.1:8000/metrics")
    ap.add_argument("--out", default=None)
    ap.add_argument("--skip-ladder", action="store_true")
    args = ap.parse_args()

    out = {"date": time.strftime("%Y-%m-%d %H:%M"), "model": args.model,
           "engine": "Splash 1.5.0", "probe": "flint_thpt_probe/§28.9-caliber"}

    def draft_metric():
        try:
            with urllib.request.urlopen(args.metrics_url, timeout=5) as r:
                for line in r.read().decode().splitlines():
                    if line.startswith("splash_accepted_draft_tokens_total"):
                        return float(line.split()[-1])
        except Exception:
            return None
        return None

    draft_before = draft_metric()

    prose_rates, code_rates = [], []
    for i in range(3):
        r = request(args.base, args.model, PROSE, 512, stream=True, timeout=600)
        prose_rates.append(decode_rate(r))
        out[f"prose_run{i+1}"] = r
    for i in range(2):
        r = request(args.base, args.model, CODE, 512, stream=True, timeout=600)
        code_rates.append(decode_rate(r))
        out[f"code_run{i+1}"] = r
    out["prose_decode_tok_s"] = prose_rates
    out["code_decode_tok_s"] = code_rates
    vals = [v for v in prose_rates if v]
    out["prose_avg"] = round(sum(vals) / len(vals), 1) if vals else None
    vals = [v for v in code_rates if v]
    out["code_avg"] = round(sum(vals) / len(vals), 1) if vals else None

    if not args.skip_ladder:
        ladder = {}
        for k, target in (("16K", 16000), ("32K", 32000)):
            p = fill_prompt(target)
            cold = request(args.base, args.model, p, 8, stream=True, timeout=900)
            warm = request(args.base, args.model, p, 8, stream=True, timeout=900)
            ptoks = cold.get("prompt_tokens")
            prefill = round(ptoks / cold["ttft"], 0) if ptoks and cold.get("ttft") else None
            ladder[k] = {"cold_ttft_s": round(cold["ttft"], 2) if cold.get("ttft") else None,
                         "warm_ttft_s": round(warm["ttft"], 2) if warm.get("ttft") else None,
                         "prompt_tokens": ptoks,
                         "cold_prefill_tok_s": prefill}
            out[f"ladder_{k}"] = ladder[k]
        out["ladder"] = {k: {"cold_ttft_s": v["cold_ttft_s"], "warm_ttft_s": v["warm_ttft_s"],
                             "prefill_tok_s": v["cold_prefill_tok_s"]} for k, v in ladder.items()}

    draft_after = draft_metric()
    if draft_before is not None and draft_after is not None:
        out["accepted_draft_tokens_delta"] = draft_after - draft_before

    print(json.dumps({k: v for k, v in out.items() if not k.startswith(("prose_run", "code_run", "ladder_"))},
                     ensure_ascii=False, indent=1))
    if args.out:
        json.dump(out, open(args.out, "w"), ensure_ascii=False, indent=1)
        print("[saved]", args.out)

if __name__ == "__main__":
    main()
