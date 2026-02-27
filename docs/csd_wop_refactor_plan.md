# nvmevirt WoP/CSD Refactor Plan (P0~P4)

## Goal
- Reduce protocol drift and state-machine duplication across kernel (`admin.c` / `csd_engine.c`) and user backend (`tools/csd_sw_backend.py`).
- Keep current behavior and latency model stable while improving maintainability and long-term compatibility.
- Deliver in phases so each phase is independently verifiable and rollback-friendly.

## Assumptions / constraints
- Branch: `ftl-emu-deep-20260128` (ahead of `main`, active development branch).
- First pass prioritizes **no behavior change** for command semantics.
- Kernel ABI and existing user-space invocation (`tools/csd_e2e_smoke.sh`) must remain compatible.
- Refactor is allowed to add helper headers/modules, but should avoid large feature rewrites in the same change.

## Research (current state)
- Modules/subsystems involved:
  - Kernel admin path: `admin.c`
  - Kernel async CSD path: `csd_engine.c`
  - IO path helpers: `io.c`
  - Dispatcher scheduling: `main.c`
  - User-space backend and smoke tooling: `tools/csd_sw_backend.py`, `tools/csd_e2e_smoke.sh`

- Key files/paths:
  - `/home/pxr/workspace/nvmevirt/admin.c`
  - `/home/pxr/workspace/nvmevirt/csd_engine.c`
  - `/home/pxr/workspace/nvmevirt/io.c`
  - `/home/pxr/workspace/nvmevirt/main.c`
  - `/home/pxr/workspace/nvmevirt/tools/csd_sw_backend.py`
  - `/home/pxr/workspace/nvmevirt/tools/csd_e2e_smoke.sh`

- Entrypoints:
  - Admin vendor op dispatch (`0xC0`) in `admin.c`
  - Async snapshot worker path in `csd_engine.c`
  - JSON socket protocol handlers (`axil_write`/`mem_write`/`mem_read`) in backend

- Interfaces/contracts:
  - WoP control word: cmd_id/mode/doorbell/ack
  - TB MMIO-like map: ring/descriptor/status regions
  - Descriptor/status 256-bit qword packing (SV packed bit layout)

- Existing patterns to follow:
  - Kernel side already separates host-control transport into `wop_host_ctrl.[ch]`
  - Backend already models descriptor ring busy/release with explicit lock
  - Existing smoke script already provides e2e coverage hooks

## Analysis
### Options
1) Big-bang rewrite (protocol + state machine + tooling split in one patch).
2) Phase-based extraction (P0 protocol freeze first, then P1 state machine, then helpers/tooling/tests).

### Decision
- Chosen: **Option 2 (phase-based extraction)**.
- Why:
  - Minimizes regression blast radius.
  - Lets us gate each phase with targeted acceptance criteria.
  - Keeps branch usable during long-running refactor.

### Risks / edge cases
- SV packed layout mismatch can silently corrupt descriptors/status.
- ACK lifecycle changes can accidentally leak busy slots or cause false timeout.
- Dispatcher path is latency-sensitive; blocking wait regression affects all queues.
- PRP parsing helper unification must preserve unaligned/PRP-list corner cases.

### Open questions
- Whether to preserve current synchronous admin wait path as-is in P1 or immediately convert to non-blocking completion.
- Whether `tools/wop_host_bridge.py` should be included in protocol-source unification scope in P0.

## Q&A results (captured)
- Outcome/acceptance criteria:
  - First deliverable is plan doc, then start refactor implementation immediately.
  - Prioritize high-impact issues first (protocol constants + state machine duplication).
- Scope boundaries:
  - In-scope: WoP/CSD protocol and flow consistency for kernel/admin/async/backend paths.
  - Out-of-scope for this pass: unrelated SSD emulation feature changes.
- Constraints/non-goals:
  - Do not break existing `0xC0` usage and current smoke workflow.

## Implementation plan
1. P0: Freeze protocol contract and move to single-source helpers.
   - Planned file changes:
     - Add `/home/pxr/workspace/nvmevirt/wop_protocol.h` (constants, layout, pack/unpack helpers).
     - Update `/home/pxr/workspace/nvmevirt/admin.c` and `/home/pxr/workspace/nvmevirt/csd_engine.c` to consume shared helpers.
     - Add `/home/pxr/workspace/nvmevirt/tools/csd_protocol.py` and migrate `/home/pxr/workspace/nvmevirt/tools/csd_sw_backend.py` to shared constants/pack logic.
   - Acceptance:
     - No duplicate TB/WOP protocol literals in `admin.c` + `csd_engine.c`.
     - Descriptor/status pack/unpack logic sourced from shared helper(s), not ad-hoc `memcpy`/manual bit slicing in multiple places.
     - Kernel module builds cleanly.

