#!/usr/bin/env bash
# ============================================================
# 批间后端状态重置（splash 专用优化，其他后端退化为纯重启）
#
# 背景（2026-11-04 实测）：
#   splash 的持久前缀缓存会随批跑单调累积——每会话的 KV 页 + recurrent state
#   落盘，19.3h / 55 个会话后：
#     · Metal 28G 硬顶贴顶（current 29.25GB / limit 30.06GB），分配拒绝 ~2.6k/分钟；
#     · SSD 配额 8GiB 用满 99.997%，prefix 命中冻结（43,168 / 93,657 = 46.1%），
#       每轮要冷 prefill ~50K tokens → TTFT 51–95s、decode 42–56 tok/s；
#     · slot 文件物理占用 32GiB（表观 51.7GiB 稀疏），降配额**不会**缩小足迹，
#       变成 macOS 换页债务（swap 29GB、系统 free% 掉到 18–28%）。
#   单靠扩配额只是延后（净增速 ≈0.45GiB/h，16G 约 36h 再满），必须**定期清零**。
#
# 本脚本做的事：优雅停后端 → 删持久缓存目录 → 重启 → 采集验收指标。
#   · 只用 manage.sh stop-backend（不 kill -9）：强杀后端会让 Metal 挂起，
#     需要重启系统才能恢复（见 AGENTS.md §8.6）。
#   · 缓存目录只在后端完全停止后删除（引擎持有 mmap 时删会损坏索引）。
#   · 删除的是缓存，不是数据：会话历史在 dsh/代理侧，重启后首个请求是冷 prefill
#     （~30–40s），跨重启不再有前缀命中。
#
# 用法：
#   tools/reset-backend-cache.sh                # 停 → 清 → 起 → 验收（交互确认）
#   tools/reset-backend-cache.sh --yes          # 非交互（批跑脚本用）
#   tools/reset-backend-cache.sh --dry-run      # 只打印将要执行的动作
#   tools/reset-backend-cache.sh --keep-cache   # 只重启，不删缓存
#   tools/reset-backend-cache.sh --no-start     # 只停 + 清（稍后手工起）
#   tools/reset-backend-cache.sh --drain-wait 120   # 等待在途请求排空的上限秒数
#
# 退出码：0 = 成功；1 = 失败（详见脚本末尾的验收判定）。
# ============================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
MANAGE="$REPO_ROOT/manage.sh"

# 默认值（可被环境变量覆盖）
: "${SPLASH_CACHE_DIR:=$HOME/Library/Caches/Splash/prefix-cache}"
: "${RESET_DRAIN_WAIT:=60}"
: "${RESET_START_TIMEOUT:=300}"

DRY_RUN=0
KEEP_CACHE=0
NO_START=0
ASSUME_YES=0
DRAIN_WAIT="$RESET_DRAIN_WAIT"

# ---------- 输出 helpers（中文；与 manage.sh 风格一致） ----------
if [[ -t 1 ]]; then
    C_RED=$'\033[0;31m'; C_GRN=$'\033[0;32m'; C_YEL=$'\033[1;33m'
    C_CYN=$'\033[0;36m'; C_DIM=$'\033[0;90m'; C_OFF=$'\033[0m'
else
    C_RED=""; C_GRN=""; C_YEL=""; C_CYN=""; C_DIM=""; C_OFF=""
fi
info() { echo "${C_CYN}[INFO]${C_OFF} $*"; }
ok()   { echo "${C_GRN}[ OK ]${C_OFF} $*"; }
warn() { echo "${C_YEL}[WARN]${C_OFF} $*" >&2; }
error(){ echo "${C_RED}[ERR ]${C_OFF} $*" >&2; }
dim()  { echo "${C_DIM}$*${C_OFF}"; }

usage() {
    sed -n '2,40p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
}

# ---------- 参数解析 ----------
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)    DRY_RUN=1 ;;
        --keep-cache) KEEP_CACHE=1 ;;
        --no-start)   NO_START=1 ;;
        --yes|-y)     ASSUME_YES=1 ;;
        --drain-wait) DRAIN_WAIT="${2:-60}"; shift ;;
        --timeout)    RESET_START_TIMEOUT="${2:-300}"; shift ;;
        -h|--help)    usage ;;
        *) echo "未知参数: $1（--help 看用法）" >&2; exit 1 ;;
    esac
    shift
