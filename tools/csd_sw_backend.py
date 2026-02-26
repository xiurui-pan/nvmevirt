#!/usr/bin/env python3
"""
Software backend for nvmevirt CSD (vendor opcode 0xC0).

It speaks the same JSON line protocol as wop_host_ctrl.* and executes
TFHE WoPBS via one of the supported engines:
- CPU engine: `cpu_reference_runner` (host CPU baseline)
- GPU engine: `gpu_runtime_service` (UNIX socket bridge)

It reads TLWE from PRP1 physical address (or nvmevirt fallback staging)
and writes GLWE back to the physical destination address via /dev/mem.

Requirements:
- Run as root (needs /dev/mem).
- Provide keyset path (default: ../hpu_fpga_fin/tmp_assets/wop_keyset.bin).
- host_ctrl_socket_path must match nvmev.ko parameter.
"""

from __future__ import annotations

import argparse
import json
import logging
import mmap
import os
import signal
import socket
import struct
import subprocess
import sys
import time
import zipfile
import tempfile
from dataclasses import asdict, dataclass, is_dataclass, replace
from pathlib import Path
import threading
from typing import Dict, List, Optional, Set, Tuple

# Centralized gpu_runtime_service UNIX-socket IPC helper.
from csd_gpu_ipc import Descriptor as GpuIpcDescriptor
from csd_gpu_ipc import GpuServiceResult as GpuIpcResult
from csd_gpu_ipc import run_gpu_service as run_gpu_service_ipc

# Optional Step5 (PrivKS) software implementation (M6).
_HAVE_PRIVKS_STEP4 = False
try:
    from csd_privks_step4 import PrivksStep4  # type: ignore
    _HAVE_PRIVKS_STEP4 = True
except Exception:
    PrivksStep4 = None  # type: ignore[assignment]

# Optional PBS primitive split (M8: KSPBS micro-flow split).
_HAVE_KSPBS_SPLIT = False
try:
    from csd_kspbs_split_engine import KspbsSplitEngine  # type: ignore
    _HAVE_KSPBS_SPLIT = True
except Exception:
    KspbsSplitEngine = None  # type: ignore[assignment]

# Optional split helpers: backend KeySwitch_lv10 (VP/BE) reuse KSPBS tooling.
_HAVE_PREKS_LV10 = False
try:
    from csd_kspbs_split_common import PreksLv10  # type: ignore

    _HAVE_PREKS_LV10 = True
except Exception:
    PreksLv10 = None  # type: ignore[assignment]

# Optional OpenSSD-like FTL staging model (software, no hardware required).
_HAVE_FTL_EMU = False
try:
    from csd_ftl_emu import FtlEmu, FtlEmuConfig  # type: ignore

    _HAVE_FTL_EMU = True
except Exception:
    FtlEmu = None  # type: ignore[assignment]
    FtlEmuConfig = None  # type: ignore[assignment]

# Mirror RTL/TB addresses
TB_DESC_BASE_ADDR = 0x0020
TB_STATUS_BASE_ADDR = 0x0040
TB_ENTRY_STRIDE_BYTES = 0x20
TB_CTRL_CMD_ADDR = 0x0000
TB_CTRL_DESC_PTR_LO_ADDR = 0x0008
TB_CTRL_DESC_PTR_HI_ADDR = 0x000C

WOP_CTRL_CMD_MODE_SHIFT = 16
WOP_CTRL_CMD_DOORBELL_MASK = 0x8000_0000
WOP_CTRL_CMD_ACK_MASK = 0x4000_0000

WOP_STATUS_PENDING = 0x0000_0001
WOP_STATUS_COMPLETE = 0x0000_0002
WOP_STATUS_ERROR = 0x8000_0000

WORD_BYTES = 8  # torus64
PREMOD_WORD_BYTES = 4  # int32 (preModSwitch output)
# NOTE: nvmevirt packs flags into cdw11[7:2], so avoid bits [1:0].
FLAG_FUNC_CONCRETE = 0x04
# FunctionEval(mode=3): reserve op=0x09 (flags=0x24) for Concrete payload execution via gpu_runtime_service.
# Keep bit7 clear to avoid nvmevirt step5_only semantics.
FLAG_FUNC_CONCRETE_GPU_OP = 0x09
FLAG_FUNC_CONCRETE_GPU = (FLAG_FUNC_CONCRETE_GPU_OP << 2) & 0xFC
FLAG_STEP5_ONLY = 0x80
FLAG_STEP4_ONLY = 0x40
FLAG_PREMOD_INPUT = 0x20
# FunctionEval(mode=3): request backend-orchestrated staged softmax via gpu_runtime_service.
# This is a trigger flag carried by nvmevirt descriptor; backend will not forward it to GPU.
FLAG_FUNC_STAGED = 0x10
# Backward-compatible alias (older name kept for log/search stability).
FLAG_FUNC_SPLIT = FLAG_FUNC_STAGED
# Backend-orchestrated split micro-flows (backend-only trigger; do not forward to GPU).
# Note: flag meanings are mode-dependent (mode=0 VP split, mode=3 KSPBS split).
FLAG_BACKEND_SPLIT = 0x08
# FunctionEval(mode=3): request backend-orchestrated KSPBS micro-flow split (M8).
# When combined with FLAG_FUNC_STAGED (0x10), run staged softmax with KSPBS split options.
FLAG_FUNC_KSPBS_SPLIT = FLAG_BACKEND_SPLIT
# VP(mode=0): request backend KeySwitch_lv10 split (GPU biglut-only -> backend KS+premod -> GPU WoKS).
FLAG_VP_KS_ON_BACKEND = FLAG_BACKEND_SPLIT
# BE(mode=1): request backend KeySwitch_lv10(gpbs) split (GPU bit_extract-only -> backend KS+premod -> GPU WoKS).
FLAG_BE_KS_ON_BACKEND = FLAG_BACKEND_SPLIT
# Variant selection (optional): use tlwe_words matching by default; flags[4:2] can override
# when CSD_VARIANT_BY_FLAGS=1 and backend-split flags are not in use.
VARIANT_FLAG_SHIFT = 2
VARIANT_FLAG_MASK = 0x1C

CONCRETE_PAYLOAD_MAGIC = b"CSDCML01"
CONCRETE_PAYLOAD_VERSION = 1
CONCRETE_VALUE_HEADER_BYTES = 64


def _env_enabled(name: str, default: str = "0") -> bool:
    value = str(os.environ.get(name, default))
    return value not in ("0", "", "false", "False")


def _prefer_concrete_gpu(flags: int) -> bool:
    if (int(flags) & int(FLAG_FUNC_CONCRETE_GPU)) == int(FLAG_FUNC_CONCRETE_GPU):
        return True
    executor = str(os.environ.get("CSD_DEEPNN_FHE_EXECUTOR", "")).strip().lower()
    return executor in ("gpu_service", "gpu-runtime", "gpu", "gpu_runtime_service")


def _pad_payload(payload: bytes, target_bytes: int) -> bytes:
    if len(payload) >= target_bytes:
        return payload[:target_bytes]
    return payload + (b"\x00" * (target_bytes - len(payload)))

def _qwords_to_bytes(qwords: List[int]) -> bytes:
    return b"".join(struct.pack("<Q", q & 0xFFFF_FFFF_FFFF_FFFF) for q in qwords)


