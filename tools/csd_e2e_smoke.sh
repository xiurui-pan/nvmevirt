#!/usr/bin/env bash
# One-shot CSD WoPBS e2e: load ko, start backend, send 0xC0 with TLWE file, save GLWE, and clean up.
set -euo pipefail

DEV=${DEV:-/dev/nvme3n1}
NSID=${NSID:-1}
TLWE_WORDS=${TLWE_WORDS:-513}
GLWE_WORDS=${GLWE_WORDS:-2049}
TLWE_FILE=${TLWE_FILE:-}
OUT_GLWE=${OUT_GLWE:-/tmp/csd_glwe_out.bin}
GOLDEN=${GOLDEN:-}
KO_PARAMS=${KO_PARAMS:-"memmap_start=128G memmap_size=16G cpus=7,8 host_ctrl_socket_path=/tmp/wop_host_ctrl.sock"}
KEYSET=${KEYSET:-../hpu_fpga_fin/tmp_assets/wop_keyset.bin}
CPU_RUNNER=${CPU_RUNNER:-../hpu_fpga_fin/sw/gpu_runtime_service/build/cpu_reference_runner}
REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
KO_PATH="$REPO_ROOT/nvmev.ko"
MEMMAP_START_HEX=${MEMMAP_START_HEX:-0x2000000000}
BOUNCE_BASE_HEX=${BOUNCE_BASE_HEX:-0x2000100000} # memmap_start + 1MB slot0

if [ -z "$TLWE_FILE" ]; then
  echo "TLWE_FILE must be set" >&2
  exit 1
fi

echo "[1/5] Reload nvmev.ko"
sudo -n rmmod nvmev >/dev/null 2>&1 || true
sudo -n insmod "$KO_PATH" $KO_PARAMS

echo "[2/5] Start software backend"
sudo -n pkill -f csd_sw_backend.py >/dev/null 2>&1 || true
sudo -n python3 "$(dirname "$0")/csd_sw_backend.py" \
  --socket /tmp/wop_host_ctrl.sock --keyset "$KEYSET" --cpu-runner "$CPU_RUNNER" \
  --keep-outputs --log-level INFO > /tmp/csd_sw_backend.log 2>&1 &
sleep 1

echo "[3/5] Load TLWE into memmap (PRP1)"
sudo dd if="$TLWE_FILE" of=/dev/mem bs=1 seek=$((MEMMAP_START_HEX)) count=$((TLWE_WORDS*8)) status=none

echo "[4/6] Send 0xC0"
TLWE_WORDS=$TLWE_WORDS GLWE_WORDS=$GLWE_WORDS BACKEND=none \
  "$(dirname "$0")/csd_vendor_test.sh" "$DEV"

if [ -n "$GOLDEN" ]; then
  echo "[5/6] Read GLWE from memmap bounce"
  sudo dd if=/dev/mem of="$OUT_GLWE" bs=1 skip=$((BOUNCE_BASE_HEX)) count=$((GLWE_WORDS*8)) status=none
  if cmp -s "$OUT_GLWE" "$GOLDEN"; then
    echo "[5/6] GLWE matches golden: $GOLDEN"
  else
    echo "[5/6] GLWE mismatch vs $GOLDEN" >&2
    exit 2
  fi
else
  echo "[5/6] Skip golden compare (GOLDEN not set)"
fi

echo "[6/6] Check dmesg tail"
sudo dmesg | tail -n 20

echo "[cleanup] Stop backend"
sudo -n pkill -f csd_sw_backend.py >/dev/null 2>&1 || true

echo "Done. GLWE saved to $OUT_GLWE"