2. P1: Unify doorbell/ACK/pending/complete lifecycle semantics.
   - Planned file changes:
     - Extract shared lifecycle helpers from `admin.c` and `csd_engine.c` into common kernel helper (e.g. `wop_lifecycle.*` or static helpers in one translation unit).
     - Align backend ACK release behavior with kernel-side slot lifecycle state transitions.
   - Acceptance:
     - Single explicit state-transition table documented in code.
     - Busy-slot reject/release paths consistent across sync admin path, async CSD worker, and backend simulation.
     - Timeout path always produces terminal status (`ERROR`) without hanging pollers.

3. P2: Extract shared IO/helpers (descriptor/status conversion, PRP copy, CQ completion glue).
   - Planned file changes:
     - Move PRP copy common logic from `csd_engine.c` / `io.c` into shared helper.
     - Consolidate completion helper usage to reduce duplicated CQ fill logic.
   - Acceptance:
     - One canonical PRP copy implementation reused by both paths.
     - No static shared buffer with cross-request mutation risk in IO path.

4. P3: Tooling decomposition (`backend` and `smoke` layering).
   - Planned file changes:
     - Split `/home/pxr/workspace/nvmevirt/tools/csd_sw_backend.py` into protocol/execution/ops modules.
     - Split `/home/pxr/workspace/nvmevirt/tools/csd_e2e_smoke.sh` into reusable sourced helpers + scenario entry script(s).
   - Acceptance:
     - Backend main file size reduced significantly; protocol and execution paths testable in isolation.
     - Smoke script supports focused scenario execution without editing huge monolith.

5. P4: Regression matrix and long-run stability gates.
   - Planned coverage:
     - Protocol consistency (descriptor/status round-trip, cmd_id/mode mismatch handling).
     - Timeout/error paths (doorbell reject, backend failure, mem_read/mem_write failure injection).
     - Stability (long-running repeated commands with ACK reuse, no slot leak).
   - Acceptance:
     - Matrix is scripted and repeatable.
     - At least one long-run soak scenario passes without ring deadlock or slot leak.

## Tests to run (per phase gate)
- Kernel build:
  - `make -C /lib/modules/$(uname -r)/build M=$PWD modules`
- Basic WoP/CSD smoke:
  - `./tools/csd_e2e_smoke.sh /dev/nvmeXn1` (with existing environment settings)
- Protocol/lifecycle checks:
  - Descriptor/status readback assertions via backend logs and status words
  - Busy-slot rejection + ACK release verification

## Execution order for this branch
- Immediate next action: implement **P0** (shared protocol constants/layout helpers) first.
- Then start **P1** with minimal semantic risk (extract state transitions without changing command contract).

## Progress on `ftl-emu-deep-20260128`
- Done (P0): protocol constants and descriptor/status packing are centralized in kernel/user helpers.
- Done (P1): shared lifecycle helper (`wop_lifecycle.*`) is wired into both admin sync path and async CSD path.
- Done (P2): shared PRP utility layer (`prp_utils.*`) is added and reused by CSD + IO DMA paths.
- Done (P3): tooling is split into reusable layers:
  - backend model/CLI/concrete payload helpers:
    - `/home/pxr/workspace/nvmevirt/tools/csd_backend_types.py`
    - `/home/pxr/workspace/nvmevirt/tools/csd_backend_args.py`
    - `/home/pxr/workspace/nvmevirt/tools/csd_concrete_payload.py`
  - backend TB-memory helper:
    - `/home/pxr/workspace/nvmevirt/tools/csd_tb_mem.py`
  - e2e shell helper libraries:
    - `/home/pxr/workspace/nvmevirt/tools/csd_e2e_common.sh`
    - `/home/pxr/workspace/nvmevirt/tools/csd_e2e_flash.sh`
- Done (P4): regression matrix runner and documentation are added for protocol/strict/soak coverage.
  - Dry-run matrix passed (`pass=6 fail=0`, `SOAK_ITERS=3`).
  - Live matrix passed with sudo wrapper (`pass=6 fail=0`, `SOAK_ITERS=3`, `OUT_DIR=/tmp/csd_regression_live_20260227`).