def _bytes_to_qwords(buf: bytes) -> List[int]:
    assert len(buf) % 8 == 0
    return list(struct.unpack("<" + "Q" * (len(buf) // 8), buf))


def _pack_concrete_payload(chunks: List[bytes]) -> bytes:
    count = len(chunks)
    header = struct.pack("<8sII", CONCRETE_PAYLOAD_MAGIC, CONCRETE_PAYLOAD_VERSION, count)
    sizes = struct.pack("<" + "I" * count, *[len(c) for c in chunks]) if count else b""
    return header + sizes + b"".join(chunks)


def _unpack_concrete_payload(payload: bytes) -> List[bytes]:
    if len(payload) < 16:
        raise RuntimeError("concrete payload too short")
    magic, version, count = struct.unpack_from("<8sII", payload, 0)
    if magic != CONCRETE_PAYLOAD_MAGIC:
        raise RuntimeError(f"concrete payload magic mismatch: {magic!r}")
    if int(version) != int(CONCRETE_PAYLOAD_VERSION):
        raise RuntimeError(f"concrete payload version mismatch: {version}")
    offset = 16
    sizes: Tuple[int, ...] = ()
    if count:
        sizes = struct.unpack_from("<" + "I" * count, payload, offset)
        offset += 4 * count
    chunks: List[bytes] = []
    for size in sizes:
        end = offset + int(size)
        if end > len(payload):
            raise RuntimeError("concrete payload length mismatch")
        chunks.append(payload[offset:end])
        offset = end
    return chunks


def _read_concrete_specs(server_zip: Path) -> dict:
    with zipfile.ZipFile(server_zip) as zf:
        if "client.specs.json" not in zf.namelist():
            raise RuntimeError("client.specs.json missing in server.zip")
        return json.loads(zf.read("client.specs.json"))


def _pick_concrete_circuit(specs: dict, func_name: str | None) -> dict:
    circuits = specs.get("circuits", [])
    if not circuits:
        raise RuntimeError("no circuits in client specs")
    if func_name:
        for circuit in circuits:
            if circuit.get("name") == func_name:
                return circuit
        raise RuntimeError(f"function not found in client specs: {func_name}")
    return circuits[0]


def _concrete_entries_for_kind(circuit: dict, kind: str) -> List[dict]:
    if kind == "input":
        return list(circuit.get("inputs", []))
    if kind == "output":
        return list(circuit.get("outputs", []))
    raise RuntimeError(f"unknown concrete kind: {kind}")


def _concrete_lwe_info(entry: dict) -> Tuple[int, str]:
    type_info = entry.get("typeInfo", {})
    if "lweCiphertext" not in type_info:
        raise RuntimeError("entry is not lweCiphertext")
    lwe = type_info["lweCiphertext"]
    lwe_dim = int(lwe["encryption"]["lweDimension"])
    compression = str(lwe.get("compression", "none"))
    return lwe_dim, compression


def _extract_concrete_raw_lwe(chunk: bytes, lwe_dim: int, header_bytes: int) -> bytes:
    raw_bytes = (int(lwe_dim) + 1) * WORD_BYTES
    end = header_bytes + raw_bytes
    if end > len(chunk):
        raise RuntimeError("concrete chunk too short for raw LWE")
    return chunk[header_bytes:end]


@dataclass
class Descriptor:
    cmd_id: int
    mode: int
    flags: int
    tlwe_src_addr: int
    glwe_dst_addr: int
    gpu_shared_addr: int
    tlwe_words: int
    glwe_words: int


GpuServiceResult = GpuIpcResult


_MAGIC = b"WOPKEY\x00\x00"
_HEADER_FMT_V1 = "<8s" + "I" * 13 + "Q" * 8 + "I" * 11  # 168 bytes
_HEADER_FMT_V2 = "<8s" + "I" * 14 + "Q" * 8 + "I" * 11  # 172 bytes (adds glwe_dimension)
_HEADER_PREFIX = struct.Struct("<8sI")
_HEADER_MAX_SIZE = max(struct.calcsize(_HEADER_FMT_V1), struct.calcsize(_HEADER_FMT_V2))


@dataclass(frozen=True)
class KeysetMeta:
    n_lvl0: int
    n_lvl1: int
    n_lvl2: int
    glwe_dimension: int


def _read_keyset_meta(path: Path) -> KeysetMeta:
    with Path(path).resolve().open("rb") as f:
        raw = f.read(_HEADER_MAX_SIZE)
    if len(raw) < _HEADER_PREFIX.size:
        raise RuntimeError(f"keyset header too short: {path} ({len(raw)} bytes)")
    magic, version = _HEADER_PREFIX.unpack_from(raw)
    if magic != _MAGIC:
        raise RuntimeError(f"keyset magic mismatch: {path} (got={magic!r})")
    if version == 1:
        fmt = _HEADER_FMT_V1
    elif version == 2:
        fmt = _HEADER_FMT_V2
    else:
        raise RuntimeError(f"unsupported keyset version: {version}")
    header_size = struct.calcsize(fmt)
    if len(raw) < header_size:
        raise RuntimeError(f"keyset header too short: {path} ({len(raw)} bytes, need {header_size})")

    vals = struct.unpack_from(fmt, raw)
    u32_count = 12 if version == 1 else 13
    u32 = vals[2 : 2 + u32_count]
    if version == 1:
        (
            _flags,
            n_lvl0,
            n_lvl1,
            n_lvl2,
            _ell_lvl2,
            _ks_length_lvl21,
            _ks_basebit_lvl21,
            _kslength_lvl10,
            _ksbasebit_lvl10,
            _kslength_lvl10_gpbs,
            _ksbasebit_lvl10_gpbs,
            _reserved32,
        ) = u32
        glwe_dimension = 1
    else:
        (
            _flags,
            n_lvl0,
            n_lvl1,
            n_lvl2,
            glwe_dimension,
            _ell_lvl2,
            _ks_length_lvl21,
            _ks_basebit_lvl21,
            _kslength_lvl10,
            _ksbasebit_lvl10,
            _kslength_lvl10_gpbs,
            _ksbasebit_lvl10_gpbs,
            _reserved32,
        ) = u32
    return KeysetMeta(
        n_lvl0=int(n_lvl0),
        n_lvl1=int(n_lvl1),
        n_lvl2=int(n_lvl2),
        glwe_dimension=int(glwe_dimension),
    )


@dataclass(frozen=True)
class VariantSpec:
    variant_id: int
    name: str
    keyset: Path
    cpu_runner: Path
    gpu_socket: str
    gpu_timeout: int
    n_lvl0: int
    n_lvl1: int
    n_lvl2: int
    glwe_dimension: int

    @property
    def tlwe_words_lvl0(self) -> int:
        return int(self.n_lvl0) + 1

    @property
    def vp_words(self) -> int:
        return (int(self.n_lvl1) + 1) * 20

    @property
    def cb_step4_words(self) -> int:
        return int(self.n_lvl2) + 1


class CsdBackend:
    def __init__(self, args: argparse.Namespace):
        self.socket_path = args.socket
        self.engine = args.engine
        self.keyset = Path(args.keyset).resolve()
        self.cpu_runner = Path(args.cpu_runner).resolve()
        self.gpu_socket = args.gpu_socket
        self.gpu_timeout = args.gpu_timeout
        self.keep_temp = args.keep_temp
        self.keep_outputs = args.keep_outputs
        self.timeout = args.runner_timeout
        self.prewarm = args.prewarm
        self.mem_fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
        self.mem_page = mmap.PAGESIZE
        # Host_ctrl "TB" memory is 4x u64 qwords per address (32B).
        # IMPORTANT: Values are stored as qwords in the same order/layout
        # as nvmevirt's wop_pack_{desc,status}_qwords() (SV packed layout).
        self.tb_mem: Dict[int, bytes] = {}
        self.tb_mem_lock = threading.Lock()
        self.slot_cmd_id: Dict[int, int] = {}
        self._ring_lock = threading.Lock()
        self._ring_busy_mask = 0  # bit[i]=1 => slot i busy (released by ACK)
        self._ring_release_count = 0
        self._listen_sock: Optional[socket.socket] = None
        self._client_sock: Optional[socket.socket] = None
        self._prewarmed = False
        self._privks_step4_cache: Dict[Path, object] = {}
        self._kspbs_split_cache: Dict[Tuple[Path, str], object] = {}
        self._vp_preks_cache: Dict[Path, object] = {}
        self._be_preks_gpbs_cache: Dict[Path, object] = {}
        self._cache_log_once: Set[Tuple[str, str]] = set()
        self._privks_step4 = None
        self._kspbs_split = None
        self._ftl_emu: Optional[object] = None
        self._variants: List[VariantSpec] = []
        self._variant_by_id: Dict[int, VariantSpec] = {}
        self._variant_default: Optional[VariantSpec] = None
        self._func_variant: Optional[VariantSpec] = None
        self._concrete_server_dir = os.environ.get("CSD_DEEPNN_SERVER_DIR", "").strip()
        self._concrete_eval_keys_path = os.environ.get("CSD_DEEPNN_EVAL_KEYS", "").strip()
        self._concrete_func_name = os.environ.get("CSD_DEEPNN_FUNC_NAME", "").strip()
        self._concrete_server = None
        self._concrete_eval_keys = None
        self._concrete_fhe = None
        self._concrete_specs = None
        self._concrete_variant_auto: Optional[VariantSpec] = None
        self._last_variant_log: Optional[Tuple[int, str]] = None
        self._concrete_header_bytes = int(
            os.environ.get("CSD_DEEPNN_CONCRETE_HEADER_BYTES", str(CONCRETE_VALUE_HEADER_BYTES))
        )
        self._concrete_lock = threading.Lock()
        self.no_fallback = _env_enabled("CSD_NO_FALLBACK")
        self._pipeline_trace = _env_enabled("CSD_PIPELINE_TRACE")
        self._pipeline_trace_out = os.environ.get("CSD_PIPELINE_TRACE_OUT", "").strip()
        self._pipeline_trace_lock = threading.Lock()
        if self._pipeline_trace and self._pipeline_trace_out:
            trace_path = Path(self._pipeline_trace_out).expanduser()
            if trace_path.parent:
                trace_path.parent.mkdir(parents=True, exist_ok=True)
            if not trace_path.exists():
                trace_path.write_text(
                    "# cmd_id mode flags tlwe_bytes glwe_bytes "
                    "t_start t_in_end t_compute_start t_compute_end t_out_start t_out_end "
                    "io_in_ns compute_ns io_out_ns total_ns error\n"
                )

        self._init_ftl_emu()
        self._init_variants(args.variants_json)

    def _emit_pipeline_trace(
        self,
        *,
        desc: Descriptor,
        tlwe_bytes: int,
        glwe_bytes: int,
        t_start: int,
        t_in_end: int,
        t_compute_start: int,
        t_compute_end: int,
        t_out_start: int,
        t_out_end: int,
        error: int = 0,
    ) -> None:
        if not self._pipeline_trace:
            return

        def _delta(a: int, b: int) -> int:
            if a < 0 or b < 0:
                return -1
            return int(b - a)

        io_in_ns = _delta(t_start, t_in_end)
        compute_ns = _delta(t_compute_start, t_compute_end)
        io_out_ns = _delta(t_out_start, t_out_end)
        total_ns = _delta(t_start, t_out_end)

        fields = [
            ("cmd_id", int(desc.cmd_id)),
            ("mode", int(desc.mode)),
            ("flags", f"0x{int(desc.flags):02x}"),
            ("tlwe_bytes", int(tlwe_bytes)),
            ("glwe_bytes", int(glwe_bytes)),
            ("t_start", int(t_start)),
            ("t_in_end", int(t_in_end)),
            ("t_compute_start", int(t_compute_start)),
            ("t_compute_end", int(t_compute_end)),
            ("t_out_start", int(t_out_start)),
            ("t_out_end", int(t_out_end)),
            ("io_in_ns", int(io_in_ns)),
            ("compute_ns", int(compute_ns)),
            ("io_out_ns", int(io_out_ns)),
            ("total_ns", int(total_ns)),
            ("error", int(error)),
        ]
        line = " ".join(f"{k}={v}" for k, v in fields)
        logging.info("[PIPELINE] %s", line)
        if not self._pipeline_trace_out:
            return
        with self._pipeline_trace_lock:
            with open(self._pipeline_trace_out, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def _log_cache_hit_once(self, tag: str, key: str) -> None:
        token = (tag, key)
        if token in self._cache_log_once:
            return
        self._cache_log_once.add(token)
        logging.info("cache hit: %s (%s)", tag, key)

    def _init_variants(self, variants_json: str) -> None:
        path = Path(variants_json).expanduser() if variants_json else None
        if not path or not path.exists():
            self._variant_default = VariantSpec(
                variant_id=0,
                name="default",
                keyset=self.keyset,
                cpu_runner=self.cpu_runner,
                gpu_socket=self.gpu_socket,
                gpu_timeout=int(self.gpu_timeout),
                n_lvl0=_read_keyset_meta(self.keyset).n_lvl0,
                n_lvl1=_read_keyset_meta(self.keyset).n_lvl1,
                n_lvl2=_read_keyset_meta(self.keyset).n_lvl2,
                glwe_dimension=_read_keyset_meta(self.keyset).glwe_dimension,
            )
            return

        obj = json.loads(path.read_text())
        records = obj.get("variants", obj) if isinstance(obj, dict) else obj
        if not isinstance(records, list):
            raise RuntimeError(f"variants_json must be list or dict with 'variants': {path}")

        for idx, item in enumerate(records):
            if not isinstance(item, dict):
                raise RuntimeError(f"invalid variant entry at index {idx}: {item!r}")
            keyset = Path(item.get("keyset", "")).expanduser().resolve()
            if not keyset.exists():
                raise RuntimeError(f"variant keyset missing: {keyset}")
            meta = _read_keyset_meta(keyset)
            variant_id = int(item.get("id", idx))
            name = str(item.get("name", keyset.stem))
            cpu_runner = Path(item.get("cpu_runner", self.cpu_runner)).expanduser().resolve()
            gpu_socket = str(item.get("gpu_socket", self.gpu_socket))
            gpu_timeout = int(item.get("gpu_timeout", self.gpu_timeout))
            spec = VariantSpec(
                variant_id=variant_id,
                name=name,
                keyset=keyset,
                cpu_runner=cpu_runner,
                gpu_socket=gpu_socket,
                gpu_timeout=gpu_timeout,
                n_lvl0=meta.n_lvl0,
                n_lvl1=meta.n_lvl1,
                n_lvl2=meta.n_lvl2,
                glwe_dimension=meta.glwe_dimension,
            )
            if variant_id in self._variant_by_id:
                raise RuntimeError(f"duplicate variant id {variant_id} in {path}")
            self._variant_by_id[variant_id] = spec
            self._variants.append(spec)

        if not self._variants:
            raise RuntimeError(f"no variants found in {path}")
        self._variant_default = self._variants[0]

        func_variant_id = os.environ.get("CSD_FUNC_VARIANT_ID", "").strip()
        if func_variant_id:
            try:
                func_id = int(func_variant_id)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"invalid CSD_FUNC_VARIANT_ID={func_variant_id!r}") from exc
            self._func_variant = self._variant_by_id.get(func_id)
            if self._func_variant is None and self.no_fallback:
                raise RuntimeError(f"CSD_FUNC_VARIANT_ID not found in variants: {func_variant_id}")
        if self._func_variant is None:
            self._func_variant = self._variant_default

    def _select_variant_for_concrete(self, desc: Descriptor) -> Optional[VariantSpec]:
        auto = os.environ.get("CSD_DEEPNN_FUNC_VARIANT_AUTO", "1") not in ("0", "", "false", "False")
        if not auto:
            return None
        if self._concrete_variant_auto is not None:
            return self._concrete_variant_auto
        if not self._variants:
            return None
        try:
            specs = self._load_concrete_specs_cached()
            circuit = _pick_concrete_circuit(specs, self._concrete_func_name or None)
            input_dims: List[int] = []
            output_dims: List[int] = []
            for entry in _concrete_entries_for_kind(circuit, "input"):
                try:
                    lwe_dim, _ = _concrete_lwe_info(entry)
                except Exception:
                    continue
                if int(lwe_dim) > 0:
                    input_dims.append(int(lwe_dim))
            for entry in _concrete_entries_for_kind(circuit, "output"):
                try:
                    lwe_dim, _ = _concrete_lwe_info(entry)
                except Exception:
                    continue
                if int(lwe_dim) > 0:
                    output_dims.append(int(lwe_dim))
            if not input_dims and not output_dims:
                return None
            req_in = max(input_dims) if input_dims else 0
            req_out = max(output_dims) if output_dims else 0
            use_n0 = req_in > 0
            if use_n0:
                max_n0 = max((int(v.n_lvl0) for v in self._variants), default=0)
                if max_n0 < req_in:
                    if self.no_fallback:
                        raise RuntimeError(
                            "concrete variant auto-select: relax n_lvl0 not allowed under CSD_NO_FALLBACK=1"
                        )
                    use_n0 = False
                    logging.warning(
                        "concrete variant auto-select: relax n_lvl0 (req_in=%d max_n_lvl0=%d)",
                        int(req_in),
                        int(max_n0),
                    )
            best: Optional[VariantSpec] = None
            best_score: Optional[int] = None
            for spec in self._variants:
                n2 = int(spec.n_lvl2)
                k = int(spec.glwe_dimension)
                if k <= 0:
                    k = 1
                allowed_lwe = n2 * (k + 1)
                if use_n0 and int(spec.n_lvl0) < req_in:
                    continue
                if req_out and allowed_lwe < req_out:
                    continue
                score = 0
                if use_n0:
                    score += int(spec.n_lvl0) - req_in
                if req_out:
                    score += allowed_lwe - req_out
                if best is None or score < best_score:  # type: ignore[operator]
                    best = spec
                    best_score = score
            if best is None:
                if self.no_fallback:
                    raise RuntimeError(
                        f"concrete variant auto-select fallback disallowed (in_lwe={int(req_in)} out_lwe={int(req_out)})"
                    )
                logging.warning(
                    "concrete variant auto-select fallback: no variant meets in_lwe=%d out_lwe=%d",
                    int(req_in),
                    int(req_out),
                )
                best = min(
                    self._variants,
                    key=lambda s: abs(int(s.n_lvl0) - req_in)
                    + abs((int(s.n_lvl2) * (int(s.glwe_dimension) + 1)) - req_out),
                )
            self._concrete_variant_auto = best
            logging.info(
                "concrete variant auto-select: in_lwe=%d out_lwe=%d use_n_lvl0=%d desc_cmd=%d -> %s",
                int(req_in),
                int(req_out),
                1 if use_n0 else 0,
                int(desc.cmd_id),
                best.name,
            )
            return best
        except Exception as exc:  # noqa: BLE001
            if self.no_fallback:
                raise RuntimeError(f"concrete variant auto-select failed under no-fallback: {exc}") from exc
            logging.warning("concrete variant auto-select failed: %s", exc)
            return None

    def _select_variant(self, desc: Descriptor) -> VariantSpec:
        if not self._variant_default:
            raise RuntimeError("variant default not initialized")
        if not self._variants:
            return self._variant_default

        if desc.mode == 3 and (desc.flags & FLAG_FUNC_CONCRETE) != 0:
            picked = self._select_variant_for_concrete(desc)
            if picked is not None:
                self._log_variant_selection(picked, reason="concrete_auto", desc=desc)
                return picked
            if os.environ.get("CSD_FUNC_VARIANT_ID", "").strip():
                picked = self._func_variant or self._variant_default
                self._log_variant_selection(picked, reason="func_variant_id", desc=desc)
                return picked
            picked = self._func_variant or self._variant_default
            self._log_variant_selection(picked, reason="func_variant_default", desc=desc)
            return picked

        if desc.mode == 3:
            softmax_variant_id = os.environ.get("CSD_SOFTMAX_VARIANT_ID", "").strip()
            if softmax_variant_id:
                try:
                    softmax_id = int(softmax_variant_id)
                except Exception:
                    softmax_id = None
                if softmax_id is not None and softmax_id in self._variant_by_id:
                    picked = self._variant_by_id[softmax_id]
                    self._log_variant_selection(picked, reason="softmax_variant_id", desc=desc)
                    return picked
                if self.no_fallback:
                    raise RuntimeError(
                        f"softmax variant id not found in variants under no-fallback: {softmax_variant_id}"
                    )
                logging.warning(
                    "softmax variant id not found in variants: %s (fallback to func/default)",
                    softmax_variant_id,
                )
            picked = self._func_variant or self._variant_default
            self._log_variant_selection(picked, reason="func_variant", desc=desc)
            return picked

        use_flag_override = os.environ.get("CSD_VARIANT_BY_FLAGS", "0") not in ("0", "", "false", "False")
        if use_flag_override and (desc.flags & FLAG_BACKEND_SPLIT) == 0:
            vid = (int(desc.flags) & VARIANT_FLAG_MASK) >> VARIANT_FLAG_SHIFT
            if vid in self._variant_by_id:
                picked = self._variant_by_id[vid]
                self._log_variant_selection(picked, reason="flag_bits", desc=desc)
                return picked

        for spec in self._variants:
            if int(desc.tlwe_words) == spec.tlwe_words_lvl0:
                self._log_variant_selection(spec, reason="tlwe_words", desc=desc)
                return spec

        if self.no_fallback:
            raise RuntimeError(
                f"variant fallback disallowed under no-fallback (tlwe_words={int(desc.tlwe_words)})"
            )
        logging.warning(
            "variant fallback: no tlwe_words match (tlwe_words=%d); using default=%s",
            int(desc.tlwe_words),
            self._variant_default.name,
        )
        self._log_variant_selection(self._variant_default, reason="fallback_default", desc=desc)
        return self._variant_default

    def _log_variant_selection(self, spec: VariantSpec, *, reason: str, desc: Descriptor) -> None:
        key = (int(spec.variant_id), str(reason))
        if key == self._last_variant_log:
            return
        self._last_variant_log = key
        logging.info(
            "variant select: reason=%s id=%d name=%s n0=%d n1=%d n2=%d K=%d mode=%d flags=0x%02x tlwe=%d glwe=%d",
            reason,
            int(spec.variant_id),
            spec.name,
            int(spec.n_lvl0),
            int(spec.n_lvl1),
            int(spec.n_lvl2),
            int(spec.glwe_dimension),
            int(desc.mode),
            int(desc.flags),
            int(desc.tlwe_words),
            int(desc.glwe_words),
        )

    def _get_vp_preks(self, keyset: Path) -> "PreksLv10":
        if not _HAVE_PREKS_LV10:
            raise RuntimeError("VP split requested but PreksLv10 import failed (missing numpy?)")
        keyset = Path(keyset).resolve()
        cached = self._vp_preks_cache.get(keyset)
        if cached is not None:
            self._log_cache_hit_once("vp_preks", str(keyset))
            return cached  # type: ignore[return-value]
        preks = PreksLv10(keyset, is_gpbs=False)
        self._vp_preks_cache[keyset] = preks
        return preks  # type: ignore[return-value]

    def _get_be_preks_gpbs(self, keyset: Path) -> "PreksLv10":
        if not _HAVE_PREKS_LV10:
            raise RuntimeError("BE split requested but PreksLv10 import failed (missing numpy?)")
        keyset = Path(keyset).resolve()
        cached = self._be_preks_gpbs_cache.get(keyset)
        if cached is not None:
            self._log_cache_hit_once("be_preks_gpbs", str(keyset))
            return cached  # type: ignore[return-value]
        preks = PreksLv10(keyset, is_gpbs=True)
        self._be_preks_gpbs_cache[keyset] = preks
        return preks  # type: ignore[return-value]

    def _run_vp_split_ks_on_backend(
        self,
        desc: Descriptor,
        tlwe_data: bytes,
        *,
        variant: VariantSpec,
    ) -> Tuple[bytes, int, int, int]:
        """
        VP (mode=0) split prototype:
          - GPU: biglut-only (output lvl1 LWE, 1025 words)
          - Backend: KeySwitch_lv10 (lvl1->lvl0) + preModSwitch (int32)
          - GPU: WoKS (mode=0, premod_input=1) -> lvl2 LWE/GLWE (2049 words)
        """
        if int(desc.mode) != 0:
            raise RuntimeError(f"VP split expects mode=0, got mode={desc.mode}")
        if (int(desc.flags) & int(FLAG_VP_KS_ON_BACKEND)) == 0:
            raise RuntimeError("VP split not requested (missing FLAG_VP_KS_ON_BACKEND)")
        if (int(desc.flags) & int(FLAG_STEP5_ONLY)) != 0:
            raise RuntimeError("VP split expects step5_only=0")

        words_lvl1 = int(variant.n_lvl1) + 1
        words_lvl0 = int(variant.n_lvl0) + 1

        start_ns = time.time_ns()

        gpu_base_flags = int(desc.flags) & (~int(FLAG_VP_KS_ON_BACKEND))

        # 1) GPU biglut-only: glwe_words=1025 returns selected lvl1 LWE payload.
        biglut_desc = replace(desc, glwe_words=words_lvl1, flags=int(gpu_base_flags))
        biglut_res = self._run_gpu_service(
            biglut_desc,
            tlwe_data,
            gpu_socket=variant.gpu_socket,
            gpu_timeout=variant.gpu_timeout,
            tlwe_word_bytes=WORD_BYTES,
            glwe_word_bytes=WORD_BYTES,
            variant_id=variant.variant_id,
        )
        biglut_ns = int(biglut_res.latency_ns)
        if len(biglut_res.payload) < words_lvl1 * WORD_BYTES:
            raise RuntimeError("VP split biglut output too short")

        # 2) Backend KeySwitch + premod.
        ks_start_ns = time.time_ns()
        preks = self._get_vp_preks(variant.keyset)
        lvl0_ks = preks.run_batch_bytes(biglut_res.payload, word_bytes=int(WORD_BYTES))
        ks_ns = time.time_ns() - ks_start_ns
        if len(lvl0_ks) != words_lvl0 * WORD_BYTES:
            raise RuntimeError(
                f"VP split KeySwitch output size mismatch: got={len(lvl0_ks)} expect={words_lvl0 * WORD_BYTES}"
            )

        premod_start_ns = time.time_ns()
        premod = self._compute_cb_premod(lvl0_ks, words_lvl0, variant.n_lvl2)
        premod_ns = time.time_ns() - premod_start_ns
        if len(premod) != words_lvl0 * PREMOD_WORD_BYTES:
            raise RuntimeError(
                f"VP split premod size mismatch: got={len(premod)} expect={words_lvl0 * PREMOD_WORD_BYTES}"
            )

        # 3) GPU WoKS: mode=0 with tlwe_words=501 routes to direct WoKS path (premod_input=1).
        woks_desc = replace(
            desc,
            tlwe_words=words_lvl0,
            flags=int(gpu_base_flags) | int(FLAG_PREMOD_INPUT),
        )
        woks_res = self._run_gpu_service(
            woks_desc,
            premod,
            gpu_socket=variant.gpu_socket,
            gpu_timeout=variant.gpu_timeout,
            tlwe_word_bytes=PREMOD_WORD_BYTES,
            glwe_word_bytes=WORD_BYTES,
            variant_id=variant.variant_id,
        )

        total_ns = int(time.time_ns() - start_ns)
        logging.info(
            "metrics cmd=%d mode=%d flags=0x%02x vp_split=1 biglut_ns=%d ks_ns=%d premod_ns=%d woks_ns=%d gpu_total_ns=%d",
            int(desc.cmd_id),
            int(desc.mode),
            int(desc.flags),
            int(biglut_ns),
            int(ks_ns),
            int(premod_ns),
            int(woks_res.woks_ns),
            int(total_ns),
        )
        return woks_res.payload, int(total_ns), int(woks_res.error_code), int(woks_res.golden_mismatch)

    def _run_be_split_ks_on_backend(
        self,
        desc: Descriptor,
        tlwe_data: bytes,
        *,
        variant: VariantSpec,
    ) -> Tuple[bytes, int, int, int]:
        """
        BE (mode=1) split prototype:
          - GPU: bit_extract-only (output lvl1 LWE, 1025 words)
          - Backend: KeySwitch_lv10 (gpbs, lvl1->lvl0) + preModSwitch (int32)
          - GPU: WoKS (mode=1, premod_input=1) -> lvl2 LWE/GLWE (2049 words)
        """
        if int(desc.mode) != 1:
            raise RuntimeError(f"BE split expects mode=1, got mode={desc.mode}")
        if (int(desc.flags) & int(FLAG_BE_KS_ON_BACKEND)) == 0:
            raise RuntimeError("BE split not requested (missing FLAG_BE_KS_ON_BACKEND)")
        if (int(desc.flags) & int(FLAG_STEP5_ONLY)) != 0:
            raise RuntimeError("BE split expects step5_only=0")

        words_lvl1 = int(variant.n_lvl1) + 1
        words_lvl0 = int(variant.n_lvl0) + 1

        start_ns = time.time_ns()
        gpu_base_flags = int(desc.flags) & (~int(FLAG_BE_KS_ON_BACKEND))

        # 1) GPU bit_extract-only: glwe_words=1025 returns lvl1 LWE payload.
        bitext_desc = replace(desc, glwe_words=words_lvl1, flags=int(gpu_base_flags))
        bitext_res = self._run_gpu_service(
            bitext_desc,
            tlwe_data,
            gpu_socket=variant.gpu_socket,
            gpu_timeout=variant.gpu_timeout,
            tlwe_word_bytes=WORD_BYTES,
            glwe_word_bytes=WORD_BYTES,
            variant_id=variant.variant_id,
        )
        bitext_ns = int(bitext_res.latency_ns)
        if len(bitext_res.payload) < words_lvl1 * WORD_BYTES:
            raise RuntimeError("BE split bit_extract output too short")

        # 2) Backend KeySwitch + premod.
        ks_start_ns = time.time_ns()
        preks = self._get_be_preks_gpbs(variant.keyset)
        lvl0_ks = preks.run_batch_bytes(bitext_res.payload, word_bytes=int(WORD_BYTES))
        ks_ns = time.time_ns() - ks_start_ns
        if len(lvl0_ks) != words_lvl0 * WORD_BYTES:
            raise RuntimeError(
                f"BE split KeySwitch output size mismatch: got={len(lvl0_ks)} expect={words_lvl0 * WORD_BYTES}"
            )

        premod_start_ns = time.time_ns()
        premod = self._compute_cb_premod(lvl0_ks, words_lvl0, variant.n_lvl2)
        premod_ns = time.time_ns() - premod_start_ns
        if len(premod) != words_lvl0 * PREMOD_WORD_BYTES:
            raise RuntimeError(
                f"BE split premod size mismatch: got={len(premod)} expect={words_lvl0 * PREMOD_WORD_BYTES}"
            )

        # 3) GPU WoKS: mode=1 with tlwe_words=501 routes to CB/BE/VP common WoKS path (premod_input=1).
        woks_desc = replace(
            desc,
            tlwe_words=words_lvl0,
            flags=int(gpu_base_flags) | int(FLAG_PREMOD_INPUT),
        )
        woks_res = self._run_gpu_service(
            woks_desc,
            premod,
            gpu_socket=variant.gpu_socket,
            gpu_timeout=variant.gpu_timeout,
            tlwe_word_bytes=PREMOD_WORD_BYTES,
            glwe_word_bytes=WORD_BYTES,
            variant_id=variant.variant_id,
        )

        total_ns = int(time.time_ns() - start_ns)
        logging.info(
            "metrics cmd=%d mode=%d flags=0x%02x be_split=1 bitext_ns=%d ks_ns=%d premod_ns=%d woks_ns=%d gpu_total_ns=%d",
            int(desc.cmd_id),
            int(desc.mode),
            int(desc.flags),
            int(bitext_ns),
            int(ks_ns),
            int(premod_ns),
            int(woks_res.woks_ns),
            int(total_ns),
        )
        return woks_res.payload, int(total_ns), int(woks_res.error_code), int(woks_res.golden_mismatch)

    def _init_ftl_emu(self) -> None:
        enable = os.environ.get("CSD_FTL_EMU", "0").strip() not in ("0", "false", "False", "")
        if not enable:
            return
        if not _HAVE_FTL_EMU:
            logging.warning("CSD_FTL_EMU=1 but csd_ftl_emu import failed; disable FTL emu")
            return

        def env_has(name: str) -> bool:
            raw = os.environ.get(name)
            return raw is not None and raw.strip() != ""

        def env_int(name: str, default: int) -> int:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return int(default)
            try:
                return int(raw, 0)
            except Exception:  # noqa: BLE001
                logging.warning("[FTL_EMU][CFG] invalid int %s=%r, using default=%d", name, raw, default)
                return int(default)

        def env_int_alias(primary: str, aliases: list[str], default: int) -> int:
            if env_has(primary):
                return env_int(primary, default)
            for name in aliases:
                if env_has(name):
                    return env_int(name, default)
            return int(default)

        def env_float(name: str, default: float) -> float:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return float(default)
            try:
                return float(raw)
            except Exception:  # noqa: BLE001
                logging.warning("[FTL_EMU][CFG] invalid float %s=%r, using default=%f", name, raw, default)
                return float(default)

        profile = os.environ.get("CSD_FTL_PROFILE", os.environ.get("CSD_FTL_PROFILE_NAME", "daisyplus")).strip()
        use_ssd_params = any(
            env_has(name)
            for name in (
                "CSD_FTL_SECSZ",
                "CSD_FTL_SECS_PER_PG",
                "CSD_FTL_PGSZ",
                "CSD_FTL_PGS_PER_BLK",
                "CSD_FTL_FLASHPGS_PER_BLK",
                "CSD_FTL_BLKS_PER_PL",
                "CSD_FTL_PLS_PER_LUN",
                "CSD_FTL_LUNS_PER_CH",
                "CSD_FTL_NCHS",
                "CSD_FTL_PG_RD_LAT",
                "CSD_FTL_PG_4KB_RD_LAT",
                "CSD_FTL_PG_WR_LAT",
                "CSD_FTL_BLK_ER_LAT",
                "CSD_FTL_FW_RD_LAT",
                "CSD_FTL_FW_4KB_RD_LAT",
                "CSD_FTL_FW_WBUF_LAT0",
                "CSD_FTL_FW_WBUF_LAT1",
            )
        )
        # DaisyPlus-ish defaults (matching docs/mock_gpu_perf_plan.md conventions).
        defaults = {
            "channels": 8,
            "page_words": 256,
            "window_bytes": 4096,
            "cycle_ns": 5,
            "tlwe_base_cycles": 2000,
            "tlwe_miss_penalty": 5200,
            "glwe_base_cycles": 4800,
            "glwe_miss_penalty": 5200,
            "hit_bonus_cycles": 0,
            "conflict_cycles": 0,
            "flash_page_words": 256,
            "flash_block_pages": 256,
            "flash_blocks_per_plane": 1024,
            "flash_planes_per_lun": 2,
            "flash_luns_per_ch": 8,
            "flash_read_cycles": 6000,
            "flash_prog_cycles": 12000,
            "flash_erase_cycles": 30000,
            "gc_threshold": 0.70,
            "gc_high_threshold": 0.85,
            "waf_target": 1.20,
        }
        if profile and profile.lower() != "daisyplus":
            logging.info("[FTL_EMU][CFG] unknown profile=%s; using daisyplus-like defaults", profile)

        delay = os.environ.get("CSD_FTL_DELAY", "0").strip() not in ("0", "false", "False", "")

        secsz = env_int("CSD_FTL_SECSZ", 0)
        secs_per_pg = env_int("CSD_FTL_SECS_PER_PG", 0)
        pgsz = env_int("CSD_FTL_PGSZ", 0)
        if pgsz <= 0 and secsz > 0 and secs_per_pg > 0:
            pgsz = int(secsz) * int(secs_per_pg)
        if pgsz > 0 and (pgsz % WORD_BYTES) != 0:
            logging.warning("[FTL_EMU][CFG] pgsz=%d is not aligned to word_bytes=%d", pgsz, WORD_BYTES)

        flash_page_words_default = defaults["flash_page_words"]
        if pgsz > 0:
            flash_page_words_default = max(1, int(pgsz) // int(WORD_BYTES))

        page_words_default = defaults["page_words"]
        if pgsz > 0:
            page_words_default = flash_page_words_default

        nchannels = env_int_alias("CSD_FTL_NCHS", ["CSD_FTL_CHANNELS"], defaults["channels"])
        pgs_per_blk = env_int_alias(
            "CSD_FTL_PGS_PER_BLK",
            ["CSD_FTL_FLASHPGS_PER_BLK"],
            defaults["flash_block_pages"],
        )
        blks_per_pl = env_int_alias("CSD_FTL_BLKS_PER_PL", [], defaults["flash_blocks_per_plane"])
        pls_per_lun = env_int_alias("CSD_FTL_PLS_PER_LUN", [], defaults["flash_planes_per_lun"])
        luns_per_ch = env_int_alias("CSD_FTL_LUNS_PER_CH", [], defaults["flash_luns_per_ch"])

        pg_rd_lat = env_int_alias("CSD_FTL_PG_RD_LAT", ["CSD_FTL_PG_4KB_RD_LAT"], 0)
        fw_rd_lat = env_int_alias("CSD_FTL_FW_RD_LAT", ["CSD_FTL_FW_4KB_RD_LAT"], 0)
        pg_wr_lat = env_int_alias("CSD_FTL_PG_WR_LAT", [], 0)
        fw_wbuf_lat0 = env_int_alias("CSD_FTL_FW_WBUF_LAT0", [], 0)
        fw_wbuf_lat1 = env_int_alias("CSD_FTL_FW_WBUF_LAT1", [], 0)
        blk_er_lat = env_int_alias("CSD_FTL_BLK_ER_LAT", [], 0)

        flash_read_ns = int(pg_rd_lat + fw_rd_lat) if (pg_rd_lat or fw_rd_lat) else 0
        flash_prog_ns = int(pg_wr_lat + fw_wbuf_lat0 + fw_wbuf_lat1) if (pg_wr_lat or fw_wbuf_lat0 or fw_wbuf_lat1) else 0
        flash_erase_ns = int(blk_er_lat) if blk_er_lat else 0

        cycle_ns_default = defaults["cycle_ns"]
        if use_ssd_params and not env_has("CSD_FTL_CYCLE_NS"):
            cycle_ns_default = 1

        tlwe_base_default = defaults["tlwe_base_cycles"]
        tlwe_miss_default = defaults["tlwe_miss_penalty"]
        glwe_base_default = defaults["glwe_base_cycles"]
        glwe_miss_default = defaults["glwe_miss_penalty"]
        if use_ssd_params:
            if not env_has("CSD_FTL_TLWE_BASE_CYCLES"):
                tlwe_base_default = 0
            if not env_has("CSD_FTL_TLWE_MISS_PENALTY"):
                tlwe_miss_default = 0
            if not env_has("CSD_FTL_GLWE_BASE_CYCLES"):
                glwe_base_default = 0
            if not env_has("CSD_FTL_GLWE_MISS_PENALTY"):
                glwe_miss_default = 0
        cfg = FtlEmuConfig(
            enabled=True,
            profile=profile or "daisyplus",
            channels=nchannels,
            page_words=env_int("CSD_FTL_PAGE_WORDS", page_words_default),
            window_bytes=env_int("CSD_FTL_WINDOW_BYTES", defaults["window_bytes"]),
            cycle_ns=env_int("CSD_FTL_CYCLE_NS", cycle_ns_default),
            tlwe_base_cycles=env_int("CSD_FTL_TLWE_BASE_CYCLES", tlwe_base_default),
            tlwe_miss_penalty=env_int("CSD_FTL_TLWE_MISS_PENALTY", tlwe_miss_default),
            glwe_base_cycles=env_int("CSD_FTL_GLWE_BASE_CYCLES", glwe_base_default),
            glwe_miss_penalty=env_int("CSD_FTL_GLWE_MISS_PENALTY", glwe_miss_default),
            hit_bonus_cycles=env_int("CSD_FTL_HIT_BONUS_CYCLES", defaults["hit_bonus_cycles"]),
            conflict_cycles=env_int("CSD_FTL_CONFLICT_CYCLES", defaults["conflict_cycles"]),
            delay=bool(delay),
            delay_scale=env_float("CSD_FTL_DELAY_SCALE", 1.0),
            flash_page_words=env_int("CSD_FTL_FLASH_PAGE_WORDS", flash_page_words_default),
            flash_block_pages=env_int("CSD_FTL_FLASH_BLOCK_PAGES", pgs_per_blk),
            flash_blocks_per_plane=env_int("CSD_FTL_FLASH_BLOCKS_PER_PLANE", blks_per_pl),
            flash_planes_per_lun=env_int("CSD_FTL_FLASH_PLANES_PER_LUN", pls_per_lun),
            flash_luns_per_ch=env_int("CSD_FTL_FLASH_LUNS_PER_CH", luns_per_ch),
            flash_read_cycles=env_int("CSD_FTL_FLASH_READ_CYCLES", flash_read_ns or defaults["flash_read_cycles"]),
            flash_prog_cycles=env_int("CSD_FTL_FLASH_PROG_CYCLES", flash_prog_ns or defaults["flash_prog_cycles"]),
            flash_erase_cycles=env_int("CSD_FTL_FLASH_ERASE_CYCLES", flash_erase_ns or defaults["flash_erase_cycles"]),
            gc_threshold=env_float("CSD_FTL_GC_THRESHOLD", defaults["gc_threshold"]),
            gc_high_threshold=env_float("CSD_FTL_GC_HIGH_THRESHOLD", defaults["gc_high_threshold"]),
            waf_target=env_float("CSD_FTL_WAF_TARGET", defaults["waf_target"]),
        )
        self._ftl_emu = FtlEmu(cfg, word_bytes=WORD_BYTES)
        logging.info(
            "[FTL_EMU][CFG] enable=1 profile=%s channels=%d page_words=%d window_bytes=%d cycle_ns=%d "
            "tlwe_base=%d tlwe_miss=%d glwe_base=%d glwe_miss=%d hit_bonus=%d conflict=%d delay=%d scale=%g "
            "flash_page_words=%d flash_block_pages=%d flash_blocks_per_plane=%d flash_planes_per_lun=%d "
            "flash_luns_per_ch=%d flash_read=%d flash_prog=%d flash_erase=%d gc_th=%.2f gc_high=%.2f waf=%.2f",
            cfg.profile,
            int(cfg.channels),
            int(cfg.page_words),
            int(cfg.window_bytes),
            int(cfg.cycle_ns),
            int(cfg.tlwe_base_cycles),
            int(cfg.tlwe_miss_penalty),
            int(cfg.glwe_base_cycles),
            int(cfg.glwe_miss_penalty),
            int(cfg.hit_bonus_cycles),
            int(cfg.conflict_cycles),
            int(cfg.delay),
            float(cfg.delay_scale),
            int(cfg.flash_page_words),
            int(cfg.flash_block_pages),
            int(cfg.flash_blocks_per_plane),
            int(cfg.flash_planes_per_lun),
            int(cfg.flash_luns_per_ch),
            int(cfg.flash_read_cycles),
            int(cfg.flash_prog_cycles),
            int(cfg.flash_erase_cycles),
            float(cfg.gc_threshold),
            float(cfg.gc_high_threshold),
            float(cfg.waf_target),
        )

    def _tb_write_qwords(self, addr: int, qwords: List[int]) -> None:
        buf = _qwords_to_bytes(qwords).ljust(32, b"\x00")
        with self.tb_mem_lock:
            self.tb_mem[addr] = buf

    def _tb_read_qwords(self, addr: int) -> List[int]:
        with self.tb_mem_lock:
            buf = self.tb_mem.get(addr, b"\x00" * 32)
        return _bytes_to_qwords(buf.ljust(32, b"\x00"))

    # --- JSON protocol handlers ---
    def handle_ping(self) -> dict:
        return {"status": "ok"}

    def handle_axil_write(self, payload: dict) -> dict:
        addr = int(payload["addr"])
        data_raw = payload["data"]
        data = int(data_raw, 0) if isinstance(data_raw, str) else int(data_raw)
        if addr == TB_CTRL_CMD_ADDR:
            cmd_id = data & 0xFFFF
            mode = (data >> WOP_CTRL_CMD_MODE_SHIFT) & 0x3
            if (data & WOP_CTRL_CMD_ACK_MASK) != 0:
                self._on_host_ack(cmd_id, mode)
            if (data & WOP_CTRL_CMD_DOORBELL_MASK) != 0:
                if self._try_accept_doorbell(cmd_id, mode):
                    # Run compute asynchronously to keep socket reply within 1s timeout
                    threading.Thread(
                        target=self._on_doorbell, args=(cmd_id, mode), daemon=True
                    ).start()
        return {"status": "ok"}

    def handle_mem_write(self, payload: dict) -> dict:
        addr = int(payload["addr"])
        qwords = [int(payload[f"data{i}"], 0) for i in range(4)]
        # Store by address (do NOT infer desc/status region by range:
        # TB_DESC_BASE_ADDR/TB_STATUS_BASE_ADDR overlap when treated as bytes).
        self._tb_write_qwords(addr, qwords)
        return {"status": "ok"}

    def handle_mem_read(self, payload: dict) -> dict:
        addr = int(payload["addr"])
        q = self._tb_read_qwords(addr)
        resp = {
            "status": "ok",
            "data0": f"0x{q[0]:016x}",
            "data1": f"0x{q[1]:016x}",
            "data2": f"0x{q[2]:016x}",
            "data3": f"0x{q[3]:016x}",
        }
        logging.debug("mem_read addr=0x%x resp=%s", addr, resp)
        return resp

    def handle_set_status(self, payload: dict) -> dict:
        return {"status": "ok"}

    def handle_notify_cmd(self, payload: dict) -> dict:
        return {"status": "ok"}

    def _slot_from_cmd_id(self, cmd_id: int) -> int:
        return int(cmd_id) & 0xF  # ring capacity 16

    def _try_accept_doorbell(self, cmd_id: int, mode: int) -> bool:
        slot = self._slot_from_cmd_id(cmd_id)
        with self._ring_lock:
            if (self._ring_busy_mask >> slot) & 0x1:
                logging.warning(
                    "[DESC_RING][REJECT] doorbell while busy: cmd_id=%d slot=%d mode=%d busy_mask=0x%04x",
                    int(cmd_id),
                    int(slot),
                    int(mode),
                    int(self._ring_busy_mask & 0xFFFF),
                )
                # Best-effort: flip the status to ERROR so pollers won't hang forever.
                status_addr = TB_STATUS_BASE_ADDR + slot * TB_ENTRY_STRIDE_BYTES
                status_qwords = [
                    (int(cmd_id) & 0xFFFF) << 48,
                    ((0x4442_0000 | (int(slot) & 0xFFFF)) << 32) | int(WOP_STATUS_ERROR),
                    0,
                    int(time.time() * 1e9),
                ]
                self._tb_write_qwords(status_addr, status_qwords)
                return False
            self._ring_busy_mask |= 1 << slot
            logging.info(
                "[DESC_RING][BUSY] doorbell accepted: cmd_id=%d slot=%d mode=%d busy_mask=0x%04x",
                int(cmd_id),
                int(slot),
                int(mode),
                int(self._ring_busy_mask & 0xFFFF),
            )
            return True

    def _on_host_ack(self, cmd_id: int, mode: int) -> None:
        slot = self._slot_from_cmd_id(cmd_id)
        with self._ring_lock:
            was_busy = (self._ring_busy_mask >> slot) & 0x1
            self._ring_busy_mask &= ~(1 << slot)
            self._ring_release_count += 1
            logging.info(
                "[DESC_RING][RELEASE] host_ack cmd_id=%d slot=%d mode=%d was_busy=%d busy_mask=0x%04x release=%d",
                int(cmd_id),
                int(slot),
                int(mode),
                int(was_busy),
                int(self._ring_busy_mask & 0xFFFF),
                int(self._ring_release_count),
            )
            self.slot_cmd_id.pop(slot, None)
            # Best-effort: clear descriptor/status so subsequent runs don't accidentally reuse stale data.
            self._tb_write_qwords(TB_DESC_BASE_ADDR + slot * TB_ENTRY_STRIDE_BYTES, [0, 0, 0, 0])
            self._tb_write_qwords(TB_STATUS_BASE_ADDR + slot * TB_ENTRY_STRIDE_BYTES, [0, 0, 0, 0])

    # --- Doorbell compute path ---
    def _parse_descriptor(self, slot: int) -> Optional[Descriptor]:
        desc_addr = TB_DESC_BASE_ADDR + slot * TB_ENTRY_STRIDE_BYTES
        q0, q1, q2, q3 = self._tb_read_qwords(desc_addr)
        if q0 == 0 and q1 == 0 and q2 == 0 and q3 == 0:
            return None

        # Match nvmevirt wop_pack_desc_qwords() SV packed layout:
        # q0: gpu_shared_addr[23:0] @ [63:40], tlwe_words @ [39:24], glwe_words @ [23:8], flags @ [7:0]
        # q1: glwe_dst_addr[23:0] @ [63:40], gpu_shared_addr[63:24] @ [39:0]
        # q2: tlwe_src_addr[23:0] @ [63:40], glwe_dst_addr[63:24] @ [39:0]
        # q3: cmd_id @ [63:48], mode @ [47:46], tlwe_src_addr[63:24] @ [39:0]
        cmd_id = (q3 >> 48) & 0xFFFF
        mode = (q3 >> 46) & 0x3
        flags = q0 & 0xFF
        glwe_words = (q0 >> 8) & 0xFFFF
        tlwe_words = (q0 >> 24) & 0xFFFF

        gpu_shared_low24 = (q0 >> 40) & 0xFFFFFF
        gpu_shared_high40 = q1 & 0xFFFFFFFFFF
        gpu_shared_addr = gpu_shared_low24 | (gpu_shared_high40 << 24)

        glwe_low24 = (q1 >> 40) & 0xFFFFFF
        glwe_high40 = q2 & 0xFFFFFFFFFF
        glwe_dst_addr = glwe_low24 | (glwe_high40 << 24)

        tlwe_low24 = (q2 >> 40) & 0xFFFFFF
        tlwe_high40 = q3 & 0xFFFFFFFFFF
        tlwe_src_addr = tlwe_low24 | (tlwe_high40 << 24)

        return Descriptor(
            cmd_id=int(cmd_id),
            mode=int(mode),
            flags=int(flags),
            tlwe_src_addr=int(tlwe_src_addr),
            glwe_dst_addr=int(glwe_dst_addr),
            gpu_shared_addr=int(gpu_shared_addr),
            tlwe_words=int(tlwe_words),
            glwe_words=int(glwe_words),
        )

    def _run_cpu_reference(
        self,
        desc: Descriptor,
        *,
        variant: VariantSpec,
    ) -> Tuple[Path, Path, float]:
        tmp_tlwe = Path(f"/tmp/csd_tlwe_{desc.cmd_id}.bin")
        tmp_glwe = Path(f"/tmp/csd_glwe_{desc.cmd_id}.bin")

        tlwe_bytes = desc.tlwe_words * WORD_BYTES
        tlwe_data = self._read_phys(desc.tlwe_src_addr, tlwe_bytes)
        tmp_tlwe.write_bytes(tlwe_data)

        start = time.time()
        cmd = [
            str(variant.cpu_runner),
            "--tlwe",
            str(tmp_tlwe),
            "--tlwe-words",
            str(desc.tlwe_words),
            "--glwe",
            str(tmp_glwe),
            "--glwe-words",
            str(desc.glwe_words),
            "--word-bytes",
            str(WORD_BYTES),
            "--mode",
            str(desc.mode),
            "--keyset",
            str(variant.keyset),
        ]
        logging.info("cpu_reference_runner: %s", " ".join(cmd))
        res = subprocess.run(cmd, timeout=self.timeout)
        if res.returncode != 0:
            raise RuntimeError(f"cpu_reference_runner failed rc={res.returncode}")
        glwe_data = tmp_glwe.read_bytes()
        elapsed = (time.time() - start) * 1e9  # ns

        if not self.keep_temp:
            tmp_tlwe.unlink(missing_ok=True)
            if not self.keep_outputs:
                tmp_glwe.unlink(missing_ok=True)

        return tmp_tlwe, tmp_glwe, elapsed

    def _run_privks_step4(
        self,
        desc: Descriptor,
        step4_payload: bytes,
        *,
        variant: VariantSpec,
    ) -> Tuple[bytes, float]:
        impl = os.environ.get("CSD_PRIVKS_IMPL", "numpy").strip().lower()
        if impl != "cpu_runner" and _HAVE_PRIVKS_STEP4:
            try:
                cached = self._privks_step4_cache.get(variant.keyset)
                if cached is None:
                    logging.info("PrivKS impl=numpy (mmap keyset): %s", variant.keyset)
                    cached = PrivksStep4(variant.keyset)
                    self._privks_step4_cache[variant.keyset] = cached
                else:
                    self._log_cache_hit_once("privks_step4", str(variant.keyset))
                start = time.time()
                out_bytes = cached.run_bytes(step4_payload, u=0, glwe_words=desc.glwe_words)
                elapsed = (time.time() - start) * 1e9  # ns
                return out_bytes, elapsed
            except Exception as exc:  # noqa: BLE001
                if self.no_fallback:
                    raise RuntimeError(f"PrivKS numpy impl failed under no-fallback: {exc}") from exc
                logging.warning("PrivKS numpy impl failed, fallback to cpu_reference_runner: %s", exc)

        tmp_in = Path(f"/tmp/csd_step4_{desc.cmd_id}.bin")
        tmp_out = Path(f"/tmp/csd_step5_{desc.cmd_id}.bin")
        tmp_in.write_bytes(step4_payload)

        cmd = [
            str(variant.cpu_runner),
            "--tlwe",
            str(tmp_in),
            "--tlwe-words",
            str(len(step4_payload) // WORD_BYTES),
            "--glwe",
            str(tmp_out),
            "--glwe-words",
            str(desc.glwe_words),
            "--word-bytes",
            str(WORD_BYTES),
            "--mode",
            "2",
            "--privks-step4",
            "--keyset",
            str(variant.keyset),
        ]
        logging.info("cpu_reference_runner (privks-step4): %s", " ".join(cmd))
        start = time.time()
        res = subprocess.run(cmd, timeout=self.timeout)
        if res.returncode != 0:
            raise RuntimeError(f"cpu_reference_runner privks-step4 failed rc={res.returncode}")
        elapsed = (time.time() - start) * 1e9  # ns
        glwe_payload = tmp_out.read_bytes()

        if not self.keep_temp:
            tmp_in.unlink(missing_ok=True)
            if not self.keep_outputs:
                tmp_out.unlink(missing_ok=True)

        return glwe_payload, elapsed

    def _run_kspbs_split(
        self,
        desc: Descriptor,
        lwe_lvl1_payload: bytes,
        *,
        variant: VariantSpec,
    ) -> Tuple[bytes, int, int, Dict[str, int]]:
        if not _HAVE_KSPBS_SPLIT:
            raise RuntimeError("KSPBS split requested but KspbsSplitEngine import failed (missing numpy?)")

        # Params are packed in gpu_shared_addr (cdw13/cdw14), backend-only:
        # - [7:0]   lut_id
        # - [23:8]  torus_size (0 => default 32)
        # - [24]    per_sample_lut (1 => read lut_id[] tail bytes appended after TLWE words)
        param = int(desc.gpu_shared_addr)
        lut_id = int(param & 0xFF) if param != 0 else 1
        torus_size = int((param >> 8) & 0xFFFF) if param != 0 else 32
        if torus_size == 0:
            torus_size = 32
        per_sample_lut = bool((param >> 24) & 0x1)

        # Cache split engine across requests (it mmaps keyset sections).
        key = (variant.keyset, variant.gpu_socket)
        engine = self._kspbs_split_cache.get(key)
        if engine is None:
            engine = KspbsSplitEngine(
                keyset=variant.keyset,
                gpu_socket=str(variant.gpu_socket),
                gpu_timeout_s=float(variant.gpu_timeout),
                word_bytes=int(WORD_BYTES),
                is_gpbs=True,
            )
            self._kspbs_split_cache[key] = engine
        else:
            self._log_cache_hit_once(
                "kspbs_split",
                f"{variant.keyset}|{variant.gpu_socket}",
            )

        words_per_sample = int(engine.n_lvl1) + 1
        if int(desc.tlwe_words) == 0 or int(desc.tlwe_words) % words_per_sample != 0:
            raise RuntimeError(
                f"KSPBS split requires tlwe_words = batch*{words_per_sample} (got {desc.tlwe_words})"
            )
        batch = int(desc.tlwe_words) // words_per_sample
        if int(desc.glwe_words) < int(desc.tlwe_words):
            raise RuntimeError(
                f"KSPBS split requires glwe_words >= tlwe_words (got {desc.glwe_words} < {desc.tlwe_words})"
            )

        validate = os.environ.get("CSD_KSPBS_SPLIT_VALIDATE", "1").strip() not in ("0", "false", "False")
        if per_sample_lut:
            base_bytes = int(desc.tlwe_words) * WORD_BYTES
            lut_tail = self._read_phys(int(desc.tlwe_src_addr) + int(base_bytes), int(batch))
            out_bytes, metrics, mismatch = engine.run_split_batch_per_sample_lut_grouped(
                cmd_id=int(desc.cmd_id),
                lwe_lvl1_payload=lwe_lvl1_payload,
                lut_ids=lut_tail,
                torus_size=int(torus_size),
                validate_full=bool(validate),
            )
        else:
            out_bytes, metrics, mismatch = engine.run_split_batch_single_lut(
                cmd_id=int(desc.cmd_id),
                lwe_lvl1_payload=lwe_lvl1_payload,
                lut_id=int(lut_id),
                torus_size=int(torus_size),
                validate_full=bool(validate),
            )

        error_code = 0
        if mismatch is not None:
            idx, got, ref = mismatch
            error_code = 0x4B53_0000 | (int(idx) & 0xFFFF)  # 'KS' + word index (low16)
            logging.error(
                "[KSPBS_SPLIT][FAIL] mismatch at word[%d]: split=0x%016x golden=0x%016x (err=0x%08x)",
                int(idx),
                int(got),
                int(ref),
                int(error_code),
            )
        else:
            logging.info("[KSPBS_SPLIT][PASS] KSPBS split matches GPU monolithic")

        logging.info(
            "metrics cmd=%d mode=%d flags=0x%02x tlwe_words=%d glwe_words=%d "
            "ks_ns=%d gpu_bootstrap_ns=%d extract_ns=%d split_total_ns=%d gpu_full_ns=%d "
            "lut_id=%d torus_size=%d per_sample=%d batch=%d groups=%d",
            desc.cmd_id,
            desc.mode,
            desc.flags,
            int(desc.tlwe_words),
            int(desc.glwe_words),
            int(metrics["ks_ns"]),
            int(metrics["gpu_bootstrap_ns"]),
            int(metrics["extract_ns"]),
            int(metrics["split_total_ns"]),
            int(metrics["gpu_full_ns"]),
            int(lut_id),
            int(torus_size),
            int(per_sample_lut),
            int(metrics.get("batch", batch)),
            int(metrics.get("groups", 0)),
        )

        total_ns = int(metrics["split_total_ns"])
        return out_bytes, total_ns, error_code, metrics

    def _load_concrete_runtime(self) -> None:
        if self._concrete_server is not None and self._concrete_eval_keys is not None:
            return
        with self._concrete_lock:
            if self._concrete_server is not None and self._concrete_eval_keys is not None:
                return
            if not self._concrete_server_dir:
                raise RuntimeError("CSD_DEEPNN_SERVER_DIR not set")
            if not self._concrete_eval_keys_path:
                raise RuntimeError("CSD_DEEPNN_EVAL_KEYS not set")
            server_zip = Path(self._concrete_server_dir) / "server.zip"
            if not server_zip.exists():
                raise RuntimeError(f"concrete server.zip missing: {server_zip}")
            eval_keys_path = Path(self._concrete_eval_keys_path)
            if not eval_keys_path.exists():
                raise RuntimeError(f"concrete eval keys missing: {eval_keys_path}")
            try:
                with zipfile.ZipFile(server_zip) as zf:
                    if "configuration.json" in zf.namelist():
                        cfg = json.loads(zf.read("configuration.json"))
                        use_gpu = bool(cfg.get("use_gpu", False))
                        fhe_exec = cfg.get("fhe_execution", None)
                        logging.info(
                            "concrete config: use_gpu=%s fhe_execution=%s",
                            use_gpu,
                            fhe_exec,
                        )
                        require_gpu = os.environ.get("CSD_DEEPNN_REQUIRE_GPU", "0")
                        if require_gpu not in ("0", "", "false", "False", "no", "No") and not use_gpu:
                            raise RuntimeError("concrete config use_gpu=0 but CSD_DEEPNN_REQUIRE_GPU=1")
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"failed to read concrete configuration: {exc!r}") from exc
            try:
                from concrete import fhe  # type: ignore
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"failed to import concrete runtime: {exc!r}") from exc
            self._concrete_fhe = fhe
            self._concrete_server = fhe.Server.load(server_zip)
            self._concrete_eval_keys = fhe.EvaluationKeys.deserialize(eval_keys_path.read_bytes())
            logging.info(
                "concrete runtime loaded: server=%s eval_keys=%s",
                server_zip,
                eval_keys_path,
            )

    def _load_concrete_specs_cached(self) -> dict:
        if self._concrete_specs is not None:
            return self._concrete_specs
        if not self._concrete_server_dir:
            raise RuntimeError("CSD_DEEPNN_SERVER_DIR not set")
        server_zip = Path(self._concrete_server_dir) / "server.zip"
        if not server_zip.exists():
            raise RuntimeError(f"server.zip missing: {server_zip}")
        with self._concrete_lock:
            if self._concrete_specs is None:
                self._concrete_specs = _read_concrete_specs(server_zip)
        return self._concrete_specs

    def _concrete_dump_dir(self) -> Optional[Path]:
        raw_dir = os.environ.get("CSD_DEEPNN_CONCRETE_DUMP_RAW_DIR", "").strip()
        if not raw_dir:
            raw_dir = os.environ.get("OUT_DIR", "").strip()
        if not raw_dir and self._concrete_server_dir:
            raw_dir = str(Path(self._concrete_server_dir).expanduser().resolve().parent)
        if not raw_dir:
            return None
        out_dir = Path(raw_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def _concrete_meta_path(self, desc: Descriptor) -> Optional[Path]:
        if not _env_enabled("CSD_DEEPNN_CONCRETE_META"):
            return None
        meta_out = os.environ.get("CSD_DEEPNN_CONCRETE_META_OUT", "").strip()
        if meta_out:
            path = Path(meta_out).expanduser()
            if path.exists() and path.is_dir():
                return path / f"concrete_fhe_meta_cmd{desc.cmd_id}.json"
            if meta_out.endswith("/") or meta_out.endswith(os.sep):
                return path / f"concrete_fhe_meta_cmd{desc.cmd_id}.json"
            return path
        out_dir = self._concrete_dump_dir()
        if out_dir is None:
            return None
        return out_dir / f"concrete_fhe_meta_cmd{desc.cmd_id}.json"

    def _write_concrete_meta(self, desc: Descriptor, *, circuit: dict, variant: Optional[VariantSpec]) -> None:
        out_path = self._concrete_meta_path(desc)
        if out_path is None:
            return
        try:
            input_dims: List[int] = []
            output_dims: List[int] = []
            for entry in _concrete_entries_for_kind(circuit, "input"):
                try:
                    lwe_dim, _ = _concrete_lwe_info(entry)
                except Exception:
                    continue
                if int(lwe_dim) > 0:
                    input_dims.append(int(lwe_dim))
            for entry in _concrete_entries_for_kind(circuit, "output"):
                try:
                    lwe_dim, _ = _concrete_lwe_info(entry)
                except Exception:
                    continue
                if int(lwe_dim) > 0:
                    output_dims.append(int(lwe_dim))
            max_in = max(input_dims) if input_dims else 0
            max_out = max(output_dims) if output_dims else 0
            contract: Dict[str, object] = {}
            if max_in:
                contract["max_input_lwe_dimension"] = max_in
                contract["require_n_lvl0_min"] = max_in
            if max_out:
                contract["max_output_lwe_dimension"] = max_out
                contract["require_allowed_lwe_min"] = max_out
            if contract:
                contract["assumptions"] = [
                    "input lweDimension matches one of {n_lvl0, n_lvl1*(K+1), n_lvl2*(K+1)}",
                    "output lweDimension matches one of {n_lvl0, n_lvl1*(K+1), n_lvl2*(K+1)}",
                ]
            meta = {
                "cmd_id": int(desc.cmd_id),
                "mode": int(desc.mode),
                "flags": int(desc.flags),
                "server_dir": self._concrete_server_dir,
                "eval_keys": self._concrete_eval_keys_path,
                "circuit_name": circuit.get("name"),
                "inputs": circuit.get("inputs"),
                "outputs": circuit.get("outputs"),
            }
            if variant is not None:
                try:
                    keyset_meta = _read_keyset_meta(variant.keyset)
                    if is_dataclass(keyset_meta):
                        keyset_meta = asdict(keyset_meta)
                except Exception as exc:  # noqa: BLE001
                    keyset_meta = {"error": repr(exc)}
                variant_meta = {
                    "id": int(variant.variant_id),
                    "name": variant.name,
                    "keyset": str(variant.keyset),
                    "gpu_socket": str(variant.gpu_socket),
                    "gpu_timeout": int(variant.gpu_timeout),
                    "keyset_meta": keyset_meta,
                }
                meta["variant"] = variant_meta
                if contract:
                    n0 = int(variant.n_lvl0)
                    n1 = int(variant.n_lvl1)
                    n2 = int(variant.n_lvl2)
                    k = int(variant.glwe_dimension) if int(variant.glwe_dimension) > 0 else 1
                    allowed_lwe = int(n2) * (int(k) + 1) if n2 > 0 else 0
                    allowed_dims = []
                    if n0 > 0:
                        allowed_dims.append(int(n0))
                    if n1 > 0:
                        allowed_dims.append(int(n1) * (int(k) + 1))
                    if n2 > 0:
                        allowed_dims.append(int(n2) * (int(k) + 1))
                    allowed_dims = sorted({int(x) for x in allowed_dims if int(x) > 0})
                    mismatches: List[str] = []
                    if allowed_dims:
                        if input_dims:
                            missing_inputs = [int(d) for d in input_dims if int(d) not in allowed_dims]
                            if missing_inputs:
                                mismatches.append(f"input_lwe_not_covered={missing_inputs}")
                        if output_dims:
                            missing_outputs = [int(d) for d in output_dims if int(d) not in allowed_dims]
                            if missing_outputs:
                                mismatches.append(f"output_lwe_not_covered={missing_outputs}")
                    elif max_in or max_out:
                        mismatches.append("keyset_lwe_dims_missing")
                    contract.update(
                        {
                            "variant_name": variant.name,
                            "variant_n_lvl0": n0,
                            "variant_n_lvl1": n1,
                            "variant_n_lvl2": n2,
                            "variant_glwe_dimension": k,
                            "variant_allowed_lwe": allowed_lwe,
                            "variant_allowed_lwe_dimensions": allowed_dims if allowed_dims else None,
                            "variant_meets_requirements": len(mismatches) == 0,
                            "variant_mismatches": mismatches,
                        }
                    )
                    if mismatches:
                        logging.warning(
                            "concrete contract mismatch: max_in=%d max_out=%d n0=%d n1=%d n2=%d K=%d allowed_lwe=%d mismatches=%s",
                            int(max_in),
                            int(max_out),
                            int(n0),
                            int(n1),
                            int(n2),
                            int(k),
                            int(allowed_lwe),
                            mismatches,
                        )
                    else:
                        logging.info(
                            "concrete contract ok: max_in=%d max_out=%d n0=%d n1=%d n2=%d K=%d allowed_lwe=%d",
                            int(max_in),
                            int(max_out),
                            int(n0),
                            int(n1),
                            int(n2),
                            int(k),
                            int(allowed_lwe),
                        )
            if contract:
                meta["contract"] = contract
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(meta, indent=2))
            logging.info("concrete meta dump: path=%s", out_path)
        except Exception as exc:  # noqa: BLE001
            logging.warning("concrete meta dump failed: %s", exc)

    def _maybe_dump_concrete_raw(self, desc: Descriptor, chunks: List[bytes], *, kind: str) -> None:
        if not _env_enabled("CSD_DEEPNN_CONCRETE_DUMP_RAW"):
            return
        try:
            specs = self._load_concrete_specs_cached()
            circuit = _pick_concrete_circuit(specs, self._concrete_func_name or None)
            entries = _concrete_entries_for_kind(circuit, kind)
        except Exception as exc:  # noqa: BLE001
            logging.warning("concrete raw dump skipped: %s", exc)
            return

        out_dir = self._concrete_dump_dir()
        if out_dir is None:
            logging.warning("concrete raw dump skipped: dump dir missing")
            return

        if len(entries) != len(chunks):
            logging.info(
                "concrete raw dump: entries=%d chunks=%d (mapping by index)",
                len(entries),
                len(chunks),
            )

        for idx, chunk in enumerate(chunks):
            entry = entries[min(idx, len(entries) - 1)]
            try:
                lwe_dim, compression = _concrete_lwe_info(entry)
                compression = str(compression).lower()
                if compression not in ("none", ""):
                    logging.warning(
                        "concrete raw dump unsupported compression=%s idx=%d",
                        compression,
                        idx,
                    )
                    continue
                raw = _extract_concrete_raw_lwe(chunk, lwe_dim, self._concrete_header_bytes)
            except Exception as exc:  # noqa: BLE001
                logging.warning("concrete raw dump failed idx=%d: %s", idx, exc)
                continue

            out_path = out_dir / f"concrete_raw_{kind}_cmd{desc.cmd_id}_idx{idx}.bin"
            out_path.write_bytes(raw)
            logging.info(
                "concrete raw dump: path=%s bytes=%d lwe_dim=%d header=%d",
                out_path,
                len(raw),
                int(lwe_dim),
                int(self._concrete_header_bytes),
            )

    def _run_concrete_fhe(
        self,
        desc: Descriptor,
        payload: bytes,
        *,
        variant: Optional[VariantSpec] = None,
    ) -> Tuple[bytes, int]:
        self._load_concrete_runtime()
        if self._concrete_server is None or self._concrete_eval_keys is None or self._concrete_fhe is None:
            raise RuntimeError("concrete runtime not initialized")
        start = time.time()
        chunks = _unpack_concrete_payload(payload)
        circuit = _pick_concrete_circuit(self._load_concrete_specs_cached(), self._concrete_func_name or None)
        self._write_concrete_meta(desc, circuit=circuit, variant=variant)
        self._maybe_dump_concrete_raw(desc, chunks, kind="input")
        inputs = [self._concrete_fhe.Value.deserialize(c) for c in chunks]
        if self._concrete_func_name:
            result = self._concrete_server.run(
                *inputs,
                evaluation_keys=self._concrete_eval_keys,
                function_name=self._concrete_func_name,
            )
        else:
            result = self._concrete_server.run(*inputs, evaluation_keys=self._concrete_eval_keys)
        outputs = result if isinstance(result, tuple) else (result,)
        out_chunks = [out.serialize() for out in outputs]
        self._maybe_dump_concrete_raw(desc, out_chunks, kind="output")
        packed = _pack_concrete_payload(out_chunks)
        out_limit = int(desc.glwe_words) * WORD_BYTES
        if out_limit <= 0:
            raise RuntimeError("concrete output requires glwe_words > 0")
        if len(packed) > out_limit:
            raise RuntimeError(
                f"concrete output exceeds glwe buffer: bytes={len(packed)} limit={out_limit}"
            )
        elapsed_ns = int((time.time() - start) * 1e9)
        return packed, elapsed_ns

    def _run_concrete_fhe_via_gpu(
        self,
        desc: Descriptor,
        payload: bytes,
        *,
        variant: Optional[VariantSpec] = None,
    ) -> Tuple[bytes, int]:
        if variant is None:
            variant = self._variant_default
        start = time.time()
        chunks = _unpack_concrete_payload(payload)
        circuit = _pick_concrete_circuit(self._load_concrete_specs_cached(), self._concrete_func_name or None)
        self._write_concrete_meta(desc, circuit=circuit, variant=variant)
        self._maybe_dump_concrete_raw(desc, chunks, kind="input")

        payload_bytes = len(payload)
        if payload_bytes <= 0:
            raise RuntimeError("concrete gpu payload is empty")
        tlwe_words = (int(payload_bytes) + WORD_BYTES - 1) // WORD_BYTES
        padded = _pad_payload(payload, int(tlwe_words) * WORD_BYTES)
        gpu_desc = replace(desc, flags=int(FLAG_FUNC_CONCRETE_GPU), tlwe_words=int(tlwe_words))
        gpu_res = self._run_gpu_service(
            gpu_desc,
            padded,
            gpu_socket=variant.gpu_socket,
            gpu_timeout=variant.gpu_timeout,
            tlwe_word_bytes=WORD_BYTES,
            glwe_word_bytes=WORD_BYTES,
            variant_id=variant.variant_id,
        )
        out_payload = gpu_res.payload
        try:
            out_chunks = _unpack_concrete_payload(out_payload)
            self._maybe_dump_concrete_raw(desc, out_chunks, kind="output")
        except Exception as exc:  # noqa: BLE001
            logging.warning("concrete raw dump output skipped: %s", exc)

        elapsed_ns = int(gpu_res.latency_ns) if int(gpu_res.latency_ns) > 0 else int((time.time() - start) * 1e9)
        return out_payload, elapsed_ns

    def _run_concrete_fhe_adapter(
        self,
        desc: Descriptor,
        payload: bytes,
        *,
        variant: Optional[VariantSpec] = None,
    ) -> Tuple[bytes, int]:
        if variant is None:
            variant = self._variant_default

        adapter = (
            os.environ.get("CSD_DEEPNN_FHE_ADAPTER", "").strip()
            or os.environ.get("WOP_GPU_FHE_ADAPTER", "").strip()
        )
        if not adapter:
            raise RuntimeError("missing CSD_DEEPNN_FHE_ADAPTER/WOP_GPU_FHE_ADAPTER for adapter executor")

        start = time.time()
        chunks = _unpack_concrete_payload(payload)
        circuit = _pick_concrete_circuit(self._load_concrete_specs_cached(), self._concrete_func_name or None)
        self._write_concrete_meta(desc, circuit=circuit, variant=variant)
        self._maybe_dump_concrete_raw(desc, chunks, kind="input")

        adapter_path = Path(adapter).expanduser()
        if adapter_path.suffix == ".py":
            python = (
                os.environ.get("CSD_DEEPNN_FHE_ADAPTER_PYTHON", "").strip()
                or os.environ.get("WOP_GPU_CONCRETE_PYTHON", "").strip()
                or "python3"
            )
            cmd = [python, str(adapter_path)]
        else:
            cmd = [str(adapter_path)]

        with tempfile.TemporaryDirectory(prefix="csd_concrete_adapter_") as tmpdir:
            tmp_dir = Path(tmpdir)
            in_path = tmp_dir / "concrete_in.bin"
            out_path = tmp_dir / "concrete_out.bin"
            in_path.write_bytes(payload)

            args = cmd + [
                "--in",
                str(in_path),
                "--out",
                str(out_path),
            ]
            if variant is not None:
                args += [
                    "--keyset",
                    str(variant.keyset),
                    "--variant-id",
                    str(variant.variant_id),
                    "--variant-name",
                    str(variant.name),
                    "--gpu-socket",
                    str(variant.gpu_socket),
                    "--gpu-timeout",
                    str(variant.gpu_timeout),
                ]
            args += ["--glwe-words", str(int(desc.glwe_words))]
            if self._concrete_server_dir:
                args += ["--server-dir", str(self._concrete_server_dir)]
            if self._concrete_eval_keys_path:
                args += ["--eval-keys", str(self._concrete_eval_keys_path)]
            if self._concrete_func_name:
                args += ["--func-name", str(self._concrete_func_name)]

            proc = subprocess.run(args, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(
                    "concrete adapter failed rc=%d stdout=%s stderr=%s"
                    % (proc.returncode, proc.stdout.strip(), proc.stderr.strip())
                )

            out_payload = out_path.read_bytes()

        try:
            out_chunks = _unpack_concrete_payload(out_payload)
            self._maybe_dump_concrete_raw(desc, out_chunks, kind="output")
        except Exception as exc:  # noqa: BLE001
            logging.warning("concrete raw dump output skipped: %s", exc)

        out_limit = int(desc.glwe_words) * WORD_BYTES
        if out_limit <= 0:
            raise RuntimeError("concrete output requires glwe_words > 0")
        if len(out_payload) > out_limit:
            raise RuntimeError(
                f"concrete output exceeds glwe buffer: bytes={len(out_payload)} limit={out_limit}"
            )

        elapsed_ns = int((time.time() - start) * 1e9)
        return out_payload, elapsed_ns

    def _run_function_eval_softmax_staged(
        self,
        desc: Descriptor,
        fp64_payload: bytes,
        *,
        variant: VariantSpec,
        force_kspbs_split: bool = False,
    ) -> Tuple[bytes, int]:
        """
        FunctionEval(mode=3) staged execution (M7): backend drives stages, gpu_runtime_service holds session state.

        Contract:
        - desc.tlwe_words = N, fp64_payload contains N fp64 (8B little-endian)
        - desc.glwe_words = N, output is N fp64 bytes
        - desc.flags carries FLAG_FUNC_STAGED trigger; this method will not forward it to the GPU.
        """
        if desc.tlwe_words <= 0:
            raise RuntimeError("FunctionEval split requires tlwe_words > 0")
        if len(fp64_payload) < desc.tlwe_words * WORD_BYTES:
            raise RuntimeError("FunctionEval split fp64 payload too short")

        def env_enabled(name: str, default: str = "0") -> bool:
            value = str(os.environ.get(name, default))
            return value not in ("0", "", "false", "False", "no", "No")

        func_opt = 0
        if force_kspbs_split or env_enabled("CSD_SOFTMAX_KSPBS_SPLIT") or env_enabled(
            "CSD_DEEPNN_OFFLOAD_SOFTMAX_KSPBS_SPLIT"
        ):
            func_opt |= 0x1
            if env_enabled("CSD_SOFTMAX_KSPBS_SPLIT_ALL_STAGES") or env_enabled(
                "WOP_GPU_KSPBS_SPLIT_ALL_STAGES"
            ):
                func_opt |= 0x2

        def fe_flags(op: int) -> int:
            # gpu_runtime_service decodes func_op = flags >> 2 (6-bit).
            return ((int(op) & 0x3F) << 2) | (int(func_opt) & 0x3)

        # Keep session_id stable across stages; pack into descriptor.status_addr (gpu_shared_addr).
        session_id = int(time.time_ns()) & 0xFFFF_FFFF_FFFF_FFFF
        base = replace(desc, mode=3, gpu_shared_addr=session_id)
        start = time.time()

        # Stage op ids must match TfheGpuExecutor::process_function_eval() staged RPC.
        op_init = 1
        op_max = 2
        op_shift = 3
        op_exp = 4
        op_sum = 5
        op_div = 6
        op_export = 7
        op_clear = 8

        if func_opt != 0:
            logging.info(
                "func_stage cfg: kspbs_split=%d all_stages=%d",
                1 if (func_opt & 0x1) else 0,
                1 if (func_opt & 0x2) else 0,
            )

        try:
            # INIT (encrypt inputs into session)
            init_desc = replace(
                base,
                flags=fe_flags(op_init),
                tlwe_words=int(desc.tlwe_words),
                glwe_words=0,
                tlwe_src_addr=0,
                glwe_dst_addr=0,
            )
            init_res = self._run_gpu_service(
                init_desc,
                fp64_payload,
                gpu_socket=variant.gpu_socket,
                gpu_timeout=variant.gpu_timeout,
                tlwe_word_bytes=WORD_BYTES,
                glwe_word_bytes=WORD_BYTES,
                variant_id=variant.variant_id,
            )
            logging.info("func_stage cmd=%d op=init session=0x%x latency_ns=%d",
                         desc.cmd_id, session_id, int(init_res.latency_ns))

            # Stateless stages: no input/output payload; gpu_runtime_service operates on session state.
            def run_stage(op: int) -> None:
                stage_desc = replace(
                    base,
                    flags=fe_flags(op),
                    tlwe_words=0,
                    glwe_words=0,
                    tlwe_src_addr=0,
                    glwe_dst_addr=0,
                )
                stage_res = self._run_gpu_service(
                    stage_desc,
                    b"",
                    gpu_socket=variant.gpu_socket,
                    gpu_timeout=variant.gpu_timeout,
                    tlwe_word_bytes=WORD_BYTES,
                    glwe_word_bytes=WORD_BYTES,
                    variant_id=variant.variant_id,
                )
                logging.info("func_stage cmd=%d op=%d session=0x%x latency_ns=%d",
                             desc.cmd_id, int(op), session_id, int(stage_res.latency_ns))

            run_stage(op_max)
            run_stage(op_shift)
            run_stage(op_exp)
            run_stage(op_sum)
            run_stage(op_div)

            export_desc = replace(
                base,
                flags=fe_flags(op_export),
                tlwe_words=0,
                glwe_words=int(desc.glwe_words),
                tlwe_src_addr=0,
                glwe_dst_addr=0,
            )
            export_res = self._run_gpu_service(
                export_desc,
                b"",
                gpu_socket=variant.gpu_socket,
                gpu_timeout=variant.gpu_timeout,
                tlwe_word_bytes=WORD_BYTES,
                glwe_word_bytes=WORD_BYTES,
                variant_id=variant.variant_id,
            )
            logging.info("func_stage cmd=%d op=export session=0x%x latency_ns=%d",
                         desc.cmd_id, session_id, int(export_res.latency_ns))

            total_ns = int((time.time() - start) * 1e9)
            return export_res.payload, total_ns
        finally:
            try:
                clear_desc = replace(
                    base,
                    flags=fe_flags(op_clear),
                    tlwe_words=0,
                    glwe_words=0,
                    tlwe_src_addr=0,
                    glwe_dst_addr=0,
                )
                self._run_gpu_service(
                    clear_desc,
                    b"",
                    gpu_socket=variant.gpu_socket,
                    gpu_timeout=variant.gpu_timeout,
                    tlwe_word_bytes=WORD_BYTES,
                    glwe_word_bytes=WORD_BYTES,
                    variant_id=variant.variant_id,
                )
            except Exception as exc:  # noqa: BLE001
                logging.warning("func_stage clear failed: %s", exc)

    def _run_gpu_service(
        self,
        desc: Descriptor,
        tlwe_data: bytes,
        *,
        gpu_socket: str,
        gpu_timeout: int,
        tlwe_word_bytes: int = WORD_BYTES,
        glwe_word_bytes: int = WORD_BYTES,
        tlwe_tail: bytes = b"",
        variant_id: int = 0,
    ) -> GpuServiceResult:
        ipc_desc = GpuIpcDescriptor(
            cmd_id=int(desc.cmd_id),
            mode=int(desc.mode),
            flags=int(desc.flags),
            tlwe_words=int(desc.tlwe_words),
            glwe_words=int(desc.glwe_words),
            tlwe_addr=int(desc.tlwe_src_addr),
            glwe_addr=int(desc.glwe_dst_addr),
            status_addr=int(desc.gpu_shared_addr),
            variant_id=int(variant_id),
        )
        res = run_gpu_service_ipc(
            socket_path=str(gpu_socket),
            desc=ipc_desc,
            tlwe_data=tlwe_data,
            tlwe_word_bytes=int(tlwe_word_bytes),
            glwe_word_bytes=int(glwe_word_bytes),
            timeout_s=float(gpu_timeout),
            tlwe_tail=tlwe_tail,
        )
        if int(res.golden_mismatch) != 0:
            logging.warning(
                "gpu_runtime_service golden_mismatch=%d cmd=%d mode=%d tlwe=%d glwe=%d",
                int(res.golden_mismatch),
                desc.cmd_id,
                desc.mode,
                desc.tlwe_words,
                desc.glwe_words,
            )
        return res

    def _compute_cb_premod(self, tlwe_data: bytes, tlwe_words: int, n_lvl2: int) -> bytes:
        expected_bytes = tlwe_words * WORD_BYTES
        if len(tlwe_data) < expected_bytes:
            raise RuntimeError(f"TLWE payload too short for premod: got={len(tlwe_data)} need={expected_bytes}")

        # Match gpu_runtime_service::normalize_pre_modswitch() for the active n_lvl2.
        # msize = 2 * n_lvl2
        msize = int(n_lvl2) * 2
        interval = ((1 << 63) // msize) * 2
        half_interval = interval // 2

        out = bytearray(tlwe_words * PREMOD_WORD_BYTES)
        for i in range(tlwe_words):
            torus64 = struct.unpack_from("<Q", tlwe_data, i * WORD_BYTES)[0]
            torus32 = torus64 & 0xFFFF_FFFF
            temp = (torus32 << 32) + half_interval
            premod = int(temp // interval)
            struct.pack_into("<i", out, i * PREMOD_WORD_BYTES, premod)
        return bytes(out)

    def _ensure_prewarm(self) -> None:
        if self._prewarmed or not self.prewarm:
            return
        # minimal prewarm: run once with 1-word TLWE/GLWE to build key caches
        dummy = Descriptor(cmd_id=0, mode=1, flags=0,
                           tlwe_src_addr=0, glwe_dst_addr=0, gpu_shared_addr=0,
                           tlwe_words=1, glwe_words=1)
        try:
            variant = self._variant_default
            if variant is not None:
                self._run_cpu_reference(dummy, variant=variant)
            logging.info("Prewarm done")
        except Exception as exc:  # noqa: BLE001
            logging.warning("Prewarm failed: %s", exc)
        self._prewarmed = True

    def _read_phys(self, phys_addr: int, length: int) -> bytes:
        page_off = phys_addr % self.mem_page
        base = phys_addr - page_off
        span = page_off + length
        attempts = 0
        while True:
            try:
                with mmap.mmap(self.mem_fd, span, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ, offset=base) as mm:  # type: ignore[arg-type]
                    mm.seek(page_off)
                    return mm.read(length)
            except BlockingIOError:
                attempts += 1
                if attempts > 3:
                    break
                time.sleep(0.01)
        # fallback: direct pread (may be slower but avoids mmap EAGAIN)
        return os.pread(self.mem_fd, length, phys_addr)

    def _write_phys(self, phys_addr: int, data: bytes) -> None:
        page_off = phys_addr % self.mem_page
        base = phys_addr - page_off
        span = page_off + len(data)
        attempts = 0
        while True:
            try:
                with mmap.mmap(self.mem_fd, span, flags=mmap.MAP_SHARED, prot=mmap.PROT_WRITE, offset=base) as mm:  # type: ignore[arg-type]
                    mm.seek(page_off)
                    mm.write(data)
                return
            except BlockingIOError:
                attempts += 1
                if attempts > 3:
                    break
                time.sleep(0.01)
        # fallback: direct pwrite (may be slower but avoids mmap EAGAIN)
        os.pwrite(self.mem_fd, data, phys_addr)

    def _on_doorbell(self, cmd_id: int, mode: int) -> None:
        slot = self._slot_from_cmd_id(cmd_id)
        desc = None
        for _ in range(20):
            desc = self._parse_descriptor(slot)
            if desc:
                break
            time.sleep(0.001)
        if not desc:
            logging.error("doorbell cmd_id=%d but no descriptor at slot=%d", cmd_id, slot)
            return

        if desc.cmd_id != cmd_id:
            logging.warning("descriptor cmd_id mismatch: doorbell=%d desc=%d slot=%d; using doorbell cmd_id",
                            cmd_id, desc.cmd_id, slot)
            desc.cmd_id = cmd_id
        if desc.mode != mode:
            logging.warning("descriptor mode mismatch: doorbell=%d desc=%d slot=%d; using doorbell mode",
                            mode, desc.mode, slot)
            desc.mode = mode

        logging.info("doorbell cmd_id=%d slot=%d mode=%d flags=0x%02x tlwe=%d glwe=%d tlwe_addr=0x%x glwe_addr=0x%x",
                     cmd_id, slot, desc.mode, desc.flags, desc.tlwe_words, desc.glwe_words,
                     desc.tlwe_src_addr, desc.glwe_dst_addr)
        self.slot_cmd_id[slot] = cmd_id

        # Mark PENDING immediately so nvmevirt can poll (SV packed status qwords).
        status_addr = TB_STATUS_BASE_ADDR + slot * TB_ENTRY_STRIDE_BYTES
        pending_qwords = [
            (cmd_id & 0xFFFF) << 48,
            int(WOP_STATUS_PENDING) & 0xFFFF_FFFF,
            0,
            int(time.time() * 1e9),
        ]
        self._tb_write_qwords(status_addr, pending_qwords)
        t_start = time.monotonic_ns()
        t_in_end = -1
        t_compute_start = -1
        t_compute_end = -1
        t_out_start = -1
        t_out_end = -1
        try:
            elapsed_ns = 0
            golden_mismatch = 0
            error_code = 0
            ftl_tlwe = None
            ftl_glwe = None
            ftl_hits = 0
            ftl_misses = 0
            ftl_ch_mask = 0
            ftl_tlwe_ns = 0
            ftl_glwe_ns = 0
            ftl_tlwe_pages = 0
            ftl_glwe_pages = 0
            if self.engine == "gpu":
                variant = self._select_variant(desc)
                tlwe_bytes = desc.tlwe_words * WORD_BYTES
                if desc.mode == 3 and (desc.flags & FLAG_FUNC_CONCRETE) != 0:
                    stage_override = os.environ.get("CSD_TLWE_STAGE_BYTES", "").strip()
                    if stage_override:
                        try:
                            override_val = int(stage_override)
                        except ValueError:
                            override_val = 0
                        if override_val > 0:
                            tlwe_bytes = override_val
                            logging.info(
                                "override tlwe_bytes=%d via CSD_TLWE_STAGE_BYTES (desc_words=%d)",
                                int(tlwe_bytes),
                                int(desc.tlwe_words),
                            )
                if self._ftl_emu is not None:
                    ftl_tlwe = self._ftl_emu.stage(
                        kind="tlwe",
                        phys_addr=int(desc.tlwe_src_addr),
                        size_bytes=int(tlwe_bytes),
                    )
                    ftl_tlwe_ns = int(ftl_tlwe.latency_ns)
                    logging.info(
                        "[FTL_EMU][TLWE] cmd=%d bytes=%d pages=%d hits=%d misses=%d ch_mask=0x%04x "
                        "flash_ns=%d gc_pages=%d gc_blocks=%d qd=%d waf=%.3f",
                        int(desc.cmd_id),
                        int(ftl_tlwe.bytes),
                        int(ftl_tlwe.pages),
                        int(ftl_tlwe.hits),
                        int(ftl_tlwe.misses),
                        int(ftl_tlwe.channel_mask & 0xFFFF),
                        int(ftl_tlwe.flash_latency_ns),
                        int(ftl_tlwe.gc_pages),
                        int(ftl_tlwe.gc_blocks),
                        int(ftl_tlwe.queue_depth),
                        float(ftl_tlwe.waf),
                    )
                    self._ftl_emu.maybe_sleep(ftl_tlwe_ns)
                tlwe_data = self._read_phys(desc.tlwe_src_addr, tlwe_bytes)
                tlwe_payload_for_gpu = tlwe_data
                tlwe_word_bytes_for_gpu = WORD_BYTES
                glwe_word_bytes_for_gpu = WORD_BYTES
                if desc.mode == 2 and (desc.flags & FLAG_PREMOD_INPUT) != 0:
                    tlwe_payload_for_gpu = self._compute_cb_premod(
                        tlwe_data,
                        desc.tlwe_words,
                        variant.n_lvl2,
                    )
                    tlwe_word_bytes_for_gpu = PREMOD_WORD_BYTES
                t_in_end = time.monotonic_ns()
                t_compute_start = t_in_end
                if desc.mode == 3 and (desc.flags & FLAG_FUNC_CONCRETE) != 0:
                    executor = os.environ.get("CSD_DEEPNN_FHE_EXECUTOR", "").strip().lower()
                    if executor in ("adapter", "wop", "wop_adapter"):
                        glwe_data, elapsed_ns = self._run_concrete_fhe_adapter(
                            desc, tlwe_data, variant=variant
                        )
                        concrete_exec = "adapter"
                    else:
                        use_gpu = _prefer_concrete_gpu(desc.flags)
                        if use_gpu:
                            glwe_data, elapsed_ns = self._run_concrete_fhe_via_gpu(
                                desc, tlwe_data, variant=variant
                            )
                            concrete_exec = "gpu_service"
                        else:
                            glwe_data, elapsed_ns = self._run_concrete_fhe(desc, tlwe_data, variant=variant)
                            concrete_exec = "runtime"
                    error_code = 0
                    golden_mismatch = 0
                    logging.info(
                        "metrics cmd=%d mode=%d flags=0x%02x tlwe_phys_bytes=%d tlwe_payload_bytes=%d "
                        "glwe_out_bytes=%d concrete_exec=%s concrete_total_ns=%d",
                        desc.cmd_id,
                        desc.mode,
                        desc.flags,
                        int(tlwe_bytes),
                        int(desc.tlwe_words * WORD_BYTES),
                        int(desc.glwe_words * WORD_BYTES),
                        concrete_exec,
                        int(elapsed_ns),
                    )
                elif desc.mode == 3 and (desc.flags & FLAG_FUNC_STAGED) != 0:
                    force_split = (desc.flags & FLAG_FUNC_KSPBS_SPLIT) != 0
                    glwe_data, elapsed_ns = self._run_function_eval_softmax_staged(
                        desc,
                        tlwe_data,
                        variant=variant,
                        force_kspbs_split=force_split,
                    )
                    error_code = 0
                    golden_mismatch = 0
                    logging.info(
                        "metrics cmd=%d mode=%d flags=0x%02x tlwe_phys_bytes=%d tlwe_payload_bytes=%d "
                        "glwe_out_bytes=%d func_split_total_ns=%d",
                        desc.cmd_id,
                        desc.mode,
                        desc.flags,
                        int(tlwe_bytes),
                        int(desc.tlwe_words * WORD_BYTES),
                        int(desc.glwe_words * WORD_BYTES),
                        int(elapsed_ns),
                    )
                elif desc.mode == 3 and (desc.flags & FLAG_FUNC_KSPBS_SPLIT) != 0:
                    glwe_data, elapsed_ns, error_code, _ = self._run_kspbs_split(
                        desc,
                        tlwe_data,
                        variant=variant,
                    )
                    golden_mismatch = 0
                elif desc.mode == 0 and (desc.flags & FLAG_VP_KS_ON_BACKEND) != 0:
                    glwe_data, elapsed_ns, error_code, golden_mismatch = self._run_vp_split_ks_on_backend(
                        desc,
                        tlwe_data,
                        variant=variant,
                    )
                elif desc.mode == 1 and (desc.flags & FLAG_BE_KS_ON_BACKEND) != 0:
                    glwe_data, elapsed_ns, error_code, golden_mismatch = self._run_be_split_ks_on_backend(
                        desc,
                        tlwe_data,
                        variant=variant,
                    )
                elif desc.mode == 2 and (desc.flags & FLAG_STEP4_ONLY) != 0:
                    privks_impl = os.environ.get("CSD_PRIVKS_IMPL", "numpy").strip().lower()
                    step4_words = int(variant.cb_step4_words)
                    logging.info(
                        "step4_only flag set; run GPU Step4 (glwe_words=%d) then backend PrivKS step5 (out_words=%d, impl=%s)",
                        step4_words,
                        desc.glwe_words,
                        privks_impl,
                    )
                    step4_desc = replace(desc, glwe_words=step4_words)
                    step4_res = self._run_gpu_service(
                        step4_desc,
                        tlwe_payload_for_gpu,
                        gpu_socket=variant.gpu_socket,
                        gpu_timeout=variant.gpu_timeout,
                        tlwe_word_bytes=tlwe_word_bytes_for_gpu,
                        glwe_word_bytes=glwe_word_bytes_for_gpu,
                        variant_id=variant.variant_id,
                    )
                    step5_payload, step5_ns = self._run_privks_step4(
                        desc,
                        step4_res.payload,
                        variant=variant,
                    )
                    glwe_data = step5_payload
                    elapsed_ns = int(step4_res.latency_ns) + int(step5_ns)
                    error_code = int(step4_res.error_code)
                    golden_mismatch = int(step4_res.golden_mismatch)
                    logging.info(
                        "metrics cmd=%d mode=%d flags=0x%02x tlwe_phys_bytes=%d tlwe_payload_bytes=%d "
                        "step4_gpu_out_bytes=%d step4_gpu_latency_ns=%d step4_woks_ns=%d step4_ks_ns=%d "
                        "step5_out_bytes=%d step5_latency_ns=%d privks_impl=%s",
                        desc.cmd_id,
                        desc.mode,
                        desc.flags,
                        int(tlwe_bytes),
                        int(desc.tlwe_words * tlwe_word_bytes_for_gpu),
                        int(step4_words * glwe_word_bytes_for_gpu),
                        int(step4_res.latency_ns),
                        int(step4_res.woks_ns),
                        int(step4_res.ks_ns),
                        int(desc.glwe_words * WORD_BYTES),
                        int(step5_ns),
                        privks_impl,
                    )
                else:
                    gpu_res = self._run_gpu_service(
                        desc,
                        tlwe_payload_for_gpu,
                        gpu_socket=variant.gpu_socket,
                        gpu_timeout=variant.gpu_timeout,
                        tlwe_word_bytes=tlwe_word_bytes_for_gpu,
                        glwe_word_bytes=glwe_word_bytes_for_gpu,
                        variant_id=variant.variant_id,
                    )
                    glwe_data = gpu_res.payload
                    elapsed_ns = int(gpu_res.latency_ns)
                    error_code = int(gpu_res.error_code)
                    golden_mismatch = int(gpu_res.golden_mismatch)
                    logging.info(
                        "metrics cmd=%d mode=%d flags=0x%02x tlwe_phys_bytes=%d tlwe_payload_bytes=%d "
                        "glwe_out_bytes=%d gpu_latency_ns=%d woks_ns=%d ks_ns=%d resp_glwe_bytes=%d",
                        desc.cmd_id,
                        desc.mode,
                        desc.flags,
                        int(tlwe_bytes),
                        int(desc.tlwe_words * tlwe_word_bytes_for_gpu),
                        int(desc.glwe_words * WORD_BYTES),
                        int(gpu_res.latency_ns),
                        int(gpu_res.woks_ns),
                        int(gpu_res.ks_ns),
                        int(gpu_res.resp_glwe_bytes),
                    )
                t_compute_end = time.monotonic_ns()
                t_out_start = t_compute_end
                if self._ftl_emu is not None:
                    ftl_glwe = self._ftl_emu.stage(
                        kind="glwe",
                        phys_addr=int(desc.glwe_dst_addr),
                        size_bytes=int(desc.glwe_words * WORD_BYTES),
                    )
                    ftl_glwe_ns = int(ftl_glwe.latency_ns)
                    logging.info(
                        "[FTL_EMU][GLWE] cmd=%d bytes=%d pages=%d hits=%d misses=%d ch_mask=0x%04x "
                        "flash_ns=%d gc_pages=%d gc_blocks=%d qd=%d waf=%.3f",
                        int(desc.cmd_id),
                        int(ftl_glwe.bytes),
                        int(ftl_glwe.pages),
                        int(ftl_glwe.hits),
                        int(ftl_glwe.misses),
                        int(ftl_glwe.channel_mask & 0xFFFF),
                        int(ftl_glwe.flash_latency_ns),
                        int(ftl_glwe.gc_pages),
                        int(ftl_glwe.gc_blocks),
                        int(ftl_glwe.queue_depth),
                        float(ftl_glwe.waf),
                    )
                if self.keep_outputs:
                    Path(f"/tmp/csd_tlwe_{desc.cmd_id}.bin").write_bytes(tlwe_data)
                    Path(f"/tmp/csd_glwe_{desc.cmd_id}.bin").write_bytes(glwe_data)
            else:
                variant = self._select_variant(desc)
                tlwe_bytes = desc.tlwe_words * WORD_BYTES
                if self._ftl_emu is not None:
                    ftl_tlwe = self._ftl_emu.stage(
                        kind="tlwe",
                        phys_addr=int(desc.tlwe_src_addr),
                        size_bytes=int(tlwe_bytes),
                    )
                    ftl_tlwe_ns = int(ftl_tlwe.latency_ns)
                    logging.info(
                        "[FTL_EMU][TLWE] cmd=%d bytes=%d pages=%d hits=%d misses=%d ch_mask=0x%04x "
                        "flash_ns=%d gc_pages=%d gc_blocks=%d qd=%d waf=%.3f",
                        int(desc.cmd_id),
                        int(ftl_tlwe.bytes),
                        int(ftl_tlwe.pages),
                        int(ftl_tlwe.hits),
                        int(ftl_tlwe.misses),
                        int(ftl_tlwe.channel_mask & 0xFFFF),
                        int(ftl_tlwe.flash_latency_ns),
                        int(ftl_tlwe.gc_pages),
                        int(ftl_tlwe.gc_blocks),
                        int(ftl_tlwe.queue_depth),
                        float(ftl_tlwe.waf),
                    )
                    self._ftl_emu.maybe_sleep(ftl_tlwe_ns)
                t_in_end = time.monotonic_ns()
                t_compute_start = t_in_end
                tmp_tlwe, tmp_glwe, elapsed_ns = self._run_cpu_reference(desc, variant=variant)
                glwe_data = tmp_glwe.read_bytes()
                t_compute_end = time.monotonic_ns()
                t_out_start = t_compute_end
                if self._ftl_emu is not None:
                    ftl_glwe = self._ftl_emu.stage(
                        kind="glwe",
                        phys_addr=int(desc.glwe_dst_addr),
                        size_bytes=int(desc.glwe_words * WORD_BYTES),
                    )
                    ftl_glwe_ns = int(ftl_glwe.latency_ns)
                    logging.info(
                        "[FTL_EMU][GLWE] cmd=%d bytes=%d pages=%d hits=%d misses=%d ch_mask=0x%04x "
                        "flash_ns=%d gc_pages=%d gc_blocks=%d qd=%d waf=%.3f",
                        int(desc.cmd_id),
                        int(ftl_glwe.bytes),
                        int(ftl_glwe.pages),
                        int(ftl_glwe.hits),
                        int(ftl_glwe.misses),
                        int(ftl_glwe.channel_mask & 0xFFFF),
                        int(ftl_glwe.flash_latency_ns),
                        int(ftl_glwe.gc_pages),
                        int(ftl_glwe.gc_blocks),
                        int(ftl_glwe.queue_depth),
                        float(ftl_glwe.waf),
                    )
            self._write_phys(
                desc.glwe_dst_addr,
                _pad_payload(glwe_data, desc.glwe_words * WORD_BYTES),
            )
            if self._ftl_emu is not None and ftl_glwe is not None:
                self._ftl_emu.maybe_sleep(ftl_glwe_ns)
            t_out_end = time.monotonic_ns()
            if self.slot_cmd_id.get(slot) != desc.cmd_id:
                logging.warning("slot %d cmd_id=%d stale complete (current=%s), skip status update",
                                slot, desc.cmd_id, self.slot_cmd_id.get(slot))
                return

            # If FTL emu delay injection is enabled, reflect the injected sleep in the reported
            # latency so nvmevirt status/metrics stay consistent with wall time.
            ftl_delay_ns = 0
            reported_latency_ns = int(elapsed_ns)
            if self._ftl_emu is not None:
                try:
                    cfg = getattr(self._ftl_emu, "cfg", None)
                    if cfg is not None and bool(getattr(cfg, "delay", False)):
                        scale = float(getattr(cfg, "delay_scale", 1.0))
                        if scale <= 0:
                            scale = 1.0
                        ftl_delay_ns = int((int(ftl_tlwe_ns) + int(ftl_glwe_ns)) * scale)
                        if ftl_delay_ns > 0:
                            reported_latency_ns += ftl_delay_ns
                except Exception:  # noqa: BLE001
                    pass
            status_word = WOP_STATUS_COMPLETE
            if golden_mismatch != 0:
                status_word = WOP_STATUS_ERROR
                error_code = golden_mismatch & 0xFFFF_FFFF
            if error_code != 0:
                status_word = WOP_STATUS_ERROR

            if self._ftl_emu is not None:
                if ftl_tlwe is not None:
                    ftl_hits += int(ftl_tlwe.hits)
                    ftl_misses += int(ftl_tlwe.misses)
                    ftl_ch_mask |= int(ftl_tlwe.channel_mask)
                    ftl_tlwe_pages = int(ftl_tlwe.pages)
                if ftl_glwe is not None:
                    ftl_hits += int(ftl_glwe.hits)
                    ftl_misses += int(ftl_glwe.misses)
                    ftl_ch_mask |= int(ftl_glwe.channel_mask)
                    ftl_glwe_pages = int(ftl_glwe.pages)
                stats = getattr(self._ftl_emu, "stats", None)
                host_wr_pages = int(getattr(stats, "host_write_pages", 0)) if stats is not None else 0
                flash_wr_pages = int(getattr(stats, "flash_write_pages", 0)) if stats is not None else 0
                flash_rd_pages = int(getattr(stats, "flash_read_pages", 0)) if stats is not None else 0
                gc_pages = int(getattr(stats, "gc_pages", 0)) if stats is not None else 0
                gc_blocks = int(getattr(stats, "gc_blocks", 0)) if stats is not None else 0
                gc_events = int(getattr(stats, "gc_events", 0)) if stats is not None else 0
                qd_peak = int(getattr(stats, "queue_depth_peak", 0)) if stats is not None else 0
                waf = float(flash_wr_pages) / float(host_wr_pages) if host_wr_pages > 0 else 1.0
                logging.info(
                    "[FTL_EMU][SUMMARY] cmd=%d tlwe_pages=%d glwe_pages=%d hits=%d misses=%d ch_mask=0x%04x "
                    "tlwe_ns=%d glwe_ns=%d sleep_ns=%d host_wr_pages=%d flash_wr_pages=%d flash_rd_pages=%d "
                    "waf=%.3f gc_pages=%d gc_blocks=%d gc_events=%d qd_peak=%d",
                    int(desc.cmd_id),
                    int(ftl_tlwe_pages),
                    int(ftl_glwe_pages),
                    int(ftl_hits),
                    int(ftl_misses),
                    int(ftl_ch_mask & 0xFFFF),
                    int(ftl_tlwe_ns),
                    int(ftl_glwe_ns),
                    int(ftl_delay_ns),
                    int(host_wr_pages),
                    int(flash_wr_pages),
                    int(flash_rd_pages),
                    float(waf),
                    int(gc_pages),
                    int(gc_blocks),
                    int(gc_events),
                    int(qd_peak),
                )

            reserved0 = int(ftl_tlwe_pages) & 0xFFFF
            reserved1 = (((int(ftl_ch_mask) & 0xFFFF) << 16) | (int(ftl_glwe_pages) & 0xFFFF)) & 0xFFFFFFFF
            status_qwords = [
                ((int(desc.cmd_id) & 0xFFFF) << 48) | ((reserved0 & 0xFFFF) << 32) | (reserved1 & 0xFFFFFFFF),
                ((int(error_code) & 0xFFFF_FFFF) << 32) | (int(status_word) & 0xFFFF_FFFF),
                int(reported_latency_ns) & 0xFFFF_FFFF_FFFF_FFFF,
                int(time.time() * 1e9) & 0xFFFF_FFFF_FFFF_FFFF,
            ]
            self._tb_write_qwords(status_addr, status_qwords)
            logging.info(
                "engine=%s cmd=%d mode=%d tlwe=%d glwe=%d latency_ns=%d golden_mismatch=%d status=0x%08x",
                self.engine,
                desc.cmd_id,
                desc.mode,
                desc.tlwe_words,
                desc.glwe_words,
                int(reported_latency_ns),
                int(golden_mismatch),
                status_word,
            )
            self._emit_pipeline_trace(
                desc=desc,
                tlwe_bytes=int(desc.tlwe_words * WORD_BYTES),
                glwe_bytes=int(desc.glwe_words * WORD_BYTES),
                t_start=int(t_start),
                t_in_end=int(t_in_end),
                t_compute_start=int(t_compute_start),
                t_compute_end=int(t_compute_end),
                t_out_start=int(t_out_start),
                t_out_end=int(t_out_end),
                error=0,
            )
        except Exception as exc:  # noqa: BLE001
            logging.exception("doorbell cmd_id=%d failed: %s", cmd_id, exc)
            status_qwords = [
                (int(desc.cmd_id) & 0xFFFF) << 48,
                (1 << 32) | int(WOP_STATUS_ERROR),
                0,
                int(time.time() * 1e9),
            ]
            self._tb_write_qwords(status_addr, status_qwords)
            if desc is not None:
                if t_out_end < 0:
                    t_out_end = time.monotonic_ns()
                if t_out_start < 0:
                    t_out_start = t_out_end
                self._emit_pipeline_trace(
                    desc=desc,
                    tlwe_bytes=int(desc.tlwe_words * WORD_BYTES),
                    glwe_bytes=int(desc.glwe_words * WORD_BYTES),
                    t_start=int(t_start),
                    t_in_end=int(t_in_end),
                    t_compute_start=int(t_compute_start),
                    t_compute_end=int(t_compute_end),
                    t_out_start=int(t_out_start),
                    t_out_end=int(t_out_end),
                    error=1,
                )

    # --- Server loop ---
    def serve(self) -> None:
        if os.path.exists(self.socket_path):
            os.remove(self.socket_path)
        self._listen_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listen_sock.bind(self.socket_path)
        self._listen_sock.listen(1)
        logging.info("Prewarm=%s", self.prewarm)
        if self.prewarm:
            threading.Thread(
                target=self._ensure_prewarm,
                name="csd_backend_prewarm",
                daemon=True,
            ).start()
        logging.info("Listening on %s", self.socket_path)
        while True:
            client, _ = self._listen_sock.accept()
            logging.info("Accepted connection")
            self._client_sock = client
            try:
                self._handle_client(client)
            finally:
                logging.info("Connection closed")
                try:
                    client.close()
                except Exception:
                    pass
                self._client_sock = None

    def _handle_client(self, sock: socket.socket) -> None:
        file = sock.makefile("rwb")
        for line in file:
            try:
                payload = json.loads(line)
                op = payload.get("op")
                if op == "mem_read":
                    logging.debug("RX op=%s payload=%s", op, payload)
                else:
                    logging.info("RX op=%s payload=%s", op, payload)
                if op == "ping":
                    resp = self.handle_ping()
                elif op == "axil_write":
                    resp = self.handle_axil_write(payload)
                elif op == "axil_read":
                    resp = {"status": "ok", "data": "0x0"}
                elif op == "mem_write":
                    resp = self.handle_mem_write(payload)
                elif op == "mem_read":
                    resp = self.handle_mem_read(payload)
                elif op == "set_status":
                    resp = self.handle_set_status(payload)
                elif op == "notify_cmd":
                    resp = self.handle_notify_cmd(payload)
                else:
                    resp = {"status": "error", "reason": f"unknown op {op}"}
            except Exception as exc:  # noqa: BLE001
                logging.exception("Error handling request")
                resp = {"status": "error", "reason": str(exc)}
            try:
                file.write((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
                file.flush()
            except BrokenPipeError:
                logging.warning("Broken pipe while replying op=%s", op)
                break


def parse_args() -> argparse.Namespace:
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
    return parser.parse_args()


def main() -> int:
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    backend = CsdBackend(args)
    try:
        backend.serve()
    finally:
        if backend._privks_step4 is not None:
            backend._privks_step4.close()
        if backend._kspbs_split is not None:
            try:
                backend._kspbs_split.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        if backend._listen_sock:
            backend._listen_sock.close()
        if backend._client_sock:
            backend._client_sock.close()
        os.close(backend.mem_fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
