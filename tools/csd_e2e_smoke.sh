#!/usr/bin/env bash
# One-shot CSD WoPBS e2e: load ko, start backend, send 0xC0 with TLWE file, save GLWE, and clean up.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/.." && pwd)

HPU_FPGA_FIN_ROOT="${HPU_FPGA_FIN_ROOT:-$REPO_ROOT/../hpu_fpga_fin}"
if [ -d "$HPU_FPGA_FIN_ROOT" ]; then
  HPU_FPGA_FIN_ROOT=$(cd "$HPU_FPGA_FIN_ROOT" && pwd)
else
  echo "[err] hpu_fpga_fin not found: $HPU_FPGA_FIN_ROOT" >&2
  echo "      Expected layout: <workspace>/{nvmevirt,hpu_fpga_fin}/" >&2
  echo "      Fix: export HPU_FPGA_FIN_ROOT=/abs/path/to/hpu_fpga_fin" >&2
  exit 1
fi

CSD_NO_FALLBACK="${CSD_NO_FALLBACK:-0}"
if [ -f "$HPU_FPGA_FIN_ROOT/scripts/csd_no_fallback.sh" ]; then
  # shellcheck source=/dev/null
  source "$HPU_FPGA_FIN_ROOT/scripts/csd_no_fallback.sh"
fi

DEV=${DEV:-/dev/nvme2n1}
NSID=${NSID:-1}
TLWE_WORDS=${TLWE_WORDS:-513}
GLWE_WORDS=${GLWE_WORDS:-2049}
TLWE_FILE=${TLWE_FILE:-}
OUT_GLWE=${OUT_GLWE:-/tmp/csd_glwe_out.bin}
GOLDEN=${GOLDEN:-}
ENGINE=${ENGINE:-cpu}  # cpu|gpu
KO_PARAMS=${KO_PARAMS:-"memmap_start=128G memmap_size=16G cpus=7,8 host_ctrl_socket_path=/tmp/wop_host_ctrl.sock"}
NVMEVIRT_PROFILE_NAME="${CSD_NVMEVIRT_PROFILE_NAME:-${NVMEVIRT_PROFILE_NAME:-}}"
NVMEVIRT_PROFILE_OVERRIDES="${CSD_NVMEVIRT_PROFILE_OVERRIDES:-${NVMEVIRT_PROFILE_OVERRIDES:-}}"
append_ko_param() {
  local key="$1"
  local val="$2"
  if [ -z "$val" ]; then
    return 0
  fi
  if [[ "$KO_PARAMS" != *"${key}="* ]]; then
    KO_PARAMS="$KO_PARAMS ${key}=${val}"
  fi
}
append_ko_param "profile_name" "$NVMEVIRT_PROFILE_NAME"
append_ko_param "profile_overrides" "$NVMEVIRT_PROFILE_OVERRIDES"
KEYSET=${KEYSET:-$HPU_FPGA_FIN_ROOT/tmp_assets/wop_keyset.bin}
BACKEND_WAIT_SEC=${BACKEND_WAIT_SEC:-300}
CSD_USE_PRP=${CSD_USE_PRP:-0} # 1: send TLWE via PRP buffer (skip /dev/mem staging)
TLWE_STAGE_BYTES=${TLWE_STAGE_BYTES:-} # optional: stage extra tail bytes beyond TLWE_WORDS*8
GPU_SHARED_ADDR=${GPU_SHARED_ADDR:-0}  # cdw13/cdw14 passthrough (backend-only params)
CSD_VARIANTS_JSON="${CSD_VARIANTS_JSON:-${CSD_BACKEND_VARIANTS_JSON:-}}"

# Optional: place keyset on nvmevirt "flash" (namespace LBA space) and pass it via a loop device.
# This is closer to the OpenSSD model (key data lives on flash; firmware loads from flash).
CSD_KEYSET_IN_FLASH=${CSD_KEYSET_IN_FLASH:-0}
CSD_KEYSET_FLASH_SLBA=${CSD_KEYSET_FLASH_SLBA:-}           # optional fixed slba (512B sectors)
CSD_KEYSET_FLASH_MARGIN_MB=${CSD_KEYSET_FLASH_MARGIN_MB:-64} # default guard band at end of dev
CSD_KEYSET_FLASH_VARIANTS=${CSD_KEYSET_FLASH_VARIANTS:-}  # optional: comma-separated variant ids/names to keep
CSD_KEYSET_LOOPDEV=""
# For internal bookkeeping / downstream flash data placement.
CSD_KEYSET_FLASH_BASE_SLBA=""
CSD_KEYSET_LOOPDEVS=()
CSD_KEYSET_FLASH_MAP_FILE=""
CSD_KEYSET_FLASH_VARIANTS_JSON=""
KEYSET_FLASH_LOOPDEV_OUT=""
declare -A KEYSET_FLASH_LOOPDEV_BY_PATH=()
declare -A KEYSET_FLASH_BASE_SLBA_BY_PATH=()

# Optional: stage TLWE/GLWE through nvmevirt "flash" (namespace LBA space).
# This mimics a computational-storage style flow: data lives on flash and is DMA'ed into DRAM staging.
# Note: this is orthogonal to CSD_KEYSET_IN_FLASH (you can enable one or both).
CSD_TLWE_IN_FLASH=${CSD_TLWE_IN_FLASH:-0}                 # 1: write TLWE to flash and stage /dev/mem from flash
CSD_GLWE_OUT_FLASH=${CSD_GLWE_OUT_FLASH:-0}               # 1: write GLWE output back to flash and verify
CSD_DATA_FLASH_MARGIN_MB=${CSD_DATA_FLASH_MARGIN_MB:-64}  # guard band (when keyset base is unknown)
CSD_TLWE_FLASH_SLBA=${CSD_TLWE_FLASH_SLBA:-}              # optional fixed slba for TLWE region
CSD_GLWE_FLASH_SLBA=${CSD_GLWE_FLASH_SLBA:-}              # optional fixed slba for GLWE region
CSD_TLWE_FLASH_BASE_SLBA=""
CSD_GLWE_FLASH_BASE_SLBA=""

# Optional: keep session resources across repeated invocations.
# When enabled, this script tries to reuse:
#   - keyset(loopdev) view (for KEYSET)
#   - gpu_runtime_service process (for ENGINE=gpu)
# This reduces repeated multi-GB keyset import costs when driving a regression that invokes
# csd_e2e_smoke.sh many times with SKIP_RELOAD=1.
CSD_KEEP_SESSION=${CSD_KEEP_SESSION:-0}
# Optional: keep the software backend process across invocations (requires CSD_KEEP_SESSION=1).
# Motivation: reuse Python-side key mmap/caches (PrivKS/KSPBS split) across regression steps.
CSD_KEEP_BACKEND=${CSD_KEEP_BACKEND:-0}
# Optional: prewarm backend caches (PrivKS/KSPBS split) on startup.
CSD_BACKEND_PREWARM=${CSD_BACKEND_PREWARM:-0}

WOP_GPU_FORCE_CPU_WOKS_DEFAULT="${WOP_GPU_FORCE_CPU_WOKS:-1}"
if [ "$CSD_NO_FALLBACK" = "1" ]; then
  if ! command -v csd_no_fallback_enabled >/dev/null 2>&1; then
    echo "[err][no-fallback] missing $HPU_FPGA_FIN_ROOT/scripts/csd_no_fallback.sh; set CSD_NO_FALLBACK=0 to allow" >&2
    exit 2
  fi
  csd_no_fallback_forbid_env CSD_KEEP_SESSION
  csd_no_fallback_forbid_env CSD_KEEP_BACKEND
  csd_no_fallback_forbid_env WOP_GPU_FORCE_CPU_WOKS
  csd_no_fallback_force_fft
  WOP_GPU_FORCE_CPU_WOKS_DEFAULT=0
fi

# gpu_runtime_service (only when ENGINE=gpu)
GPU_SOCKET=${GPU_SOCKET:-/tmp/wop_gpu_runtime.sock}
GPU_TIMEOUT=${GPU_TIMEOUT:-120}
GPU_SERVICE_LOG=${GPU_SERVICE_LOG:-/tmp/csd_gpu_runtime_service.log}
GPU_SERVICE_BIN="${GPU_SERVICE_BIN:-}"
if [ -z "$GPU_SERVICE_BIN" ]; then
  if [ -x "$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build-clean/gpu_runtime_service" ]; then
    GPU_SERVICE_BIN="$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build-clean/gpu_runtime_service"
  elif [ -x "$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build/gpu_runtime_service" ]; then
    GPU_SERVICE_BIN="$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build/gpu_runtime_service"
  fi
fi
GPU_SERVICE_PID=""
GPU_SERVICE_PIDS=()

CPU_RUNNER="${CPU_RUNNER:-}"
if [ -z "$CPU_RUNNER" ]; then
  if [ -x "$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build-clean/cpu_reference_runner" ]; then
    CPU_RUNNER="$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build-clean/cpu_reference_runner"
  elif [ -x "$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build/cpu_reference_runner" ]; then
    CPU_RUNNER="$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build/cpu_reference_runner"
  fi
fi

CSD_VARIANTS_JSON_FILTERED=""
if [ -n "$CSD_VARIANTS_JSON" ] && [ -f "$CSD_VARIANTS_JSON" ] && [ -n "$CSD_KEYSET_FLASH_VARIANTS" ]; then
  if [ "$CSD_KEYSET_FLASH_VARIANTS" != "*" ] && [ "$CSD_KEYSET_FLASH_VARIANTS" != "all" ]; then
    CSD_VARIANTS_JSON_FILTERED="$(mktemp /tmp/csd_variants_flash_filter.XXXXXX.json)"
    python3 - "$CSD_VARIANTS_JSON" "$CSD_VARIANTS_JSON_FILTERED" "$CSD_KEYSET_FLASH_VARIANTS" <<'PY'
import json
import re
import sys
from pathlib import Path

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
allow_raw = sys.argv[3]

tokens = [t for t in re.split(r"[,\s]+", allow_raw) if t]
allow_ids = {int(t) for t in tokens if t.isdigit()}
allow_names = {t for t in tokens if not t.isdigit()}

obj = json.loads(src.read_text())
records = obj.get("variants", obj) if isinstance(obj, dict) else obj
if not isinstance(records, list):
    raise SystemExit(f"variants_json must be list or dict with 'variants': {src}")

kept = []
for rec in records:
    if not isinstance(rec, dict):
        continue
    vid = rec.get("id")
    name = rec.get("name")
    if (vid in allow_ids) or (name in allow_names):
        kept.append(rec)

if not kept:
    raise SystemExit(f"[err] CSD_KEYSET_FLASH_VARIANTS matched no variants in {src}")

if isinstance(obj, dict) and "variants" in obj:
    obj["variants"] = kept
    dst.write_text(json.dumps(obj, indent=2))
else:
    dst.write_text(json.dumps(kept, indent=2))
PY
    CSD_VARIANTS_JSON="$CSD_VARIANTS_JSON_FILTERED"
  fi
fi

