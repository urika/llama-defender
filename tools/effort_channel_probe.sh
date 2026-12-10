#!/usr/bin/env bash
# ============================================================
# effort_channel_probe.sh — DEF-340 本地 reasoning effort 面的活体验收探针
#
# 用途：在**隔离影子代理**（工作树代码＋临时目录＋独立端口）上打真实引擎，
#       逐例核对「请求头 → 代理决策 → 引擎实收档位」三方一致。
#       不改生产 configs/models.json，不动生产代理/引擎/conf。
#       激活窗第一项（Qwen4 上 none 是否真关思考）与每次换模后都应跑一遍。
#
# 验收矩阵（每例断言：引擎日志 effort 词 ＋ 响应头 X-Proxy-Effort-Applied）：
#   A cli-default   客户端带 output_config.effort=high、无头 ⇒ 引擎 effort absent（陷阱不漏）
#   B header-none   X-Proxy-Reasoning-Effort: none ⇒ 引擎 effort none · thinking off
#   C header-low    …: low  ⇒ 引擎 effort low
#   D header-high   …: high ⇒ 引擎 effort high
#   E header-bogus  …: bogus ⇒ 忽略并回落基线
#   F model-floor   max_tokens=8 的 opus 别名探针 ⇒ 模型级 min_max_tokens 兜底
#
# 用法:
#   tools/effort_channel_probe.sh                 # 通道开、基线=引擎缺省
#   tools/effort_channel_probe.sh --channel off   # 通道关：头必须被忽略（B/C/D 期望 absent）
#   tools/effort_channel_probe.sh --policy low    # 固定档：A/E 引擎实收 low，头仍优先
#   tools/effort_channel_probe.sh --port 4031 --keep
#   tools/effort_channel_probe.sh --e2e         # 不跑探针，改对影子代理跑标准 e2e 层
# 退出码：0 全过 / 1 有失败 / 2 前置不满足（批在跑、引擎不可达、影子代理未起）
#
# bash 3.2 约束（/bin/bash，UTF-8 locale）：双引号内 `$var` 不得紧跟多字节字符
# （全角括号、『』、中文）——首字节会被并进变量名，set -u 下报 `<var>\xef: unbound
# variable` 并中止。一律写 `${var}`。
# ============================================================
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

CHANNEL="true"
POLICY="engine_default"
PORT="4031"
KEEP=0
FORCE=0
E2E=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --channel) CHANNEL="$2"; shift 2;;
    --policy)  POLICY="$2"; shift 2;;
    --port)    PORT="$2"; shift 2;;
    --keep)    KEEP=1; shift;;
    --force)   FORCE=1; shift;;
    --e2e)     E2E=1; shift;;
    -h|--help) sed -n '2,24p' "$0"; exit 0;;
    *) echo "未知参数: $1（--help 看用法）" >&2; exit 2;;
  esac
done

ENGINE_LOG="$ROOT/logs/llama-server.log"
SID_PREFIX="effortprobe$(date +%H%M%S)"

# ---- 前置检查 --------------------------------------------------------------
if [[ "$FORCE" != "1" ]] && pgrep -f "run_agent.py|swe_test exp" >/dev/null 2>&1; then
  echo "[effort-probe] 批在跑（run_agent.py / swe_test exp 存活）——批期不打引擎；确认无碍可加 --force" >&2
  exit 2
fi

_conf_values() (
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/configs/active.conf" 2>/dev/null
  # shellcheck disable=SC1091
  [[ -f "$ROOT/configs/secret.local.conf" ]] && source "$ROOT/configs/secret.local.conf" 2>/dev/null
  printf '%s\n' "${MODEL_NAME:-}" "${LLAMA_BASE_URL:-http://127.0.0.1:8081/v1}" "${LLAMA_API_KEY:-}"
)
_cv="$(_conf_values | python3 -I -c 'import sys; print("|".join(l.rstrip("\n") for l in sys.stdin), end="")')"
MODEL="${_cv%%|*}"
_r="${_cv#*|}"
BASE="${_r%%|*}"
BASE="${BASE:-http://127.0.0.1:8081/v1}"
KEY="${_r#*|}"
[[ -n "$MODEL" ]] || { echo "[effort-probe] 现役 conf 未声明 MODEL_NAME" >&2; exit 2; }
ENGINE_ROOT="${BASE%/v1}"
AUTH=()
[[ -n "$KEY" ]] && AUTH=(-H "Authorization: Bearer $KEY")

