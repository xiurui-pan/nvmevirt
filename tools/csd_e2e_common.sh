#!/usr/bin/env bash
# Shared helpers for CSD e2e shell tooling.

set -euo pipefail

append_ko_param() {
  local key="$1"
  local val="$2"
  if [ -z "$val" ]; then
    return 0
  fi
  if [[ "${KO_PARAMS:-}" != *"${key}="* ]]; then
    KO_PARAMS="${KO_PARAMS:-} ${key}=${val}"
  fi
}

log() { printf '%s\n' "$*"; }
cfg() { printf '[cfg] %-18s %s\n' "$1" "$2"; }
step() { printf '\n[%s] %s\n' "$1" "$2"; }

abs_path() {
  local path="$1"
  if command -v realpath >/dev/null 2>&1; then
    realpath "$path"
  else
    python3 - "$path" <<'PY'
import os
import sys
print(os.path.realpath(sys.argv[1]))
PY
  fi
}

print_backend_excerpt() {
  local log_path="$1"
  local pat="doorbell cmd_id=|\\[DESC_RING\\]|\\[FTL_EMU\\]|failed:|PermissionError|Traceback|RuntimeError|metrics cmd=|glwe_addr=0x"
  if [ -z "$log_path" ] || [ ! -f "$log_path" ]; then
    echo "[err] backend log not found: $log_path" >&2
    return 0
  fi
  echo "[err] backend log excerpt: $log_path" >&2
  if command -v rg >/dev/null 2>&1; then
    rg -n "$pat" "$log_path" | tail -n 120 || true
  else
    grep -nE "$pat" "$log_path" | tail -n 120 || true
  fi
  echo "[err] full log: $log_path" >&2
}

backend_log_delta() {
  local log_path="$1"
  local offset_bytes="$2"
  if [ -z "$log_path" ] || [ ! -f "$log_path" ]; then
    return 0
  fi
  dd if="$log_path" bs=1 skip="$offset_bytes" status=none 2>/dev/null || true
}
