#!/usr/bin/env python3
"""
PrivKS Step5 (PrivKS) reference implementation for nvmevirt CSD backend.

This implements the same algorithm as tfhe-cpu-baseline-wopbs:
  circuitPrivKS(result, u=0, x=Step4_LWE_lvl2)

Notes:
- Input: Step4 output is LWE(lvl2) with (n_lvl2 + 1) torus64 words (little-endian u64).
- Output: TLweSample32 flattened as (k+1) * n_lvl1 torus32 words, but encoded as 8-byte
  little-endian words (zero-extended) to match existing nvmevirt e2e contracts.
- Key: uses privKS section in wop_keyset.bin (WOPKEY v1), memory-mapped read-only.
"""

from __future__ import annotations

import argparse
import mmap
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

from csd_file_utils import fd_size_bytes


_MAGIC = b"WOPKEY\x00\x00"
_HEADER_FMT_V1 = "<8s" + "I" * 13 + "Q" * 8 + "I" * 11  # 168 bytes
_HEADER_FMT_V2 = "<8s" + "I" * 14 + "Q" * 8 + "I" * 11  # 172 bytes (adds glwe_dimension)
_HEADER_PREFIX = struct.Struct("<8sI")
_HEADER_MAX_SIZE = max(struct.calcsize(_HEADER_FMT_V1), struct.calcsize(_HEADER_FMT_V2))


@dataclass(frozen=True)
class KeysetHeader:
    version: int
    flags: int
    n_lvl0: int
    n_lvl1: int
    n_lvl2: int
    glwe_dimension: int
    ell_lvl2: int
    ks_length_lvl21: int
    ks_basebit_lvl21: int
    offset_privks: int
    privks_values: int


def read_keyset_header(path: Path) -> KeysetHeader:
    with path.open("rb") as f:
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
    q64 = vals[2 + u32_count : 2 + u32_count + 8]
    counts = vals[2 + u32_count + 8 :]

    if version == 1:
        (
            flags,
            n_lvl0,
            n_lvl1,
            n_lvl2,
            ell_lvl2,
            ks_length_lvl21,
            ks_basebit_lvl21,
            _kslength_lvl10,
            _ksbasebit_lvl10,
            _kslength_lvl10_gpbs,
            _ksbasebit_lvl10_gpbs,
            _reserved32,
        ) = u32
        glwe_dimension = 1
    else:
        (
            flags,
            n_lvl0,
            n_lvl1,
            n_lvl2,
            glwe_dimension,
            ell_lvl2,
            ks_length_lvl21,
            ks_basebit_lvl21,
            _kslength_lvl10,
            _ksbasebit_lvl10,
            _kslength_lvl10_gpbs,
            _ksbasebit_lvl10_gpbs,
            _reserved32,
        ) = u32

    offset_privks = int(q64[6])
    privks_values = int(counts[4])

    return KeysetHeader(
        version=int(version),
        flags=int(flags),
        n_lvl0=int(n_lvl0),
        n_lvl1=int(n_lvl1),
        n_lvl2=int(n_lvl2),
        glwe_dimension=int(glwe_dimension),
        ell_lvl2=int(ell_lvl2),
        ks_length_lvl21=int(ks_length_lvl21),
        ks_basebit_lvl21=int(ks_basebit_lvl21),
        offset_privks=offset_privks,
        privks_values=privks_values,
    )


