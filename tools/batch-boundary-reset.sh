#!/usr/bin/env bash
# ============================================================
# 批界重置闸（batch-boundary reset gate）
# ------------------------------------------------------------
# 用途：批跑流程（swe-eval 的 run_agent.py）在【批界】与【任务界】调用本脚本；
#       本脚本自己判断"该不该重置"，不该重置就**什么都不做**（不重启后端）。
#
# 为什么需要它（2026-11-03/04 实测）
# ----------------------------------
# splash 的内存与缓存是**单调累积**的：KV 页 + recurrent state 撑满 Metal 预算，
# SSD 前缀缓存配额同时被填满 ⇒ 后果是 prefix 无法再扩展（cached 卡死在某个
# token 数）→ 每轮都要重新冷 prefill 50–95s，TTFT 持续恶化。
# 实测：8–16 小时即可把两个上限顶满（比按配额倒推的 36h 快得多），
# 而**引擎侧没有任何自愈路径**（--idle-release 只释放权重，不释放 KV/state）。
# ⇒ 唯一有效的手段就是定期清零，即 tools/reset-backend-cache.sh。
#
# 设计约束
# --------
# · **fail-open**：任何失败都只告警、退出码 0 —— 绝不因重置失败而打断批跑；
# · **不滥杀**：只有当 SSD 配额或 Metal 占用达到阈值（或已有分配拒绝）时才重置，
#   因为一次重置 = 一次冷 prefill（30–50s）+ 模型重载，不能无谓触发；
# · **节流**：两次重置之间至少间隔 BATCH_RESET_MIN_INTERVAL_S；
# · **只对 splash 生效**：其他后端没有持久前缀缓存，直接跳过（不重启）。
#
# 环境变量
# --------
#   BATCH_RESET_ENABLED=1|0        总开关（默认 1）
#   BATCH_RESET_THRESHOLD_PCT=90    触发阈值（占配额百分比，默认 90）
#   BATCH_RESET_MIN_INTERVAL_S=7200 两次重置的最小间隔（默认 2h）
#   BATCH_RESET_DRAIN_WAIT=30       停后端前等在途请求排空的上限秒数
#   BATCH_RESET_BACKEND_PORT=8081   后端 metrics 端口
#   BATCH_WARMUP_ENABLED=1|0        批前预热开关（默认 1）
#   BATCH_WARMUP_CHARS=24000        合成预热前缀字符数（无 prompt-file 时用）
#   BATCH_WARMUP_PROMPT_FILE=       真实前缀文件（推荐：直接灌进 prefix cache）
#   BATCH_WARMUP_TIMEOUT=180        预热请求超时秒数
#   BATCH_WARMUP_PHASE_MATCH=批开始 该 phase（子串匹配）额外触发预热；置空则只预热重置后
#
# 批前预热（2026-11-21 新增）
# ----------------------------
# 重置/重启后的【首个】请求要一次性承担权重装载 + KV/state 分配 + 冷 prefill，
# 长上下文实测 30–130s，客户端常在 10–15s 就超时断开（2026-11-21 01:19 实测：
# 133K 冷请求 11s 被 Cancelled）。预热 = 放批之前先打一条代表性长前缀，把这份
# 一次性成本吸收到批外，并让该前缀进入 prefix cache。
# 触发时机：① 每次重置成功后（此时必冷）；② phase 命中 BATCH_WARMUP_PHASE_MATCH
# 且本次未重置（避免重复预热）。同样 fail-open，失败只告警。
#
# 用法（批跑侧调用，返回码恒为 0）
#   bash /Users/jinsongwang/APP/llama.cpp/tools/batch-boundary-reset.sh "批开始"
# ============================================================

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

