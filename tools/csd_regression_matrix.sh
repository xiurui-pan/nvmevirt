#!/usr/bin/env bash
# Regression matrix runner for WoP/CSD protocol/lifecycle checks.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SMOKE_SCRIPT="$SCRIPT_DIR/csd_e2e_smoke.sh"

DEV="${DEV:-/dev/nvme2n1}"
TLWE_FILE="${TLWE_FILE:-}"
GOLDEN="${GOLDEN:-}"
KEYSET="${KEYSET:-}"
ENGINE="${ENGINE:-cpu}" # cpu|gpu
MODE="${MODE:-0}"
FLAGS="${FLAGS:-0x80}"

SOAK_ITERS="${SOAK_ITERS:-20}"
DRY_RUN="${DRY_RUN:-1}"
OUT_DIR="${OUT_DIR:-/tmp/csd_regression_$(date +%Y%m%d_%H%M%S)}"

if [ -z "$TLWE_FILE" ]; then
  echo "[err] TLWE_FILE is required" >&2
  echo "      Example: TLWE_FILE=/path/to/tlwe.bin ./tools/csd_regression_matrix.sh" >&2
  exit 1
fi

if [ ! -x "$SMOKE_SCRIPT" ]; then
  echo "[err] smoke script not executable: $SMOKE_SCRIPT" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"

PASS=0
FAIL=0

run_case() {
  local name="$1"
  local expect_rc="$2"
  shift 2

  local case_dir="$OUT_DIR/$name"
  mkdir -p "$case_dir"

  local env_args=(
    "TLWE_FILE=$TLWE_FILE"
    "DEV=$DEV"
    "ENGINE=$ENGINE"
    "MODE=$MODE"
    "FLAGS=$FLAGS"
    "BACKEND_LOG=$case_dir/backend.log"
    "OUT_GLWE=$case_dir/out_glwe.bin"
    "DMESG_OUT=$case_dir/dmesg.log"
    "SKIP_RELOAD=${SKIP_RELOAD:-0}"
  )

  if [ -n "$GOLDEN" ]; then
    env_args+=("GOLDEN=$GOLDEN")
  fi
  if [ -n "$KEYSET" ]; then
    env_args+=("KEYSET=$KEYSET")
  fi
  env_args+=("$@")

  echo "[case] $name"
  echo "       expect_rc=$expect_rc"
  echo "       out=$case_dir"

  if [ "$DRY_RUN" = "1" ]; then
    printf '       cmd: env'
    for kv in "${env_args[@]}"; do
      printf ' %q' "$kv"
    done
    printf ' %q %q\n' "$SMOKE_SCRIPT" "$DEV"
    PASS=$((PASS + 1))
    return 0
  fi

  set +e
  env "${env_args[@]}" "$SMOKE_SCRIPT" "$DEV" >"$case_dir/stdout.log" 2>"$case_dir/stderr.log"
  local rc=$?
  set -e

  if [ "$rc" -eq "$expect_rc" ]; then
    echo "       result=PASS rc=$rc"
    PASS=$((PASS + 1))
  else
    echo "       result=FAIL rc=$rc expected=$expect_rc" >&2
    FAIL=$((FAIL + 1))
  fi
}

run_soak() {
  local name_prefix="$1"
  local iters="$2"
  local i

  for i in $(seq 1 "$iters"); do
    run_case "${name_prefix}_$(printf '%03d' "$i")" 0 \
      "SKIP_RELOAD=1" \
      "CSD_KEEP_SESSION=1" \
      "CSD_KEEP_BACKEND=1" \
      "CSD_USE_PRP=0"
  done
}

echo "[matrix] out_dir=$OUT_DIR dry_run=$DRY_RUN engine=$ENGINE"

# Protocol consistency matrix
run_case "protocol_cpu_memmap" 0 "CSD_USE_PRP=0" "SKIP_RELOAD=0"
run_case "protocol_cpu_prp" 0 "CSD_USE_PRP=1" "SKIP_RELOAD=1"

# Timeout/error path guardrail (strict no-fallback path should still pass if setup is correct)
run_case "strict_no_fallback" 0 "CSD_NO_FALLBACK=1" "CSD_USE_PRP=0" "SKIP_RELOAD=1"

# Stability / long-run reuse
run_soak "soak_keep_session" "$SOAK_ITERS"

echo "[summary] pass=$PASS fail=$FAIL out_dir=$OUT_DIR"
if [ "$FAIL" -ne 0 ]; then
  exit 1
fi
