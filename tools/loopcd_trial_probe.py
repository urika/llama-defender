#!/usr/bin/env python3
"""loopcd_trial_probe.py —— Looped Qwen4 + LoopCD 试跑的验收探针（标准库）

对 sushi serve 的 OpenAI 兼容端点做：
  1) 固定质量探针（3 题，温度 0）— 对比 LoopCD 开/关输出是否漂移
  2) decode 速率测量（256 tok 请求，wall/tok）
  3) 上下文与状态读取（/v1/models、/metrics 若可用）

用法:
    python3 tools/loopcd_trial_probe.py --base http://127.0.0.1:12345 --tag loopcd_on
    python3 tools/loopcd_trial_probe.py --base http://127.0.0.1:12345 --tag loopcd_off
结果写到 /tmp/loopcd_trial_<tag>.json
"""
import argparse, json, time, urllib.request

PROMPTS = [
    "中国的首都是哪里？一句话回答。",
    "用一句话解释什么是黑洞。",
    "1+1等于几？只回答数字。",
]

def chat(base, model, q, max_tokens=256, temperature=0.0):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": q}],
        "max_tokens": max_tokens, "temperature": temperature,
    }).encode()
    req = urllib.request.Request(base + "/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.load(r)
    dt = time.time() - t
    m = d["choices"][0]["message"]
    return {"q": q, "answer": (m.get("content") or "")[:300],
            "reasoning_len": len(m.get("reasoning_content") or ""),
            "finish": d["choices"][0].get("finish_reason"),
            "wall_s": round(dt, 2),
            "completion_tokens": d.get("usage", {}).get("completion_tokens", 0)}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:12345")
    ap.add_argument("--model", default="")
    ap.add_argument("--tag", default="trial")
    args = ap.parse_args()

    try:
        with urllib.request.urlopen(args.base + "/v1/models", timeout=10) as r:
            models = json.load(r).get("data", [])
    except Exception as e:
        models = [{"error": str(e)}]
    model = args.model or (models[0].get("id") if models and "id" in models[0] else "")

    out = {"tag": args.tag, "base": args.base, "model": model,
           "models": models, "probes": []}
    for q in PROMPTS:
        try:
            out["probes"].append(chat(args.base, model, q))
        except Exception as e:
            out["probes"].append({"q": q, "error": str(e)})
        # 速率用第 3 题的 completion_tokens/wall 估算
        p = out["probes"][-1]
        if "completion_tokens" in p and p.get("wall_s"):
            out["effective_decode_tok_s"] = round(
                p["completion_tokens"] / max(p["wall_s"] - 0.3, 0.1), 1)

    fn = f"/tmp/loopcd_trial_{args.tag}.json"
    with open(fn, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(json.dumps(out, ensure_ascii=False, indent=2)[:3000])
    print(f"\nSaved: {fn}")

if __name__ == "__main__":
    main()
