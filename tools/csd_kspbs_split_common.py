#!/usr/bin/env python3
"""
Common utilities for KSPBS split tooling (backend/CSD side).

This module intentionally contains no CLI. It provides:
- keyset header parsing for wop_keyset.bin
- a mmap-backed KeySwitch_lv10 executor (PreksLv10)
- TLWE accumulator -> lvl1 LWE extraction helper
"""

from __future__ import annotations

import mmap
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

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
    glwe_dimension: int
    kslength_lvl10: int
    ksbasebit_lvl10: int
    kslength_lvl10_gpbs: int
    ksbasebit_lvl10_gpbs: int
    offset_preks_lvl10: int
    offset_preks_lvl10_gpbs: int
    preks_lvl10_samples: int
    preks_lvl10_words: int
    preks_lvl10_gpbs_samples: int
    preks_lvl10_gpbs_words: int


def read_keyset_header(path: Path) -> KeysetHeader:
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
    q64 = vals[2 + u32_count : 2 + u32_count + 8]
    counts = vals[2 + u32_count + 8 :]

    if version == 1:
        (
            flags,
            n_lvl0,
            n_lvl1,
            _n_lvl2,
            _ell_lvl2,
            _ks_length_lvl21,
            _ks_basebit_lvl21,
            kslength_lvl10,
            ksbasebit_lvl10,
            kslength_lvl10_gpbs,
            ksbasebit_lvl10_gpbs,
            _reserved32,
        ) = u32
        glwe_dimension = 1
    else:
        (
            flags,
            n_lvl0,
            n_lvl1,
            _n_lvl2,
            glwe_dimension,
            _ell_lvl2,
            _ks_length_lvl21,
            _ks_basebit_lvl21,
            kslength_lvl10,
            ksbasebit_lvl10,
            kslength_lvl10_gpbs,
            ksbasebit_lvl10_gpbs,
            _reserved32,
        ) = u32

    offset_preks_lvl10 = int(q64[3])
    offset_preks_lvl10_gpbs = int(q64[4])
    preks_lvl10_samples = int(counts[6])
    preks_lvl10_words = int(counts[7])
    preks_lvl10_gpbs_samples = int(counts[8])
    preks_lvl10_gpbs_words = int(counts[9])

    return KeysetHeader(
        version=int(version),
        flags=int(flags),
        n_lvl0=int(n_lvl0),
        n_lvl1=int(n_lvl1),
        glwe_dimension=int(glwe_dimension),
        kslength_lvl10=int(kslength_lvl10),
        ksbasebit_lvl10=int(ksbasebit_lvl10),
        kslength_lvl10_gpbs=int(kslength_lvl10_gpbs),
        ksbasebit_lvl10_gpbs=int(ksbasebit_lvl10_gpbs),
        offset_preks_lvl10=offset_preks_lvl10,
        offset_preks_lvl10_gpbs=offset_preks_lvl10_gpbs,
        preks_lvl10_samples=preks_lvl10_samples,
        preks_lvl10_words=preks_lvl10_words,
        preks_lvl10_gpbs_samples=preks_lvl10_gpbs_samples,
        preks_lvl10_gpbs_words=preks_lvl10_gpbs_words,
    )


