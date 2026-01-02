#!/usr/bin/env bash
# Quick vendor 0xC0 smoke test. Requires nvme-cli and nvmevirt; uses io-passthru.
set -euo pipefail

NS=${NS:-/dev/nvme3n1}
OP=0xC0
TLWE=${TLWE_WORDS:-513}
GLWE=${GLWE_WORDS:-2049}
MODE=${MODE:-1}   # 0=VP/CB,1=BE,2=CB,3=FunctionEval
FLAGS=${FLAGS:-0}
EXTRA=${EXTRA_CYCLES:-0}
BACKEND=${BACKEND:-none}  # none|sw
TLWE_FILE=${TLWE_FILE:-}
OUT_GLWE=${OUT_GLWE:-/tmp/csd_vendor_glwe.bin}
NSID=${NSID:-1}
CSD_PRP_IN=${CSD_PRP_IN:-0}  # 1: send TLWE via PRP (nvme-cli --write --input-file)
GPU_SHARED_ADDR=${GPU_SHARED_ADDR:-0}  # cdw13/cdw14: backend-only param passthrough

SUDO="${SUDO:-}"
if [ -z "$SUDO" ]; then
  if sudo -n true >/dev/null 2>&1; then
    SUDO="sudo -n"
  else
    SUDO="sudo"
  fi
fi

usage() {
  cat >&2 <<EOF
Usage: TLWE_WORDS=... GLWE_WORDS=... MODE=... FLAGS=... EXTRA=... BACKEND=sw $0 [device]
Defaults: device=/dev/nvme3n1. Data copy is handled via memmap, not nvme-cli buffers.
EOF
  exit 1
}

if [ "$#" -ge 1 ]; then
  NS=$1
fi

# Optional SW backend
if [ "$BACKEND" = "sw" ]; then
  $SUDO pkill -f csd_sw_backend.py >/dev/null 2>&1 || true
  $SUDO python3 "$(dirname "$0")/csd_sw_backend.py" \
    --socket /tmp/wop_host_ctrl.sock \
    --keyset ../hpu_fpga_fin/tmp_assets/wop_keyset.bin \
    --cpu-runner ../hpu_fpga_fin/sw/gpu_runtime_service/build-clean/cpu_reference_runner \
    > /tmp/csd_sw_backend.log 2>&1 &
  sleep 1
fi

printf '[vendor] ns=%s tlwe=%s glwe=%s mode=%s flags=0x%02x extra=%s prp_in=%s backend=%s\n' \
  "$NS" "$TLWE" "$GLWE" "$MODE" "$FLAGS" "$EXTRA" "$CSD_PRP_IN" "$BACKEND"

# Build cdw10/cdw11/cdw12
cdw10=$(( (GLWE & 0xFFFF) << 16 | (TLWE & 0xFFFF) ))
# cdw11[1:0] = mode, cdw11[7:2] = flags (bit7 keeps step5_only semantics).
cdw11=$(( (FLAGS & 0xFC) | (MODE & 0x3) ))
cdw12=$(( EXTRA & 0xFFFFFFFF ))
# cdw13/cdw14 carry an optional 64-bit gpu_shared_addr (backend-only params).
gpu_shared=$((GPU_SHARED_ADDR))
cdw13=$(( gpu_shared & 0xFFFFffff ))
cdw14=$(( (gpu_shared >> 32) & 0xFFFFffff ))

if [ "$CSD_PRP_IN" = "1" ]; then
  if [ -z "$TLWE_FILE" ] || [ ! -f "$TLWE_FILE" ]; then
    echo "[err] CSD_PRP_IN=1 requires TLWE_FILE (got: $TLWE_FILE)" >&2
    exit 1
  fi
  tlwe_bytes=${TLWE_BYTES:-$((TLWE * 8))}
  nvme_warn_file="$(mktemp /tmp/csd_nvme_cli_warn.XXXXXX)"
  $SUDO nvme io-passthru "$NS" --opcode=$OP \
      --cdw10=$cdw10 --cdw11=$cdw11 --cdw12=$cdw12 --cdw13=$cdw13 --cdw14=$cdw14 \
      --namespace-id=$NSID --timeout=30000 \
      --data-len=$tlwe_bytes --write --input-file="$TLWE_FILE" \
      2> "$nvme_warn_file"
  # Silence known harmless nvme-cli warning for vendor opcodes.
  grep -v "write flag set but write direction bit is not set in the opcode" "$nvme_warn_file" >&2 || true
  rm -f "$nvme_warn_file" >/dev/null 2>&1 || true
else
  $SUDO nvme io-passthru "$NS" --opcode=$OP \
      --cdw10=$cdw10 --cdw11=$cdw11 --cdw12=$cdw12 --cdw13=$cdw13 --cdw14=$cdw14 \
      --namespace-id=$NSID --timeout=30000 --data-len=0
fi

if [ "$BACKEND" = "sw" ]; then
  $SUDO pkill -f csd_sw_backend.py >/dev/null 2>&1 || true
fi
