#!/usr/bin/env bash
# ============================================================
# Unified test runner for the anthropic_proxy project.
#
# Layout:
#   test/unit/         — pure logic, no network (Python unittest)
#   test/integration/  — boots a mock backend, no real LLM
#   test/e2e/          — requires a running proxy + backend
#
# Usage:
#   bash test/run_tests.sh                  # default: --unit
#   bash test/run_tests.sh --unit
#   bash test/run_tests.sh --integration
#   bash test/run_tests.sh --e2e
#   bash test/run_tests.sh --all
#   bash test/run_tests.sh --fast           # alias for --unit (used by pre-commit)
#
# Exit code is 0 on full pass, 1 if any tier fails.
# ============================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

print_banner() { echo -e "${CYAN}${BOLD}=== $1 ===${NC}"; }
ok()   { echo -e "  ${GREEN}✓${NC} $1"; }
fail() { echo -e "  ${RED}✗${NC} $1"; }
warn() { echo -e "  ${YELLOW}!${NC} $1"; }

TIER_RESULTS=()  # each entry: "tier|ok|detail"

record() {
  local tier=$1 ok=$2 detail=$3
  TIER_RESULTS+=("$tier|$ok|$detail")
}

# ------------------------------------------------------------
# Tier 1: unit tests
# ------------------------------------------------------------
run_unit() {
  print_banner "Unit tests (test/unit/)"
  local log="$REPO_ROOT/logs/unit_test.log"
  mkdir -p "$REPO_ROOT/logs"
  # 配置恢复哨兵: 进程内包装 discover——套件结束断言 proxy_state 属性
  # 相对导入基线零漂移(跨测试配置泄漏 = 某测试改全局属性未恢复)
  if python3 "$SCRIPT_DIR/lib/config_sentinel.py" "$SCRIPT_DIR/unit" \
        2>&1 | tee "$log" | tail -5; then
    local n
    n=$(grep -c "^test_" "$log" 2>/dev/null || echo "?")
    record "unit" "ok" "$n tests passed (config sentinel ✓)"
  else
    record "unit" "fail" "see logs/unit_test.log (含配置漂移检查)"
  fi
}

# ------------------------------------------------------------
# Tier 1b: ctx-case single-step gate (shadow proxy + mock backend, no LLM)
# 门语义见 tools/ctx_case_runner.py： exit 0=通过(含在册未到期 known-red)
#   / exit 1=意外失败 / exit 2=门自身错误(到期未转绿/转绿未销账/登记册非法)
# 影子代理(:4100)+内嵌 mock(:8100) 从工作树启动，不 source conf、无
# secret.local.conf ⇒ 云端物理不可达、不触生产栈，故批期同样安全。
# 默认整套(43 例，~35s)；CTX_CASE_QUICK=1 只跑 17 例快速档(~10s，pre-commit 用)。
# ------------------------------------------------------------
run_ctx_case() {
  local mode="" label="整套"
  if [[ "${CTX_CASE_QUICK:-0}" == "1" ]]; then mode="--quick"; label="快速档"; fi
  print_banner "ctx-case single-step gate ($label, shadow env)"
  local out rc
  out=$(python3 "$REPO_ROOT/tools/ctx_case_runner.py" $mode 2>&1)
  rc=$?
  echo "$out" | tail -3
  mkdir -p "$REPO_ROOT/logs"
  echo "$out" > "$REPO_ROOT/logs/ctx_case_gate.log"
  local verdict
  verdict=$(echo "$out" | grep -E "^== 门判词:" | tail -1 | sed -E 's/.*门判词: *([A-Z_]+).*/\1/')
  case $rc in
    0) record "ctx-case" "ok" "${verdict:-PASS} ($label; 详见 logs/ctx_case_gate.log)" ;;
    2) record "ctx-case" "fail" "GATE_ERROR ($label) — 见 [门错误] 行与 logs/ctx_case_gate.log" ;;
    *) record "ctx-case" "fail" "意外失败 ($label) — 见 [失败] 行与 logs/ctx_case_gate.log" ;;
  esac
}