class PreksLv10:
    """
    KeySwitch_lv10 executor backed by a memory-mapped preKS (lvl10) section.
    """

    def __init__(self, keyset_path: Path, *, is_gpbs: bool):
        self.keyset_path = Path(keyset_path).resolve()
        self.header = read_keyset_header(self.keyset_path)
        if self.header.version not in (1, 2):
            raise RuntimeError(f"unsupported keyset version: {self.header.version}")

        self.n_lvl0 = int(self.header.n_lvl0)
        self.n_lvl1 = int(self.header.n_lvl1)
        self.is_gpbs = bool(is_gpbs)
        if self.is_gpbs:
            self.kslen = int(self.header.kslength_lvl10_gpbs)
            self.basebit = int(self.header.ksbasebit_lvl10_gpbs)
        else:
            self.kslen = int(self.header.kslength_lvl10)
            self.basebit = int(self.header.ksbasebit_lvl10)
        self.base = 1 << self.basebit
        self.mask = self.base - 1

        shift = 32 - (1 + self.basebit * self.kslen)
        if shift <= 0 or shift >= 32:
            raise RuntimeError(f"invalid KeySwitch precision shift: {shift}")
        self.prec_offset = np.uint32(1) << np.uint32(shift)

        expected_samples = self.n_lvl1 * self.kslen * self.base
        samples_hdr = (
            self.header.preks_lvl10_gpbs_samples if self.is_gpbs else self.header.preks_lvl10_samples
        )
        if samples_hdr != expected_samples:
            raise RuntimeError(
                "keyset preKS lvl10 samples mismatch "
                f"(expected {expected_samples}, got {samples_hdr}, is_gpbs={self.is_gpbs})"
            )
        expected_words = self.n_lvl0 + 1
        words_hdr = (
            self.header.preks_lvl10_gpbs_words if self.is_gpbs else self.header.preks_lvl10_words
        )
        if words_hdr != expected_words:
            raise RuntimeError(
                "keyset preKS lvl10 words mismatch "
                f"(expected {expected_words}, got {words_hdr}, is_gpbs={self.is_gpbs})"
            )

        preks_bytes = expected_samples * expected_words * 4
        offset_preks = (
            int(self.header.offset_preks_lvl10_gpbs) if self.is_gpbs else int(self.header.offset_preks_lvl10)
        )

        self._fd: Optional[int] = None
        self._mm: Optional[mmap.mmap] = None

        fd = os.open(self.keyset_path, os.O_RDONLY)
        self._fd = fd
        keyset_size = fd_size_bytes(fd)
        if offset_preks + preks_bytes > keyset_size:
            raise RuntimeError(
                "preKS section exceeds keyset file size "
                f"(need end={offset_preks + preks_bytes}, size={keyset_size})"
            )

        page = mmap.PAGESIZE
        base_off = offset_preks - (offset_preks % page)
        inner_off = offset_preks - base_off
        if inner_off % 4 != 0:
            raise RuntimeError(f"preKS offset not int32-aligned: {offset_preks}")

        mm = mmap.mmap(fd, inner_off + preks_bytes, access=mmap.ACCESS_READ, offset=base_off)
        self._mm = mm
        self.preks = np.ndarray(
            shape=(self.n_lvl1, self.kslen, self.base, expected_words),
            dtype=np.dtype("<i4"),
            buffer=mm,
            offset=inner_off,
            order="C",
        )

        self._digit_shifts = [32 - (j + 1) * self.basebit for j in range(self.kslen)]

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

    def run_batch_bytes(self, lwe_lvl1_payload: bytes, *, word_bytes: int) -> bytes:
        """
        KeySwitch a batch of lvl1 LWEs.

        Input layout:
          lwe_lvl1_payload = batch * (n_lvl1+1) words, each word is 4B(u32) or 8B(u64 with low32 used).
        Output layout:
          batch * (n_lvl0+1) words, encoded as 8B words with zero-extended torus32.
        """
        expected_words_lvl1 = int(self.n_lvl1) + 1
        word_bytes = int(word_bytes)
        if word_bytes not in (4, 8):
            raise ValueError(f"unsupported word_bytes={word_bytes} (expected 4 or 8)")
        sample_bytes = expected_words_lvl1 * word_bytes
        if len(lwe_lvl1_payload) == 0 or len(lwe_lvl1_payload) % sample_bytes != 0:
            raise ValueError(
                "lvl1 payload size mismatch: "
                f"bytes={len(lwe_lvl1_payload)} expect_multiple_of={sample_bytes}"
            )
        batch = len(lwe_lvl1_payload) // sample_bytes

        if word_bytes == 8:
            x_u32 = np.frombuffer(lwe_lvl1_payload, dtype=np.dtype("<u8")).astype(np.uint32)
        else:
            x_u32 = np.frombuffer(lwe_lvl1_payload, dtype=np.dtype("<u4"))
        if x_u32.size != batch * expected_words_lvl1:
            raise ValueError(
                f"lvl1 payload words mismatch: got={x_u32.size} expect={batch * expected_words_lvl1}"
            )
        x_u32 = x_u32.reshape((batch, expected_words_lvl1))

        start = time.time()
        aibar = x_u32[:, : self.n_lvl1] + self.prec_offset  # (batch, n_lvl1) u32
        res = np.zeros((batch, self.n_lvl0 + 1), dtype=np.int32)
        res[:, self.n_lvl0] = x_u32[:, self.n_lvl1].view(np.int32)

        mask = self.mask
        shifts = self._digit_shifts
        for i in range(self.n_lvl1):
            row_i = self.preks[i]  # (kslen, base, n_lvl0+1)
            aibar_i = aibar[:, i]
            for j, shift in enumerate(shifts):
                digits = ((aibar_i >> shift) & mask).astype(np.intp)
                nz = digits != 0
                if np.any(nz):
                    res[nz] -= row_i[j, digits[nz]]

        _ = time.time() - start  # local hook for optional profiling
        out_u64 = res.astype(np.uint32).astype(np.uint64)
        return out_u64.astype(np.dtype("<u8")).tobytes()

    def run_bytes(self, lwe_lvl1_payload: bytes) -> bytes:
        """
        Backward-compatible single-sample wrapper.
        """
        expected_words_lvl1 = int(self.n_lvl1) + 1
        if len(lwe_lvl1_payload) == expected_words_lvl1 * 4:
            word_bytes = 4
        elif len(lwe_lvl1_payload) == expected_words_lvl1 * 8:
            word_bytes = 8
        else:
            raise ValueError(
                "lvl1 payload size mismatch (single-sample): "
                f"bytes={len(lwe_lvl1_payload)} expect={expected_words_lvl1 * 4} or {expected_words_lvl1 * 8}"
            )
        return self.run_batch_bytes(lwe_lvl1_payload, word_bytes=word_bytes)