done

[[ -x "$MANAGE" ]] || { error "找不到 manage.sh: $MANAGE"; exit 1; }

# ---------- 读取当前激活配置 ----------
LLAMA_BACKEND="unknown"
LLAMA_PORT="8081"
# shellcheck source=/dev/null
[[ -f "$REPO_ROOT/configs/active.conf" ]] && source "$REPO_ROOT/configs/active.conf"
: "${LLAMA_BACKEND:=unknown}"
: "${LLAMA_PORT:=8081}"

# 残留进程匹配必须**只认主后端**：辅助引擎（如 embedgemma2 的 llama-server-eg2）
# 与主后端同名族，用宽模式会误杀辅助引擎（2026-11-04 首跑事故）。
_main_backend_proc_re() {
    case "$LLAMA_BACKEND" in
        splash)
            # splash 1.4.0 = 前端 python -m server.server + 引擎 splash serve-native
            echo "libexec/engine/splash serve-native|libexec/python/bin/python[0-9.]* .*-m server\.server" ;;
        llama-server)
            # 排除 llama-server-eg2 等辅助实例（其后是 '-' 而非空格）
            echo "llama-server( |$)" ;;
        rapid-mlx)
            echo "rapid-mlx|mlx_lm\.server" ;;
        *)
            echo "" ;;
    esac
}

# ---------- 指标采集 ----------
# 从 :PORT/metrics 抓一个标量；取不到返回空
_metric() {
    local name="$1"
    curl -s -m 5 "http://127.0.0.1:${LLAMA_PORT}/metrics" 2>/dev/null \
        | awk -v n="$name" 'index($1, n) == 1 {print $NF; exit}' \
        | tr -d '\r' || true
}

# 带 label 的标量（如 splash_memory_pressure{state="normal"}）
_metric_label() {
    local name="$1" state="$2"
    curl -s -m 5 "http://127.0.0.1:${LLAMA_PORT}/metrics" 2>/dev/null \
        | awk -v n="$name" -v s="$state" 'index($1, n) && index($1, s) {print $NF; exit}' \
        | tr -d '\r' || true
}

# 在途请求数（splash 前端活跃数；其它后端返回 0）
_active_requests() {
    local v
    v="$(_metric splash_frontend_active)"
    [[ "$v" =~ ^[0-9]+$ ]] && echo "$v" || echo 0
}

_cache_dir() {
    if [[ "$LLAMA_BACKEND" == "splash" ]]; then
        echo "$SPLASH_CACHE_DIR"
    else
        echo ""
    fi
}

_cache_size() {
    local d="$1"
    [[ -n "$d" && -d "$d" ]] || { echo "0B"; return; }
    local out
    out="$(du -sh "$d" 2>/dev/null | cut -f1)"
    echo "${out:-0B}"
}