: "${BATCH_RESET_ENABLED:=1}"
: "${BATCH_RESET_THRESHOLD_PCT:=90}"
: "${BATCH_RESET_MIN_INTERVAL_S:=7200}"
: "${BATCH_RESET_DRAIN_WAIT:=30}"
: "${BATCH_RESET_BACKEND_PORT:=8081}"
: "${BATCH_RESET_DRY_RUN:=0}"   # 1 = 只报判据不动手（验证/演练用）

# 批前预热（默认开）
: "${BATCH_WARMUP_ENABLED:=1}"
: "${BATCH_WARMUP_CHARS:=24000}"
: "${BATCH_WARMUP_PROMPT_FILE:=}"
: "${BATCH_WARMUP_TIMEOUT:=180}"
: "${BATCH_WARMUP_PHASE_MATCH:=批开始}"

PHASE="${1:-}"

STAMP="$REPO_ROOT/logs/.last_batch_reset"
RESET_SCRIPT="$SCRIPT_DIR/reset-backend-cache.sh"
WARMUP_SCRIPT="$SCRIPT_DIR/splash_warmup.py"

say() { echo "[batch-reset][$(date "+%H:%M:%S")] $*"; }

# 预热：把重启后首次冷 prefill 挪到批外。fail-open —— 失败只告警。
maybe_warmup() {
    local why="${1:-批前预热}"
    if [[ "$BATCH_WARMUP_ENABLED" != "1" ]]; then
        say "跳过预热（BATCH_WARMUP_ENABLED=${BATCH_WARMUP_ENABLED}）"
        return 0
    fi
    if [[ ! -f "$WARMUP_SCRIPT" ]]; then
        say "跳过预热（缺少 ${WARMUP_SCRIPT}）"
        return 0
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        say "跳过预热（无 python3）"
        return 0
    fi
    local args=(--base "http://127.0.0.1:${BATCH_RESET_BACKEND_PORT}/v1"
                --max-tokens 8 --timeout "$BATCH_WARMUP_TIMEOUT")
    if [[ -n "$BATCH_WARMUP_PROMPT_FILE" ]]; then
        args+=(--prompt-file "$BATCH_WARMUP_PROMPT_FILE")
    else
        args+=(--chars "$BATCH_WARMUP_CHARS")
    fi
    say "预热开始（${why}；前缀=${BATCH_WARMUP_PROMPT_FILE:-合成 ${BATCH_WARMUP_CHARS} 字符}）"
    local out rc
    out="$(python3 "$WARMUP_SCRIPT" "${args[@]}" 2>&1)"; rc=$?
    if (( rc == 0 )); then
        say "预热完成: $(printf '%s' "$out" | tail -n 1)"
    else
        say "预热失败（不影响批跑，rc=${rc}）: $(printf '%s' "$out" | tail -n 2 | tr '\n' ' ')"
    fi
    return 0
}

phase_is_batch_start() {
    [[ -n "$BATCH_WARMUP_PHASE_MATCH" && -n "$PHASE" && "$PHASE" == *"$BATCH_WARMUP_PHASE_MATCH"* ]]
}

# 1) 总开关
if [[ "$BATCH_RESET_ENABLED" != "1" ]]; then
    say "跳过（BATCH_RESET_ENABLED=${BATCH_RESET_ENABLED}）"
    exit 0
fi

# 2) 节流：距上次重置不足最小间隔就不动
if [[ -f "$STAMP" ]]; then
    now="$(date +%s)"
    last="$(stat -f%m "$STAMP" 2>/dev/null || echo 0)"
    age=$(( now - last ))
    if (( age < BATCH_RESET_MIN_INTERVAL_S )); then
        say "跳过（距上次重置 ${age}s < ${BATCH_RESET_MIN_INTERVAL_S}s）"
        exit 0
    fi
fi

# 3) 取引擎指标（非 splash 后端没有 splash_* 指标 → 直接跳过）
metrics="$(curl -s -m 5 "http://127.0.0.1:${BATCH_RESET_BACKEND_PORT}/metrics" 2>/dev/null || true)"
if [[ -z "$metrics" ]] || ! grep -q "^splash_ready" <<< "$metrics"; then
    say "跳过（后端 :${BATCH_RESET_BACKEND_PORT} 无 splash 指标 —— 非 splash 后端或未启动）"
    exit 0
