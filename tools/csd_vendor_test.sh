#!/usr/bin/env bash
# Quick vendor 0xC0 smoke test. Requires nvme-cli and nvmevirt; uses io-passthru.
set -euo pipefail
NS=${NS:-/dev/nvme3n1}
OP=0xC0
TLWE=${TLWE_WORDS:-513}
GLWE=${GLWE_WORDS:-2049}
MODE=${MODE:-1}   # 0=VP/CB,1=BE
FLAGS=${FLAGS:-0}
EXTRA=${EXTRA_CYCLES:-0}

if [ $# -ge 1 ]; then
  NS=$1
fi

echo "Sending vendor 0xC0 to $NS: tlwe=$TLWE glwe=$GLWE mode=$MODE flags=$FLAGS extra=$EXTRA (io-passthru)"

# Build cdw10/cdw11/cdw12
cdw10=$(( (GLWE & 0xFFFF) << 16 | (TLWE & 0xFFFF) ))
cdw11=$(( (MODE & 0x3) | ((FLAGS & 0xFF) << 0) ))
cdw12=$(( EXTRA & 0xFFFFFFFF ))

nvme io-passthru "$NS" --opcode=$OP \
    --cdw10=$cdw10 --cdw11=$cdw11 --cdw12=$cdw12 \
    --data-len=0 --namespace-id=1 --timeout=30000 || true
