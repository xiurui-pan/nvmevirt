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
BOUNCE_BASE_HEX=${BOUNCE_BASE_HEX:-0x2000100000} # fallback: memmap_start + 1MB slot0
SKIP_RELOAD=${SKIP_RELOAD:-0}
BACKEND_LOG=${BACKEND_LOG:-/tmp/csd_sw_backend.log}
DMESG_STRICT=${DMESG_STRICT:-1} # 1: fail on new Oops/timeout
DMESG_BASELINE_LINES=""
DMESG_NEW_FILE=""

SYSFS_BASE=/sys/module/nvmev/parameters
TLWE_STAGE_DEC_DEFAULT=$((MEMMAP_START_HEX + 2 * 1024 * 1024))
MEMMAP_START_DEC=""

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

cleanup() {
  # NOTE: use "[c]md" regex trick to avoid pkill matching/killing itself (bash would print "Killed ...").
  sudo pkill -f "[c]sd_sw_backend.py" >/dev/null 2>&1 || true
  pkill -f "[c]sd_sw_backend.py" >/dev/null 2>&1 || true
  if [ -n "${GPU_SERVICE_PID:-}" ]; then
    kill "$GPU_SERVICE_PID" >/dev/null 2>&1 || true
    sleep 0.2
    kill -9 "$GPU_SERVICE_PID" >/dev/null 2>&1 || true
  fi
  # Be brutal: lingering gpu_runtime_service instances will accumulate VRAM and eventually OOM.
  sudo pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
  pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
  if [ -n "${DMESG_NEW_FILE:-}" ] && [ -f "$DMESG_NEW_FILE" ]; then
    rm -f "$DMESG_NEW_FILE" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "[cfg] dev=$DEV engine=$ENGINE mode=${MODE:-<inherit>} tlwe_words=$TLWE_WORDS glwe_words=$GLWE_WORDS"
echo "[cfg] HPU_FPGA_FIN_ROOT=$HPU_FPGA_FIN_ROOT"
echo "[cfg] keyset=$KEYSET"
echo "[cfg] backend_log=$BACKEND_LOG"
if [ "$ENGINE" = "gpu" ]; then
  echo "[cfg] gpu_service_bin=$GPU_SERVICE_BIN gpu_socket=$GPU_SOCKET gpu_timeout=$GPU_TIMEOUT"
  echo "[cfg] gpu_service_log=$GPU_SERVICE_LOG"
else
  echo "[cfg] cpu_runner=$CPU_RUNNER"
fi
echo "[cfg] tlwe_file=$TLWE_FILE"
if [ -n "$GOLDEN" ]; then
  echo "[cfg] golden=$GOLDEN"
fi
echo "[cfg] csd_use_prp=$CSD_USE_PRP"
if [ -n "$GOLDEN" ] && [ "$KEYSET" -nt "$GOLDEN" ]; then
  echo "[warn] keyset is newer than golden; regenerate golden with cpu_reference_runner (same threads) to avoid mismatch" >&2
fi

if sudo dmesg >/dev/null 2>&1; then
  DMESG_BASELINE_LINES="$(sudo dmesg | wc -l | tr -d ' ' || true)"
fi

echo "[1/6] Reload nvmev.ko"
if [ "$SKIP_RELOAD" = "1" ]; then
  echo "[1/6] SKIP_RELOAD=1, keep existing nvmev.ko"
else
  sudo rmmod nvmev >/dev/null 2>&1 || true
  sudo insmod "$KO_PATH" $KO_PARAMS
fi

MEMMAP_START_DEC=""
if [ -r "$SYSFS_BASE/memmap_start" ]; then
  MEMMAP_START_DEC="$(cat "$SYSFS_BASE/memmap_start" 2>/dev/null || true)"
fi

if [ "$ENGINE" = "gpu" ]; then
  echo "[2/6] Start gpu_runtime_service (socket: $GPU_SOCKET)"
  sudo rm -f "$GPU_SOCKET" >/dev/null 2>&1 || true
  sudo rm -f "$GPU_SERVICE_LOG" >/dev/null 2>&1 || true
  sudo pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true
  pkill -9 -f "[g]pu_runtime_service.*${GPU_SOCKET}" >/dev/null 2>&1 || true

  export WOP_GPU_KEY_IMPORT="${WOP_GPU_KEY_IMPORT:-$KEYSET}"
  export WOP_GPU_KEY_EXPORT="${WOP_GPU_KEY_EXPORT:-$KEYSET}"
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
else
  echo "[2/6] Skip gpu_runtime_service (ENGINE=$ENGINE)"
fi

echo "[3/6] Start software backend (ENGINE=$ENGINE)"
sudo pkill -f "[c]sd_sw_backend.py" >/dev/null 2>&1 || true
sudo rm -f /tmp/wop_host_ctrl.sock >/dev/null 2>&1 || true
sudo rm -f "$BACKEND_LOG" >/dev/null 2>&1 || true
: > "$BACKEND_LOG"
BACKEND_ARGS=(
  --socket /tmp/wop_host_ctrl.sock
  --keyset "$KEYSET"
  --keep-outputs
  --log-level INFO
)
if [ "$ENGINE" = "cpu" ]; then
  BACKEND_ARGS+=(--cpu-runner "$CPU_RUNNER")
elif [ "$ENGINE" = "gpu" ]; then
  # Even when ENGINE=gpu, backend may still need cpu_reference_runner for:
  # - step4_only split (GPU Step4 + CPU PrivKS)
  # - debug compare / golden generation helpers
  if [ -n "${CPU_RUNNER:-}" ]; then
    BACKEND_ARGS+=(--cpu-runner "$CPU_RUNNER")
  fi
  BACKEND_ARGS+=(--engine gpu --gpu-socket "$GPU_SOCKET" --gpu-timeout "$GPU_TIMEOUT")
else
  echo "[3/6][err] ENGINE must be cpu|gpu (got: $ENGINE)" >&2
  exit 1
fi
sudo python3 "$SCRIPT_DIR/csd_sw_backend.py" "${BACKEND_ARGS[@]}" > "$BACKEND_LOG" 2>&1 &

for _ in $(seq 1 10); do
  if [ -S /tmp/wop_host_ctrl.sock ]; then
    break
  fi
  sleep 0.2
done
if [ ! -S /tmp/wop_host_ctrl.sock ]; then
  echo "[3/6][err] backend socket not ready: /tmp/wop_host_ctrl.sock" >&2
  tail -n 120 "$BACKEND_LOG" || true
  exit 1
fi

echo "[4/6] Load TLWE into memmap storage window (PRP1 fallback, memmap_start+2MB)"
if [ "$CSD_USE_PRP" = "1" ]; then
  echo "[4/6] CSD_USE_PRP=1: skip /dev/mem staging (nvmevirt stages TLWE from PRPs)"
else
  if [ -n "$MEMMAP_START_DEC" ]; then
    TLWE_STAGE_DEC=$((MEMMAP_START_DEC + 2 * 1024 * 1024))
    sudo dd if="$TLWE_FILE" of=/dev/mem bs=1 seek="$TLWE_STAGE_DEC" count=$((TLWE_WORDS*8)) status=none
  else
    sudo dd if="$TLWE_FILE" of=/dev/mem bs=1 seek="$TLWE_STAGE_DEC_DEFAULT" count=$((TLWE_WORDS*8)) status=none
  fi
fi

echo "[5/6] Send 0xC0"
MODE_VAL=${MODE:-1}
FLAGS_VAL=${FLAGS:-0}
EXTRA_VAL=${EXTRA_CYCLES:-0}
CSD_PRP_IN=0
if [ "$CSD_USE_PRP" = "1" ]; then
  CSD_PRP_IN=1
fi
TLWE_WORDS=$TLWE_WORDS GLWE_WORDS=$GLWE_WORDS MODE=$MODE_VAL FLAGS=$FLAGS_VAL EXTRA_CYCLES=$EXTRA_VAL \
  TLWE_FILE="$TLWE_FILE" CSD_PRP_IN="$CSD_PRP_IN" BACKEND=none \
  "$SCRIPT_DIR/csd_vendor_test.sh" "$DEV"

echo "[wait] Waiting for backend completion (up to ${BACKEND_WAIT_SEC}s) ..."
deadline=$((SECONDS + BACKEND_WAIT_SEC))
while [ $SECONDS -lt $deadline ]; do
  if grep -q "engine=${ENGINE} " "$BACKEND_LOG" 2>/dev/null; then
    break
  fi
  if grep -qE "doorbell cmd_id=.* failed:" "$BACKEND_LOG" 2>/dev/null; then
    echo "[err] backend reported failure (see tail below)" >&2
    tail -n 200 "$BACKEND_LOG" || true
    exit 1
  fi
  sleep 1
done
if ! grep -q "engine=${ENGINE} " "$BACKEND_LOG" 2>/dev/null; then
  echo "[err] backend did not report completion within ${BACKEND_WAIT_SEC}s" >&2
  tail -n 200 "$BACKEND_LOG" || true
  exit 1
fi

echo "[6/6] Read GLWE from memmap bounce"
mkdir -p "$(dirname "$OUT_GLWE")" >/dev/null 2>&1 || true
GLWE_ADDR_HEX="$(grep -oE "glwe_addr=0x[0-9a-fA-F]+" "$BACKEND_LOG" | tail -n 1 | cut -d= -f2 || true)"
if [ -n "$GLWE_ADDR_HEX" ]; then
  sudo dd if=/dev/mem of="$OUT_GLWE" bs=1 skip=$((GLWE_ADDR_HEX)) count=$((GLWE_WORDS*8)) status=none
else
  sudo dd if=/dev/mem of="$OUT_GLWE" bs=1 skip=$((BOUNCE_BASE_HEX)) count=$((GLWE_WORDS*8)) status=none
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
  DMESG_NEW_FILE="$(mktemp /tmp/csd_dmesg_new.XXXXXX)"
  DMESG_START_LINE=$((DMESG_BASELINE_LINES + 1))
  sudo dmesg -T | tail -n +"$DMESG_START_LINE" > "$DMESG_NEW_FILE" || true

  if command -v rg >/dev/null 2>&1; then
    rg -n "nvmev|NVMeVirt|CSD host_ctrl|Oops|timeout" "$DMESG_NEW_FILE" | tail -n 120 || true
  else
    grep -nE "nvmev|NVMeVirt|CSD host_ctrl|Oops|timeout" "$DMESG_NEW_FILE" | tail -n 120 || true
  fi

if [ "$DMESG_STRICT" = "1" ]; then
    if grep -qE "Oops|timeout" "$DMESG_NEW_FILE"; then
      echo "[check][err] New dmesg contains Oops/timeout (DMESG_STRICT=1)" >&2
      exit 3
    fi
    if [ "$CSD_USE_PRP" = "1" ]; then
      if ! grep -q "staged TLWE to memmap" "$DMESG_NEW_FILE"; then
        echo "[check][err] CSD_USE_PRP=1 but dmesg missing TLWE staging evidence" >&2
        echo "             Expect: 'CSD host_ctrl: staged TLWE to memmap ...'" >&2
        exit 4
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