fi

read -r disk_used disk_limit mem_cur mem_limit denied ready <<EOF
$(awk '
  /^splash_ready /                        {ready=$NF}
  /^splash_disk_used_bytes /              {du=$NF}
  /^splash_disk_limit_bytes /             {dl=$NF}
  /^splash_memory_current_bytes /         {mu=$NF}
  /^splash_memory_limit_bytes /           {ml=$NF}
  /^splash_memory_denied_reservations_total/ {dn=$NF}
  END {printf "%s %s %s %s %s %s", du, dl, mu, ml, dn, ready}
' <<< "$metrics")
EOF

if [[ "${ready:-0}" != "1" ]]; then
    say "跳过（引擎未就绪 splash_ready=${ready:-?}）"
    exit 0
fi

# 4) 判据：SSD 配额或 Metal 占用达到阈值，或已有内存分配拒绝
dirty=0
reason=""
if [[ -n "${disk_used:-}" && -n "${disk_limit:-}" && "${disk_limit:-0}" -gt 0 ]]; then
    pct=$(( disk_used * 100 / disk_limit ))
    if (( pct >= BATCH_RESET_THRESHOLD_PCT )); then
        dirty=1; reason="SSD 配额 ${pct}% ≥ ${BATCH_RESET_THRESHOLD_PCT}%"
    fi
fi
if [[ -n "${mem_cur:-}" && -n "${mem_limit:-}" && "${mem_limit:-0}" -gt 0 ]]; then
    pct=$(( mem_cur * 100 / mem_limit ))
    if (( pct >= BATCH_RESET_THRESHOLD_PCT )); then
        dirty=1; reason="${reason:+${reason}；}Metal 占用 ${pct}% ≥ ${BATCH_RESET_THRESHOLD_PCT}%"
    fi
fi
if [[ -n "${denied:-}" ]] && (( ${denied:-0} > 0 )); then
    dirty=1; reason="${reason:+${reason}；}内存分配拒绝 ${denied} 次"
fi

if (( dirty == 0 )); then
    say "跳过（未达阈值：SSD $(( ${disk_used:-0} * 100 / ${disk_limit:-1} ))% / Metal $(( ${mem_cur:-0} * 100 / ${mem_limit:-1} ))% / denied ${denied:-0}）"
    # 批开始即使不重置也预热：引擎可能刚重启过（缓存为空），或上批结束后空闲释放了权重
    if phase_is_batch_start; then
        maybe_warmup "批前预热（phase=${PHASE}，未触发重置）"
    fi
    exit 0
fi

if [[ "$BATCH_RESET_DRY_RUN" == "1" ]]; then
    say "[dry-run] 会重置（原因: ${reason}）—— 未执行"
    exit 0
fi

# 5) 执行重置（fail-open：失败只告警）
say "触发重置（${reason}）"
if [[ ! -x "$RESET_SCRIPT" ]]; then
    say "重置脚本不存在或不可执行: $RESET_SCRIPT —— 跳过"
    exit 0
fi

if bash "$RESET_SCRIPT" --yes --drain-wait "$BATCH_RESET_DRAIN_WAIT" >/dev/null 2>&1; then
    mkdir -p "$(dirname "$STAMP")" 2>/dev/null || true
    date +%s > "$STAMP" 2>/dev/null || true
    say "重置完成（原因: ${reason}）"
    # 重置后缓存必空：立即预热，避免批内首个长请求撞冷 prefill 而被客户端超时打断
    maybe_warmup "批前预热（重置后必冷）"
else
    say "重置失败（不影响批跑）—— 详见 tools/reset-backend-cache.sh 的输出"
fi
exit 0
