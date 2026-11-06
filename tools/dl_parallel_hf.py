#!/usr/bin/env python3
"""分片并行的 HuggingFace 仓库下载器（可续传）。

为什么需要它（2026-11-06 实测）
------------------------------
本机到 HF 镜像的 **单连接** 被限到 ~2.2 MB/s，但**多连接可叠加**：
4 并发实测 2.2×4 ≈ 8.9 MB/s。`huggingface-cli` 在本机反而更慢（该仓走 Xet，
8 workers 一度 0 MB/s），且中断后 `.incomplete` 分片会丢。

本工具按固定块（默认 32MB）用 range 请求并行下载，块文件落盘即"已完成"：
断了重跑同一条命令 → 只补缺块。全部分片下载完后按序拼装成最终文件。

用法
----
    python3 tools/dl_parallel_hf.py <repo_id> <local_dir> [--workers 10] [--chunk-mb 32]
    python3 tools/dl_parallel_hf.py kapitsaprime/Clover-35B-A3B-Preview-MLX-4bit \
        ~/models/.partial/clover-35b-a3b-4bit

环境变量：HF_ENDPOINT（默认 https://hf-mirror.com）、HF_TOKEN（私有仓需要）。

退出码：0 = 全部文件就位；1 = 有失败（重跑续传）。
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

ENDPOINT = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com").rstrip("/")
TOKEN = os.environ.get("HF_TOKEN", "")

_print_lock = threading.Lock()


class _Redirect308(urllib.request.HTTPRedirectHandler):
    """Python 3.9 的默认处理器不认 308（HF 镜像对大文件用 308 Permanent Redirect）。

    3.9 里 ``http_error_302`` 被绑定到 301/303/307 而**没有 308**（3.11 才加），
    所以 308 会直接落到 ``http_error_default``。这里把 308 也接到 302 的处理上
    （308 语义 = 307：保留方法与 Range 头），再复制原请求头重发。
    """

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code == 308:
            newheaders = {k: v for k, v in req.headers.items()}
            return urllib.request.Request(newurl, headers=newheaders,
                                          method=req.get_method())
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_Redirect308())


def log(msg):
    with _print_lock:
        print(f"[dl] {msg}", flush=True)


def _headers(extra=None):
    h = {}
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    if extra:
        h.update(extra)
    return h


def list_files(repo):
    """返回 [(rfilename, size)]；size 取 API 的 size 字段（不可得则 None）。"""
    url = f"{ENDPOINT}/api/models/{repo}?blobs=true"
    req = urllib.request.Request(url, headers=_headers())
    with _OPENER.open(req, timeout=30) as r:
        data = json.load(r)
    out = []
    for s in data.get("siblings") or []:
        name = s.get("rfilename")
        if not name:
            continue
        size = s.get("size")
        if size is None and isinstance(s.get("lfs"), dict):
            size = s["lfs"].get("size")
        out.append((name, size))
    return out


def resolve_url(repo, name):
    return f"{ENDPOINT}/{repo}/resolve/main/{name}"


def file_size_via_head(repo, name):
    req = urllib.request.Request(resolve_url(repo, name), headers=_headers(), method="HEAD")
    with _OPENER.open(req, timeout=30) as r:
        # 跟随重定向后 content-length 是真实大小；x-linked-size 也可能给出
        n = r.headers.get("x-linked-size") or r.headers.get("Content-Length")
        return int(n) if n else None


def fetch_range(repo, name, start, end, dest):
    """下载 [start, end] 到 dest（已存在且大小正确则跳过）。"""
    want = end - start + 1
    if os.path.exists(dest) and os.path.getsize(dest) == want:
        return want
    req = urllib.request.Request(
        resolve_url(repo, name),
        headers=_headers({"Range": f"bytes={start}-{end}"}),
    )
    for attempt in range(4):
        try:
            with _OPENER.open(req, timeout=60) as r:
                if r.status not in (200, 206):
                    raise RuntimeError(f"HTTP {r.status}")
                data = r.read()
            if len(data) != want:
                raise RuntimeError(f"短读 {len(data)}/{want}")
            tmp = dest + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, dest)
            return want
        except Exception as e:
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))
            log(f"  重试 {name} [{start}-{end}]：{type(e).__name__} {str(e)[:80]}")
    return 0


def download_file(repo, name, size, local_dir, chunk_bytes, pool, progress):
    final = os.path.join(local_dir, name)
    if os.path.exists(final) and size and os.path.getsize(final) == size:
        progress["done_bytes"] += size
        log(f"跳过（已完整）{name} {size/2**20:.1f} MiB")
        return 0

    if not size:
        size = file_size_via_head(repo, name)
    if not size:
        raise RuntimeError(f"无法确定大小: {name}")

    os.makedirs(os.path.dirname(final) or ".", exist_ok=True)
    parts_dir = final + ".parts"
    os.makedirs(parts_dir, exist_ok=True)

    ranges = [(i, min(i + chunk_bytes, size) - 1) for i in range(0, size, chunk_bytes)]
    log(f"{name}: {size/2**20:.1f} MiB / {len(ranges)} 块（{chunk_bytes//2**20}MB×{len(ranges)}）")

    futures = []
    for idx, (s, e) in enumerate(ranges):
        dest = os.path.join(parts_dir, f"{idx:05d}.part")
        futures.append(pool.submit(fetch_range, repo, name, s, e, dest))

    got = 0
    for fut in as_completed(futures):
        n = fut.result()
        got += n
        progress["done_bytes"] += n
        if progress["total_bytes"]:
            pct = 100.0 * progress["done_bytes"] / progress["total_bytes"]
            speed = progress["done_bytes"] / max(time.time() - progress["t0"], 1)
            log(f"  {name} {got/2**20:.0f}/{size/2**20:.0f} MiB | 总计 {pct:5.1f}% | {speed/2**20:.1f} MiB/s")

    # 拼装
    if os.path.exists(final):
        os.remove(final)
    with open(final, "wb") as out:
        for idx in range(len(ranges)):
            part = os.path.join(parts_dir, f"{idx:05d}.part")
            with open(part, "rb") as pf:
                while True:
                    buf = pf.read(8 << 20)
                    if not buf:
                        break
                    out.write(buf)
    # 拼装完成后删掉分片，否则目录会被"最终文件 + 分片"双份占用（实测 19.5GB → 36GB）
    for idx in range(len(ranges)):
        part = os.path.join(parts_dir, f"{idx:05d}.part")
        if os.path.exists(part):
            os.remove(part)
    try:
        os.rmdir(parts_dir)
    except OSError:
        pass
    if os.path.getsize(final) != size:
        raise RuntimeError(f"拼装后大小不符 {name}: {os.path.getsize(final)} != {size}")
    log(f"完成 {name}（{size/2**20:.1f} MiB）")
    return size


def main():
    ap = argparse.ArgumentParser(description="分片并行 HF 下载器（可续传）")
    ap.add_argument("repo")
    ap.add_argument("local_dir")
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--chunk-mb", type=int, default=32)
    ap.add_argument("--include", default="", help="只下匹配的子串（逗号分隔）")
    args = ap.parse_args()

    os.makedirs(args.local_dir, exist_ok=True)
    files = list_files(args.repo)
    if args.include:
        pats = [p for p in args.include.split(",") if p]
        files = [(n, s) for n, s in files if any(p in n for p in pats)]
    log(f"{args.repo}: {len(files)} 个文件；endpoint={ENDPOINT} workers={args.workers}")

    total = sum(s for _, s in files if s) or 0
    have = 0
    for n, s in files:
        fp = os.path.join(args.local_dir, n)
        if s and os.path.exists(fp) and os.path.getsize(fp) == s:
            have += s
    progress = {"done_bytes": have, "total_bytes": total, "t0": time.time()}

    chunk = args.chunk_mb * 2**20
    errors = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        # 大文件优先，先把带宽吃满
        for name, size in sorted(files, key=lambda x: -(x[1] or 0)):
            try:
                download_file(args.repo, name, size, args.local_dir, chunk, pool, progress)
            except Exception as e:
                errors += 1
                log(f"失败 {name}: {type(e).__name__} {str(e)[:120]}")
    spent = time.time() - progress["t0"]
    log(f"结束：{progress['done_bytes']/2**30:.2f} GiB / {total/2**30:.2f} GiB，用时 {spent/60:.1f} min，"
        f"平均 {(progress['done_bytes']-have)/max(spent,1)/2**20:.1f} MiB/s，失败 {errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