# ------------------------------------------------------------
# Tier 2: integration tests (mock backend, no LLM)
# ------------------------------------------------------------
run_integration() {
  print_banner "Integration tests (test/integration/)"
  source "$SCRIPT_DIR/lib/state_sentinel.sh"
  state_sentinel_begin
  # Make sure no stale process holds the integration ports.
  for port in 8089 8090 8091 8092 8093 8095 4001 4002 4003 4004 4005 4007; do
    if lsof -ti :"$port" >/dev/null 2>&1; then
      warn "port $port is busy; killing stale holder"
      lsof -ti :"$port" | xargs kill -9 2>/dev/null || true
      sleep 0.3
    fi
  done

  # 8091 仍被占用 ⇒ 占用者是**外部常驻服务**（典型：launchd 托管的常驻
  # 进程，kill 后立即被拉起，kill 循环赢不了）⇒ mock backend 起不来 ⇒
  # 用例假失败（Address already in use）。此时换一个空闲端口，通过
  # MOCK_PORT 传给用它的用例（默认 8091 的两个）。
  local mock_port=8091
  if lsof -ti :8091 >/dev/null 2>&1; then
    local _alt
    for _alt in 8096 8097 8098 8099; do
      if ! lsof -ti ":$_alt" >/dev/null 2>&1; then
        mock_port="$_alt"
        break
      fi
    done
    if [[ "$mock_port" != "8091" ]]; then
      warn "port 8091 held by an external service — using MOCK_PORT=$mock_port"
    fi
  fi

  local blocker_rc=0 loop_rc=0 cache_rc=0 memory_rc=0 status_rc=0
  local blocker_out loop_out cache_out memory_out status_out

  blocker_out=$(bash "$SCRIPT_DIR/integration/test_blocker_integration.sh" 2>&1)
  blocker_rc=$?
  echo "$blocker_out" | tail -25
  if [[ $blocker_rc -ne 0 ]]; then
    record "integration" "fail" "test_blocker_integration.sh exited $blocker_rc"
  else
    local bp bf
    bp=$(echo "$blocker_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Passed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    bf=$(echo "$blocker_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Failed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${bf:-0}" == "0" ]]; then
      record "integration" "ok" "blocker: all ${bp:-?} cases passed"
    else
      record "integration" "fail" "blocker: $bf of ${bp:-?} cases failed"
    fi
  fi

  loop_out=$(bash "$SCRIPT_DIR/integration/test_loop_integration.sh" 2>&1)
  loop_rc=$?
  echo "$loop_out" | tail -25
  if [[ $loop_rc -ne 0 ]]; then
    record "integration" "fail" "test_loop_integration.sh exited $loop_rc"
  else
    local lp lf
    lp=$(echo "$loop_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Passed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    lf=$(echo "$loop_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Failed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${lf:-0}" == "0" ]]; then
      record "integration" "ok" "loop: all ${lp:-?} cases passed"
    else
      record "integration" "fail" "loop: $lf of ${lp:-?} cases failed"
    fi
  fi

  cache_out=$(bash "$SCRIPT_DIR/integration/test_cache_align_integration.sh" 2>&1)
  cache_rc=$?
  echo "$cache_out" | tail -25
  if [[ $cache_rc -ne 0 ]]; then
    record "integration" "fail" "test_cache_align_integration.sh exited $cache_rc"
  else
    local cp cf
    cp=$(echo "$cache_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "passed\." | tail -1 | grep -oE "[0-9]+" | head -1)
    cf=$(echo "$cache_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "failed," | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${cf:-0}" == "0" ]]; then
      record "integration" "ok" "cache-align: all ${cp:-?} cases passed"
    else
      record "integration" "fail" "cache-align: $cf cases failed"
    fi
  fi

  local diaghit_rc=0
  local diaghit_out
  diaghit_out=$(bash "$SCRIPT_DIR/integration/test_diag_hit_ratio_integration.sh" 2>&1)
  diaghit_rc=$?
  echo "$diaghit_out" | tail -25
  if [[ $diaghit_rc -ne 0 ]]; then
    record "integration" "fail" "test_diag_hit_ratio_integration.sh exited $diaghit_rc"
  else
    local dhp dhf
    dhp=$(echo "$diaghit_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "passed\." | tail -1 | grep -oE "[0-9]+" | head -1)
    dhf=$(echo "$diaghit_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "failed," | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${dhf:-0}" == "0" ]]; then
      record "integration" "ok" "diag-hit-ratio: all ${dhp:-?} cases passed"
    else
      record "integration" "fail" "diag-hit-ratio: $dhf cases failed"
    fi
  fi

  compress_out=$(bash "$SCRIPT_DIR/integration/test_compress_integration.sh" 2>&1)
  compress_rc=$?
  echo "$compress_out" | tail -25
  if [[ $compress_rc -ne 0 ]]; then
    record "integration" "fail" "test_compress_integration.sh exited $compress_rc"
  else
    local comp_p comp_f
    comp_p=$(echo "$compress_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "passed\." | tail -1 | grep -oE "[0-9]+" | head -1)
    comp_f=$(echo "$compress_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "failed," | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${comp_f:-0}" == "0" ]]; then
      record "integration" "ok" "compress: all ${comp_p:-?} cases passed"
    else
      record "integration" "fail" "compress: $comp_f cases failed"
    fi
  fi

  memory_out=$(MOCK_PORT="$mock_port" bash "$SCRIPT_DIR/integration/test_memory_reject_integration.sh" 2>&1)
  memory_rc=$?
  echo "$memory_out" | tail -25
  if [[ $memory_rc -ne 0 ]]; then
    record "integration" "fail" "test_memory_reject_integration.sh exited $memory_rc"
  else
    local mp mf
    mp=$(echo "$memory_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "passed\." | tail -1 | grep -oE "[0-9]+" | head -1)
    mf=$(echo "$memory_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "failed," | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${mf:-0}" == "0" ]]; then
      record "integration" "ok" "memory-reject: all ${mp:-?} cases passed"
    else
      record "integration" "fail" "memory-reject: $mf cases failed"
    fi
  fi

  status_out=$(bash "$SCRIPT_DIR/integration/test_status_integration.sh" 2>&1)
  status_rc=$?
  echo "$status_out" | tail -25
  if [[ $status_rc -ne 0 ]]; then
    record "integration" "fail" "test_status_integration.sh exited $status_rc"
  else
    local sp sf
    sp=$(echo "$status_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "passed\." | tail -1 | grep -oE "[0-9]+" | head -1)
    sf=$(echo "$status_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "failed," | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${sf:-0}" == "0" ]]; then
      record "integration" "ok" "status: all ${sp:-?} cases passed"
    else
      record "integration" "fail" "status: $sf cases failed"
    fi
  fi

  longctx_out=$(bash "$SCRIPT_DIR/integration/test_long_context_integration.sh" 2>&1)
  longctx_rc=$?
  echo "$longctx_out" | tail -20
  if [[ $longctx_rc -ne 0 ]]; then
    record "integration" "fail" "test_long_context_integration.sh exited $longctx_rc"
  else
    local lp lf
    lp=$(echo "$longctx_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Passed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    lf=$(echo "$longctx_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Failed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${lf:-0}" == "0" ]]; then
      record "integration" "ok" "long-context: all ${lp:-?} cases passed"
    else
      record "integration" "fail" "long-context: $lf of ${lp:-?} cases failed"
    fi
  fi

  ifc_out=$(MOCK_PORT="$mock_port" bash "$SCRIPT_DIR/integration/test_ifc_manifest_integration.sh" 2>&1)
  ifc_rc=$?
  echo "$ifc_out" | tail -15
  if [[ $ifc_rc -ne 0 ]]; then
    record "integration" "fail" "test_ifc_manifest_integration.sh exited $ifc_rc"
  else
    local ifc_p ifc_f
    ifc_p=$(echo "$ifc_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -oE "[0-9]+ passed," | grep -oE "[0-9]+")
    ifc_f=$(echo "$ifc_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -oE "[0-9]+ failed\." | grep -oE "[0-9]+")
    if [[ "${ifc_f:-0}" == "0" ]]; then
      record "integration" "ok" "ifc-manifest: all ${ifc_p:-?} cases passed"
    else
      record "integration" "fail" "ifc-manifest: $ifc_f of ${ifc_p:-?} cases failed"
    fi
  fi

  mt_out=$(bash "$SCRIPT_DIR/integration/test_micro_turn_integration.sh" 2>&1)
  mt_rc=$?
  echo "$mt_out" | tail -15
  if [[ $mt_rc -ne 0 ]]; then
    record "integration" "fail" "test_micro_turn_integration.sh exited $mt_rc"
  else
    record "integration" "ok" "micro-turn: all cases passed"
  fi

  rh_out=$(bash "$SCRIPT_DIR/integration/test_recall_hint_integration.sh" 2>&1)
  rh_rc=$?
  echo "$rh_out" | tail -10
  if [[ $rh_rc -ne 0 ]]; then
    record "integration" "fail" "test_recall_hint_integration.sh exited $rh_rc"
  else
    record "integration" "ok" "recall-hint: all cases passed"
  fi

  rcm_out=$(bash "$SCRIPT_DIR/integration/test_rcm_memory_handoff.sh" 2>&1)
  rcm_rc=$?
  echo "$rcm_out" | tail -15
  if [[ $rcm_rc -ne 0 ]]; then
    record "integration" "fail" "test_rcm_memory_handoff.sh exited $rcm_rc"
  else
    local rcm_p rcm_f
    rcm_p=$(echo "$rcm_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -oE "R-CM integration: [0-9]+ passed" | grep -oE "[0-9]+")
    rcm_f=$(echo "$rcm_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -oE "[0-9]+ failed" | tail -1 | grep -oE "[0-9]+")
    if [[ "${rcm_f:-0}" == "0" ]]; then
      record "integration" "ok" "rcm-memory-handoff: all ${rcm_p:-?} cases passed"
    else
      record "integration" "fail" "rcm-memory-handoff: $rcm_f cases failed"
    fi
  fi

  lock_out=$(bash "$SCRIPT_DIR/integration/test_manage_lock.sh" 2>&1)
  lock_rc=$?
  echo "$lock_out" | tail -10
  if [[ $lock_rc -ne 0 ]]; then
    record "integration" "fail" "test_manage_lock.sh exited $lock_rc"
  else
    local lock_p lock_f
    lock_p=$(echo "$lock_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Passed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    lock_f=$(echo "$lock_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Failed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${lock_f:-0}" == "0" ]]; then
      record "integration" "ok" "manage-lock: all ${lock_p:-?} cases passed"
    else
      record "integration" "fail" "manage-lock: $lock_f of ${lock_p:-?} cases failed"
    fi
  fi

  wd_out=$(bash "$SCRIPT_DIR/integration/test_watchdog_status.sh" 2>&1)
  wd_rc=$?
  echo "$wd_out" | tail -10
  if [[ $wd_rc -ne 0 ]]; then
    record "integration" "fail" "test_watchdog_status.sh exited $wd_rc"
  else
    local wd_p wd_f
    wd_p=$(echo "$wd_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Passed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    wd_f=$(echo "$wd_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Failed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${wd_f:-0}" == "0" ]]; then
      record "integration" "ok" "watchdog-status: all ${wd_p:-?} cases passed"
    else
      record "integration" "fail" "watchdog-status: $wd_f of ${wd_p:-?} cases failed"
    fi
  fi

  lc_out=$(bash "$SCRIPT_DIR/integration/test_lifecycle_integration.sh" 2>&1)
  lc_rc=$?
  echo "$lc_out" | tail -10
  if [[ $lc_rc -ne 0 ]]; then
    record "integration" "fail" "test_lifecycle_integration.sh exited $lc_rc"
  else
    local lc_p lc_f
    lc_p=$(echo "$lc_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Passed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    lc_f=$(echo "$lc_out" | sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | grep -E "Failed:" | tail -1 | grep -oE "[0-9]+" | head -1)
    if [[ "${lc_f:-0}" == "0" ]]; then
      record "integration" "ok" "lifecycle: all ${lc_p:-?} cases passed"
    else
      record "integration" "fail" "lifecycle: $lc_f of ${lc_p:-?} cases failed"
    fi
  fi

  # 状态泄漏哨兵(元测试): itest 会话状态残留 = 清理 trap 失效
  if ! state_sentinel_end; then
    record "integration" "fail" "state sentinel: itest 会话状态残留(泄漏)"
  else
    record "integration" "ok" "state sentinel: no itest leftovers"
  fi
}

# ------------------------------------------------------------
# Tier 3: Promptfoo regression tests (requires running proxy)
# ------------------------------------------------------------
run_promptfoo() {
  print_banner "Promptfoo regression tests (test/promptfoo/)"

  local promptfoo_bin="$REPO_ROOT/node_modules/.bin/promptfoo"
  if [[ ! -x "$promptfoo_bin" ]]; then
    warn "Promptfoo not installed — skipping promptfoo tier"
    warn "install with: cd $REPO_ROOT && npm install promptfoo @libsql/darwin-arm64"
    record "promptfoo" "skip" "Promptfoo not installed"
    return 0
  fi

  # Preflight: 影子环境只需真实后端（模型内容断言）——不再依赖生产代理。
  # 鉴权: llama-server 从 LLAMA_API_KEY 强制校验（manage.sh 由钥匙串导出）；
  # 不带头会 401 → 被误判不可达并静默 skip（2026-12-05 Qwen4 GGUF 接入实锤）。
  local backend="${LLAMA_BASE_URL:-http://127.0.0.1:8081/v1}"
  local -a _pf_pre_auth=()
  [[ -n "${LLAMA_API_KEY:-}" ]] && _pf_pre_auth=(-H "Authorization: Bearer $LLAMA_API_KEY")
  if ! curl -sf --max-time 5 ${_pf_pre_auth[@]+"${_pf_pre_auth[@]}"} "${backend%/v1}/v1/models" >/dev/null 2>&1; then
    warn "backend not reachable at ${backend%/v1} — skipping promptfoo tier"
    warn "start it with: ./manage.sh start-backend"
    record "promptfoo" "skip" "backend not reachable"
    return 0
  fi

  # 影子代理环境（2026-09-06）: 从工作树启动独立代理——测的是待提交代码,
  # 引擎关(一发式 prompt 与 append-only 语义不兼容, 见 lib/promptfoo_env.sh
  # 头注), 状态隔离, 不打生产代理。状态哨兵覆盖 pfshadow 足迹(与集成同款
  # 元测试: 拆除后 diag 不得有残留)。
  # shellcheck source=/dev/null
  source "$REPO_ROOT/test/lib/state_sentinel.sh"
  state_sentinel_begin
  # shellcheck source=/dev/null
  source "$REPO_ROOT/test/lib/promptfoo_env.sh"
  if ! pf_shadow_start; then
    state_sentinel_end
    warn "promptfoo shadow env failed to start — skipping tier"
    record "promptfoo" "skip" "shadow env start failed"
    return 0
  fi

  local log="$REPO_ROOT/logs/promptfoo_test.log"
  local json_out="$REPO_ROOT/logs/promptfoo_test.json"
  mkdir -p "$REPO_ROOT/logs"

  local extra_args=()
  if [[ "${PROMPTFOO_FAST:-0}" == "1" ]]; then
    extra_args+=(--filter-first-n 5)
    echo "PROMPTFOO_FAST=1 — running core 5 tests only (~40s)"
  fi

  local out rc
  # Build arg list safely (handles empty extra_args with set -u)
  local args=(
      --config "$PF_SHADOW_CONFIG"
      --no-cache
      --no-share
      --max-concurrency 1
      --output "$json_out"
      --description "run_tests.sh regression"
  )
  if [[ ${#extra_args[@]} -gt 0 ]]; then
      args+=("${extra_args[@]}")
  fi
  out=$(cd "$REPO_ROOT" && "$promptfoo_bin" eval "${args[@]}" 2>&1)
  rc=$?
  pf_shadow_stop
  echo "$out" | tail -15 | tee "$log"

  # 哨兵终检(拆除后 diag 不得有 pfshadow 残留)——fail 与用例失败合并计
  if ! state_sentinel_end; then
    record "promptfoo" "fail" "state sentinel: pfshadow 会话状态残留(泄漏)"
    return
  fi

  if [[ $rc -ne 0 ]]; then
    record "promptfoo" "fail" "promptfoo eval exited $rc (see logs/promptfoo_test.log)"
    return
  fi

  # Parse results from JSON.
  local total passed failed
  total=$(python3 -c "
import json, sys
try:
    with open('$json_out') as f: d = json.load(f)
    print(len(d.get('results', {}).get('results', [])))
except: print('?')
" 2>/dev/null || echo "?")
  passed=$(python3 -c "
import json, sys
try:
    with open('$json_out') as f: d = json.load(f)
    results = d.get('results', {}).get('results', [])
    print(sum(1 for r in results if r.get('success')))
except: print('?')
" 2>/dev/null || echo "?")
  failed=$(python3 -c "
import json, sys
try:
    with open('$json_out') as f: d = json.load(f)
    results = d.get('results', {}).get('results', [])
    print(sum(1 for r in results if not r.get('success')))
except: print('?')
" 2>/dev/null || echo "?")

  if [[ "$failed" == "0" ]]; then
    record "promptfoo" "ok" "$passed/$total tests passed"
  else
    record "promptfoo" "fail" "$failed of $total tests failed"
  fi
}

# ------------------------------------------------------------
# Tier 4: e2e tests (requires running proxy + backend)
# ------------------------------------------------------------
run_e2e() {
  print_banner "End-to-end tests (test/e2e/)"

  # Preflight: proxy must be reachable.
  local proxy="${PROXY_BASE:-http://127.0.0.1:4000}"
  if ! curl -sf --max-time 5 "$proxy/v1/models" >/dev/null 2>&1; then
    warn "proxy not reachable at $proxy — skipping e2e suite"
    warn "start it with: ./manage.sh start   (or)   ./manage.sh start-cloud"
    record "e2e" "skip" "proxy not reachable at $proxy"
    return 0
  fi
  # Preflight: backend (when not in cloud mode).
  if [[ "$proxy" != *"deepseek"* && "$proxy" != *"api."* ]]; then
    local backend="${BACKEND_URL:-http://127.0.0.1:8081}"
    if ! curl -sf --max-time 5 "$backend/v1/models" >/dev/null 2>&1; then
      warn "backend not reachable at $backend — e2e suite will likely fail"
    fi
  fi

  local log="$REPO_ROOT/logs/e2e_test.log"
  mkdir -p "$REPO_ROOT/logs"
  local overall_rc=0
  local out_a out_b
  out_a=$(PROXY_BASE="$proxy" python3 "$SCRIPT_DIR/e2e/test_proxy_integration.py" 2>&1)
  local rc_a=$?
  out_b=$(PROXY_URL="$proxy" bash "$SCRIPT_DIR/e2e/e2e_tools_fallback.sh" 2>&1)
  local rc_b=$?
  # Persist & display.
  {
    echo "==== proxy integration ===="
    echo "$out_a"
    echo ""
    echo "==== tool-call fallback ===="
    echo "$out_b"
  } > "$log"
  echo ""
  echo -e "${CYAN}--- e2e: proxy integration matrix ---${NC}"
  echo "$out_a" | tail -10
  echo ""
  echo -e "${CYAN}--- e2e: tool-call fallback ---${NC}"
  echo "$out_b" | tail -8

  if [[ $rc_a -ne 0 ]]; then
    overall_rc=1
    warn "test_proxy_integration.py exited $rc_a"
  fi
  if [[ $rc_b -ne 0 ]]; then
    overall_rc=1
    warn "e2e_tools_fallback.sh exited $rc_b"
  fi

  if [[ $overall_rc -eq 0 ]]; then
    record "e2e" "ok" "all e2e sub-suites passed"
  else
    record "e2e" "fail" "see logs/e2e_test.log"
  fi
}

# ------------------------------------------------------------
# Tier 4: requirement traceability (--strict exits non-zero on issues)
# ------------------------------------------------------------
# ------------------------------------------------------------
# Tier: function signature equivalence (refactoring regression)
# ------------------------------------------------------------
run_signature() {
  print_banner "Function signature preservation (tools/gen_func_signatures.py --verify)"
  local out rc
  out=$(python3 "$REPO_ROOT/tools/gen_func_signatures.py" --verify 2>&1)
  rc=$?
  echo "$out"
  if [[ $rc -eq 0 ]]; then
    record "signature" "ok" "all function signatures preserved"
  else
    record "signature" "fail" "signature drift detected"
  fi
}

# ------------------------------------------------------------
# Tier: behavior snapshot equivalence (refactoring regression)
# ------------------------------------------------------------
run_snapshot() {
  print_banner "Behavior snapshot equivalence (tools/gen_behavior_snapshots.py --verify)"
  local out rc
  out=$(python3 "$REPO_ROOT/tools/gen_behavior_snapshots.py" --verify 2>&1)
  rc=$?
  echo "$out"
  if [[ $rc -eq 0 ]]; then
    record "snapshot" "ok" "all behavior snapshots match"
  else
    record "snapshot" "fail" "behavior drift detected"
  fi
}

run_trace() {
  print_banner "Requirement traceability (tools/trace_requirements.py)"
  local out rc
  out=$(python3 "$REPO_ROOT/tools/trace_requirements.py" --strict 2>&1)
  rc=$?
  echo "$out" | tail -20
  if [[ $rc -ne 0 ]]; then
    record "trace" "fail" "trace_requirements.py --strict exited $rc"
    return
  fi
  # Parse the "N requirements, M with code anchor, K with test coverage" line.
  local summary
  summary=$(echo "$out" | grep -E "^\*\*[0-9]+ requirements" | tail -1)
  record "trace" "ok" "${summary#\*\*}"
}

# ------------------------------------------------------------
# Main dispatch
# ------------------------------------------------------------
usage() {
  cat <<'USAGE'
Usage: bash test/run_tests.sh [TIER]

Tiers:
  --unit          Pure logic tests (default if no flag given)
  --ctx-case      ctx-case single-step gate (shadow proxy + mock backend, no LLM;
                  exits 0 pass / 1 unexpected failure / 2 gate-itself error)
  --integration   Boots a mock backend, no LLM needed
  --promptfoo     Promptfoo fixed-prompt regression tests (requires proxy)
  --e2e           Requires a running proxy + backend
  --signature     Check function signature snapshot equivalence
  --snapshot      Check behavior snapshot equivalence
  --trace         Requirement traceability matrix (docs/requirements.yaml)
  --refactor      --signature + --snapshot (refactoring regression checks)
  --all           Run all tiers in order
  --fast          Alias for --unit (used by pre-commit hook)
  -h, --help      Show this help

Environment:
  PROXY_BASE      Override proxy URL (default: http://127.0.0.1:4000)
  BACKEND_URL     Override backend URL (default: http://127.0.0.1:8081)
  SKIP_E2E=1      Skip the e2e tier when using --all
  SKIP_PROMPTFOO=1  Skip the promptfoo tier when using --all
  CTX_CASE_QUICK=1  Run only the 17-case quick set for --ctx-case (~10s vs ~35s)
  SKIP_CTX_CASE=1   Skip the ctx-case tier when using --all
USAGE
}

main() {
  local mode="${1:---unit}"

  case "$mode" in
    -h|--help) usage; exit 0 ;;
    --unit)         run_unit ;;
    --ctx-case)     run_ctx_case ;;
    --integration)  run_integration ;;
    --promptfoo)    run_promptfoo ;;
    --e2e)          run_e2e ;;
    --signature)    run_signature ;;
    --snapshot)     run_snapshot ;;
    --refactor)     run_signature; echo ""; run_snapshot ;;
    --trace)        run_trace ;;
    --all)
      run_unit
      echo ""
      if [[ "${SKIP_CTX_CASE:-0}" == "1" ]]; then
        warn "SKIP_CTX_CASE=1 — skipping ctx-case tier"
        record "ctx-case" "skip" "SKIP_CTX_CASE=1"
      else
        run_ctx_case
      fi
      echo ""
      run_integration
      echo ""
      if [[ "${SKIP_PROMPTFOO:-0}" == "1" ]]; then
        warn "SKIP_PROMPTFOO=1 — skipping promptfoo tier"
        record "promptfoo" "skip" "SKIP_PROMPTFOO=1"
      else
        run_promptfoo
      fi
      echo ""
      if [[ "${SKIP_E2E:-0}" == "1" ]]; then
        warn "SKIP_E2E=1 — skipping e2e tier"
        record "e2e" "skip" "SKIP_E2E=1"
      else
        run_e2e
      fi
      run_signature
      echo ""
      run_snapshot
      echo ""
      run_trace
      ;;
    --fast) run_unit ;;
    *)
      echo "Unknown tier: $mode" >&2
      usage
      exit 2
      ;;
  esac

  # Summary  # Summary
  echo ""
  print_banner "Summary"
  local total=0 failed=0
  for entry in "${TIER_RESULTS[@]}"; do
    local tier ok detail
    tier="${entry%%|*}"
    local rest="${entry#*|}"
    ok="${rest%%|*}"
    detail="${rest#*|}"
    total=$((total + 1))
    if [[ "$ok" == "ok" ]]; then
      ok   "  $tier: $detail"
    elif [[ "$ok" == "skip" ]]; then
      warn "  $tier: $detail"
    else
      fail "  $tier: $detail"
      failed=$((failed + 1))
    fi
  done

  echo ""
  if [[ $failed -eq 0 ]]; then
    echo -e "${GREEN}${BOLD}All $total tier(s) passed.${NC}"
    exit 0
  else
    echo -e "${RED}${BOLD}$failed of $total tier(s) failed.${NC}"
    exit 1
  fi
}

main "$@"
