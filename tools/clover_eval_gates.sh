#!/usr/bin/env bash
# ============================================================
# Clover-35B-A3B-Preview 四门评估（队列项 clover-eval-1101）
# ------------------------------------------------------------
# ① 加载冒烟（1 分钟，出非空输出）
# ② 质量门 v3 = tools/knowledge_gate_9b.py（62 金标 / 7 类，通过线 overall≥0.75
#    且 unanswerable=1.0；基线：官方 27B@Splash1.5.0 PASS 59/62 = 95.2%）
# ③ 思考分布探针（4096 预算，看 content/reasoning 字符分布——扩散解码的已知坑：
#    思考型模型可能"消耗 4096 token 但输出全空"）
# ④ decode 对比（长输出 tok/s，对标官方 35B：splash 116-117 / kapitsa 148-150）
#
# 用法：
#   tools/clover_eval_gates.sh                # 全流程（需权重已在本地）
#   tools/clover_eval_gates.sh --wait-pack    # 先等权重落地，再自动跑完
#   tools/clover_eval_gates.sh --keep-running # 评估完不切回生产（调试用）
#
# 退出码：0=四门跑完（不代表全过，看输出）；1=权重缺失或引擎起不来。
# ⚠️ 评估期间会切走生产后端（splash 35B），结束时自动切回并 reload。
# ============================================================

set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

CLOVER_CONF="kapitsa-clover-35b-a3b"
PROD_CONF="splash-qwen36-35b-optiq"
PACK_DIR="${CLOVER_PACK_DIR:-$HOME/models/.partial/clover-35b-a3b-4bit}"
BASE="http://127.0.0.1:8081/v1"
MODEL="clover-35b-a3b:4bit"

WAIT_PACK=0
KEEP_RUNNING=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --wait-pack)    WAIT_PACK=1 ;;
        --keep-running) KEEP_RUNNING=1 ;;
        *) echo "未知参数: $1" >&2; exit 1 ;;
    esac
    shift
done

info() { echo "[clover-gate][$(date "+%H:%M:%S")] $*"; }
ok()   { echo "[clover-gate][ OK ] $*"; }
warn() { echo "[clover-gate][WARN] $*" >&2; }
err()  { echo "[clover-gate][ERR ] $*" >&2; }

# 权重是否齐（4 个 shard + 索引）
pack_ready() {
    local d="$1"
    [[ -d "$d" ]] || return 1
    local n
    n="$(find "$d" -maxdepth 1 -name "model-*.safetensors" -size +100M 2>/dev/null | wc -l | tr -d ' ')"
    [[ "$n" -ge 4 ]]
}

# 生产栈恢复（评估结束/异常都要走）
restore_prod() {
    [[ "$KEEP_RUNNING" -eq 1 ]] && { warn "--keep-running：保持 clover 引擎，不切回"; return 0; }
    info "恢复生产栈（${PROD_CONF}）..."
    ./manage.sh switch "$PROD_CONF" >/dev/null 2>&1 || true
    ./manage.sh stop-backend >/dev/null 2>&1 || true
    ./manage.sh start-backend >/dev/null 2>&1 || true
    sleep 3
    ./manage.sh reload >/dev/null 2>&1 || true
    sleep 3
    local m
    m="$(curl -s -m 8 http://127.0.0.1:8081/v1/models 2>/dev/null | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"][0]["id"])' 2>/dev/null)"
    if [[ "$m" == *"35B-A3B-OptiQ"* ]]; then
        ok "生产栈已恢复：$m"
    else
        warn "生产栈恢复异常（当前模型: ${m:-未知}）—— 请手工 ./manage.sh switch $PROD_CONF && ./manage.sh start-backend"
    fi
}
trap restore_prod EXIT

# ---------- 等权重 ----------
if [[ "$WAIT_PACK" -eq 1 ]]; then
    info "等待权重落地（${PACK_DIR}）..."
    while ! pack_ready "$PACK_DIR"; do
        sz="$(du -sh "$PACK_DIR" 2>/dev/null | cut -f1)"
        info "  尚不齐（当前 ${sz:-0}）… 60s 后再看"
        sleep 60
    done
    ok "权重已齐：$PACK_DIR"
fi

if ! pack_ready "$PACK_DIR"; then
    err "权重不齐：${PACK_DIR}（需要 4 个 >100MB 的 model-*.safetensors）"
    err "下载（可续传：断了重跑同一条即可，已下的分片不重下）："
    err "  HF_ENDPOINT=https://hf-mirror.com huggingface-cli download \\"
    err "      kapitsaprime/Clover-35B-A3B-Preview-MLX-4bit --local-dir ${PACK_DIR}"
    err "  注：当前网络到美西 CDN 仅 1–6 MB/s（19.5GB ≈ 数小时）⇒ 换网络/时段再下。"
    exit 1
fi

# ---------- 就位（用本地包克隆进 kapitsa 目录） ----------
info "把本地权重并入 kapitsa 模型目录（APFS clone，校验 checksum）..."
if ! kapitsa pull "$MODEL" --from "$PACK_DIR" 2>&1 | tail -5; then
    err "kapitsa pull --from 失败"
    exit 1
fi

