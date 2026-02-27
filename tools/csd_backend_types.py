#!/usr/bin/env python3
"""Shared descriptor/variant/keyset model helpers for CSD backend."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path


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


def read_keyset_meta(path: Path) -> KeysetMeta:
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