class PrivksStep4:
    """
    Step5 (PrivKS) executor with a memory-mapped privKS keyset section.
    """

    def __init__(self, keyset_path: Path):
        self.keyset_path = Path(keyset_path).resolve()
        self.header = read_keyset_header(self.keyset_path)
        if self.header.version not in (1, 2):
            raise RuntimeError(f"unsupported keyset version: {self.header.version}")

        self.k_plus_1 = int(self.header.glwe_dimension) + 1
        self.n_lvl1 = int(self.header.n_lvl1)
        self.n_lvl2 = int(self.header.n_lvl2)
        self.kslen = int(self.header.ks_length_lvl21)
        self.basebit = int(self.header.ks_basebit_lvl21)
        self.base = 1 << self.basebit
        self.mask = self.base - 1

        # prec_offset = 1<<(64-(1+basebit*kslen))
        shift = 64 - (1 + self.basebit * self.kslen)
        if shift <= 0 or shift >= 64:
            raise RuntimeError(f"invalid privKS precision shift: {shift}")
        self.prec_offset = np.uint64(1) << np.uint64(shift)

        # privKS section layout matches cpu_reference_runner::apply_keyset():
        # privKS[u][i][j][aij].a[q].coefs[p] (little-endian int32)
        priv_dim_u = self.k_plus_1
        priv_dim_i = self.n_lvl2 + 1
        priv_dim_j = self.kslen
        priv_dim_digit = self.base
        priv_dim_q = self.k_plus_1
        priv_dim_p = self.n_lvl1
        expected_values = (
            priv_dim_u
            * priv_dim_i
            * priv_dim_j
            * priv_dim_digit
            * priv_dim_q
            * priv_dim_p
        )
        if self.header.privks_values != expected_values:
            raise RuntimeError(
                "keyset privKS size mismatch "
                f"(expected {expected_values}, got {self.header.privks_values})"
            )

        privks_bytes = expected_values * 4
        offset_privks = int(self.header.offset_privks)

        self._fd: Optional[int] = None
        self._mm: Optional[mmap.mmap] = None

        fd = os.open(self.keyset_path, os.O_RDONLY)
        self._fd = fd
        keyset_size = fd_size_bytes(fd)
        if offset_privks + privks_bytes > keyset_size:
            raise RuntimeError(
                "privKS section exceeds keyset file size "
                f"(need end={offset_privks + privks_bytes}, size={keyset_size})"
            )

        page = mmap.PAGESIZE
        base_off = offset_privks - (offset_privks % page)
        inner_off = offset_privks - base_off
        if inner_off % 4 != 0:
            raise RuntimeError(f"privKS offset not int32-aligned: {offset_privks}")

        mm = mmap.mmap(fd, inner_off + privks_bytes, access=mmap.ACCESS_READ, offset=base_off)
        self._mm = mm

        self.privks = np.ndarray(
            shape=(priv_dim_u, priv_dim_i, priv_dim_j, priv_dim_digit, priv_dim_q, priv_dim_p),
            dtype=np.dtype("<i4"),
            buffer=mm,
            offset=inner_off,
            order="C",
        )

        # Precompute digit extraction shifts for all j.
        self._digit_shifts = [64 - (j + 1) * self.basebit for j in range(self.kslen)]

    def close(self) -> None:
        if self._mm is not None:
            self._mm.close()
            self._mm = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def run_bytes(self, step4_payload: bytes, *, u: int = 0, glwe_words: int = 2048) -> bytes:
        if u < 0 or u >= self.k_plus_1:
            raise ValueError(f"unsupported u={u} (expected 0..{self.k_plus_1 - 1})")

        x_u64 = np.frombuffer(step4_payload, dtype=np.dtype("<u8"))
        expected_words = self.n_lvl2 + 1
        if x_u64.size < expected_words:
            raise ValueError(
                f"step4 payload too short: need {expected_words} u64 words, got {x_u64.size}"
            )
        x_u64 = x_u64[:expected_words]

        start = time.time()
        aibar = x_u64 + self.prec_offset
        res = np.zeros((self.k_plus_1, self.n_lvl1), dtype=np.int32)

        # Tight loop: 2049 * 10 = 20490 iterations; each does one (2x1024) int32 subtract.
        priv_u = self.privks[u]
        mask = self.mask
        shifts = self._digit_shifts
        for i in range(expected_words):
            row_i = priv_u[i]  # (kslen, base, k+1, n_lvl1)
            aibar_i = int(aibar[i])
            for j, shift in enumerate(shifts):
                digit = (aibar_i >> shift) & mask
                if digit:
                    res -= row_i[j, int(digit)]

        flat = res.reshape(-1)
        default_words = int(flat.size)  # (k+1) * n_lvl1
        out_words = default_words if glwe_words == 0 else min(int(glwe_words), default_words)
        out_u64 = flat[:out_words].astype(np.uint32).astype(np.uint64)
        _ = time.time() - start  # keep local for optional profiling hooks
        return out_u64.astype(np.dtype("<u8")).tobytes()


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="PrivKS step4-only executor (software)")
    p.add_argument("--keyset", required=True, help="wop_keyset.bin path")
    p.add_argument("--step4", required=True, help="Step4 input file (u64 words)")
    p.add_argument("--out", required=True, help="Output file (u64 words, zero-extended torus32)")
    p.add_argument("--glwe-words", type=int, default=2048, help="Output words (default: 2048)")
    p.add_argument("--u", type=int, default=0, help="PrivKS u selector (default: 0)")
    return p.parse_args()


def main() -> int:
    args = _parse_args()
    keyset = Path(args.keyset).resolve()
    step4 = Path(args.step4).resolve()
    out = Path(args.out).resolve()
    payload = step4.read_bytes()

    runner = PrivksStep4(keyset)
    try:
        out_bytes = runner.run_bytes(payload, u=args.u, glwe_words=args.glwe_words)
    finally:
        runner.close()

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(out_bytes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
