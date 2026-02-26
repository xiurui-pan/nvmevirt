#!/usr/bin/env python3
"""
FP64 softmax offload helper (CSD/GPU runtime service).

Goal
  Provide a tiny, dependency-free API/CLI so external workloads (e.g. macrobench deep-nn)
  can trigger our existing FunctionEval(mode=3) staged softmax path.

Backends
  - IPC (NO_SUDO=1): direct UNIX-socket IPC to gpu_runtime_service via csd_gpu_ipc.py
  - nvmevirt e2e (NO_SUDO=0): run vendor opcode 0xC0 (mode=3, flags=0x10) via csd_e2e_smoke.sh

Notes
  - This helper only offloads the softmax computation itself; it does NOT integrate
    a full end-to-end FHE runtime for arbitrary workloads.
  - For best performance on repeated calls, keep gpu_runtime_service alive and reuse
    the same socket (see hpu_fpga_fin/scripts/csd_gpu_nvmevirt_macro_deepnn_oneclick.sh).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Sequence

from csd_gpu_ipc import Descriptor, GpuServiceResult, run_gpu_service


def _pack_fp64(values: Sequence[float]) -> bytes:
    if not values:
        return b""
    fmt = "<" + ("d" * len(values))
    return struct.pack(fmt, *[float(v) for v in values])


def _unpack_fp64(data: bytes, n: int) -> List[float]:
    need = int(n) * 8
    if len(data) < need:
        raise ValueError(f"fp64 payload too short: got={len(data)} need={need}")
    fmt = "<" + ("d" * int(n))
    return list(struct.unpack(fmt, data[:need]))


def _fe_flags(op: int) -> int:
    # mode is carried separately; flags[7:2]=op, flags[1:0]=unused
    return (int(op) & 0x3F) << 2


@dataclass(frozen=True)
class SoftmaxResult:
    values: List[float]
    metrics: List[GpuServiceResult]


def _env_enabled(name: str, default: str = "0") -> bool:
    value = str(os.environ.get(name, default))
    return value not in ("0", "", "false", "False", "no", "No")


def _variant_id_from_env() -> int:
    for key in ("CSD_SOFTMAX_VARIANT_ID", "CSD_FUNC_VARIANT_ID", "WOP_GPU_VARIANT_ID"):
        raw = str(os.environ.get(key, "")).strip()
        if not raw:
            continue
        try:
            parsed = int(raw)
        except Exception:
            continue
        if parsed >= 0:
            return parsed
    return 0


def _resolve_variant_socket(socket_path: str) -> str:
    variants_json = (
        os.environ.get("CSD_SOFTMAX_VARIANTS_JSON", "").strip()
        or os.environ.get("CSD_VARIANTS_JSON", "").strip()
    )
    if not variants_json:
        return socket_path
    path = Path(variants_json).expanduser()
    if not path.exists():
        return socket_path
    try:
        obj = json.loads(path.read_text())
    except Exception:
        return socket_path
    records = obj.get("variants", obj) if isinstance(obj, dict) else obj
    if not isinstance(records, list):
        return socket_path
    variant_id = _variant_id_from_env()
    if variant_id:
        for rec in records:
            try:
                rec_id = int(rec.get("id", -1))
            except Exception:
                continue
            if rec_id == variant_id:
                socket = str(rec.get("gpu_socket", "")).strip()
                if socket:
                    return socket
    if len(records) == 1:
        socket = str(records[0].get("gpu_socket", "")).strip()
        if socket:
            return socket
    return socket_path


def _func_opt_from_env() -> int:
    opt = 0
    if _env_enabled("CSD_SOFTMAX_KSPBS_SPLIT") or _env_enabled(
        "CSD_DEEPNN_OFFLOAD_SOFTMAX_KSPBS_SPLIT"
    ):
        opt |= 0x1
        if _env_enabled("CSD_SOFTMAX_KSPBS_SPLIT_ALL_STAGES") or _env_enabled(
            "WOP_GPU_KSPBS_SPLIT_ALL_STAGES"
        ):
            opt |= 0x2
    return opt


def _sudo_ticket_ready() -> bool:
    try:
        subprocess.run(
            ["sudo", "-n", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return True
    except Exception:
        return False


def _softmax_fp64_staged_ipc_only(
    *,
    values: Sequence[float],
    socket_path: str,
    timeout_s: float = 120.0,
) -> SoftmaxResult:
    """
    Run staged softmax via gpu_runtime_service IPC (FunctionEval mode=3).
    """

    n = int(len(values))
    if n <= 0:
        raise ValueError("softmax expects non-empty values")

    payload = _pack_fp64(values)
    session_id = int(time.time_ns()) & 0xFFFF_FFFF_FFFF_FFFF
    cmd_base = int(time.time_ns()) & 0xFFFF

    # FunctionEval staged ops (see hpu_fpga_fin/scripts/csd_gpu_nvmevirt_softmax_oneclick.sh).
    op_init = 1
    op_max = 2
    op_shift = 3
    op_exp = 4
    op_sum = 5
    op_div = 6
    op_export = 7
    op_clear = 8

    metrics: List[GpuServiceResult] = []
    func_opt = _func_opt_from_env()

    variant_id = _variant_id_from_env()

    def submit(desc: Descriptor, tlwe_data: bytes, tlwe_words: int, glwe_words: int) -> GpuServiceResult:
        res = run_gpu_service(
            socket_path=socket_path,
            desc=desc,
            tlwe_data=tlwe_data,
            tlwe_word_bytes=8,
            glwe_word_bytes=8,
            timeout_s=float(timeout_s),
        )
        metrics.append(res)
        return res

    try:
        init_desc = Descriptor(
            cmd_id=(cmd_base + 0) & 0xFFFF,
            mode=3,
            flags=_fe_flags(op_init) | func_opt,
            tlwe_words=n,
            glwe_words=0,
            status_addr=session_id,
            variant_id=variant_id,
        )
        submit(init_desc, payload, tlwe_words=n, glwe_words=0)

        for step, op in enumerate([op_max, op_shift, op_exp, op_sum, op_div], start=1):
            stage_desc = Descriptor(
                cmd_id=(cmd_base + step) & 0xFFFF,
                mode=3,
                flags=_fe_flags(op) | func_opt,
                tlwe_words=0,
                glwe_words=0,
                status_addr=session_id,
                variant_id=variant_id,
            )
            submit(stage_desc, b"", tlwe_words=0, glwe_words=0)

        export_desc = Descriptor(
            cmd_id=(cmd_base + 7) & 0xFFFF,
            mode=3,
            flags=_fe_flags(op_export) | func_opt,
            tlwe_words=0,
            glwe_words=n,
            status_addr=session_id,
            variant_id=variant_id,
        )
        out = submit(export_desc, b"", tlwe_words=0, glwe_words=n).payload[: n * 8]
        return SoftmaxResult(values=_unpack_fp64(out, n), metrics=metrics)
    finally:
        try:
            clear_desc = Descriptor(
                cmd_id=(cmd_base + 8) & 0xFFFF,
                mode=3,
                flags=_fe_flags(op_clear) | func_opt,
                tlwe_words=0,
                glwe_words=0,
                status_addr=session_id,
                variant_id=variant_id,
            )
            submit(clear_desc, b"", tlwe_words=0, glwe_words=0)
        except Exception:
            # Best-effort cleanup; do not mask the real error.
            pass


def _softmax_fp64_staged_nvmevirt(
    *,
    values: Sequence[float],
    socket_path: str,
    timeout_s: float = 120.0,
    out_dir: str | None = None,
) -> SoftmaxResult:
    """
    Run staged softmax via nvmevirt e2e (vendor opcode 0xC0, mode=3, flags=0x10 or 0x18).

    Artifacts
      - OUT_DIR/backend.log (host backend evidence: func_stage/metrics)
      - OUT_DIR/dmesg_new.log (kernel evidence: CSD: op=0xc0 ...)
      - OUT_DIR/gpu_runtime_service.log (if gpu_runtime_service is started by csd_e2e_smoke.sh)
      - OUT_DIR/softmax_offload_e2e.log (stdout/stderr of csd_e2e_smoke.sh)
    """

    n = int(len(values))
    if n <= 0:
        raise ValueError("softmax expects non-empty values")

    allow_prompt = _env_enabled("CSD_SOFTMAX_ALLOW_SUDO_PROMPT") or _env_enabled(
        "CSD_DEEPNN_ALLOW_SUDO_PROMPT"
    )
    if not _sudo_ticket_ready():
        if allow_prompt:
            # Best-effort: ask for sudo once, then re-check.
            subprocess.run(["sudo", "-v"], check=True)
        if not _sudo_ticket_ready():
            raise RuntimeError(
                "nvmevirt offload requires sudo without prompt.\n"
                "Hint: run 'sudo -v' in a terminal before starting the macrobenchmark, "
                "or set CSD_SOFTMAX_ALLOW_SUDO_PROMPT=1 to allow interactive sudo."
            )

    # Prefer caller-provided OUT_DIR (macrobenchmark wrapper exports it).
    base = out_dir or os.environ.get("OUT_DIR", "")
    if base:
        out_path = Path(base).resolve()
        out_path.mkdir(parents=True, exist_ok=True)
    else:
        out_path = Path(tempfile.mkdtemp(prefix="csd_softmax_offload_nvmevirt_"))

    tlwe_file = out_path / "softmax_input_fp64.bin"
    out_glwe = out_path / "softmax_out_fp64.bin"
    e2e_log = out_path / "softmax_offload_e2e.log"
    backend_log = out_path / "backend.log"
    dmesg_out = out_path / "dmesg_new.log"
    gpu_log = out_path / "gpu_runtime_service.log"

    tlwe_file.write_bytes(_pack_fp64(values))

    e2e_sh = Path(__file__).resolve().with_name("csd_e2e_smoke.sh")
    if not e2e_sh.is_file():
        raise FileNotFoundError(f"nvmevirt e2e script not found: {e2e_sh}")

    env = os.environ.copy()

    def set_default_env(key: str, default: str) -> None:
        # Do not override explicit "0"/"false" disables, but treat empty as unset.
        if str(env.get(key, "")).strip() == "":
            env[key] = str(default)

    # NOTE: Without spqlios FFT tables, exp_minus may produce incorrect results for some inputs.
    # Keep defaults aligned with hpu_fpga_fin/scripts/csd_gpu_nvmevirt_softmax_oneclick.sh.
    set_default_env("TFHE_GPU_TWIDDLES_LIBM", "1")
    set_default_env("TFHE_GPU_SPQLIOS_FFT", "1")
    set_default_env("TFHE_GPU_SPQLIOS_IFFT", "1")
    set_default_env("TFHE_GPU_SPQLIOS_FFT_TABLE", "/tmp/spqlios_fft_table.n4096.bin")
    set_default_env("TFHE_GPU_SPQLIOS_IFFT_TABLE", "/tmp/spqlios_ifft_table.n4096.bin")

    def _value_enabled(v: str) -> bool:
        return str(v) not in ("0", "", "false", "False", "no", "No")

    if _value_enabled(env.get("TFHE_GPU_SPQLIOS_FFT", "0")) or _value_enabled(
        env.get("TFHE_GPU_SPQLIOS_IFFT", "0")
    ):
        fft_tbl = Path(str(env.get("TFHE_GPU_SPQLIOS_FFT_TABLE", "")))
        ifft_tbl = Path(str(env.get("TFHE_GPU_SPQLIOS_IFFT_TABLE", "")))
        if not fft_tbl.is_file() or not ifft_tbl.is_file():
            raise RuntimeError(
                "spqlios FFT tables are required but missing.\n"
                f"fft={fft_tbl}\n"
                f"ifft={ifft_tbl}\n"
                "Hint: generate tables via spqlios_table_exporter in hpu_fpga_fin, "
                "or disable spqlios by exporting TFHE_GPU_SPQLIOS_FFT=0 TFHE_GPU_SPQLIOS_IFFT=0."
            )

    timeout_int_s = max(1, int(float(timeout_s)))
    func_opt = _func_opt_from_env()
    flags = int(env.get("FLAGS", "0x10"), 0)
    if func_opt & 0x1:
        flags |= 0x08
    env.update(
        {
            "ENGINE": "gpu",
            "MODE": "3",
            "FLAGS": f"0x{flags:02x}",
            "TLWE_WORDS": str(n),
            "GLWE_WORDS": str(n),
            "TLWE_FILE": str(tlwe_file),
            "OUT_GLWE": str(out_glwe),
            "GPU_SOCKET": str(socket_path),
            # nvmevirt backend CLI expects int seconds (argparse type=int).
            "GPU_TIMEOUT": str(timeout_int_s),
            "BACKEND_LOG": str(backend_log),
            "DMESG_OUT": str(dmesg_out),
            # Only used when csd_e2e_smoke.sh launches gpu_runtime_service.
            "GPU_SERVICE_LOG": str(gpu_log),
        }
    )

    with e2e_log.open("wb") as f:
        subprocess.run(
            [str(e2e_sh)],
            env=env,
            stdout=f,
            stderr=subprocess.STDOUT,
            check=True,
        )

    out = out_glwe.read_bytes()
    return SoftmaxResult(values=_unpack_fp64(out, n), metrics=[])


def softmax_fp64_staged_ipc(
    *,
    values: Sequence[float],
    socket_path: str,
    timeout_s: float = 120.0,
    backend: str = "auto",
    out_dir: str | None = None,
) -> SoftmaxResult:
    """
    Backward-compatible entry used by the deep-nn hook.

    backend
      - "auto": NO_SUDO=1 -> IPC, otherwise nvmevirt e2e
      - "ipc": direct IPC to gpu_runtime_service
      - "nvmevirt": nvmevirt/0xC0 e2e (mode=3, flags=0x10)
    """

    backend_eff = str(backend or "auto").strip().lower()
    if backend_eff in ("", "auto"):
        # Default to IPC when NO_SUDO is unset (safer for ad-hoc runs without sudo).
        backend_eff = "ipc" if _env_enabled("NO_SUDO", default="1") else "nvmevirt"
        # Allow explicit override without touching NO_SUDO.
        backend_eff = str(os.environ.get("CSD_SOFTMAX_OFFLOAD_BACKEND", backend_eff)).strip().lower()

    if backend_eff in ("ipc", "socket", "direct"):
        socket_path = _resolve_variant_socket(socket_path)
        return _softmax_fp64_staged_ipc_only(values=values, socket_path=socket_path, timeout_s=timeout_s)
    if backend_eff in ("nvmevirt", "e2e", "0xc0"):
        return _softmax_fp64_staged_nvmevirt(
            values=values, socket_path=socket_path, timeout_s=timeout_s, out_dir=out_dir
        )
    raise ValueError(f"invalid backend: {backend} (expect: auto|ipc|nvmevirt)")


def _parse_values(values_arg: str) -> List[float]:
    parts = values_arg.replace(",", " ").split()
    if not parts:
        raise ValueError("--values expects at least one number")
    return [float(x) for x in parts]


def _print_metrics(metrics: Iterable[GpuServiceResult]) -> None:
    metrics_list = list(metrics)
    if not metrics_list:
        return
    sum_latency_ns = int(sum(int(m.latency_ns) for m in metrics_list))
    last = metrics_list[-1]
    # Provide a compact summary line for evidence (per-stage sum + last stage).
    print(
        "[metrics] last="
        f"latency_ns={last.latency_ns} woks_ns={last.woks_ns} ks_ns={last.ks_ns} "
        f"seq_no={last.seq_no} outstanding={last.outstanding} "
        f"sum_latency_ns={sum_latency_ns}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="fp64 softmax offload helper (auto: NO_SUDO=1->IPC, NO_SUDO=0->nvmevirt/0xC0)"
    )
    parser.add_argument(
        "--backend",
        type=str,
        default=os.environ.get("CSD_SOFTMAX_OFFLOAD_BACKEND", "auto"),
        help="auto|ipc|nvmevirt (default: $CSD_SOFTMAX_OFFLOAD_BACKEND or auto)",
    )
    parser.add_argument(
        "--out-dir",
        type=str,
        default=os.environ.get("OUT_DIR", ""),
        help="artifact dir for nvmevirt backend (default: $OUT_DIR; empty -> mkdtemp)",
    )
    parser.add_argument(
        "--socket",
        type=str,
        default=os.environ.get("GPU_SOCKET", "/tmp/wop_gpu_runtime.sock"),
        help="gpu_runtime_service UNIX socket path (default: $GPU_SOCKET or /tmp/wop_gpu_runtime.sock)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("GPU_TIMEOUT", "120")),
        help="request timeout seconds (default: $GPU_TIMEOUT or 120)",
    )
    parser.add_argument(
        "--values",
        type=str,
        required=True,
        help="fp64 values, space or comma separated (example: '0.1 0.2 0.3')",
    )
    parser.add_argument(
        "--print",
        type=int,
        default=8,
        help="print first K output values (0 disables)",
    )
    args = parser.parse_args()

    values = _parse_values(args.values)
    out_dir = str(args.out_dir).strip() or None
    res = softmax_fp64_staged_ipc(
        values=values,
        socket_path=args.socket,
        timeout_s=args.timeout,
        backend=args.backend,
        out_dir=out_dir,
    )

    k = int(args.print)
    if k < 0:
        k = 0
    if k > len(res.values):
        k = len(res.values)
    if k:
        print("[softmax] out(head=%d):" % k)
        print("  " + " ".join(f"{v:.8f}" for v in res.values[:k]))

    _print_metrics(res.metrics)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
