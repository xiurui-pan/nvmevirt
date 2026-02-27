#!/usr/bin/env python3
"""In-memory 256-bit qword store used by host_ctrl backend simulation."""

from __future__ import annotations

import struct
import threading
from typing import Dict, Iterable, List


def qwords_to_bytes(qwords: Iterable[int]) -> bytes:
    return b"".join(struct.pack("<Q", int(q) & 0xFFFF_FFFF_FFFF_FFFF) for q in qwords)


def bytes_to_qwords(buf: bytes) -> List[int]:
    if len(buf) % 8 != 0:
        raise ValueError("buffer length must be multiple of 8 bytes")
    return list(struct.unpack("<" + "Q" * (len(buf) // 8), buf))


class TbMemStore:
    """Thread-safe sparse memory for 32-byte qword windows."""

    def __init__(self) -> None:
        self._mem: Dict[int, bytes] = {}
        self._lock = threading.Lock()

    def write_qwords(self, addr: int, qwords: Iterable[int]) -> None:
        buf = qwords_to_bytes(qwords).ljust(32, b"\x00")
        with self._lock:
            self._mem[int(addr)] = buf

    def read_qwords(self, addr: int) -> List[int]:
        with self._lock:
            buf = self._mem.get(int(addr), b"\x00" * 32)
        return bytes_to_qwords(buf.ljust(32, b"\x00"))
