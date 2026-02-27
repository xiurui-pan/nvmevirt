#!/usr/bin/env python3
"""CLI argument parser for nvmevirt CSD software backend."""

from __future__ import annotations

import argparse
import os


def parse_backend_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="nvmevirt CSD software backend")
    parser.add_argument(
        "--socket",
        default="/tmp/wop_host_ctrl.sock",
        help="Unix socket path (must match nvmev host_ctrl_socket_path)",
    )
    parser.add_argument(
        "--keyset",
        default="../hpu_fpga_fin/tmp_assets/wop_keyset.bin",
        help="TFHE keyset file",
    )
    parser.add_argument(
        "--engine",
        choices=["cpu", "gpu"],
        default="cpu",
        help="Computation engine: cpu=cpu_reference_runner, gpu=gpu_runtime_service (default: cpu)",
    )
    parser.add_argument(
        "--cpu-runner",
        default="../hpu_fpga_fin/sw/gpu_runtime_service/build/cpu_reference_runner",
        help="cpu_reference_runner binary",
    )
    parser.add_argument(
        "--gpu-socket",
        default=os.environ.get("WOP_GPU_RUNTIME_SOCKET", "/tmp/wop_gpu_runtime.sock"),
        help="gpu_runtime_service socket path (default: %(default)s)",
    )
    parser.add_argument(
        "--gpu-timeout",
        type=int,
        default=120,
        help="Timeout seconds for gpu_runtime_service request (default: 120)",
    )
    parser.add_argument(
        "--runner-timeout",
        type=int,
        default=120,
        help="timeout seconds for cpu_reference_runner",
    )
    parser.add_argument("--prewarm", action="store_true", help="precompute key caches on startup")
    parser.add_argument("--keep-temp", action="store_true", help="keep temp TLWE file")
    parser.add_argument("--keep-outputs", action="store_true", help="keep GLWE outputs in /tmp")
    parser.add_argument(
        "--variants-json",
        default=os.environ.get(
            "CSD_VARIANTS_JSON",
            os.environ.get("CSD_BACKEND_VARIANTS_JSON", ""),
        ),
        help="Optional variants.json for multi-variant keysets (default: $CSD_VARIANTS_JSON)",
    )
    parser.add_argument("--log-level", default="INFO", help="logging level")
    return parser.parse_args(argv)
