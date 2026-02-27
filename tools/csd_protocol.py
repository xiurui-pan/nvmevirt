#!/usr/bin/env python3
"""Shared WoP/CSD protocol constants and qword packing helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List

WOP_DESC_RING_CAPACITY = 16

TB_RING_CTRL_ADDR = 0x0000
TB_DESC_BASE_ADDR = 0x0020
TB_STATUS_BASE_ADDR = 0x0040
TB_ENTRY_STRIDE_BYTES = 0x20

TB_CTRL_CMD_ADDR = 0x0000
TB_CTRL_DESC_PTR_LO_ADDR = 0x0008
TB_CTRL_DESC_PTR_HI_ADDR = 0x000C

WOP_CTRL_CMD_MODE_SHIFT = 16
WOP_CTRL_CMD_CMD_ID_MASK = 0x0000_FFFF
WOP_CTRL_CMD_DOORBELL_MASK = 0x8000_0000
WOP_CTRL_CMD_ACK_MASK = 0x4000_0000

WOP_STATUS_PENDING = 0x0000_0001
WOP_STATUS_COMPLETE = 0x0000_0002
WOP_STATUS_ERROR = 0x8000_0000


@dataclass(frozen=True)
class PackedDescriptor:
    cmd_id: int
    mode: int
    flags: int
    tlwe_src_addr: int
    glwe_dst_addr: int
    gpu_shared_addr: int
    tlwe_words: int
    glwe_words: int


@dataclass(frozen=True)
class PackedStatus:
    cmd_id: int
    status: int
    error_code: int
    latency_ns: int
    timestamp_ns: int
    reserved0: int
    reserved1: int


def pack_desc_qwords(
    *,
    cmd_id: int,
    mode: int,
    flags: int,
    tlwe_src_addr: int,
    glwe_dst_addr: int,
    gpu_shared_addr: int,
    tlwe_words: int,
    glwe_words: int,
) -> List[int]:
    q0 = ((int(gpu_shared_addr) & 0xFFFFFF) << 40) | ((int(tlwe_words) & 0xFFFF) << 24) | (
        (int(glwe_words) & 0xFFFF) << 8
    ) | (int(flags) & 0xFF)

    q1 = ((int(glwe_dst_addr) & 0xFFFFFF) << 40) | ((int(gpu_shared_addr) >> 24) & 0xFFFFFFFFFF)
    q2 = ((int(tlwe_src_addr) & 0xFFFFFF) << 40) | ((int(glwe_dst_addr) >> 24) & 0xFFFFFFFFFF)
    q3 = ((int(cmd_id) & 0xFFFF) << 48) | ((int(mode) & 0x3) << 46) | ((int(tlwe_src_addr) >> 24) & 0xFFFFFFFFFF)

    return [q0 & 0xFFFF_FFFF_FFFF_FFFF, q1 & 0xFFFF_FFFF_FFFF_FFFF, q2 & 0xFFFF_FFFF_FFFF_FFFF, q3 & 0xFFFF_FFFF_FFFF_FFFF]


def unpack_desc_qwords(qwords: Iterable[int]) -> PackedDescriptor:
    q0, q1, q2, q3 = [int(v) & 0xFFFF_FFFF_FFFF_FFFF for v in qwords]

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

    return PackedDescriptor(
        cmd_id=int(cmd_id),
        mode=int(mode),
        flags=int(flags),
        tlwe_src_addr=int(tlwe_src_addr),
        glwe_dst_addr=int(glwe_dst_addr),
        gpu_shared_addr=int(gpu_shared_addr),
        tlwe_words=int(tlwe_words),
        glwe_words=int(glwe_words),
    )


def pack_status_qwords(
    *,
    cmd_id: int,
    status: int,
    error_code: int = 0,
    latency_ns: int = 0,
    timestamp_ns: int = 0,
    reserved0: int = 0,
    reserved1: int = 0,
) -> List[int]:
    q0 = ((int(cmd_id) & 0xFFFF) << 48) | ((int(reserved0) & 0xFFFF) << 32) | (int(reserved1) & 0xFFFF_FFFF)
    q1 = ((int(error_code) & 0xFFFF_FFFF) << 32) | (int(status) & 0xFFFF_FFFF)
    q2 = int(latency_ns) & 0xFFFF_FFFF_FFFF_FFFF
    q3 = int(timestamp_ns) & 0xFFFF_FFFF_FFFF_FFFF
    return [q0, q1, q2, q3]


def unpack_status_qwords(qwords: Iterable[int]) -> PackedStatus:
    q0, q1, q2, q3 = [int(v) & 0xFFFF_FFFF_FFFF_FFFF for v in qwords]
    return PackedStatus(
        cmd_id=int((q0 >> 48) & 0xFFFF),
        status=int(q1 & 0xFFFF_FFFF),
        error_code=int((q1 >> 32) & 0xFFFF_FFFF),
        latency_ns=int(q2),
        timestamp_ns=int(q3),
        reserved0=int((q0 >> 32) & 0xFFFF),
        reserved1=int(q0 & 0xFFFF_FFFF),
    )
