#!/usr/bin/env python3
"""Splash 引擎预热（重启后一键跑）。

背景（2026-11-04 TTFT 分析）：引擎重启后首个请求要一次性承担
「权重装载 + KV/state 池分配 + 冷 prefill」；批跑期这条冷 TTFT 实测可达 30-40s，
而热态命中只需 0.1-1s。预热 = 重启完成、放批之前先跑一条代表性长 prompt，
把这份一次性成本吸收掉；若提供 --prompt-file（真实前缀），该前缀同时进入
prefix cache，后续同前缀请求直接命中。

用法:
  python3 tools/splash_warmup.py                          # 合成 24K 字符前缀
  python3 tools/splash_warmup.py --chars 40000            # 更长的合成前缀
  python3 tools/splash_warmup.py --prompt-file /tmp/p.txt # 真实前缀（推荐）
  python3 tools/splash_warmup.py --base http://127.0.0.1:8081/v1 --json

退出码: 0=预热成功 / 1=引擎不可用或请求失败（可直接用于重启流程的门）。
依赖: Python 标准库 only。
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:8081/v1"

_PARAGRAPH = (
    "系统说明：你是一个本地部署的编码代理，需要在仓库内定位问题、修改代码并运行测试。"
    "工作纪律：先读后改、改动最小、每次修改后运行相关测试；无法确定的事实必须查证而不是猜测；"
    "长任务优先保留可复现的中间结论，避免重复读取同一文件。"
)


def _build_prompt(chars: int, prompt_file: str = "") -> str:
    if prompt_file:
        with open(os.path.expanduser(prompt_file), encoding="utf-8") as f:
            text = f.read()
        if not text.strip():
            raise SystemExit("[warmup] prompt file is empty: %s" % prompt_file)
        return text
    if chars <= len(_PARAGRAPH):
        return _PARAGRAPH[:chars] if chars > 0 else _PARAGRAPH
    reps = int(chars / len(_PARAGRAPH)) + 1
    return (_PARAGRAPH * reps)[:chars]


def _resolve_model(base: str, model: str, api_key: str, timeout: int) -> str:
    if model:
        return model
    req = urllib.request.Request(base.rstrip("/") + "/models")
    if api_key:
        req.add_header("Authorization", "Bearer %s" % api_key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8"))
        data = body.get("data") or []
        if data and data[0].get("id"):
            return str(data[0]["id"])
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError, OSError) as e:
        raise SystemExit("[warmup] cannot resolve model from %s/models: %s" % (base, e))
    raise SystemExit("[warmup] /models returned no model id; pass --model explicitly")


def warmup(base: str, model: str, prompt: str, api_key: str,
           max_tokens: int, timeout: int) -> dict:
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }).encode("utf-8")
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions", data=payload,
        headers={"Content-Type": "application/json"}, method="POST")
    if api_key:
        req.add_header("Authorization", "Bearer %s" % api_key)
    t0 = time.time()
    ttft_ms = None
    chunks = 0
    usage = {}
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            # 只把「首个真正产出 token 的增量」记为 TTFT；role-only / 空 delta 不算
            delta = ((obj.get("choices") or [{}])[0] or {}).get("delta") or {}
            if ttft_ms is None and (delta.get("content") or delta.get("reasoning_content")):
                ttft_ms = int((time.time() - t0) * 1000)
            chunks += 1
            if obj.get("usage"):
                usage = obj["usage"]
    total_ms = int((time.time() - t0) * 1000)
    gen_tokens = usage.get("completion_tokens") or chunks
    decode_tps = None
    if ttft_ms is not None and total_ms > ttft_ms and gen_tokens:
        decode_tps = round(gen_tokens / ((total_ms - ttft_ms) / 1000.0), 1)
    return {
        "ttft_ms": ttft_ms,
        "total_ms": total_ms,
        "prompt_chars": len(prompt),
        "prompt_tokens": usage.get("prompt_tokens"),
        "gen_tokens": gen_tokens,
        "decode_tok_s": decode_tps,
        "model": model,
        "base": base,
    }


def main():
    ap = argparse.ArgumentParser(description="Splash 引擎预热（重启后一键跑）")
    ap.add_argument("--base", default=os.environ.get("PROXY_BASE", DEFAULT_BASE),
                    help="OpenAI 兼容 base（默认 %s；也读 PROXY_BASE）" % DEFAULT_BASE)
    ap.add_argument("--model", default="", help="模型 id（缺省从 /models 自动取）")
    ap.add_argument("--chars", type=int, default=24000,
                    help="合成前缀字符数（默认 24000；<0 用内置单段）")
    ap.add_argument("--prompt-file", default="", help="真实前缀文件（推荐，直接灌 prefix cache）")
    ap.add_argument("--max-tokens", type=int, default=8, help="生成长度（默认 8）")
    ap.add_argument("--timeout", type=int, default=300, help="请求超时秒数（默认 300）")
    ap.add_argument("--api-key", default=os.environ.get("LLAMA_API_KEY", ""),
                    help="可选 Bearer（默认读 LLAMA_API_KEY）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    prompt = _build_prompt(args.chars, args.prompt_file)
    model = _resolve_model(args.base, args.model, args.api_key, min(args.timeout, 60))
    try:
        res = warmup(args.base, model, prompt, args.api_key,
                     args.max_tokens, args.timeout)
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as e:
        print("[warmup] FAILED: %s" % e, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print("[warmup] ok  model=%s  chars=%d  ttft=%sms  total=%sms  "
              "decode=%s tok/s  gen_tokens=%s"
              % (res["model"], res["prompt_chars"], res["ttft_ms"], res["total_ms"],
                 res["decode_tok_s"], res["gen_tokens"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