# ---------- 切引擎 ----------
# 批跑保护：批跑在跑时切引擎 = 打断在途请求 ⇒ 等待批跑结束（可 --no-wait-batch 关闭）
if [[ "${NO_WAIT_BATCH:-0}" != "1" ]]; then
    while pgrep -f "exp _exec|run_agent.py" >/dev/null 2>&1; do
        info "检测到批跑在跑（exp _exec / run_agent.py）—— 等它结束再切引擎..."
        sleep 60
    done
    ok "无批跑在跑，可以切引擎"
fi

info "切到 $CLOVER_CONF 并启动（会停掉生产 splash 引擎，二者互斥）..."
./manage.sh switch "$CLOVER_CONF" >/dev/null 2>&1
./manage.sh stop-backend >/dev/null 2>&1
if ! ./manage.sh start-backend 2>&1 | tail -3; then
    err "clover 引擎启动失败——详见 ./manage.sh logs"
    exit 1
fi
sleep 3
./manage.sh reload >/dev/null 2>&1
sleep 3
srv="$(curl -s -m 8 http://127.0.0.1:8081/v1/models 2>/dev/null | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"][0]["id"])' 2>/dev/null)"
if [[ "$srv" != *clover* ]]; then
    err "引擎模型不是 clover（当前: ${srv:-未知}）"
    exit 1
fi
ok "引擎就绪：$srv"

# ---------- 门 ① 加载冒烟 ----------
info "门① 加载冒烟（短请求，看是否有非空输出）"
python3 - <<'PY'
import json, urllib.request
body={"model":"clover-35b-a3b:4bit","max_tokens":256,"temperature":1.0,
      "messages":[{"role":"user","content":"用一句话解释什么是扩散语言模型。"}]}
req=urllib.request.Request("http://127.0.0.1:8081/v1/chat/completions",
    data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
try:
    r=json.loads(urllib.request.urlopen(req,timeout=180).read().decode())
    u=r.get("usage",{}) or {}
    txt="".join((c.get("message") or {}).get("content","") for c in (r.get("choices") or []))
    print(f"    输出字符={len(txt)}  usage={json.dumps(u, ensure_ascii=False)[:160]}")
    print(f"    文本片段: {txt[:120]!r}")
except Exception as e:
    print("    冒烟失败:", type(e).__name__, str(e)[:160])
PY

# ---------- 门 ② 质量门 v3 ----------
info "门② 质量门 v3（62 金标 / 7 类，直连 ${BASE}）"
python3 tools/knowledge_gate_9b.py --base "$BASE" --model "$MODEL" 2>&1 | tail -18
gate2_rc=$?
if [[ "$gate2_rc" -eq 0 ]]; then ok "门② 通过（overall≥0.75 且 unanswerable=1.0）"; else warn "门② 未通过（exit ${gate2_rc}）——详见 logs/knowledge_gate/"; fi

# ---------- 门 ③ 思考分布探针 ----------
info "门③ 思考分布探针（4096 预算 → content/reasoning 字符分布）"
python3 - <<'PY'
import json, urllib.request
body={"model":"clover-35b-a3b:4bit","max_tokens":4096,"temperature":1.0,
      "messages":[{"role":"user","content":"请用中文写一段 300 字的说明，介绍扩散语言模型的块解码。"}]}
req=urllib.request.Request("http://127.0.0.1:8081/v1/chat/completions",
    data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
try:
    r=json.loads(urllib.request.urlopen(req,timeout=600).read().decode())
    u=r.get("usage",{}) or {}
    ch=(r.get("choices") or [{}])[0]
    msg=ch.get("message") or {}
    content=msg.get("content") or ""
    reasoning=msg.get("reasoning_content") or msg.get("reasoning") or ""
    if isinstance(content,list): content=json.dumps(content,ensure_ascii=False)
    if isinstance(reasoning,list): reasoning=json.dumps(reasoning,ensure_ascii=False)
    print(f"    finish={ch.get('finish_reason')}  completion_tokens={u.get('completion_tokens')}")
    print(f"    content 字符={len(content)}   reasoning 字符={len(reasoning)}")
    print(f"    content 片段: {content[:120]!r}")
    if len(content)==0:
        print("    ⚠️ 输出全空——与 ThinkingCap DWQ 在 Kapitsa 上的同款症状，需查导出/解码路径")
except Exception as e:
    print("    探针失败:", type(e).__name__, str(e)[:160])
PY

# ---------- 门 ④ decode 对比 ----------
info "门④ decode（长输出；引擎自己的计时行最准）"
python3 - <<'PY'
import json, urllib.request, time
ask="请用中文写一段 1200 字左右的说明，介绍 Python 装饰器的用法、常见坑与最佳实践。"
body={"model":"clover-35b-a3b:4bit","max_tokens":3000,"temperature":1.0,
      "messages":[{"role":"user","content":ask}]}
req=urllib.request.Request("http://127.0.0.1:8081/v1/chat/completions",
    data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
t0=time.time()
r=json.loads(urllib.request.urlopen(req,timeout=900).read().decode())
el=time.time()-t0; u=r.get("usage",{}) or {}
out=u.get("completion_tokens",0)
print(f"    墙钟 {el:.1f}s  in={u.get('prompt_tokens')} out={out}  端点侧≈{out/max(el-1.0,0.1):.1f} tok/s")
PY
grep -a "clover\|tokens in" logs/llama-server.log | tail -3 | cut -c1-200

info "四门结束（报告目录：logs/knowledge_gate/）"
