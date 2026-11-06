#!/usr/bin/env bash
# ============================================================
# 10 实例 A/B：Qwen3.6-35B OptiQ（Splash :8081） vs Ornith-1.5-35B-A3B（rapid-mlx :8081）
#
# 为什么只做"单臂串行"：48GB 内存只装得下一个 35B 级引擎（见 AGENTS.md §8），
# 两个臂必须顺序跑，每个臂前切 conf + 起停后端 + reload（避免 MODEL_NAME 漂移
# 造成 model_not_found）。
#
# 用法：
#   tools/ab_local_engines.sh              # 跑两个臂，顺序 OptiQ → Ornith
#   tools/ab_local_engines.sh ornith       # 只跑 Ornith 臂
#   AB_INSTANCES=5 AB_MAX_TURNS=20 tools/ab_local_engines.sh   # 缩小预算
#
# 产物：logs/ab/<时间戳>/
#   arm-opiq.log / arm-ornith.log      每实例的原样输出（含 agent_ending/turns/耗时）
#   summary.txt                        两臂对照摘要（从 runs.jsonl 抽最近记录）
#
# 注意：
#   - 跑完自动切回生产 conf（splash-qwen36-35b-optiq）并重启后端。
#   - 用 --skip-preflight：A/B 靶的 expected_model 断言与本次临时引擎不一致，
#     预检会 fail-closed；A/B 目的是比引擎，不是过生产门。
#   - 每个实例有 8 分钟硬超时（SWE_RUN_TIMEOUT_MIN=5 + 外层 timeout 480s）。
# ============================================================
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SWE="${SWE_EVAL_DIR:-$HOME/APP/swe-eval}"
PY="$SWE/.venv/bin/python"
[[ -x "$PY" ]] || PY=python3
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="${AB_OUT:-$ROOT/logs/ab/$STAMP}"
MAX_TURNS="${AB_MAX_TURNS:-25}"
N_INST="${AB_INSTANCES:-10}"
PER_INST_MIN="${AB_PER_INSTANCE_MIN:-8}"   # 分钟；harness 侧 SWE_RUN_TIMEOUT_MIN 生效（macOS 无 timeout 命令）
ARMS="${1:-both}"

CONF_A=splash-qwen36-35b-optiq
CONF_B=ornith-35b-a3b
CONF_C=ornith-35b-a3b-oq4e-mtp
TARGET_A=llama-defender-splash35
TARGET_B=llama-defender-ornith35
TARGET_C=llama-defender-38

info()  { printf '\033[0;32m[AB]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[AB]\033[0m %s\n' "$*"; }
err()   { printf '\033[0;31m[AB]\033[0m %s\n' "$*"; }

mkdir -p "$OUT"

# 10 个实例（tasks.json 前 N 个；tasks_public.json 不含 test_patch，harness 会拒跑）
# 注意：macOS 自带 bash 3.2 没有 mapfile/readarray ⇒ 用 while read 累积。
INSTANCES=()
while IFS= read -r _line; do
    [[ -n "$_line" ]] && INSTANCES+=("$_line")