VARIANT_GPU_SERVICES=()
if [ -n "$CSD_VARIANTS_JSON" ] && [ -f "$CSD_VARIANTS_JSON" ]; then
  mapfile -t VARIANT_GPU_SERVICES < <(python3 - "$CSD_VARIANTS_JSON" <<'PY'
import json
import os
import sys
from pathlib import Path

path = Path(sys.argv[1])
obj = json.loads(path.read_text())
records = obj.get("variants", obj) if isinstance(obj, dict) else obj
def_socket = os.environ.get("GPU_SOCKET", "/tmp/wop_gpu_runtime.sock")
def_bin = os.environ.get("GPU_SERVICE_BIN", "")
def_timeout = os.environ.get("GPU_TIMEOUT", "120")
out = []
for idx, rec in enumerate(records):
    if not isinstance(rec, dict):
        continue
    keyset = rec.get("keyset", "")
    if not keyset:
        continue
    socket = rec.get("gpu_socket") or def_socket
    binpath = rec.get("gpu_service_bin") or rec.get("gpu_bin") or def_bin
    timeout = rec.get("gpu_timeout") or def_timeout
    variant_id = rec.get("id", idx)
    name = rec.get("name") or Path(str(keyset)).stem
    if not socket or not binpath:
        continue
    out.append((str(socket), str(binpath), str(timeout), str(keyset), str(variant_id), str(name)))

seen = set()
for socket, binpath, timeout, keyset, variant_id, name in out:
    key = (socket, binpath, keyset)
    if key in seen:
        continue
    seen.add(key)
    print(f"{socket}|{binpath}|{timeout}|{keyset}|{variant_id}|{name}")
PY
  )
fi
KO_PATH="$REPO_ROOT/nvmev.ko"
MEMMAP_START_HEX=${MEMMAP_START_HEX:-0x2000000000}
BOUNCE_BASE_HEX=${BOUNCE_BASE_HEX:-0x2000300000} # fallback: memmap_start + 3MB (bounce stripe base)
SKIP_RELOAD=${SKIP_RELOAD:-0}
BACKEND_LOG=${BACKEND_LOG:-/tmp/csd_sw_backend.log}
DMESG_OUT=${DMESG_OUT:-} # if set, keep filtered dmesg snippet at this path
DMESG_STRICT=${DMESG_STRICT:-1} # 1: fail on new Oops/timeout
DMESG_BASELINE_LINES=""
DMESG_BASELINE_TIME=""
DMESG_NEW_FILE=""

SYSFS_BASE=/sys/module/nvmev/parameters
TLWE_STAGE_DEC_DEFAULT=$((MEMMAP_START_HEX + 2 * 1024 * 1024))
MEMMAP_START_DEC=""

# If variants define a GPU socket/bin, pick the first as the default for single-service paths.
if [ "${#VARIANT_GPU_SERVICES[@]}" -ge 1 ]; then
  IFS='|' read -r GPU_SOCKET GPU_SERVICE_BIN GPU_TIMEOUT VARIANT_KEYSET0 VARIANT_ID0 VARIANT_NAME0 <<< "${VARIANT_GPU_SERVICES[0]}"
  if [ "${#VARIANT_GPU_SERVICES[@]}" -eq 1 ]; then
    if [ -n "${VARIANT_ID0:-}" ] && [ -z "${WOP_GPU_VARIANT_ID:-}" ]; then
      WOP_GPU_VARIANT_ID="$VARIANT_ID0"
    fi
    if [ -n "${VARIANT_NAME0:-}" ] && [ -z "${WOP_GPU_VARIANT_NAME:-}" ]; then
      WOP_GPU_VARIANT_NAME="$VARIANT_NAME0"
    fi
  fi
fi

# Session state files (only when CSD_KEEP_SESSION=1).
DEV_BASE="$(basename "$DEV")"
GPU_SOCKET_BASE="$(basename "$GPU_SOCKET")"
CSD_SESSION_DIR="${CSD_SESSION_DIR:-/tmp/csd_nvmevirt_session_${DEV_BASE}_${GPU_SOCKET_BASE}}"
CSD_SESSION_KEYSET_LOOPDEV_FILE="${CSD_SESSION_KEYSET_LOOPDEV_FILE:-$CSD_SESSION_DIR/keyset_loopdev}"
CSD_SESSION_KEYSET_LOOPDEV_MAP_FILE="${CSD_SESSION_KEYSET_LOOPDEV_MAP_FILE:-$CSD_SESSION_DIR/keyset_loopdev_map}"
CSD_SESSION_GPU_LOG_FILE="${CSD_SESSION_GPU_LOG_FILE:-$CSD_SESSION_DIR/gpu_service_log}"
CSD_SESSION_BACKEND_CFG_FILE="${CSD_SESSION_BACKEND_CFG_FILE:-$CSD_SESSION_DIR/backend_cfg}"
CSD_SESSION_BACKEND_SERVICE_LOG_FILE="${CSD_SESSION_BACKEND_SERVICE_LOG_FILE:-$CSD_SESSION_DIR/backend_service.log}"

detect_nvmevirt_dev() {
  # NVMeVirt exposes a fixed model/serial prefix (see admin.c): CSL_Virt_MN_XX / CSL_Virt_SN_XX.
  local sysdev
  for sysdev in /sys/block/nvme*n*; do
    [ -e "$sysdev" ] || continue
    local name
    name="$(basename "$sysdev")"
    local model_path="/sys/block/${name}/device/model"
    local model=""
    if [ -f "$model_path" ]; then
      model="$(cat "$model_path" 2>/dev/null | tr -d ' ' || true)"
    fi
    if [[ "$model" == CSL_Virt_MN_* ]] || [[ "$model" == *NVMeVirt* ]]; then
      echo "/dev/${name}"
      return 0
    fi
  done
  return 1
}

recompute_session_paths() {
  DEV_BASE="$(basename "$DEV")"
  GPU_SOCKET_BASE="$(basename "$GPU_SOCKET")"
  CSD_SESSION_DIR="/tmp/csd_nvmevirt_session_${DEV_BASE}_${GPU_SOCKET_BASE}"
  CSD_SESSION_KEYSET_LOOPDEV_FILE="$CSD_SESSION_DIR/keyset_loopdev"
  CSD_SESSION_KEYSET_LOOPDEV_MAP_FILE="$CSD_SESSION_DIR/keyset_loopdev_map"
  CSD_SESSION_GPU_LOG_FILE="$CSD_SESSION_DIR/gpu_service_log"
  CSD_SESSION_BACKEND_CFG_FILE="$CSD_SESSION_DIR/backend_cfg"
  CSD_SESSION_BACKEND_SERVICE_LOG_FILE="$CSD_SESSION_DIR/backend_service.log"
}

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

track_loopdev() {
  local loopdev="$1"
  local existing
  for existing in "${CSD_KEYSET_LOOPDEVS[@]}"; do
    if [ "$existing" = "$loopdev" ]; then
      return 0
    fi
  done
  CSD_KEYSET_LOOPDEVS+=("$loopdev")
}

lookup_keyset_loopdev_map() {
  local keyset_abs="$1"
  local map_file="$CSD_SESSION_KEYSET_LOOPDEV_MAP_FILE"
  if [ ! -f "$map_file" ]; then
    return 0
  fi
  awk -F'|' -v key="$keyset_abs" '$1==key {print $2; exit}' "$map_file" 2>/dev/null || true
}

update_keyset_loopdev_map() {
  local keyset_abs="$1"
  local loopdev="$2"
  local map_file="$CSD_SESSION_KEYSET_LOOPDEV_MAP_FILE"
  local tmp_file
  tmp_file="$(mktemp)"
  if [ -f "$map_file" ]; then
    awk -F'|' -v key="$keyset_abs" '$1!=key' "$map_file" >"$tmp_file" 2>/dev/null || true
  fi
  printf '%s|%s\n' "$keyset_abs" "$loopdev" >>"$tmp_file"
  mv "$tmp_file" "$map_file"
}

resolve_nvmevirt_dev() {
  local dev_base
  dev_base="$(basename "$DEV")"
  if [ -b "$DEV" ] && [ -r "/sys/block/${dev_base}/size" ]; then
    return 0
  fi

  local found=""
  for _ in $(seq 1 50); do
    found="$(detect_nvmevirt_dev 2>/dev/null || true)"
    if [ -n "$found" ]; then
      break
    fi
    sleep 0.1
  done
  if [ -z "$found" ]; then
    echo "[err] DEV not found and cannot auto-detect NVMeVirt device (expected model CSL_Virt_MN_XX)" >&2
    echo "[err] DEV=$DEV" >&2
    echo "[err] /dev candidates:" >&2
    ls -la /dev/nvme*n* 2>/dev/null | tail -n 50 >&2 || true
    echo "[err] /sys/block candidates:" >&2
    if command -v rg >/dev/null 2>&1; then
      ls -la /sys/block 2>/dev/null | rg -n "nvme" >&2 || true
    else
      ls -la /sys/block 2>/dev/null | grep -nE "nvme" >&2 || true
    fi
    exit 1
  fi

  echo "[warn] DEV=$DEV not found; auto-detected NVMeVirt dev=$found" >&2
  DEV="$found"
  recompute_session_paths
}

if [ ! -f "$KEYSET" ]; then
  echo "[err] keyset not found: $KEYSET" >&2
  exit 1
fi
if [ -n "$CSD_VARIANTS_JSON" ] && [ "${#VARIANT_GPU_SERVICES[@]}" -gt 0 ]; then
  for entry in "${VARIANT_GPU_SERVICES[@]}"; do
    IFS='|' read -r _socket _binpath _timeout v_keyset _v_id _v_name <<< "$entry"
    if [ ! -f "$v_keyset" ]; then
      echo "[err] variant keyset not found: $v_keyset" >&2
      exit 1
    fi
  done
fi

if [ "$ENGINE" = "gpu" ] && [ ! -x "${GPU_SERVICE_BIN:-}" ]; then
  echo "[err] gpu_runtime_service binary not found/executable: ${GPU_SERVICE_BIN:-<empty>}" >&2
  echo "      Fix: build it under $HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service, or set GPU_SERVICE_BIN=..." >&2
  exit 1
fi
if [ "$ENGINE" = "gpu" ] && [ "${#VARIANT_GPU_SERVICES[@]}" -gt 0 ]; then
  for entry in "${VARIANT_GPU_SERVICES[@]}"; do
    IFS='|' read -r _socket binpath _timeout _keyset _v_id _v_name <<< "$entry"
    if [ ! -x "$binpath" ]; then
      echo "[err] gpu_runtime_service binary not found/executable: $binpath" >&2
      echo "      Fix: build it under $HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service, or update CSD_VARIANTS_JSON." >&2
      exit 1
    fi
  done
fi

if [ "$ENGINE" = "cpu" ] && [ ! -x "${CPU_RUNNER:-}" ]; then
  echo "[err] cpu_reference_runner not found/executable: ${CPU_RUNNER:-<empty>}" >&2
  echo "      Fix: build it under $HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service, or set CPU_RUNNER=..." >&2
  exit 1
fi

if [ -n "$TLWE_FILE" ] && [ ! -f "$TLWE_FILE" ]; then
  if [ -f "$REPO_ROOT/$TLWE_FILE" ]; then
    TLWE_FILE="$REPO_ROOT/$TLWE_FILE"
  elif [ -f "$HPU_FPGA_FIN_ROOT/$TLWE_FILE" ]; then
    TLWE_FILE="$HPU_FPGA_FIN_ROOT/$TLWE_FILE"
  fi
fi
if [ -n "$GOLDEN" ] && [ ! -f "$GOLDEN" ]; then
  if [ -f "$REPO_ROOT/$GOLDEN" ]; then
    GOLDEN="$REPO_ROOT/$GOLDEN"
  elif [ -f "$HPU_FPGA_FIN_ROOT/$GOLDEN" ]; then
    GOLDEN="$HPU_FPGA_FIN_ROOT/$GOLDEN"
  fi