def extract_lvl1_from_tlwe32_bytes(tlwe_payload: bytes, *, word_bytes: int = 8) -> bytes:
    """
    Extract LWE(lvl1) from TLWE accumulator (k=1, N=1024):
      out.a[n] = b[0], out.a[0] = a[0], out.a[i] = -a[n-i] for i in 1..n-1

    tlwe_payload layout: [(q=0) 1024][(q=1) 1024] torus32 words, encoded as 4B or 8B words.
    """
    n = 1024
    if word_bytes not in (4, 8):
        raise ValueError(f"unsupported word_bytes={word_bytes}")
    expect_words = 2 * n
    if len(tlwe_payload) < expect_words * word_bytes:
        raise ValueError(
            f"tlwe payload too short: need {expect_words * word_bytes} bytes, got {len(tlwe_payload)}"
        )

    if word_bytes == 8:
        tlwe_u32 = np.frombuffer(tlwe_payload, dtype=np.dtype("<u8")).astype(np.uint32)
    else:
        tlwe_u32 = np.frombuffer(tlwe_payload, dtype=np.dtype("<u4"))
    tlwe_u32 = tlwe_u32[:expect_words]

    tlwe = tlwe_u32.reshape((2, n))
    a = tlwe[0].view(np.int32)
    b = tlwe[1].view(np.int32)

    out = np.zeros((n + 1,), dtype=np.int32)
    out[n] = b[0]
    out[0] = a[0]
    out[1:n] = (-a[n - 1 : 0 : -1]).astype(np.int32)

    out_u64 = out.astype(np.uint32).astype(np.uint64)
    return out_u64.astype(np.dtype("<u8")).tobytes()


def first_mismatch(a: bytes, b: bytes, *, word_bytes: int) -> Optional[Tuple[int, int, int]]:
    if len(a) != len(b):
        raise ValueError("buffers size mismatch")
    if len(a) % word_bytes != 0:
        raise ValueError("buffer not aligned to word_bytes")
    words = len(a) // word_bytes
    for i in range(words):
        off = i * word_bytes
        wa = int.from_bytes(a[off : off + word_bytes], "little", signed=False)
        wb = int.from_bytes(b[off : off + word_bytes], "little", signed=False)
        if wa != wb:
            return i, wa, wb
    return None