done < <("$PY" - "$N_INST" <<'PY'
import json, sys
n = int(sys.argv[1])
d = json.load(open('/Users/jinsongwang/APP/swe-eval/tasks.json'))
ts = d if isinstance(d, list) else d.get('tasks') or []
for t in ts[:n]:
    print(t['instance_id'])
PY
)
[[ ${#INSTANCES[@]} -gt 0 ]] || { err "取不到实例列表"; exit 1; }
info "实例数=${#INSTANCES[@]}  max-turns=$MAX_TURNS  单实例预算=${PER_INST_MIN}min  输出=$OUT"

_switch_engine() {   # $1=conf   $2=期望引擎身份（用于校验）
    local conf="$1" want="$2"
    info "切换引擎 → $conf"
    "$ROOT/manage.sh" switch "$conf" >/dev/null 2>&1 || { err "switch $conf 失败"; return 1; }
    "$ROOT/manage.sh" stop-backend >/dev/null 2>&1 || true
    "$ROOT/manage.sh" start-backend 2>&1 | tail -2
    "$ROOT/manage.sh" reload >/dev/null 2>&1 || true
    local i
    for i in $(seq 1 40); do
        local got
        got="$(curl -s -m 3 http://127.0.0.1:8081/v1/models 2>/dev/null \
              | "$PY" -c 'import sys,json;d=json.load(sys.stdin);print(d["data"][0]["id"])' 2>/dev/null)"
        if [[ "$got" == "$want" ]]; then
            info "引擎就绪：$got"
            return 0
        fi
        sleep 3
    done
    err "引擎未就绪（期望 ${want}）"
    return 1
}

_run_arm() {  # $1=arm名  $2=conf  $3=target  $4=期望引擎身份
    local arm="$1" conf="$2" target="$3" want="$4"
    local log="$OUT/arm-$arm.log"
    : > "$log"
    if ! _switch_engine "$conf" "$want"; then
        err "[$arm] 引擎切换失败，跳过该臂"
        return 1
    fi
    local n=0
    local inst
    for inst in "${INSTANCES[@]}"; do
        n=$((n+1))
        info "[$arm] ($n/${#INSTANCES[@]}) $inst"
        (
            cd "$SWE" || exit 1
            SWE_EXP_ARM="$arm" SWE_RUN_TIMEOUT_MIN="$PER_INST_MIN" \
            "$PY" scripts/run_agent.py \
                --target "$target" \
                --tasks "$SWE/tasks.json" \
                --only "$inst" \
                --max-turns "$MAX_TURNS" \
                --skip-preflight --force 2>&1
        ) >> "$log" 2>&1
        local rc=$?
        if [[ $rc -eq 124 ]]; then
            warn "[$arm] 超时（${PER_INST_TIMEOUT}s）：$inst"
        elif [[ $rc -ne 0 ]]; then
            warn "[${arm}] 失败 rc=${rc}：${inst}"
        fi
    done
    info "[$arm] 完成，日志：$log"
    return 0
}

_summary() {
    local s="$OUT/summary.txt"
    {
        echo "=== A/B 摘要 $(date '+%F %T') ==="
        echo "实例数=${#INSTANCES[@]}  max-turns=$MAX_TURNS"
        echo
        "$PY" - "$SWE/results/runs.jsonl" "$STAMP" <<'PY'
import json, sys, collections
path, stamp = sys.argv[1], sys.argv[2]
rows = []
for line in open(path):
    try:
        r = json.loads(line)
    except Exception:
        continue
    if r.get('target') not in ('llama-defender-splash35', 'llama-defender-ornith35', 'llama-defender-38'):
        continue
    started = r.get('started_at') or ''
    if not started.startswith('2026-11-06') and not started.startswith('2026-11-07'):
        continue
    rows.append(r)
by_arm = collections.defaultdict(list)
for r in rows:
    by_arm[r.get('target')].append(r)
for tgt, rs in by_arm.items():
    print(f'--- {tgt}: {len(rs)} 条')
    endings = collections.Counter(str(r.get('agent_ending'))[:60] for r in rs)
    turns = [r.get('turns') for r in rs if isinstance(r.get('turns'), int)]
    patches = sum(1 for r in rs if (r.get('patch_path') or '').strip())
    print(f'    agent_ending: {dict(endings)}')
    if turns:
        print(f'    turns: mean={sum(turns)/len(turns):.1f} max={max(turns)}')
    print(f'    产出补丁: {patches}/{len(rs)}')
PY
        echo
        echo "（逐实例细节见 arm-*.log；resolved 判定需另跑 scripts/evaluate.py）"
    } > "$s"
    cat "$s"
}

trap 'warn "中断：恢复生产 conf"; "$ROOT/manage.sh" switch "$CONF_A" >/dev/null 2>&1; "$ROOT/manage.sh" stop-backend >/dev/null 2>&1; "$ROOT/manage.sh" start-backend >/dev/null 2>&1; exit 130' INT TERM

if [[ "$ARMS" == "both" || "$ARMS" == "optiq" ]]; then
    _run_arm optiq "$CONF_A" "$TARGET_A" "mlx-community/Qwen3.6-35B-A3B-OptiQ-4bit"
fi
if [[ "$ARMS" == "both" || "$ARMS" == "ornith" ]]; then
    _run_arm ornith "$CONF_B" "$TARGET_B" "ornith-ai/Ornith-1.5-35B-A3B-MLX-4bit"
fi
if [[ "$ARMS" == "mtp" ]]; then
    _run_arm ornithmtp "$CONF_C" "$TARGET_C" "pyros-vault/Ornith-1.5-35B-A3B-oQ4e-fixed-mtp"
fi

info "恢复生产 conf：$CONF_A"
"$ROOT/manage.sh" switch "$CONF_A" >/dev/null 2>&1
"$ROOT/manage.sh" stop-backend >/dev/null 2>&1
"$ROOT/manage.sh" start-backend 2>&1 | tail -2
"$ROOT/manage.sh" reload >/dev/null 2>&1

_summary
info "全部完成：$OUT"