# 删除前的路径安全闸：必须是绝对路径、不得是 / 或家目录顶层、至少两级深度。
# 目的：即便 SPLASH_CACHE_DIR 被误配成 $HOME 之类，也不会被"清空"。
_cache_dir_is_safe() {
    local d="${1:-}"
    [[ -n "$d" ]] || return 1
    [[ "$d" == /* ]] || return 1
    case "$d" in
        "/"|"$HOME"|"$HOME/Library"|"$HOME/Library/Caches") return 1 ;;
    esac
    [[ "$d" =~ ^/[^/]+/[^/]+/ ]] || return 1
    return 0
}

_snapshot() {
    # 输出 KEY=VALUE 的键值对，便于前后对比
    local d; d="$(_cache_dir)"
    echo "backend=${LLAMA_BACKEND}"
    echo "port=${LLAMA_PORT}"
    echo "ready=$(_metric splash_ready)"
    echo "memory_limit=$(_metric splash_memory_limit_bytes)"
    echo "memory_current=$(_metric splash_memory_current_bytes)"
    echo "mem_pressure_normal=$(_metric_label splash_memory_pressure 'state="normal"')"
    echo "mem_pressure_warning=$(_metric_label splash_memory_pressure 'state="warning"')"
    echo "disk_limit=$(_metric splash_disk_limit_bytes)"
    echo "disk_used=$(_metric splash_disk_used_bytes)"
    echo "denied_reservations=$(_metric splash_memory_denied_reservations_total)"
    echo "kv_pages_allocated=$(_metric splash_kv_pages_allocated)"
    echo "cache_dir_size=$(_cache_size "$d")"
    echo "swap_used=$(sysctl -n vm.swapusage 2>/dev/null | sed -n 's/.*used = \([0-9.]*\)\([MG]\).*/\1\2/p')"
    echo "mem_free_pct=$(memory_pressure 2>/dev/null | awk -F': ' '/free percentage/{print $2}')"
}

_print_snapshot() {
    local title="$1"; shift
    local kv="$1"
    echo
    info "$title"
    while IFS='=' read -r k v; do
        [[ -n "$k" ]] || continue
        printf "    %-24s %s\n" "$k" "$v"
    done <<< "$kv"
}

# ---------- 确认 ----------
_confirm() {
    [[ "$ASSUME_YES" -eq 1 ]] && return 0
    [[ -t 0 ]] || { warn "非交互环境且未给 --yes，跳过（不会中断在途请求）"; return 1; }
    local ans
    read -r -p "确认执行后端重启？会中断当前在途请求 [y/N] " ans
    [[ "$ans" =~ ^[Yy]$ ]]
}

# ---------- 主流程 ----------
main() {
    local cache_dir; cache_dir="$(_cache_dir)"
    local before; before="$(_snapshot)"

    _print_snapshot "重置前状态" "$before"

    if [[ "$LLAMA_BACKEND" != "splash" ]]; then
        warn "当前后端为 ${LLAMA_BACKEND}，没有 splash 持久缓存目录 → 本脚本退化为纯重启。"
    fi

    # 1) 等待在途请求排空（尽量不打断正在生成的响应）
    if [[ "$DRY_RUN" -eq 0 ]]; then
        local waited=0 active
        active="$(_active_requests)"
        while [[ "$active" -gt 0 && "$waited" -lt "$DRAIN_WAIT" ]]; do
            info "等待在途请求排空（active=${active}，已等 ${waited}s）..."
            sleep 2
            waited=$((waited + 2))
            active="$(_active_requests)"
        done
        if [[ "$active" -gt 0 ]]; then
            warn "仍有 $active 个在途请求（已等 ${waited}s，达到 --drain-wait 上限）"
        fi
    fi

    if [[ "$DRY_RUN" -eq 1 ]]; then
        info "[dry-run] 将执行："
        dim "    1) $MANAGE stop-backend      # 优雅停后端（禁用 kill -9）"
        if [[ "$KEEP_CACHE" -eq 0 && -n "$cache_dir" ]]; then
            dim "    2) 清空 ${cache_dir}/*        # 清持久前缀缓存（当前 $(_cache_size "$cache_dir")）"
        else
            dim "    2) 跳过清缓存（--keep-cache 或该后端无缓存目录）"
        fi
        if [[ "$NO_START" -eq 1 ]]; then
            dim "    3) 不重启（--no-start）"
        else
            dim "    3) $MANAGE start-backend    # 重启并等待就绪"
            dim "    4) 采集验收指标"
        fi
        return 0
    fi

    if ! _confirm; then
        info "已取消，未做任何改动。"
        return 0
    fi

    # 2) 优雅停后端
    info "停止本地后端（优雅）..."
    "$MANAGE" stop-backend || { error "stop-backend 失败"; return 1; }
    sleep 2

    # 3) 检查残留进程（2026-10-22 事故：残留 serve-native 仍占 ~21GB Metal 内存）
    #    ⚠️ 只匹配【主后端】自己的进程，绝不碰辅助引擎（embedgemma2 等）。
    local proc_re; proc_re="$(_main_backend_proc_re)"
    local leftovers=""
    if [[ -n "$proc_re" ]]; then
        leftovers="$(pgrep -f "$proc_re" 2>/dev/null | tr '\n' ' ' || true)"
    fi
    if [[ -n "${leftovers// /}" ]]; then
        warn "检测到残留主后端进程: ${leftovers} → 兜底 SIGTERM（不用 SIGKILL，避免 Metal 挂起）"
        pkill -TERM -f "$proc_re" 2>/dev/null || true
        sleep 5
        leftovers="$(pgrep -f "$proc_re" 2>/dev/null | tr '\n' ' ' || true)"
        if [[ -n "${leftovers// /}" ]]; then
            warn "仍有残留: ${leftovers} → 再次 SIGTERM"
            pkill -TERM -f "$proc_re" 2>/dev/null || true
            sleep 5
        fi
    fi

    # 4) 清持久缓存（必须在后端完全停止之后）
    if [[ "$KEEP_CACHE" -eq 0 && -n "$cache_dir" && -d "$cache_dir" ]]; then
        if ! _cache_dir_is_safe "$cache_dir"; then
            error "缓存目录路径不安全，拒绝删除: ${cache_dir}"
            error "（请显式设置 SPLASH_CACHE_DIR 指向引擎的 prefix-cache 目录）"
            return 1
        fi
        local size_before; size_before="$(_cache_size "$cache_dir")"
        info "清理持久前缀缓存: ${cache_dir}（${size_before}）"
        # 用 find -delete（等价于递归删除目录内容，但不走 rm -rf 的通配符展开）
        find "$cache_dir" -mindepth 1 -delete 2>/dev/null || true
        ok "缓存已清空（释放 ${size_before} 磁盘占用；swap 回收需系统压力/purge，脚本不代劳）"
    else
        info "跳过清理持久缓存（--keep-cache 或无缓存目录）"
    fi

    if [[ "$NO_START" -eq 1 ]]; then
        warn "已停后端并清缓存，按 --no-start 不再启动。手工启动：./manage.sh start-backend"
        return 0
    fi

    # 5) 重启
    info "启动本地后端..."
    if ! "$MANAGE" start-backend; then
        error "start-backend 失败 —— 请人工检查: ./manage.sh status / logs/llama-server.log"
        return 1
    fi

    # 6) 验收
    sleep 3
    local after; after="$(_snapshot)"
    _print_snapshot "重置后状态" "$after"

    local failed=0
    local ready mem_now mem_limit denied kv_pages
    ready="$(grep '^ready=' <<< "$after" | cut -d= -f2)"
    mem_now="$(grep '^memory_current=' <<< "$after" | cut -d= -f2)"
    mem_limit="$(grep '^memory_limit=' <<< "$after" | cut -d= -f2)"
    denied="$(grep '^denied_reservations=' <<< "$after" | cut -d= -f2)"
    kv_pages="$(grep '^kv_pages_allocated=' <<< "$after" | cut -d= -f2)"

    if [[ "$ready" == "1" ]]; then
        ok "引擎就绪 (splash_ready=1)"
    else
        error "引擎未就绪 (splash_ready=${ready:-n/a})"; failed=1
    fi
    if [[ -n "${mem_now:-}" && -n "${mem_limit:-}" ]] \
       && awk "BEGIN{exit !($mem_now <= $mem_limit)}"; then
        ok "Metal 占用 ${mem_now} ≤ 预算 ${mem_limit}"
    else
        warn "Metal 占用/预算异常: ${mem_now:-n/a} / ${mem_limit:-n/a}"
    fi
    if [[ "${denied:-0}" == "0" ]]; then
        ok "分配拒绝计数归零（denied_reservations=0）"
    else
        warn "分配拒绝非零（denied_reservations=${denied}）"
    fi
    if [[ "${kv_pages:-0}" -lt 8000 ]]; then
        ok "KV 页已清零重建（allocated=${kv_pages}）"
    else
        warn "KV 页仍偏多（allocated=${kv_pages}）"
    fi

    echo
    warn "提醒：重启后【首个】请求是冷 prefill（~30–40s TTFT），跨重启不再有前缀命中。"
    dim  "批跑脚本建议在两批之间调用本脚本（--yes 非交互），并把批次间隔设成 >60s。"

    [[ "$failed" -eq 0 ]] && return 0
    return 1
}

main "$@"