MODELS_JSON="$(curl -sf --max-time 5 ${AUTH[@]+"${AUTH[@]}"} "$ENGINE_ROOT/v1/models" 2>/dev/null)" \
  || { echo "[effort-probe] 引擎不可达：${ENGINE_ROOT}（代理重启前须先起引擎）" >&2; exit 2; }
_meta="$(printf '%s' "$MODELS_JSON" | python3 -I -c "
import json, sys, urllib.request
d = json.load(sys.stdin)
m = (d.get('data') or [{}])[0]
r = m.get('reasoning') or {}
released = 'unknown'
try:
    s = json.load(urllib.request.urlopen('$ENGINE_ROOT/status', timeout=5))
    released = str(bool(((s.get('weights') or {}).get('released')))).lower()
except Exception:
    pass
print(','.join(r.get('efforts') or []), r.get('default') or 'low', released, sep='|')
")"
EFFORTS="${_meta%%|*}"
_m="${_meta#*|}"
DEFAULT_EFFORT="${_m%%|*}"
WEIGHTS_RELEASED="${_m#*|}"
[[ -n "$EFFORTS" ]] || { echo "[effort-probe] 引擎未自报 reasoning.efforts（非 Splash 系或版本过旧）" >&2; exit 2; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/effort-probe.XXXXXX")"
PROXY_PID=""
cleanup() {
  set +e
  if [[ -n "$PROXY_PID" ]] && kill -0 "$PROXY_PID" 2>/dev/null; then
    kill "$PROXY_PID" 2>/dev/null
    for _ in $(seq 1 20); do kill -0 "$PROXY_PID" 2>/dev/null || break; sleep 0.1; done
    kill -9 "$PROXY_PID" 2>/dev/null
  fi
  # 回收作业，避免 bash 打印 "Terminated" 作业通知
  wait "$PROXY_PID" 2>/dev/null
  if [[ -f "$ROOT/test/lib/diag_cleanup.sh" ]]; then
    # shellcheck source=/dev/null
    source "$ROOT/test/lib/diag_cleanup.sh"
    diag_cleanup "$ROOT" "$SID_PREFIX"
  fi
  if [[ "$KEEP" == "1" ]]; then
    echo "[effort-probe] 产物保留：$TMP"
  else
    rm -rf "$TMP"
  fi
}
trap cleanup EXIT

# ---- 临时目录：生产 models.json ＋ 现役本地模型条目（不落生产文件）----------
MODEL="$MODEL" EFFORTS="$EFFORTS" TMP="$TMP" python3 -I - <<'PY'
import json, os
cat = json.load(open("configs/models.json", encoding="utf-8"))
efforts = os.environ["EFFORTS"].split(",")
cat.setdefault("models", {})[os.environ["MODEL"]] = {
    "provider": "local",
    "tier": "standard",
    "price": {"input": 0, "output": 0, "currency": "CNY"},
    "capabilities": {
        "thinking": "supported", "json": "loose", "context_tokens": 262144,
        "reasoning_effort_levels": ["none"] + efforts,
    },
    "request_quirks": {"min_max_tokens": 3000},
}
json.dump(cat, open(os.path.join(os.environ["TMP"], "catalog.json"), "w"),
          ensure_ascii=False, indent=2)
PY

# ---- 影子代理：工作树代码＋隔离 env（仿 test/lib/promptfoo_env.sh）----------
(
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/configs/active.conf" 2>/dev/null
  # shellcheck disable=SC1091
  [[ -f "$ROOT/configs/secret.local.conf" ]] && source "$ROOT/configs/secret.local.conf" 2>/dev/null
  set +a
  PORT="$PORT" \
  LLAMA_BASE_URL="$BASE" \
  PROXY_MODELS_CATALOG="$TMP/catalog.json" \
  PROXY_LOCAL_REASONING_EFFORT="$POLICY" \
  PROXY_REASONING_EFFORT_OVERRIDE_ENABLED="$CHANNEL" \
  PROXY_LOG_PATH="$TMP/proxy.log" \
  PROXY_METRICS_ENABLED=false \
  PROXY_DIAG_ENABLED=false \
  PROXY_REQUEST_ARCHIVE_ENABLED=false \
  PROXY_HBE_ENABLED=false \
  PROXY_QUEUE_ENABLED=false \
  PROXY_DEDUP_WINDOW=0 \
  PROXY_ROUTE_ENABLED=false \
  PROXY_COMPRESS_ENABLED=false \
  PROXY_CLEAR_ENABLED=false \
  PROXY_PD_ENABLED=true \
  PROXY_PD_MICRO_TURN_ENABLED=false \
  PROXY_CTX_ENGINE_ENABLED=false \
  PROXY_AUTO_RECALL_ENABLED=false \
  PROXY_TOMBSTONE_RECALL_ENABLED=false \
  PROXY_CTX_LIMIT_ENABLED=false \
  PROXY_FNF_GUIDE_ENABLED=false \
  PROXY_FNF_CANDIDATES_ENABLED=false \
  PROXY_FNF_TEST_STATUS_ENABLED=false \
  PROXY_FNF_EVIDENCE_ENABLED=false \
  PROXY_FNF_ESCALATION_ENABLED=false \
  PROXY_LOOP_ESCALATION_MEMORY_ENABLED=false \
  PROXY_LOOP_BASH_PATH_KEYS_ENABLED=false \
  PROXY_PIN_ENABLED=false \
  PROXY_SCAFFOLD_ROUTE_ENABLED=false \
  PROXY_TEST_STATE_ENABLED=false \
    exec python3 "$ROOT/anthropic_proxy.py"
) >>"$TMP/proxy.stdout" 2>&1 &
PROXY_PID=$!

_up=0
for _ in $(seq 1 100); do
  if curl -sf --max-time 1 "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1; then _up=1; break; fi
  kill -0 "$PROXY_PID" 2>/dev/null || break
  sleep 0.1
done
if [[ "$_up" != "1" ]]; then
  echo "[effort-probe] 影子代理未能在 :$PORT 起来" >&2
  tail -20 "$TMP/proxy.stdout" 2>/dev/null >&2
  exit 2
fi

echo "[effort-probe] 模型=$MODEL 引擎档位=[none ${EFFORTS//,/ }] 缺省=$DEFAULT_EFFORT"
echo "[effort-probe] 权重驻留=$([[ "$WEIGHTS_RELEASED" == "false" ]] && echo 是 || echo "否/未知（首例会触发权重恢复，耗时偏长）")"
echo "[effort-probe] 通道=$CHANNEL 基线策略=$POLICY 影子端口=$PORT 引擎日志=$ENGINE_LOG"

if [[ "$E2E" == "1" ]]; then
  # 标准 e2e 层改打影子代理（PROXY_BASE 覆盖）：验证的是工作树代码＋临时目录，
  # 生产代理（旧代码）不受影响；e2e 脚本只依赖标准库，不导入仓内模块。
  echo "[effort-probe] 对影子代理 :$PORT 跑标准 e2e 层"
  PROXY_BASE="http://127.0.0.1:$PORT" bash "$ROOT/test/run_tests.sh" --e2e
  _rc=$?
  echo "[effort-probe] e2e 层退出码=${_rc}（明细见 logs/e2e_test.log）"
  exit "$_rc"
fi

# ---- 逐例探测 --------------------------------------------------------------
FAILS=0
ABSENT="absent → $DEFAULT_EFFORT"
_rows=""

# _expect <header>：该例「引擎应实收的档位」（空＝absent）
# 取值比对前先做代理侧同款别名归一（off ⇒ none，见 _effort_normalized）
_expect() {
  local hdr="$1" pol="$POLICY"
  [[ "$hdr" == "off" ]] && hdr="none"
  [[ "$pol" == "off" ]] && pol="none"
  if [[ -n "$hdr" && "$CHANNEL" == "true" && "$hdr" != "bogus" ]]; then
    printf '%s' "$hdr"
  elif [[ "$pol" != "engine_default" && "$pol" != "client" ]]; then
    printf '%s' "$pol"
  else
    printf ''
  fi
}

# probe <name> <header|""> <max_tokens> <model>
probe() {
  local name="$1" hdr="$2" mt="$3" model="$4"
  local sid="${SID_PREFIX}-${name}"
  local want; want="$(_expect "$hdr")"
  local body
  body="$(printf '{"model":"%s","max_tokens":%s,"messages":[{"role":"user","content":"What is 17*23? Reply with the number only."}],"output_config":{"effort":"high"},"thinking":{"type":"adaptive"}}' "$model" "$mt")"
  local before; before="$(wc -l < "$ENGINE_LOG" 2>/dev/null | tr -d ' ')"
  local -a ha=()
  [[ -n "$hdr" ]] && ha=(-H "X-Proxy-Reasoning-Effort: $hdr")
  curl -s --max-time 300 -D "$TMP/h_$name.txt" -o "$TMP/b_$name.json" \
    -H "Content-Type: application/json" -H "X-Claude-Code-Session-Id: $sid" \
    ${AUTH[@]+"${AUTH[@]}"} ${ha[@]+"${ha[@]}"} \
    -d "$body" "http://127.0.0.1:$PORT/v1/messages"
  local applied readout
  applied="$(grep -i -F "X-Proxy-Effort-Applied:" "$TMP/h_$name.txt" 2>/dev/null | tail -1 | tr -d '\r' | awk '{print $2}')"
  readout="$(before="$before" log="$ENGINE_LOG" body="$TMP/b_$name.json" python3 -I - <<'PY'
import json, os, re
before = int(os.environ["before"] or 0)
tok = ""
try:
    with open(os.environ["log"], errors="replace") as f:
        for i, line in enumerate(f, 1):
            if i <= before or "Started \u00b7 request" not in line:
                continue
            m = re.search(r"input ([\d,]+)", line)
            # 本探针的请求输入极短；跳过期间穿插的他人大上下文请求
            if m and int(m.group(1).replace(",", "")) < 1500:
                tok = line.split(" \u00b7 effort ", 1)[-1].strip()
                break
except OSError:
    pass
think = 0
text = ""
status = ""
try:
    d = json.load(open(os.environ["body"]))
    for b in d.get("content") or []:
        if b.get("type") == "thinking":
            think += len(b.get("thinking") or "")
        elif b.get("type") == "text":
            text += b.get("text") or ""
    status = d.get("stop_reason") or ((d.get("error") or {}).get("type")) or ""
except Exception as e:
    status = "body-parse-fail:%s" % type(e).__name__
print("%s\t%s\t%s\t%s" % (tok, think, text.strip()[:24].replace("\n", " "), status))
PY
)"
  IFS=$'\t' read -r tok think text status <<<"$readout"
  local verdict="PASS" why=""
  if [[ -z "$tok" ]]; then
    verdict="FAIL"; why="引擎日志未见本例请求"
  elif [[ -n "$want" ]]; then
    [[ "$tok" == "$want · "* ]] || { verdict="FAIL"; why="引擎实收『${tok}』"; }
    [[ "$applied" == "$want" ]] || { verdict="FAIL"; why="${why} 响应头『${applied}』"; }
  else
    [[ "$tok" == "$ABSENT"* ]] || { verdict="FAIL"; why="引擎实收『${tok}』"; }
    [[ -z "$applied" ]] || { verdict="FAIL"; why="${why} 响应头『${applied}』"; }
  fi
  # none 的语义断言：确实不思考
  if [[ "$want" == "none" && "$think" != "0" ]]; then
    verdict="FAIL"; why="$why none 仍产生 $think 字符思考"
  fi
  [[ "$verdict" == "PASS" ]] || FAILS=$((FAILS + 1))
  printf '  %-4s %-13s 头=%-6s → 引擎『%s』 响应头=%-6s 思考=%-5s 正文=%-24s %s %s\n' \
    "$verdict" "$name" "${hdr:--}" "$tok" "${applied:--}" "$think" "${text:--}" "[$status]" "$why"
}

probe A-cli-default ""      512 claude-sonnet-4-6
probe B-header-none  "none"  512 claude-sonnet-4-6
probe C-header-low   "low"   512 claude-sonnet-4-6
probe D-header-high  "high"  512 claude-sonnet-4-6
probe E-header-bogus "bogus" 512 claude-sonnet-4-6

# F：模型级 min_max_tokens（opus 别名无路由级下限 ⇒ 只能由目录 quirk 兜底）
_fm_before="$(wc -l < "$TMP/proxy.log" | tr -d ' ')"
probe F-model-floor  ""      8   claude-opus-4-7
if tail -n +"$((_fm_before + 1))" "$TMP/proxy.log" | grep -q -F "[quirk] max_tokens 8 -> 3000"; then
  echo "  PASS F-floor       模型级 min_max_tokens 兜底生效（[quirk] max_tokens 8 -> 3000）"
else
  echo "  FAIL F-floor       未见模型级 min_max_tokens 兜底" >&2
  FAILS=$((FAILS + 1))
fi

echo "[effort-probe] 结论：$([[ "$FAILS" == "0" ]] && echo "全过" || echo "$FAILS 例失败")（影子日志 $TMP/proxy.log）"
[[ "$FAILS" == "0" ]] && exit 0
exit 1
