#!/usr/bin/env bash
# Quick vendor 0xC0 smoke test. Requires nvme-cli and nvmevirt; uses io-passthru.
set -euo pipefail

NS=${NS:-/dev/nvme3n1}
OP=0xC0
TLWE=${TLWE_WORDS:-513}
GLWE=${GLWE_WORDS:-2049}
MODE=${MODE:-1}   # 0=VP/CB,1=BE,2=CB
FLAGS=${FLAGS:-0}
EXTRA=${EXTRA_CYCLES:-0}
BACKEND=${BACKEND:-none}  # none|sw
TLWE_FILE=${TLWE_FILE:-}
OUT_GLWE=${OUT_GLWE:-/tmp/csd_vendor_glwe.bin}
NSID=${NSID:-1}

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
  sudo -n pkill -f csd_sw_backend.py >/dev/null 2>&1 || true
  sudo -n python3 "$(dirname "$0")/csd_sw_backend.py" \
    --socket /tmp/wop_host_ctrl.sock \
    --keyset ../hpu_fpga_fin/tmp_assets/wop_keyset.bin \
    --cpu-runner ../hpu_fpga_fin/sw/gpu_runtime_service/build/cpu_reference_runner \
    > /tmp/csd_sw_backend.log 2>&1 &
  sleep 1
fi

echo "Sending vendor 0xC0 to $NS: tlwe=$TLWE glwe=$GLWE mode=$MODE flags=$FLAGS extra=$EXTRA backend=$BACKEND"

# Build cdw10/cdw11/cdw12
cdw10=$(( (GLWE & 0xFFFF) << 16 | (TLWE & 0xFFFF) ))
cdw11=$(( (MODE & 0x3) | ((FLAGS & 0xFF) << 0) ))
cdw12=$(( EXTRA & 0xFFFFFFFF ))

sudo nvme io-passthru "$NS" --opcode=$OP \
    --cdw10=$cdw10 --cdw11=$cdw11 --cdw12=$cdw12 \
    --namespace-id=$NSID --timeout=30000 --data-len=0

if [ "$BACKEND" = "sw" ]; then
  sudo -n pkill -f csd_sw_backend.py >/dev/null 2>&1 || true
fi
