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

DEV=${DEV:-/dev/nvme2n1}
NSID=${NSID:-1}
TLWE_WORDS=${TLWE_WORDS:-513}
GLWE_WORDS=${GLWE_WORDS:-2049}
TLWE_FILE=${TLWE_FILE:-}
OUT_GLWE=${OUT_GLWE:-/tmp/csd_glwe_out.bin}
GOLDEN=${GOLDEN:-}
ENGINE=${ENGINE:-cpu}  # cpu|gpu
KO_PARAMS=${KO_PARAMS:-"memmap_start=128G memmap_size=16G cpus=7,8 host_ctrl_socket_path=/tmp/wop_host_ctrl.sock"}
KEYSET=${KEYSET:-$HPU_FPGA_FIN_ROOT/tmp_assets/wop_keyset.bin}
BACKEND_WAIT_SEC=${BACKEND_WAIT_SEC:-300}
CSD_USE_PRP=${CSD_USE_PRP:-0} # 1: send TLWE via PRP buffer (skip /dev/mem staging)
TLWE_STAGE_BYTES=${TLWE_STAGE_BYTES:-} # optional: stage extra tail bytes beyond TLWE_WORDS*8
GPU_SHARED_ADDR=${GPU_SHARED_ADDR:-0}  # cdw13/cdw14 passthrough (backend-only params)

# Optional: place keyset on nvmevirt "flash" (namespace LBA space) and pass it via a loop device.
# This is closer to the OpenSSD model (key data lives on flash; firmware loads from flash).
CSD_KEYSET_IN_FLASH=${CSD_KEYSET_IN_FLASH:-0}
CSD_KEYSET_FLASH_SLBA=${CSD_KEYSET_FLASH_SLBA:-}           # optional fixed slba (512B sectors)
CSD_KEYSET_FLASH_MARGIN_MB=${CSD_KEYSET_FLASH_MARGIN_MB:-64} # default guard band at end of dev
CSD_KEYSET_LOOPDEV=""
# For internal bookkeeping / downstream flash data placement.
CSD_KEYSET_FLASH_BASE_SLBA=""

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

CPU_RUNNER="${CPU_RUNNER:-}"
if [ -z "$CPU_RUNNER" ]; then
  if [ -x "$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build-clean/cpu_reference_runner" ]; then
    CPU_RUNNER="$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build-clean/cpu_reference_runner"
  elif [ -x "$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build/cpu_reference_runner" ]; then
    CPU_RUNNER="$HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service/build/cpu_reference_runner"
  fi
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

# Session state files (only when CSD_KEEP_SESSION=1).
DEV_BASE="$(basename "$DEV")"
GPU_SOCKET_BASE="$(basename "$GPU_SOCKET")"
CSD_SESSION_DIR="${CSD_SESSION_DIR:-/tmp/csd_nvmevirt_session_${DEV_BASE}_${GPU_SOCKET_BASE}}"
CSD_SESSION_KEYSET_LOOPDEV_FILE="${CSD_SESSION_KEYSET_LOOPDEV_FILE:-$CSD_SESSION_DIR/keyset_loopdev}"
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
  CSD_SESSION_GPU_LOG_FILE="$CSD_SESSION_DIR/gpu_service_log"
  CSD_SESSION_BACKEND_CFG_FILE="$CSD_SESSION_DIR/backend_cfg"
  CSD_SESSION_BACKEND_SERVICE_LOG_FILE="$CSD_SESSION_DIR/backend_service.log"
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

if [ "$ENGINE" = "gpu" ] && [ ! -x "${GPU_SERVICE_BIN:-}" ]; then
  echo "[err] gpu_runtime_service binary not found/executable: ${GPU_SERVICE_BIN:-<empty>}" >&2
  echo "      Fix: build it under $HPU_FPGA_FIN_ROOT/sw/gpu_runtime_service, or set GPU_SERVICE_BIN=..." >&2
  exit 1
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
    if [ -n "${GPU_SERVICE_PID:-}" ]; then
      kill "$GPU_SERVICE_PID" >/dev/null 2>&1 || true
      sleep 0.2
      kill -9 "$GPU_SERVICE_PID" >/dev/null 2>&1 || true
    fi
    # Be brutal: lingering gpu_runtime_service instances will accumulate VRAM and eventually OOM.
    sudo pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
    pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
    if [ -n "${CSD_KEYSET_LOOPDEV:-}" ]; then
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
if [ -n "$GOLDEN" ]; then
  cfg "golden" "$GOLDEN"
fi
cfg "csd_use_prp" "$CSD_USE_PRP"
cfg "csd_keyset_in_flash" "$CSD_KEYSET_IN_FLASH"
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