fi

if [ -z "$TLWE_FILE" ]; then
  echo "TLWE_FILE must be set" >&2
  exit 1
fi
if [ ! -f "$TLWE_FILE" ]; then
  echo "[err] TLWE_FILE not found: $TLWE_FILE" >&2
  exit 1
fi
if [ -n "$GOLDEN" ] && [ ! -f "$GOLDEN" ]; then
  echo "[err] GOLDEN not found: $GOLDEN" >&2
  exit 1
fi

TLWE_STAGE_BYTES_EFF="${TLWE_STAGE_BYTES:-$((TLWE_WORDS * 8))}"
TLWE_FLASH_SECTORS=$(( (TLWE_STAGE_BYTES_EFF + 511) / 512 ))
GLWE_BYTES_EFF=$((GLWE_WORDS * 8))
GLWE_FLASH_SECTORS=$(( (GLWE_BYTES_EFF + 511) / 512 ))

if [ "$CSD_TLWE_IN_FLASH" = "1" ] && [ "$CSD_USE_PRP" = "1" ]; then
  echo "[err] CSD_TLWE_IN_FLASH=1 requires CSD_USE_PRP=0 (flash staging uses /dev/mem as DRAM window)" >&2
  exit 1
fi

cleanup() {
  # NOTE: use "[c]md" regex trick to avoid pkill matching/killing itself (bash would print "Killed ...").
  if [ "$CSD_KEEP_SESSION" != "1" ] || [ "${CSD_KEEP_BACKEND:-0}" != "1" ]; then
    sudo pkill -f "[c]sd_sw_backend.py" >/dev/null 2>&1 || true
    pkill -f "[c]sd_sw_backend.py" >/dev/null 2>&1 || true
  fi
  if [ "$CSD_KEEP_SESSION" != "1" ]; then
    if [ "${#GPU_SERVICE_PIDS[@]}" -gt 0 ]; then
      for pid in "${GPU_SERVICE_PIDS[@]}"; do
        kill "$pid" >/dev/null 2>&1 || true
      done
      sleep 0.2
      for pid in "${GPU_SERVICE_PIDS[@]}"; do
        kill -9 "$pid" >/dev/null 2>&1 || true
      done
    elif [ -n "${GPU_SERVICE_PID:-}" ]; then
      kill "$GPU_SERVICE_PID" >/dev/null 2>&1 || true
      sleep 0.2
      kill -9 "$GPU_SERVICE_PID" >/dev/null 2>&1 || true
    fi
    # Be brutal: lingering gpu_runtime_service instances will accumulate VRAM and eventually OOM.
    if [ "${#VARIANT_GPU_SERVICES[@]}" -gt 0 ]; then
      for entry in "${VARIANT_GPU_SERVICES[@]}"; do
        IFS='|' read -r v_socket _rest <<< "$entry"
        sudo pkill -9 -f "[g]pu_runtime_service.*${v_socket}" >/dev/null 2>&1 || true
        pkill -9 -f "[g]pu_runtime_service.*${v_socket}" >/dev/null 2>&1 || true
      done
    else
      sudo pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
      pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
    fi
    if [ "${#CSD_KEYSET_LOOPDEVS[@]}" -gt 0 ]; then
      for loopdev in "${CSD_KEYSET_LOOPDEVS[@]}"; do
        sudo losetup -d "$loopdev" >/dev/null 2>&1 || true
      done
      CSD_KEYSET_LOOPDEVS=()
    elif [ -n "${CSD_KEYSET_LOOPDEV:-}" ]; then
      sudo losetup -d "$CSD_KEYSET_LOOPDEV" >/dev/null 2>&1 || true
      CSD_KEYSET_LOOPDEV=""
    fi
  fi
  if [ -z "${DMESG_OUT:-}" ] && [ -n "${DMESG_NEW_FILE:-}" ] && [ -f "$DMESG_NEW_FILE" ]; then
    rm -f "$DMESG_NEW_FILE" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

log() { printf '%s\n' "$*"; }
cfg() { printf '[cfg] %-18s %s\n' "$1" "$2"; }
step() { printf '\n[%s] %s\n' "$1" "$2"; }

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

cfg "dev" "$DEV"
cfg "nsid" "$NSID"
cfg "engine" "$ENGINE"
cfg "mode" "${MODE:-<inherit>}"
cfg "flags" "${FLAGS:-<inherit>}"
cfg "tlwe_words" "$TLWE_WORDS"
cfg "glwe_words" "$GLWE_WORDS"
cfg "HPU_FPGA_FIN_ROOT" "$HPU_FPGA_FIN_ROOT"
cfg "keyset" "$KEYSET"
cfg "tlwe_file" "$TLWE_FILE"
if [ -n "$CSD_VARIANTS_JSON" ]; then
  cfg "csd_variants_json" "$CSD_VARIANTS_JSON"
fi
if [ -n "$GOLDEN" ]; then
  cfg "golden" "$GOLDEN"
fi
cfg "csd_use_prp" "$CSD_USE_PRP"
cfg "csd_keyset_in_flash" "$CSD_KEYSET_IN_FLASH"
if [ -n "$CSD_KEYSET_FLASH_VARIANTS" ]; then
  cfg "csd_keyset_flash_variants" "$CSD_KEYSET_FLASH_VARIANTS"
fi
cfg "csd_tlwe_in_flash" "$CSD_TLWE_IN_FLASH"
cfg "csd_glwe_out_flash" "$CSD_GLWE_OUT_FLASH"
if [ "$CSD_TLWE_IN_FLASH" = "1" ] || [ "$CSD_GLWE_OUT_FLASH" = "1" ]; then
  cfg "tlwe_stage_bytes" "${TLWE_STAGE_BYTES_EFF} (sectors=${TLWE_FLASH_SECTORS})"
  cfg "glwe_bytes" "${GLWE_BYTES_EFF} (sectors=${GLWE_FLASH_SECTORS})"
fi
cfg "gpu_shared_addr" "$GPU_SHARED_ADDR"
cfg "csd_privks_impl" "${CSD_PRIVKS_IMPL:-numpy}"
cfg "backend_log" "$BACKEND_LOG"
cfg "csd_keep_session" "$CSD_KEEP_SESSION"
cfg "csd_keep_backend" "$CSD_KEEP_BACKEND"
cfg "no_fallback" "$CSD_NO_FALLBACK"
if [ "$ENGINE" = "gpu" ]; then
  cfg "gpu_service_bin" "$GPU_SERVICE_BIN"
  cfg "gpu_socket" "$GPU_SOCKET"
  cfg "gpu_timeout" "$GPU_TIMEOUT"
  cfg "gpu_service_log" "$GPU_SERVICE_LOG"
else
  cfg "cpu_runner" "$CPU_RUNNER"
fi
if [ -n "$GOLDEN" ] && [ "$KEYSET" -nt "$GOLDEN" ]; then
  echo "[warn] keyset is newer than golden; regenerate golden with cpu_reference_runner (same threads) to avoid mismatch" >&2
fi

# Capture dmesg baseline as early as possible.
# Prefer `dmesg -T --since` to avoid the expensive full-buffer `wc -l` scan.
if sudo dmesg -T >/dev/null 2>&1; then
  DMESG_BASELINE_TIME="$(date '+%Y-%m-%d %H:%M:%S')"
  if sudo dmesg -T --since "$DMESG_BASELINE_TIME" >/dev/null 2>&1; then
    # Sentinel "0": baseline lines are intentionally not computed.
    DMESG_BASELINE_LINES="0"
  else
    DMESG_BASELINE_LINES="$(sudo dmesg -T | wc -l | tr -d ' ' || true)"
  fi
fi

step "1/6" "Reload nvmev.ko"
if [ "$SKIP_RELOAD" = "1" ]; then
  log "  - SKIP_RELOAD=1 (keep existing nvmev.ko)"
else
  sudo rmmod nvmev >/dev/null 2>&1 || true
  sudo insmod "$KO_PATH" $KO_PARAMS
fi

resolve_nvmevirt_dev
cfg "dev(resolved)" "$DEV"

MEMMAP_START_DEC=""
if [ -r "$SYSFS_BASE/memmap_start" ]; then
  MEMMAP_START_DEC="$(cat "$SYSFS_BASE/memmap_start" 2>/dev/null || true)"
fi

keyset_flash_prepare_one() {
  local keyset_host="$1"
  local base_slba="$2"
  local keyset_abs
  local keyset_bytes
  local keyset_bytes_aligned
  local base_blk

  KEYSET_FLASH_LOOPDEV_OUT=""
  keyset_abs="$(abs_path "$keyset_host")"
  keyset_bytes="$(stat -c %s "$keyset_host" 2>/dev/null || true)"
  if [ -z "$keyset_bytes" ]; then
    echo "[err] failed to stat keyset file: $keyset_host" >&2
    exit 1
  fi

  log "  [KEYSET_FLASH] host=$keyset_host bytes=$keyset_bytes"
  log "  [KEYSET_FLASH] dev=$DEV slba=$base_slba margin_mb=$CSD_KEYSET_FLASH_MARGIN_MB"

  # Align up to 512B: losetup will otherwise truncate the tail and warn.
  keyset_bytes_aligned=$(( ((keyset_bytes + 511) / 512) * 512 ))
  base_blk=$((base_slba / 8))

  local mid_blk
  local tail_blk
  mid_blk=$(( (keyset_bytes / 2) / 4096 ))
  tail_blk=0
  if [ "$keyset_bytes" -ge 4096 ]; then
    # Sample the last *full* 4KB block to avoid partial-block compare pitfalls.
    tail_blk=$(( (keyset_bytes / 4096) - 1 ))
  fi

  # Avoid false positives: regenerating a keyset typically keeps the same header layout.
  # Compare a few 4KB samples (head/mid/tail) to decide whether flash already contains this keyset.
  local blocks=()
  blocks+=(0)
  if [ "$mid_blk" -ne 0 ]; then
    blocks+=("$mid_blk")
  fi
  if [ "$tail_blk" -ne 0 ] && [ "$tail_blk" -ne "$mid_blk" ]; then
    blocks+=("$tail_blk")
  fi

  local match_ok=1
  for blk in "${blocks[@]}"; do
    local tmp_host
    local tmp_dev
    tmp_host="$(mktemp)"
    tmp_dev="$(mktemp)"
    # NOTE: Avoid `sudo dd ... of=/tmp/tmp.*` because some systems enable
    # sticky-dir protections that deny root from truncating user-owned files in /tmp.
    dd if="$keyset_host" of="$tmp_host" bs=4096 skip="$blk" count=1 status=none conv=sync
    # Use direct I/O to avoid Linux page-cache false positives when comparing flash contents.
    # Fall back to buffered reads if O_DIRECT is unsupported on this system.
    sudo dd if="$DEV" bs=4096 skip=$((base_blk + blk)) count=1 status=none iflag=direct >"$tmp_dev" || \
      sudo dd if="$DEV" bs=4096 skip=$((base_blk + blk)) count=1 status=none >"$tmp_dev"
    if ! cmp -s "$tmp_host" "$tmp_dev"; then
      match_ok=0
      rm -f "$tmp_host" "$tmp_dev" >/dev/null 2>&1 || true
      break
    fi
    rm -f "$tmp_host" "$tmp_dev" >/dev/null 2>&1 || true
  done

  if [ "$match_ok" = "1" ]; then
    log "  [KEYSET_FLASH] samples match; skip programming"
  else
    log "  [KEYSET_FLASH] program keyset -> $DEV (this can take a while)"
    # Use 4KB blocks so seek aligns with base_slba/8.
    sudo dd if="$keyset_host" of="$DEV" bs=4096 seek="$base_blk" status=progress
    sudo sync
  fi

  local saved_loop=""
  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    saved_loop="$(lookup_keyset_loopdev_map "$keyset_abs")"
    if [ -z "$saved_loop" ] && [ -f "$CSD_SESSION_KEYSET_LOOPDEV_FILE" ]; then
      saved_loop="$(cat "$CSD_SESSION_KEYSET_LOOPDEV_FILE" 2>/dev/null || true)"
    fi
  fi

  if [ -n "$saved_loop" ] && [ -b "$saved_loop" ]; then
    local loop_name
    loop_name="$(basename "$saved_loop")"
    local loop_sys="/sys/block/${loop_name}/loop"
    if [ -r "$loop_sys/backing_file" ] && [ -r "$loop_sys/offset" ] && [ -r "$loop_sys/sizelimit" ]; then
      local backing_file
      local offset_bytes
      local sizelimit_bytes
      backing_file="$(cat "$loop_sys/backing_file" 2>/dev/null || true)"
      offset_bytes="$(cat "$loop_sys/offset" 2>/dev/null || true)"
      sizelimit_bytes="$(cat "$loop_sys/sizelimit" 2>/dev/null || true)"
      if [ -n "$backing_file" ] && [ "$backing_file" = "$DEV" ] && \
         [ "$offset_bytes" = "$((base_slba * 512))" ] && \
         { [ "$sizelimit_bytes" = "0" ] || [ "$sizelimit_bytes" -ge "$keyset_bytes_aligned" ]; }; then
        log "  [SESSION] reuse keyset loopdev: $saved_loop"
        sudo chown "$(id -u):$(id -g)" "$saved_loop" >/dev/null 2>&1 || true
        sudo chmod 0644 "$saved_loop" >/dev/null 2>&1 || true
        KEYSET_FLASH_LOOPDEV_OUT="$saved_loop"
        track_loopdev "$saved_loop"
        return 0
      fi
    fi
  fi

  local loopdev
  loopdev="$(sudo losetup --find --show --offset $((base_slba * 512)) --sizelimit "$keyset_bytes_aligned" "$DEV")"
  if [ -z "${loopdev:-}" ]; then
    echo "[err] failed to create loop device for keyset flash view" >&2
    exit 1
  fi
  log "  [KEYSET_FLASH] loopdev=$loopdev"
  # Allow the current user-mode gpu_runtime_service to read the loopdev.
  sudo chown "$(id -u):$(id -g)" "$loopdev" >/dev/null 2>&1 || true
  sudo chmod 0644 "$loopdev" >/dev/null 2>&1 || true

  # Quick sanity: loopdev must expose the same header as the host keyset file.
  local tmp_loop_hdr
  local tmp_host_hdr2
  tmp_loop_hdr="$(mktemp)"
  tmp_host_hdr2="$(mktemp)"
  dd if="$keyset_host" of="$tmp_host_hdr2" bs=4096 count=1 status=none
  # Use direct I/O to avoid page-cache artifacts (loop devices are still block devices).
  # Fall back to buffered reads if O_DIRECT is unsupported on this system.
  sudo dd if="$loopdev" bs=4096 count=1 status=none iflag=direct >"$tmp_loop_hdr" || \
    sudo dd if="$loopdev" bs=4096 count=1 status=none >"$tmp_loop_hdr"
  if ! cmp -s "$tmp_host_hdr2" "$tmp_loop_hdr"; then
    echo "[err] keyset loopdev header mismatch (host vs $loopdev)" >&2
    rm -f "$tmp_loop_hdr" "$tmp_host_hdr2" >/dev/null 2>&1 || true
    exit 1
  fi
  rm -f "$tmp_loop_hdr" "$tmp_host_hdr2" >/dev/null 2>&1 || true

  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    update_keyset_loopdev_map "$keyset_abs" "$loopdev"
  fi
  track_loopdev "$loopdev"
  KEYSET_FLASH_LOOPDEV_OUT="$loopdev"
}

setup_keyset_flash() {
  if [ "$CSD_KEYSET_IN_FLASH" != "1" ]; then
    return 0
  fi
  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    mkdir -p "$CSD_SESSION_DIR" >/dev/null 2>&1 || true
  fi
  local keyset_paths=()
  if [ "${#VARIANT_GPU_SERVICES[@]}" -gt 0 ]; then
    declare -A keyset_seen_map=()
    for entry in "${VARIANT_GPU_SERVICES[@]}"; do
      IFS='|' read -r _socket _binpath _timeout v_keyset _v_id _v_name <<< "$entry"
      if [ -n "$v_keyset" ] && [ -z "${keyset_seen_map[$v_keyset]+x}" ]; then
        keyset_paths+=("$v_keyset")
        keyset_seen_map[$v_keyset]=1
      fi
    done
  else
    keyset_paths+=("$KEYSET")
  fi
  if [ "${#keyset_paths[@]}" -eq 0 ]; then
    echo "[err] CSD_KEYSET_IN_FLASH=1 requires at least one keyset" >&2
    exit 1
  fi
  for keyset_host in "${keyset_paths[@]}"; do
    if [ ! -f "$keyset_host" ]; then
      echo "[err] CSD_KEYSET_IN_FLASH=1 requires host keyset file: $keyset_host" >&2
      exit 1
    fi
  done

  local dev_base
  dev_base="$(basename "$DEV")"
  local dev_sectors
  dev_sectors="$(cat "/sys/block/${dev_base}/size" 2>/dev/null || true)"
  if [ -z "$dev_sectors" ]; then
    echo "[err] failed to read /sys/block/${dev_base}/size for dev=$DEV" >&2
    exit 1
  fi

  local margin_sectors
  margin_sectors=$(( (CSD_KEYSET_FLASH_MARGIN_MB * 1024 * 1024) / 512 ))

  local cursor
  if [ -n "${CSD_KEYSET_FLASH_SLBA:-}" ]; then
    cursor="$CSD_KEYSET_FLASH_SLBA"
  else
    cursor=$(( dev_sectors - margin_sectors ))
  fi
  cursor=$(( (cursor / 8) * 8 ))

  local min_base=""
  local idx=0
  for keyset_host in "${keyset_paths[@]}"; do
    local keyset_bytes
    local keyset_sectors
    local base_slba
    keyset_bytes="$(stat -c %s "$keyset_host" 2>/dev/null || true)"
    if [ -z "$keyset_bytes" ]; then
      echo "[err] failed to stat keyset file: $keyset_host" >&2
      exit 1
    fi
    keyset_sectors=$(( (keyset_bytes + 511) / 512 ))
    if [ -n "${CSD_KEYSET_FLASH_SLBA:-}" ] && [ "$idx" -eq 0 ]; then
      base_slba="$cursor"
    else
      base_slba=$(( cursor - keyset_sectors ))
    fi
    # Align to 4KB (8x512B) to keep mmap offsets sane.
    base_slba=$(( (base_slba / 8) * 8 ))
    if [ "$base_slba" -le 0 ]; then
      echo "[err] keyset base_slba invalid: $base_slba (dev_sectors=$dev_sectors keyset_sectors=$keyset_sectors)" >&2
      if [ "${#keyset_paths[@]}" -gt 1 ]; then
        echo "[err] keyset flash capacity too small for ${#keyset_paths[@]} variants; set CSD_KEYSET_FLASH_VARIANTS to limit." >&2
      fi
      exit 1
    fi
    if [ $((base_slba + keyset_sectors)) -ge "$dev_sectors" ]; then
      echo "[err] keyset does not fit: base_slba=$base_slba keyset_sectors=$keyset_sectors dev_sectors=$dev_sectors" >&2
      exit 1
    fi
    local keyset_abs
    keyset_abs="$(abs_path "$keyset_host")"
    KEYSET_FLASH_BASE_SLBA_BY_PATH["$keyset_abs"]="$base_slba"
    if [ -z "$min_base" ] || [ "$base_slba" -lt "$min_base" ]; then
      min_base="$base_slba"
    fi
    cursor="$base_slba"
    idx=$((idx + 1))
  done

  CSD_KEYSET_FLASH_BASE_SLBA="$min_base"

  step "1.5/6" "Provision keyset into nvmevirt flash + loopdev"
  CSD_KEYSET_FLASH_MAP_FILE="$(mktemp)"
  for keyset_host in "${keyset_paths[@]}"; do
    local keyset_abs
    keyset_abs="$(abs_path "$keyset_host")"
    local base_slba
    base_slba="${KEYSET_FLASH_BASE_SLBA_BY_PATH[$keyset_abs]:-}"
    if [ -z "$base_slba" ]; then
      echo "[err] missing keyset flash base_slba for $keyset_host" >&2
      exit 1
    fi
    keyset_flash_prepare_one "$keyset_host" "$base_slba"
    if [ -z "${KEYSET_FLASH_LOOPDEV_OUT:-}" ]; then
      echo "[err] failed to provision keyset loopdev for $keyset_host" >&2
      exit 1
    fi
    KEYSET_FLASH_LOOPDEV_BY_PATH["$keyset_abs"]="$KEYSET_FLASH_LOOPDEV_OUT"
    printf '%s|%s\n' "$keyset_abs" "$KEYSET_FLASH_LOOPDEV_OUT" >>"$CSD_KEYSET_FLASH_MAP_FILE"
  done

  local default_keyset_host="$KEYSET"
  if [ -n "${VARIANT_KEYSET0:-}" ]; then
    default_keyset_host="$VARIANT_KEYSET0"
  fi
  local default_keyset_abs
  default_keyset_abs="$(abs_path "$default_keyset_host")"
  if [ -n "${KEYSET_FLASH_LOOPDEV_BY_PATH[$default_keyset_abs]:-}" ]; then
    KEYSET="${KEYSET_FLASH_LOOPDEV_BY_PATH[$default_keyset_abs]}"
    CSD_KEYSET_LOOPDEV="$KEYSET"
    cfg "keyset(loopdev)" "$KEYSET"
    log "  [KEYSET_FLASH] keyset(loopdev)=$KEYSET"
    if [ "$CSD_KEEP_SESSION" = "1" ]; then
      echo "$KEYSET" >"$CSD_SESSION_KEYSET_LOOPDEV_FILE"
    fi
  fi

  if [ -n "$CSD_VARIANTS_JSON" ] && [ -f "$CSD_VARIANTS_JSON" ] && [ "${#VARIANT_GPU_SERVICES[@]}" -gt 0 ]; then
    if [ "$CSD_KEEP_SESSION" = "1" ]; then
      CSD_KEYSET_FLASH_VARIANTS_JSON="$CSD_SESSION_DIR/variants_keyset_flash.json"
    else
      CSD_KEYSET_FLASH_VARIANTS_JSON="$(mktemp /tmp/csd_variants_flash.XXXXXX.json)"
    fi
    python3 - "$CSD_VARIANTS_JSON" "$CSD_KEYSET_FLASH_VARIANTS_JSON" "$CSD_KEYSET_FLASH_MAP_FILE" <<'PY'
import json
import sys
from pathlib import Path

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
map_path = Path(sys.argv[3])

mapping = {}
for line in map_path.read_text().splitlines():
    if not line.strip():
        continue
    host, loopdev = line.split("|", 1)
    mapping[str(Path(host).expanduser().resolve())] = loopdev

obj = json.loads(src.read_text())
records = obj.get("variants", obj) if isinstance(obj, dict) else obj
if not isinstance(records, list):
    raise SystemExit(f"variants_json must be list or dict with 'variants': {src}")

updated = False
for rec in records:
    if not isinstance(rec, dict):
        continue
    host = rec.get("keyset", "")
    if not host:
        continue
    host_abs = str(Path(host).expanduser().resolve())
    loopdev = mapping.get(host_abs)
    if not loopdev:
        raise SystemExit(f"keyset flash map missing for {host_abs}")
    rec["keyset"] = loopdev
    updated = True

if not updated:
    raise SystemExit(f"no keyset entries updated for {src}")

dst.write_text(json.dumps(obj, indent=2))
PY
    CSD_VARIANTS_JSON="$CSD_KEYSET_FLASH_VARIANTS_JSON"
    cfg "csd_variants_json_flash" "$CSD_VARIANTS_JSON"
  fi
}

setup_data_flash_regions() {
  if [ "$CSD_TLWE_IN_FLASH" != "1" ] && [ "$CSD_GLWE_OUT_FLASH" != "1" ]; then
    return 0
  fi

  local dev_base
  dev_base="$(basename "$DEV")"
  local dev_sectors
  dev_sectors="$(cat "/sys/block/${dev_base}/size" 2>/dev/null || true)"
  if [ -z "$dev_sectors" ]; then
    echo "[err] failed to read /sys/block/${dev_base}/size for dev=$DEV" >&2
    exit 1
  fi

  local end_slba
  if [ -n "${CSD_KEYSET_FLASH_BASE_SLBA:-}" ]; then
    end_slba="$CSD_KEYSET_FLASH_BASE_SLBA"
  else
    local margin_sectors
    margin_sectors=$(( (CSD_DATA_FLASH_MARGIN_MB * 1024 * 1024) / 512 ))
    end_slba=$(( dev_sectors - margin_sectors ))
  fi
  end_slba=$(( (end_slba / 8) * 8 ))
  if [ "$end_slba" -le 0 ]; then
    echo "[err] data flash end_slba invalid: $end_slba (dev_sectors=$dev_sectors)" >&2
    exit 1
  fi

  local cursor
  cursor="$end_slba"

  if [ "$CSD_GLWE_OUT_FLASH" = "1" ]; then
    local glwe_slba
    if [ -n "${CSD_GLWE_FLASH_SLBA:-}" ]; then
      glwe_slba="$CSD_GLWE_FLASH_SLBA"
    else
      glwe_slba=$(( cursor - GLWE_FLASH_SECTORS ))
    fi
    glwe_slba=$(( (glwe_slba / 8) * 8 ))
    if [ "$glwe_slba" -le 0 ]; then
      echo "[err] GLWE flash slba invalid: $glwe_slba" >&2
      exit 1
    fi
    if [ $((glwe_slba + GLWE_FLASH_SECTORS)) -gt "$dev_sectors" ]; then
      echo "[err] GLWE flash region out of range: slba=$glwe_slba sectors=$GLWE_FLASH_SECTORS dev=$dev_sectors" >&2
      exit 1
    fi
    if [ -n "${CSD_KEYSET_FLASH_BASE_SLBA:-}" ] && \
       [ $((glwe_slba + GLWE_FLASH_SECTORS)) -gt "$CSD_KEYSET_FLASH_BASE_SLBA" ]; then
      echo "[err] GLWE flash region overlaps keyset: glwe_slba=$glwe_slba glwe_sectors=$GLWE_FLASH_SECTORS keyset_slba=$CSD_KEYSET_FLASH_BASE_SLBA" >&2
      exit 1
    fi
    CSD_GLWE_FLASH_BASE_SLBA="$glwe_slba"
    cursor="$glwe_slba"
    log "  [DATA_FLASH] glwe slba=$CSD_GLWE_FLASH_BASE_SLBA sectors=$GLWE_FLASH_SECTORS bytes=$GLWE_BYTES_EFF"
  fi

  if [ "$CSD_TLWE_IN_FLASH" = "1" ]; then
    local tlwe_slba
    if [ -n "${CSD_TLWE_FLASH_SLBA:-}" ]; then
      tlwe_slba="$CSD_TLWE_FLASH_SLBA"
    else
      tlwe_slba=$(( cursor - TLWE_FLASH_SECTORS ))
    fi
    tlwe_slba=$(( (tlwe_slba / 8) * 8 ))
    if [ "$tlwe_slba" -le 0 ]; then
      echo "[err] TLWE flash slba invalid: $tlwe_slba" >&2
      exit 1
    fi
    if [ $((tlwe_slba + TLWE_FLASH_SECTORS)) -gt "$dev_sectors" ]; then
      echo "[err] TLWE flash region out of range: slba=$tlwe_slba sectors=$TLWE_FLASH_SECTORS dev=$dev_sectors" >&2
      exit 1
    fi
    if [ -n "${CSD_KEYSET_FLASH_BASE_SLBA:-}" ] && \
       [ $((tlwe_slba + TLWE_FLASH_SECTORS)) -gt "$CSD_KEYSET_FLASH_BASE_SLBA" ]; then
      echo "[err] TLWE flash region overlaps keyset: tlwe_slba=$tlwe_slba tlwe_sectors=$TLWE_FLASH_SECTORS keyset_slba=$CSD_KEYSET_FLASH_BASE_SLBA" >&2
      exit 1
    fi
    if [ -n "${CSD_GLWE_FLASH_BASE_SLBA:-}" ] && [ $((tlwe_slba + TLWE_FLASH_SECTORS)) -gt "$CSD_GLWE_FLASH_BASE_SLBA" ]; then
      echo "[err] TLWE/GLWE flash regions overlap: tlwe_slba=$tlwe_slba tlwe_sectors=$TLWE_FLASH_SECTORS glwe_slba=$CSD_GLWE_FLASH_BASE_SLBA" >&2
      exit 1
    fi
    CSD_TLWE_FLASH_BASE_SLBA="$tlwe_slba"
    log "  [DATA_FLASH] tlwe slba=$CSD_TLWE_FLASH_BASE_SLBA sectors=$TLWE_FLASH_SECTORS bytes=$TLWE_STAGE_BYTES_EFF"
  fi
}

setup_keyset_flash
setup_data_flash_regions

if [ "$ENGINE" = "gpu" ]; then
  step "2/6" "Start gpu_runtime_service"
  multi_variant_gpu=0
  if [ "${#VARIANT_GPU_SERVICES[@]}" -gt 1 ]; then
    multi_variant_gpu=1
  fi

  if [ "$multi_variant_gpu" = "1" ]; then
    mkdir -p "$(dirname "$GPU_SERVICE_LOG")" >/dev/null 2>&1 || true
    service_idx=0
    for entry in "${VARIANT_GPU_SERVICES[@]}"; do
      IFS='|' read -r v_socket v_bin v_timeout v_keyset v_id v_name <<< "$entry"
      service_log="$GPU_SERVICE_LOG"
      if [ "$service_idx" -gt 0 ]; then
        service_log="${GPU_SERVICE_LOG%.log}_${service_idx}.log"
      fi
      sudo rm -f "$v_socket" >/dev/null 2>&1 || true
      sudo rm -f "$service_log" >/dev/null 2>&1 || true
      sudo pkill -9 -f "[g]pu_runtime_service.*${v_socket}" >/dev/null 2>&1 || true
      pkill -9 -f "[g]pu_runtime_service.*${v_socket}" >/dev/null 2>&1 || true

      if [ "$CSD_KEYSET_IN_FLASH" = "1" ]; then
        v_keyset_abs="$(abs_path "$v_keyset")"
        key_import="${KEYSET_FLASH_LOOPDEV_BY_PATH[$v_keyset_abs]:-}"
        if [ -z "$key_import" ]; then
          echo "[2/6][err] keyset loopdev missing for variant keyset: $v_keyset" >&2
          exit 1
        fi
      else
        key_import="$v_keyset"
      fi
      WOP_GPU_KEY_IMPORT="$key_import" \
      WOP_GPU_KEY_EXPORT="$key_import" \
      WOP_GPU_VARIANT_NAME="${v_name:-}" \
      WOP_GPU_VARIANT_ID="${v_id:-}" \
      WOP_GPU_FORCE_CPU_WOKS="$WOP_GPU_FORCE_CPU_WOKS_DEFAULT" \
      WOP_GPU_CPU_THREADS="${WOP_GPU_CPU_THREADS:-16}" \
      "$v_bin" "$v_socket" > "$service_log" 2>&1 &
      GPU_SERVICE_PIDS+=("$!")

      for _ in $(seq 1 60); do
        if [ -S "$v_socket" ]; then
          break
        fi
        sleep 1
      done
      if [ ! -S "$v_socket" ]; then
        echo "[2/6][err] gpu_runtime_service socket not ready: $v_socket" >&2
        tail -n 120 "$service_log" || true
        exit 1
      fi
      service_idx=$((service_idx + 1))
    done
  else
    if [ "$CSD_KEEP_SESSION" = "1" ]; then
      mkdir -p "$CSD_SESSION_DIR" >/dev/null 2>&1 || true
      if [ -f "$CSD_SESSION_GPU_LOG_FILE" ]; then
        session_gpu_log="$(cat "$CSD_SESSION_GPU_LOG_FILE" 2>/dev/null || true)"
        if [ -n "${session_gpu_log:-}" ]; then
          # Ensure per-invocation log path points to the session log (symlink) for downstream parsers.
          if [ "$GPU_SERVICE_LOG" != "$session_gpu_log" ]; then
            ln -sf "$session_gpu_log" "$GPU_SERVICE_LOG" >/dev/null 2>&1 || true
          fi
          GPU_SERVICE_LOG="$session_gpu_log"
        fi
      else
        echo "$GPU_SERVICE_LOG" >"$CSD_SESSION_GPU_LOG_FILE"
      fi
    fi

    mkdir -p "$(dirname "$GPU_SERVICE_LOG")" >/dev/null 2>&1 || true
    gpu_reuse=0
    force_gpu_restart=0
    if [ -n "${CSD_DEEPNN_SERVER_DIR:-}" ] || [ -n "${CSD_DEEPNN_EVAL_KEYS:-}" ] || \
       [ -n "${WOP_GPU_CONCRETE_RUNNER:-}" ] || [ -n "${WOP_GPU_CONCRETE_PYTHON:-}" ]; then
      # Concrete FunctionEval relies on env passed into gpu_runtime_service; do not reuse
      # an existing service that may have been started without these variables.
      force_gpu_restart=1
    fi
    if [ -n "${WOP_GPU_VARIANT_NAME:-}" ] || [ -n "${WOP_GPU_VARIANT_ID:-}" ]; then
      force_gpu_restart=1
    fi
    if [ "$CSD_KEEP_SESSION" = "1" ] && [ -S "$GPU_SOCKET" ]; then
      if pgrep -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1; then
        gpu_reuse=1
      fi
    fi
    if [ "$gpu_reuse" = "1" ] && [ "$force_gpu_restart" = "1" ]; then
      gpu_reuse=0
      log "  [SESSION] disable gpu_runtime_service reuse for env changes"
    fi
    if [ "$gpu_reuse" = "1" ]; then
      log "  [SESSION] reuse gpu_runtime_service: $GPU_SOCKET"
    else
      sudo rm -f "$GPU_SOCKET" >/dev/null 2>&1 || true
      sudo rm -f "$GPU_SERVICE_LOG" >/dev/null 2>&1 || true
      sudo pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
      pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true

      gpu_keyset_for_service="$KEYSET"
      if [ -n "${VARIANT_KEYSET0:-}" ]; then
        gpu_keyset_for_service="$VARIANT_KEYSET0"
      fi
      if [ "$CSD_KEYSET_IN_FLASH" = "1" ]; then
        export WOP_GPU_KEY_IMPORT="$KEYSET"
        export WOP_GPU_KEY_EXPORT="$KEYSET"
      else
        export WOP_GPU_KEY_IMPORT="${WOP_GPU_KEY_IMPORT:-$gpu_keyset_for_service}"
        export WOP_GPU_KEY_EXPORT="${WOP_GPU_KEY_EXPORT:-$gpu_keyset_for_service}"
      fi
      export WOP_GPU_VARIANT_NAME="${WOP_GPU_VARIANT_NAME:-}"
      export WOP_GPU_VARIANT_ID="${WOP_GPU_VARIANT_ID:-}"
      export WOP_GPU_FORCE_CPU_WOKS="$WOP_GPU_FORCE_CPU_WOKS_DEFAULT"
      export WOP_GPU_CPU_THREADS="${WOP_GPU_CPU_THREADS:-16}"

      "$GPU_SERVICE_BIN" "$GPU_SOCKET" > "$GPU_SERVICE_LOG" 2>&1 &
      GPU_SERVICE_PID=$!

      for _ in $(seq 1 60); do
        if [ -S "$GPU_SOCKET" ]; then
          break
        fi
        sleep 1
      done
      if [ ! -S "$GPU_SOCKET" ]; then
        echo "[2/6][err] gpu_runtime_service socket not ready: $GPU_SOCKET" >&2
        tail -n 120 "$GPU_SERVICE_LOG" || true
        exit 1
      fi
    fi
  fi
else
  step "2/6" "Skip gpu_runtime_service (ENGINE=$ENGINE)"
fi

step "3/6" "Start software backend (ENGINE=$ENGINE)"
mkdir -p "$(dirname "$BACKEND_LOG")" >/dev/null 2>&1 || true

BACKEND_SOCKET="/tmp/wop_host_ctrl.sock"
BACKEND_SERVICE_LOG="$BACKEND_LOG"
BACKEND_LOG_OFFSET=0
backend_reuse=0

# Always keep a per-invocation backend log (for downstream parsers/metrics).
rm -f "$BACKEND_LOG" >/dev/null 2>&1 || true
: >"$BACKEND_LOG"

if [ "$CSD_KEEP_SESSION" = "1" ] && [ "$CSD_KEEP_BACKEND" = "1" ]; then
  mkdir -p "$CSD_SESSION_DIR" >/dev/null 2>&1 || true
  BACKEND_SERVICE_LOG="$CSD_SESSION_BACKEND_SERVICE_LOG_FILE"
fi

BACKEND_ARGS=(
  --socket "$BACKEND_SOCKET"
  --keyset "$KEYSET"
  --keep-outputs
  --log-level INFO
)
if [ "$CSD_BACKEND_PREWARM" = "1" ]; then
  BACKEND_ARGS+=(--prewarm)
fi
if [ "$ENGINE" = "cpu" ]; then
  BACKEND_ARGS+=(--cpu-runner "$CPU_RUNNER")
elif [ "$ENGINE" = "gpu" ]; then
  # Even when ENGINE=gpu, backend may still need cpu_reference_runner for:
  # - step4_only split (GPU Step4 + backend PrivKS; fallback/compare may call cpu_reference_runner)
  # - debug compare / golden generation helpers
  if [ -n "${CPU_RUNNER:-}" ]; then
    BACKEND_ARGS+=(--cpu-runner "$CPU_RUNNER")
  fi
  BACKEND_ARGS+=(--engine gpu --gpu-socket "$GPU_SOCKET" --gpu-timeout "$GPU_TIMEOUT")
else
  echo "[3/6][err] ENGINE must be cpu|gpu (got: $ENGINE)" >&2
  exit 1
fi
if [ -n "$CSD_VARIANTS_JSON" ] && [ -f "$CSD_VARIANTS_JSON" ]; then
  BACKEND_ARGS+=(--variants-json "$CSD_VARIANTS_JSON")
fi
# Forward selected knobs to the backend even under sudo (sudo typically resets env).
BACKEND_ENV=()
if [ "$CSD_NO_FALLBACK" = "1" ]; then
  BACKEND_ENV+=(CSD_NO_FALLBACK=1)
fi
if [ -n "${CSD_PRIVKS_IMPL:-}" ]; then
  BACKEND_ENV+=(CSD_PRIVKS_IMPL="$CSD_PRIVKS_IMPL")
fi
if [ -n "$CSD_VARIANTS_JSON" ]; then
  BACKEND_ENV+=(CSD_VARIANTS_JSON="$CSD_VARIANTS_JSON")
fi
if [ -n "${CSD_FUNC_VARIANT_ID:-}" ]; then
  BACKEND_ENV+=(CSD_FUNC_VARIANT_ID="$CSD_FUNC_VARIANT_ID")
fi
if [ -n "${CSD_SOFTMAX_VARIANT_ID:-}" ]; then
  BACKEND_ENV+=(CSD_SOFTMAX_VARIANT_ID="$CSD_SOFTMAX_VARIANT_ID")
fi
if [ -n "${CSD_SOFTMAX_KSPBS_SPLIT:-}" ]; then
  BACKEND_ENV+=(CSD_SOFTMAX_KSPBS_SPLIT="$CSD_SOFTMAX_KSPBS_SPLIT")
fi
if [ -n "${CSD_SOFTMAX_KSPBS_SPLIT_ALL_STAGES:-}" ]; then
  BACKEND_ENV+=(CSD_SOFTMAX_KSPBS_SPLIT_ALL_STAGES="$CSD_SOFTMAX_KSPBS_SPLIT_ALL_STAGES")
fi
if [ -n "${CSD_DEEPNN_OFFLOAD_SOFTMAX_KSPBS_SPLIT:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_OFFLOAD_SOFTMAX_KSPBS_SPLIT="$CSD_DEEPNN_OFFLOAD_SOFTMAX_KSPBS_SPLIT")
fi
if [ -n "${CSD_PIPELINE_TRACE:-}" ]; then
  BACKEND_ENV+=(CSD_PIPELINE_TRACE="$CSD_PIPELINE_TRACE")
fi
if [ -n "${CSD_PIPELINE_TRACE_OUT:-}" ]; then
  BACKEND_ENV+=(CSD_PIPELINE_TRACE_OUT="$CSD_PIPELINE_TRACE_OUT")
fi
if [ -n "${WOP_GPU_KSPBS_SPLIT:-}" ]; then
  BACKEND_ENV+=(WOP_GPU_KSPBS_SPLIT="$WOP_GPU_KSPBS_SPLIT")
fi
if [ -n "${WOP_GPU_KSPBS_SPLIT_ALL_STAGES:-}" ]; then
  BACKEND_ENV+=(WOP_GPU_KSPBS_SPLIT_ALL_STAGES="$WOP_GPU_KSPBS_SPLIT_ALL_STAGES")
fi
if [ -n "${CSD_VARIANT_BY_FLAGS:-}" ]; then
  BACKEND_ENV+=(CSD_VARIANT_BY_FLAGS="$CSD_VARIANT_BY_FLAGS")
fi
if [ -n "${CSD_DEEPNN_SERVER_DIR:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_SERVER_DIR="$CSD_DEEPNN_SERVER_DIR")
fi
if [ -n "${CSD_DEEPNN_EVAL_KEYS:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_EVAL_KEYS="$CSD_DEEPNN_EVAL_KEYS")
fi
if [ -n "${CSD_DEEPNN_FUNC_NAME:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_FUNC_NAME="$CSD_DEEPNN_FUNC_NAME")
fi
if [ -n "${CSD_DEEPNN_FHE_EXECUTOR:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_FHE_EXECUTOR="$CSD_DEEPNN_FHE_EXECUTOR")
fi
if [ -n "${CSD_DEEPNN_FHE_ADAPTER:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_FHE_ADAPTER="$CSD_DEEPNN_FHE_ADAPTER")
fi
if [ -n "${WOP_GPU_FHE_ADAPTER:-}" ]; then
  BACKEND_ENV+=(WOP_GPU_FHE_ADAPTER="$WOP_GPU_FHE_ADAPTER")
fi
if [ -n "${CSD_DEEPNN_FHE_ADAPTER_PYTHON:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_FHE_ADAPTER_PYTHON="$CSD_DEEPNN_FHE_ADAPTER_PYTHON")
fi
if [ -n "${CSD_TLWE_STAGE_BYTES:-}" ]; then
  BACKEND_ENV+=(CSD_TLWE_STAGE_BYTES="$CSD_TLWE_STAGE_BYTES")
fi
if [ -n "${CSD_DEEPNN_REQUIRE_GPU:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_REQUIRE_GPU="$CSD_DEEPNN_REQUIRE_GPU")
fi
if [ -n "${CSD_DEEPNN_CONCRETE_DUMP_RAW:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_CONCRETE_DUMP_RAW="$CSD_DEEPNN_CONCRETE_DUMP_RAW")
fi
if [ -n "${CSD_DEEPNN_CONCRETE_DUMP_RAW:-}" ] \
  && [ -z "${CSD_DEEPNN_CONCRETE_DUMP_RAW_DIR:-}" ] \
  && [ -n "${OUT_DIR:-}" ]; then
  CSD_DEEPNN_CONCRETE_DUMP_RAW_DIR="$OUT_DIR"
fi
if [ -n "${CSD_DEEPNN_CONCRETE_DUMP_RAW_DIR:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_CONCRETE_DUMP_RAW_DIR="$CSD_DEEPNN_CONCRETE_DUMP_RAW_DIR")
fi
if [ -n "${CSD_DEEPNN_CONCRETE_HEADER_BYTES:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_CONCRETE_HEADER_BYTES="$CSD_DEEPNN_CONCRETE_HEADER_BYTES")
fi
if [ -n "${CSD_DEEPNN_CONCRETE_META:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_CONCRETE_META="$CSD_DEEPNN_CONCRETE_META")
fi
if [ -n "${CSD_DEEPNN_CONCRETE_META_OUT:-}" ]; then
  BACKEND_ENV+=(CSD_DEEPNN_CONCRETE_META_OUT="$CSD_DEEPNN_CONCRETE_META_OUT")
fi
	for v in \
	  CSD_FTL_EMU \
	  CSD_FTL_PROFILE \
	  CSD_FTL_PROFILE_NAME \
	  CSD_FTL_SECSZ \
	  CSD_FTL_SECS_PER_PG \
	  CSD_FTL_PGSZ \
	  CSD_FTL_PGS_PER_BLK \
	  CSD_FTL_FLASHPGS_PER_BLK \
	  CSD_FTL_BLKS_PER_PL \
	  CSD_FTL_PLS_PER_LUN \
	  CSD_FTL_LUNS_PER_CH \
	  CSD_FTL_NCHS \
	  CSD_FTL_PG_RD_LAT \
	  CSD_FTL_PG_4KB_RD_LAT \
	  CSD_FTL_PG_WR_LAT \
	  CSD_FTL_BLK_ER_LAT \
	  CSD_FTL_FW_RD_LAT \
	  CSD_FTL_FW_4KB_RD_LAT \
	  CSD_FTL_FW_WBUF_LAT0 \
	  CSD_FTL_FW_WBUF_LAT1 \
	  CSD_FTL_CHANNELS \
	  CSD_FTL_PAGE_WORDS \
	  CSD_FTL_FLASH_PAGE_WORDS \
	  CSD_FTL_FLASH_BLOCK_PAGES \
	  CSD_FTL_FLASH_BLOCKS_PER_PLANE \
	  CSD_FTL_FLASH_PLANES_PER_LUN \
	  CSD_FTL_FLASH_LUNS_PER_CH \
	  CSD_FTL_FLASH_READ_CYCLES \
	  CSD_FTL_FLASH_PROG_CYCLES \
	  CSD_FTL_FLASH_ERASE_CYCLES \
	  CSD_FTL_WINDOW_BYTES \
	  CSD_FTL_CYCLE_NS \
	  CSD_FTL_TLWE_BASE_CYCLES \
	  CSD_FTL_TLWE_MISS_PENALTY \
	  CSD_FTL_GLWE_BASE_CYCLES \
	  CSD_FTL_GLWE_MISS_PENALTY \
	  CSD_FTL_HIT_BONUS_CYCLES \
	  CSD_FTL_CONFLICT_CYCLES \
	  CSD_FTL_GC_THRESHOLD \
	  CSD_FTL_GC_HIGH_THRESHOLD \
	  CSD_FTL_WAF_TARGET \
	  CSD_FTL_DELAY \
	  CSD_FTL_DELAY_SCALE \
; do
  if [ -n "${!v:-}" ]; then
    BACKEND_ENV+=("$v=${!v}")
  fi
done

backend_cfg_lines=()
backend_cfg_lines+=("ENGINE=$ENGINE")
backend_cfg_lines+=("KEYSET=$KEYSET")
backend_cfg_lines+=("CSD_PIPELINE_TRACE=${CSD_PIPELINE_TRACE:-}")
backend_cfg_lines+=("CSD_PIPELINE_TRACE_OUT=${CSD_PIPELINE_TRACE_OUT:-}")
if [ -n "${CSD_BACKEND_PYTHON:-}" ]; then
  backend_cfg_lines+=("CSD_BACKEND_PYTHON=$CSD_BACKEND_PYTHON")
fi
if [ -n "$CSD_VARIANTS_JSON" ]; then
  backend_cfg_lines+=("CSD_VARIANTS_JSON=$CSD_VARIANTS_JSON")
fi
if [ "$ENGINE" = "cpu" ]; then
  backend_cfg_lines+=("CPU_RUNNER=$CPU_RUNNER")
else
  backend_cfg_lines+=("CPU_RUNNER=${CPU_RUNNER:-}")
  backend_cfg_lines+=("GPU_SOCKET=$GPU_SOCKET")
  backend_cfg_lines+=("GPU_TIMEOUT=$GPU_TIMEOUT")
fi
for v in CSD_PRIVKS_IMPL \
  CSD_BACKEND_PREWARM \
  CSD_FUNC_VARIANT_ID \
  CSD_VARIANT_BY_FLAGS \
  CSD_DEEPNN_SERVER_DIR \
  CSD_DEEPNN_EVAL_KEYS \
  CSD_DEEPNN_FUNC_NAME \
  CSD_TLWE_STAGE_BYTES \
  CSD_DEEPNN_REQUIRE_GPU \
  CSD_DEEPNN_CONCRETE_DUMP_RAW \
  CSD_DEEPNN_CONCRETE_DUMP_RAW_DIR \
  CSD_DEEPNN_CONCRETE_HEADER_BYTES \
  CSD_DEEPNN_CONCRETE_META \
  CSD_DEEPNN_CONCRETE_META_OUT \
  CSD_FTL_EMU \
  CSD_FTL_PROFILE \
  CSD_FTL_PROFILE_NAME \
  CSD_FTL_SECSZ \
  CSD_FTL_SECS_PER_PG \
  CSD_FTL_PGSZ \
  CSD_FTL_PGS_PER_BLK \
  CSD_FTL_FLASHPGS_PER_BLK \
  CSD_FTL_BLKS_PER_PL \
  CSD_FTL_PLS_PER_LUN \
  CSD_FTL_LUNS_PER_CH \
  CSD_FTL_NCHS \
  CSD_FTL_PG_RD_LAT \
  CSD_FTL_PG_4KB_RD_LAT \
  CSD_FTL_PG_WR_LAT \
  CSD_FTL_BLK_ER_LAT \
  CSD_FTL_FW_RD_LAT \
  CSD_FTL_FW_4KB_RD_LAT \
  CSD_FTL_FW_WBUF_LAT0 \
  CSD_FTL_FW_WBUF_LAT1 \
  CSD_FTL_CHANNELS \
  CSD_FTL_PAGE_WORDS \
  CSD_FTL_FLASH_PAGE_WORDS \
  CSD_FTL_FLASH_BLOCK_PAGES \
  CSD_FTL_FLASH_BLOCKS_PER_PLANE \
  CSD_FTL_FLASH_PLANES_PER_LUN \
  CSD_FTL_FLASH_LUNS_PER_CH \
  CSD_FTL_FLASH_READ_CYCLES \
  CSD_FTL_FLASH_PROG_CYCLES \
  CSD_FTL_FLASH_ERASE_CYCLES \
  CSD_FTL_WINDOW_BYTES \
  CSD_FTL_CYCLE_NS \
  CSD_FTL_TLWE_BASE_CYCLES \
  CSD_FTL_TLWE_MISS_PENALTY \
  CSD_FTL_GLWE_BASE_CYCLES \
  CSD_FTL_GLWE_MISS_PENALTY \
  CSD_FTL_HIT_BONUS_CYCLES \
  CSD_FTL_CONFLICT_CYCLES \
  CSD_FTL_GC_THRESHOLD \
  CSD_FTL_GC_HIGH_THRESHOLD \
  CSD_FTL_WAF_TARGET \
  CSD_FTL_DELAY \
  CSD_FTL_DELAY_SCALE \
; do
  if [ -n "${!v:-}" ]; then
    backend_cfg_lines+=("$v=${!v}")
  fi
done
backend_cfg="$(printf '%s\n' "${backend_cfg_lines[@]}")"

if [ "$CSD_KEEP_SESSION" = "1" ] && [ "$CSD_KEEP_BACKEND" = "1" ]; then
  saved_cfg="$(cat "$CSD_SESSION_BACKEND_CFG_FILE" 2>/dev/null || true)"
  if [ "$saved_cfg" = "$backend_cfg" ] && [ -S "$BACKEND_SOCKET" ]; then
    if pgrep -f "[c]sd_sw_backend.py.*--socket ${BACKEND_SOCKET}" >/dev/null 2>&1; then
      backend_reuse=1
    fi
  fi
fi

if [ "$backend_reuse" = "1" ]; then
  log "  [SESSION] reuse csd_sw_backend: $BACKEND_SOCKET"
else
  sudo pkill -f "[c]sd_sw_backend.py" >/dev/null 2>&1 || true
  pkill -f "[c]sd_sw_backend.py" >/dev/null 2>&1 || true
  sudo rm -f "$BACKEND_SOCKET" >/dev/null 2>&1 || true

  mkdir -p "$(dirname "$BACKEND_SERVICE_LOG")" >/dev/null 2>&1 || true
  rm -f "$BACKEND_SERVICE_LOG" >/dev/null 2>&1 || true
  : >"$BACKEND_SERVICE_LOG"

  BACKEND_PYTHON="${CSD_BACKEND_PYTHON:-python3}"
  sudo env "${BACKEND_ENV[@]}" "$BACKEND_PYTHON" "$SCRIPT_DIR/csd_sw_backend.py" "${BACKEND_ARGS[@]}" >"$BACKEND_SERVICE_LOG" 2>&1 &

  for _ in $(seq 1 10); do
    if [ -S "$BACKEND_SOCKET" ]; then
      break
    fi
    sleep 0.2
  done
  if [ ! -S "$BACKEND_SOCKET" ]; then
    echo "[3/6][err] backend socket not ready: $BACKEND_SOCKET" >&2
    tail -n 120 "$BACKEND_SERVICE_LOG" || true
    exit 1
  fi

  if [ "$CSD_KEEP_SESSION" = "1" ] && [ "$CSD_KEEP_BACKEND" = "1" ]; then
    printf '%s' "$backend_cfg" >"$CSD_SESSION_BACKEND_CFG_FILE" || true
  fi
fi

step "4/6" "Stage TLWE input"
if [ "$CSD_USE_PRP" = "1" ]; then
  log "  - staging=prp (skip /dev/mem, kernel stages from PRP1/2)"
else
  tlwe_stage_bytes="$TLWE_STAGE_BYTES_EFF"
  if [ -n "$MEMMAP_START_DEC" ]; then
    TLWE_STAGE_DEC=$((MEMMAP_START_DEC + 2 * 1024 * 1024))
  else
    TLWE_STAGE_DEC="$TLWE_STAGE_DEC_DEFAULT"
  fi

  if [ "$CSD_TLWE_IN_FLASH" = "1" ]; then
    if [ -z "${CSD_TLWE_FLASH_BASE_SLBA:-}" ]; then
      echo "[err] TLWE flash slba not computed (CSD_TLWE_IN_FLASH=1)" >&2
      exit 1
    fi
    tlwe_file_bytes="$(stat -c %s "$TLWE_FILE" 2>/dev/null || true)"
    if [ -z "$tlwe_file_bytes" ] || [ "$tlwe_file_bytes" -lt "$tlwe_stage_bytes" ]; then
      echo "[err] TLWE_FILE too short for staging: file_bytes=$tlwe_file_bytes need=$tlwe_stage_bytes file=$TLWE_FILE" >&2
      exit 1
    fi

    log "  [DATA_FLASH] program TLWE -> $DEV slba=$CSD_TLWE_FLASH_BASE_SLBA sectors=$TLWE_FLASH_SECTORS bytes=$tlwe_stage_bytes"
    sudo dd if="$TLWE_FILE" of="$DEV" bs=512 seek="$CSD_TLWE_FLASH_BASE_SLBA" count="$TLWE_FLASH_SECTORS" conv=sync status=none
    sudo sync

    tmp_tlwe="$(mktemp)"
    # Avoid `sudo dd ... of=/tmp/tmp.*` because some systems enable sticky-dir protections
    # that deny root from truncating user-owned files in /tmp.
    sudo dd if="$DEV" bs=512 skip="$CSD_TLWE_FLASH_BASE_SLBA" count="$TLWE_FLASH_SECTORS" status=none >"$tmp_tlwe"
    if ! cmp -n "$tlwe_stage_bytes" "$TLWE_FILE" "$tmp_tlwe"; then
      echo "[err] TLWE flash verify failed (dev=$DEV slba=$CSD_TLWE_FLASH_BASE_SLBA)" >&2
      rm -f "$tmp_tlwe" >/dev/null 2>&1 || true
      exit 1
    fi
    rm -f "$tmp_tlwe" >/dev/null 2>&1 || true

    log "  [DATA_FLASH] stage TLWE flash->/dev/mem addr=$TLWE_STAGE_DEC bytes=$tlwe_stage_bytes"
    sudo dd if="$DEV" of=/dev/mem bs=512 skip="$CSD_TLWE_FLASH_BASE_SLBA" seek=$((TLWE_STAGE_DEC / 512)) count="$TLWE_FLASH_SECTORS" status=none
  else
    log "  - staging=/dev/mem (bytes=$tlwe_stage_bytes)"
    sudo dd if="$TLWE_FILE" of=/dev/mem bs=1 seek="$TLWE_STAGE_DEC" count="$tlwe_stage_bytes" status=none
  fi
fi

step "5/6" "Send vendor opcode 0xC0"
MODE_VAL=${MODE:-1}
FLAGS_VAL=${FLAGS:-0}
EXTRA_VAL=${EXTRA_CYCLES:-0}
if [ -n "${CSD_TLWE_STAGE_BYTES:-}" ] && [ "$MODE_VAL" = "3" ] && [ $((FLAGS_VAL & 0x04)) -ne 0 ]; then
  if [ -z "${EXTRA_CYCLES:-}" ] || [ "${EXTRA_CYCLES:-0}" = "0" ]; then
    EXTRA_VAL="$CSD_TLWE_STAGE_BYTES"
  fi
fi

sync_backend_log() {
  if [ -z "${BACKEND_SERVICE_LOG:-}" ] || [ -z "${BACKEND_LOG_OFFSET:-}" ]; then
    return 0
  fi
  if [ "$BACKEND_SERVICE_LOG" = "$BACKEND_LOG" ]; then
    return 0
  fi
  backend_log_delta "$BACKEND_SERVICE_LOG" "$BACKEND_LOG_OFFSET" >"$BACKEND_LOG" 2>/dev/null || true
}

# Backward-compatible wrapper: env knob -> descriptor flags (mode=0 only).
# VP split flag is carried by descriptor.flags; backend triggers off the flag, not env.
if [ "$MODE_VAL" = "0" ] && [ -n "${CSD_VP_KS_ON_BACKEND:-}" ] && [ "$CSD_VP_KS_ON_BACKEND" != "0" ] && [ "$CSD_VP_KS_ON_BACKEND" != "false" ] && [ "$CSD_VP_KS_ON_BACKEND" != "False" ]; then
  FLAGS_VAL=$((FLAGS_VAL | 0x08))
fi

CSD_PRP_IN=0
if [ "$CSD_USE_PRP" = "1" ]; then
  CSD_PRP_IN=1
fi

# If BACKEND_SERVICE_LOG is shared across multiple invocations (CSD_KEEP_BACKEND=1),
# only scan the newly appended portion to avoid matching previous completions.
BACKEND_LOG_OFFSET="$(stat -c %s "$BACKEND_SERVICE_LOG" 2>/dev/null || echo 0)"

TLWE_WORDS=$TLWE_WORDS GLWE_WORDS=$GLWE_WORDS MODE=$MODE_VAL FLAGS=$FLAGS_VAL EXTRA_CYCLES=$EXTRA_VAL \
  TLWE_FILE="$TLWE_FILE" CSD_PRP_IN="$CSD_PRP_IN" GPU_SHARED_ADDR="$GPU_SHARED_ADDR" BACKEND=none \
  "$SCRIPT_DIR/csd_vendor_test.sh" "$DEV" 2>&1 | sed -u 's/^/  | /'

echo "[wait] Waiting for backend completion (up to ${BACKEND_WAIT_SEC}s) ..."
deadline=$((SECONDS + BACKEND_WAIT_SEC))
while [ $SECONDS -lt $deadline ]; do
  backend_delta="$(backend_log_delta "$BACKEND_SERVICE_LOG" "$BACKEND_LOG_OFFSET")"
  if grep -q "engine=${ENGINE} " <<<"$backend_delta" 2>/dev/null; then
    break
  fi
  if grep -qE "doorbell cmd_id=.* failed:" <<<"$backend_delta" 2>/dev/null; then
    echo "[err] backend reported failure" >&2
    sync_backend_log
    print_backend_excerpt "$BACKEND_LOG"
    exit 1
  fi
  sleep 1
done
backend_delta="$(backend_log_delta "$BACKEND_SERVICE_LOG" "$BACKEND_LOG_OFFSET")"
if ! grep -q "engine=${ENGINE} " <<<"$backend_delta" 2>/dev/null; then
  echo "[err] backend did not report completion within ${BACKEND_WAIT_SEC}s" >&2
  sync_backend_log
  print_backend_excerpt "$BACKEND_LOG"
  exit 1
fi

sync_backend_log

step "6/6" "Read GLWE from memmap bounce"
mkdir -p "$(dirname "$OUT_GLWE")" >/dev/null 2>&1 || true
GLWE_ADDR_HEX="$(grep -oE "glwe_addr=0x[0-9a-fA-F]+" "$BACKEND_LOG" | tail -n 1 | cut -d= -f2 || true)"
if [ -n "$GLWE_ADDR_HEX" ]; then
  sudo dd if=/dev/mem of="$OUT_GLWE" bs=1 skip=$((GLWE_ADDR_HEX)) count=$((GLWE_WORDS*8)) status=none
else
  sudo dd if=/dev/mem of="$OUT_GLWE" bs=1 skip=$((BOUNCE_BASE_HEX)) count=$((GLWE_WORDS*8)) status=none
fi

if [ "$CSD_GLWE_OUT_FLASH" = "1" ]; then
  if [ -z "${CSD_GLWE_FLASH_BASE_SLBA:-}" ]; then
    echo "[err] GLWE flash slba not computed (CSD_GLWE_OUT_FLASH=1)" >&2
    exit 1
  fi
  log "  [DATA_FLASH] write GLWE -> $DEV slba=$CSD_GLWE_FLASH_BASE_SLBA sectors=$GLWE_FLASH_SECTORS bytes=$GLWE_BYTES_EFF"
  sudo dd if="$OUT_GLWE" of="$DEV" bs=512 seek="$CSD_GLWE_FLASH_BASE_SLBA" count="$GLWE_FLASH_SECTORS" conv=sync status=none
  sudo sync

  tmp_glwe="$(mktemp)"
  # Avoid `sudo dd ... of=/tmp/tmp.*` because some systems enable sticky-dir protections
  # that deny root from truncating user-owned files in /tmp.
  sudo dd if="$DEV" bs=512 skip="$CSD_GLWE_FLASH_BASE_SLBA" count="$GLWE_FLASH_SECTORS" status=none >"$tmp_glwe"
  if ! cmp -n "$GLWE_BYTES_EFF" "$OUT_GLWE" "$tmp_glwe"; then
    echo "[err] GLWE flash verify failed (dev=$DEV slba=$CSD_GLWE_FLASH_BASE_SLBA)" >&2
    rm -f "$tmp_glwe" >/dev/null 2>&1 || true
    exit 1
  fi
  rm -f "$tmp_glwe" >/dev/null 2>&1 || true
fi

if [ -n "$GOLDEN" ]; then
  if cmp -s "$OUT_GLWE" "$GOLDEN"; then
    echo "[6/6] GLWE matches golden: $GOLDEN"
  else
    echo "[6/6] GLWE mismatch vs $GOLDEN" >&2
    exit 2
  fi
else
  echo "[6/6] Skip golden compare (GOLDEN not set)"
fi

echo "[check] dmesg since script start (Oops/timeout filter)"
if [ -n "${DMESG_BASELINE_LINES:-}" ]; then
  if [ -n "${DMESG_OUT:-}" ]; then
    DMESG_NEW_FILE="$DMESG_OUT"
  else
    DMESG_NEW_FILE="$(mktemp /tmp/csd_dmesg_new.XXXXXX)"
  fi
  DMESG_DELTA_METHOD=""
  DMESG_DELTA_EMPTY=0
  if [ -n "${DMESG_BASELINE_TIME:-}" ] && sudo dmesg -T --since "$DMESG_BASELINE_TIME" >/dev/null 2>&1; then
    sudo dmesg -T --since "$DMESG_BASELINE_TIME" > "$DMESG_NEW_FILE" || true
    DMESG_DELTA_METHOD="since"
  elif [ -n "${DMESG_BASELINE_LINES:-}" ] && [ "$DMESG_BASELINE_LINES" != "0" ]; then
    DMESG_START_LINE=$((DMESG_BASELINE_LINES + 1))
    sudo dmesg -T | tail -n +"$DMESG_START_LINE" > "$DMESG_NEW_FILE" || true
    DMESG_DELTA_METHOD="lines"
  else
    # Baseline not captured (or intentionally skipped) and --since is unavailable.
    # Fall back to tail, but mark it as "untrusted delta" to avoid false failures.
    DMESG_DELTA_EMPTY=1
    sudo dmesg -T | tail -n 400 > "$DMESG_NEW_FILE" || true
    DMESG_DELTA_METHOD="tail"
  fi
  if [ ! -s "$DMESG_NEW_FILE" ]; then
    DMESG_DELTA_EMPTY=1
    echo "[check][warn] dmesg delta capture empty (method=$DMESG_DELTA_METHOD baseline_lines=$DMESG_BASELINE_LINES); fallback to tail" >&2
    sudo dmesg -T | tail -n 400 > "$DMESG_NEW_FILE" || true
    DMESG_DELTA_METHOD="tail"
  fi

  if command -v rg >/dev/null 2>&1; then
    rg -n "nvmev|NVMeVirt|CSD host_ctrl|Oops|timeout" "$DMESG_NEW_FILE" | tail -n 120 || true
  else
    grep -nE "nvmev|NVMeVirt|CSD host_ctrl|Oops|timeout" "$DMESG_NEW_FILE" | tail -n 120 || true
  fi

if [ "$DMESG_STRICT" = "1" ]; then
    # Avoid false positives from unrelated kernel logs that embed user command lines
    # (e.g., "tool_exit_timeout"), by matching "Oops"/"timeout" as standalone tokens.
    OOPS_TIMEOUT_PAT='(^|[^[:alnum:]_])(Oops|timeout)([^[:alnum:]_]|$)'
    if grep -qiE "$OOPS_TIMEOUT_PAT" "$DMESG_NEW_FILE"; then
      if [ "${DMESG_DELTA_EMPTY:-0}" = "1" ]; then
        echo "[check][warn] dmesg tail contains Oops/timeout, but delta capture failed; continue" >&2
      else
        echo "[check][err] New dmesg contains Oops/timeout (DMESG_STRICT=1)" >&2
        exit 3
      fi
    fi
    if [ "$CSD_USE_PRP" = "1" ]; then
      if ! grep -q "staged TLWE to memmap" "$DMESG_NEW_FILE"; then
        if [ "${DMESG_DELTA_EMPTY:-0}" = "1" ]; then
          echo "[check][warn] CSD_USE_PRP=1 but cannot prove TLWE staging from dmesg delta (delta empty); continue" >&2
        elif ! grep -qE "NVMeVirt|nvmev|CSD host_ctrl" "$DMESG_NEW_FILE"; then
          echo "[check][warn] CSD_USE_PRP=1 but dmesg delta has no NVMeVirt/CSD logs; cannot prove staging; continue" >&2
        else
          echo "[check][err] CSD_USE_PRP=1 but dmesg missing TLWE staging evidence" >&2
          echo "             Expect: 'CSD host_ctrl: staged TLWE to memmap ...'" >&2
          exit 4
        fi
      fi
    fi
    echo "[check] dmesg OK: no new Oops/timeout"
  fi
else
  echo "[check][warn] cannot read dmesg baseline; fallback to tail" >&2
  if command -v rg >/dev/null 2>&1; then
    sudo dmesg -T | tail -n 400 | rg -n "nvmev|NVMeVirt|CSD host_ctrl|Oops|timeout" | tail -n 120 || true
  else
    sudo dmesg -T | tail -n 400 | grep -nE "nvmev|NVMeVirt|CSD host_ctrl|Oops|timeout" | tail -n 120 || true
  fi
fi

echo "Done. GLWE saved to $OUT_GLWE"
