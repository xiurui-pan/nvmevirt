# CSD/WoP Regression Matrix

## Purpose
- Validate protocol consistency across admin/async/backend paths.
- Exercise timeout/error guardrails.
- Catch long-run ring/ACK stability regressions.

## Runner
- Script: [tools/csd_regression_matrix.sh](/home/pxr/workspace/nvmevirt/tools/csd_regression_matrix.sh)
- Underlying scenario driver: [tools/csd_e2e_smoke.sh](/home/pxr/workspace/nvmevirt/tools/csd_e2e_smoke.sh)

## Scenario Groups
1. Protocol consistency
   - `protocol_cpu_memmap` (`CSD_USE_PRP=0`)
   - `protocol_cpu_prp` (`CSD_USE_PRP=1`)
2. Timeout/error guardrail
   - `strict_no_fallback` (`CSD_NO_FALLBACK=1`)
3. Stability soak
   - `soak_keep_session_###` (`SKIP_RELOAD=1`, `CSD_KEEP_SESSION=1`, `CSD_KEEP_BACKEND=1`)

## Usage
Dry-run (print matrix commands only):
```bash
TLWE_FILE=/path/to/tlwe.bin \
DEV=/dev/nvme2n1 \
./tools/csd_regression_matrix.sh
```

Execute matrix:
```bash
TLWE_FILE=/path/to/tlwe.bin \
DEV=/dev/nvme2n1 \
DRY_RUN=0 \
SOAK_ITERS=50 \
./tools/csd_regression_matrix.sh
```

Note:
- `DRY_RUN=0` invokes `tools/csd_e2e_smoke.sh`, which reloads `nvmev.ko` via `sudo`.
- Run from an interactive terminal with `sudo` rights (or passwordless sudo for automation).

Optional knobs:
- `GOLDEN=/path/to/golden.bin`
- `KEYSET=/path/to/wop_keyset.bin`
- `ENGINE=cpu|gpu`
- `OUT_DIR=/tmp/csd_regression_custom`

## Pass Criteria
- All protocol and strict-path cases return expected `rc=0`.
- No soak iteration fails.
- Per-case logs are captured under `OUT_DIR/<case>/` for triage (`stdout.log`, `stderr.log`, `backend.log`, `dmesg.log`).

## Latest Validation Snapshot (2026-02-26)
- Dry-run (`DRY_RUN=1`, `SOAK_ITERS=3`): pass=6, fail=0.
- Live run with sudo wrapper (`DRY_RUN=0`, `SOAK_ITERS=3`, 2026-02-27): pass=6, fail=0.
  - Example wrapper: `/home/pxr/workspace/mindflow/0225/scripts/run_with_sudo_pass.sh`
  - Example output dir: `/tmp/csd_regression_live_20260227`