setup_keyset_flash() {
  if [ "$CSD_KEYSET_IN_FLASH" != "1" ]; then
    return 0
  fi
  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    mkdir -p "$CSD_SESSION_DIR" >/dev/null 2>&1 || true
  fi
  if [ ! -f "$KEYSET" ]; then
    echo "[err] CSD_KEYSET_IN_FLASH=1 requires host keyset file (KEYSET): $KEYSET" >&2
    exit 1
  fi

  local keyset_host="$KEYSET"
  local keyset_bytes
  keyset_bytes="$(stat -c %s "$keyset_host" 2>/dev/null || true)"
  if [ -z "$keyset_bytes" ]; then
    echo "[err] failed to stat keyset file: $keyset_host" >&2
    exit 1
  fi

  local dev_base
  dev_base="$(basename "$DEV")"
  local dev_sectors
  dev_sectors="$(cat "/sys/block/${dev_base}/size" 2>/dev/null || true)"
  if [ -z "$dev_sectors" ]; then
    echo "[err] failed to read /sys/block/${dev_base}/size for dev=$DEV" >&2
    exit 1
  fi

  local keyset_sectors
  keyset_sectors=$(( (keyset_bytes + 511) / 512 ))
  local margin_sectors
  margin_sectors=$(( (CSD_KEYSET_FLASH_MARGIN_MB * 1024 * 1024) / 512 ))

  local base_slba
  if [ -n "${CSD_KEYSET_FLASH_SLBA:-}" ]; then
    base_slba="$CSD_KEYSET_FLASH_SLBA"
  else
    base_slba=$(( dev_sectors - keyset_sectors - margin_sectors ))
  fi
  # Align to 4KB (8x512B) to keep mmap offsets sane.
  base_slba=$(( (base_slba / 8) * 8 ))
  if [ "$base_slba" -le 0 ]; then
    echo "[err] keyset base_slba invalid: $base_slba (dev_sectors=$dev_sectors keyset_sectors=$keyset_sectors)" >&2
    exit 1
  fi
  if [ $((base_slba + keyset_sectors)) -ge "$dev_sectors" ]; then
    echo "[err] keyset does not fit: base_slba=$base_slba keyset_sectors=$keyset_sectors dev_sectors=$dev_sectors" >&2
    exit 1
  fi

  CSD_KEYSET_FLASH_BASE_SLBA="$base_slba"

  step "1.5/6" "Provision keyset into nvmevirt flash + loopdev"
  log "  [KEYSET_FLASH] host=$keyset_host bytes=$keyset_bytes"
  log "  [KEYSET_FLASH] dev=$DEV slba=$base_slba margin_mb=$CSD_KEYSET_FLASH_MARGIN_MB"

  # Align up to 512B: losetup will otherwise truncate the tail and warn.
  local keyset_bytes_aligned
  keyset_bytes_aligned=$(( ((keyset_bytes + 511) / 512) * 512 ))

  local base_blk
  base_blk=$((base_slba / 8))
  local mid_blk
  mid_blk=$(( (keyset_bytes / 2) / 4096 ))
  local tail_blk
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

  if [ "$CSD_KEEP_SESSION" = "1" ] && [ -f "$CSD_SESSION_KEYSET_LOOPDEV_FILE" ]; then
    local saved_loop
    saved_loop="$(cat "$CSD_SESSION_KEYSET_LOOPDEV_FILE" 2>/dev/null || true)"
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
          CSD_KEYSET_LOOPDEV="$saved_loop"
          log "  [SESSION] reuse keyset loopdev: $CSD_KEYSET_LOOPDEV"
          sudo chown "$(id -u):$(id -g)" "$CSD_KEYSET_LOOPDEV" >/dev/null 2>&1 || true
          sudo chmod 0644 "$CSD_KEYSET_LOOPDEV" >/dev/null 2>&1 || true
          KEYSET="$CSD_KEYSET_LOOPDEV"
          cfg "keyset(loopdev)" "$KEYSET"
          log "  [KEYSET_FLASH] keyset(loopdev)=$KEYSET"
          return 0
        fi
      fi
    fi
  fi

  CSD_KEYSET_LOOPDEV="$(sudo losetup --find --show --offset $((base_slba * 512)) --sizelimit "$keyset_bytes_aligned" "$DEV")"
  if [ -z "${CSD_KEYSET_LOOPDEV:-}" ]; then
    echo "[err] failed to create loop device for keyset flash view" >&2
    exit 1
  fi
  log "  [KEYSET_FLASH] loopdev=$CSD_KEYSET_LOOPDEV"
  # Allow the current user-mode gpu_runtime_service to read the loopdev.
  sudo chown "$(id -u):$(id -g)" "$CSD_KEYSET_LOOPDEV" >/dev/null 2>&1 || true
  sudo chmod 0644 "$CSD_KEYSET_LOOPDEV" >/dev/null 2>&1 || true
  KEYSET="$CSD_KEYSET_LOOPDEV"
  # Quick sanity: loopdev must expose the same header as the host keyset file.
  local tmp_loop_hdr
  local tmp_host_hdr2
  tmp_loop_hdr="$(mktemp)"
  tmp_host_hdr2="$(mktemp)"
  dd if="$keyset_host" of="$tmp_host_hdr2" bs=4096 count=1 status=none
  # Use direct I/O to avoid page-cache artifacts (loop devices are still block devices).
  # Fall back to buffered reads if O_DIRECT is unsupported on this system.
  sudo dd if="$KEYSET" bs=4096 count=1 status=none iflag=direct >"$tmp_loop_hdr" || \
    sudo dd if="$KEYSET" bs=4096 count=1 status=none >"$tmp_loop_hdr"
  if ! cmp -s "$tmp_host_hdr2" "$tmp_loop_hdr"; then
    echo "[err] keyset loopdev header mismatch (host vs $KEYSET)" >&2
    rm -f "$tmp_loop_hdr" "$tmp_host_hdr2" >/dev/null 2>&1 || true
    exit 1
  fi
  rm -f "$tmp_loop_hdr" "$tmp_host_hdr2" >/dev/null 2>&1 || true
  cfg "keyset(loopdev)" "$KEYSET"
  log "  [KEYSET_FLASH] keyset(loopdev)=$KEYSET"
  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    echo "$KEYSET" >"$CSD_SESSION_KEYSET_LOOPDEV_FILE"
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
  if [ "$CSD_KEEP_SESSION" = "1" ] && [ -S "$GPU_SOCKET" ]; then
    if pgrep -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1; then
      gpu_reuse=1
    fi
  fi
  if [ "$gpu_reuse" = "1" ]; then
    log "  [SESSION] reuse gpu_runtime_service: $GPU_SOCKET"
  else
    sudo rm -f "$GPU_SOCKET" >/dev/null 2>&1 || true
    sudo rm -f "$GPU_SERVICE_LOG" >/dev/null 2>&1 || true
    sudo pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
    pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true

    if [ "$CSD_KEYSET_IN_FLASH" = "1" ]; then
      export WOP_GPU_KEY_IMPORT="$KEYSET"
      export WOP_GPU_KEY_EXPORT="$KEYSET"
    else
      export WOP_GPU_KEY_IMPORT="${WOP_GPU_KEY_IMPORT:-$KEYSET}"
      export WOP_GPU_KEY_EXPORT="${WOP_GPU_KEY_EXPORT:-$KEYSET}"
    fi
    export WOP_GPU_FORCE_CPU_WOKS="${WOP_GPU_FORCE_CPU_WOKS:-1}"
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
# Forward selected knobs to the backend even under sudo (sudo typically resets env).
BACKEND_ENV=()
if [ -n "${CSD_PRIVKS_IMPL:-}" ]; then
  BACKEND_ENV+=(CSD_PRIVKS_IMPL="$CSD_PRIVKS_IMPL")
fi
	for v in \
	  CSD_FTL_EMU \
	  CSD_FTL_PROFILE \
	  CSD_FTL_PROFILE_NAME \
	  CSD_FTL_CHANNELS \
	  CSD_FTL_PAGE_WORDS \
  CSD_FTL_WINDOW_BYTES \
  CSD_FTL_CYCLE_NS \
  CSD_FTL_TLWE_BASE_CYCLES \
  CSD_FTL_TLWE_MISS_PENALTY \
  CSD_FTL_GLWE_BASE_CYCLES \
  CSD_FTL_GLWE_MISS_PENALTY \
  CSD_FTL_HIT_BONUS_CYCLES \
  CSD_FTL_CONFLICT_CYCLES \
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
if [ "$ENGINE" = "cpu" ]; then
  backend_cfg_lines+=("CPU_RUNNER=$CPU_RUNNER")
else
  backend_cfg_lines+=("CPU_RUNNER=${CPU_RUNNER:-}")
  backend_cfg_lines+=("GPU_SOCKET=$GPU_SOCKET")
  backend_cfg_lines+=("GPU_TIMEOUT=$GPU_TIMEOUT")
fi
for v in CSD_PRIVKS_IMPL \
  CSD_FTL_EMU \
  CSD_FTL_PROFILE \
  CSD_FTL_PROFILE_NAME \
  CSD_FTL_CHANNELS \
  CSD_FTL_PAGE_WORDS \
  CSD_FTL_WINDOW_BYTES \
  CSD_FTL_CYCLE_NS \
  CSD_FTL_TLWE_BASE_CYCLES \
  CSD_FTL_TLWE_MISS_PENALTY \
  CSD_FTL_GLWE_BASE_CYCLES \
  CSD_FTL_GLWE_MISS_PENALTY \
  CSD_FTL_HIT_BONUS_CYCLES \
  CSD_FTL_CONFLICT_CYCLES \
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

  sudo env "${BACKEND_ENV[@]}" python3 "$SCRIPT_DIR/csd_sw_backend.py" "${BACKEND_ARGS[@]}" >"$BACKEND_SERVICE_LOG" 2>&1 &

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
