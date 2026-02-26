#!/usr/bin/env python3
"""
gpu_runtime_service UNIX-socket IPC helper.

This module centralizes the SubmitRequest/SubmitResponse wire format shared by:
- nvmevirt/tools/csd_sw_backend.py (root backend)
- nvmevirt/tools/csd_kspbs_split.py (backend/CSD smoke tool)

It also supports "tail bytes" appended after the TLWE word payload, used by
PBS primitive variants such as per-sample LUT id lists.
"""

from __future__ import annotations

import socket
import struct
import time
from dataclasses import dataclass


GPU_CMD_SUBMIT_DESCRIPTOR = 0x5750_4F30  # 'WPO0'
SUBMIT_REQUEST_FMT = "<IIHBBIIIQQQIIII"  # 64 bytes, matches alignas(8) SubmitRequest
SUBMIT_RESPONSE_FMT = "<IIQIIQQII"  # 48 bytes, matches alignas(8) SubmitResponse


@dataclass(frozen=True)
class Descriptor:
    cmd_id: int
    mode: int
    flags: int
    tlwe_words: int
    glwe_words: int
    tlwe_addr: int = 0
    glwe_addr: int = 0
    status_addr: int = 0
    variant_id: int = 0


@dataclass(frozen=True)
class GpuServiceResult:
    payload: bytes
    latency_ns: int
    error_code: int
    golden_mismatch: int
    resp_glwe_bytes: int
    woks_ns: int
    ks_ns: int
    seq_no: int
    outstanding: int


def _gpu_send_all(sock: socket.socket, data: bytes) -> None:
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        chunk = sock.send(view[sent:])
        if chunk <= 0:
            raise RuntimeError("gpu_runtime_service send failed")
        sent += chunk


def _gpu_recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray(size)
    view = memoryview(buf)
    recvd = 0
    while recvd < size:
        chunk = sock.recv(size - recvd)
        if not chunk:
            raise RuntimeError("gpu_runtime_service recv failed")
        view[recvd : recvd + len(chunk)] = chunk
        recvd += len(chunk)
    return bytes(buf)


def run_gpu_service(
    *,
    socket_path: str,
    desc: Descriptor,
    tlwe_data: bytes,
    tlwe_word_bytes: int,
    glwe_word_bytes: int,
    timeout_s: float,
    tlwe_tail: bytes = b"",
) -> GpuServiceResult:
    tlwe_base_bytes = int(desc.tlwe_words) * int(tlwe_word_bytes)
    glwe_bytes = int(desc.glwe_words) * int(glwe_word_bytes)
    if len(tlwe_data) < tlwe_base_bytes:
        raise RuntimeError(f"TLWE payload too short: got={len(tlwe_data)} need={tlwe_base_bytes}")

    tlwe_payload = tlwe_data[:tlwe_base_bytes] + (tlwe_tail or b"")
    tlwe_bytes = len(tlwe_payload)
    if tlwe_bytes > 0xFFFF_FFFF:
        raise RuntimeError(f"TLWE payload too large for u32 tlwe_bytes: {tlwe_bytes}")

    req = struct.pack(
        SUBMIT_REQUEST_FMT,
        GPU_CMD_SUBMIT_DESCRIPTOR,
        0,  # padding for 8B alignment
        int(desc.cmd_id) & 0xFFFF,
        int(desc.mode) & 0xFF,
        int(desc.flags) & 0xFF,
        int(desc.tlwe_words) & 0xFFFF_FFFF,
        int(desc.glwe_words) & 0xFFFF_FFFF,
        int(desc.variant_id) & 0xFFFF_FFFF,
        int(desc.tlwe_addr) & 0xFFFF_FFFF_FFFF_FFFF,
        int(desc.glwe_addr) & 0xFFFF_FFFF_FFFF_FFFF,
        int(desc.status_addr) & 0xFFFF_FFFF_FFFF_FFFF,
        int(tlwe_bytes) & 0xFFFF_FFFF,
        int(glwe_bytes) & 0xFFFF_FFFF,
        0,
        0,
    )

    start_ns = time.time_ns()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(float(timeout_s))
        sock.connect(socket_path)
        _gpu_send_all(sock, req)
        if tlwe_bytes > 0:
            _gpu_send_all(sock, tlwe_payload)
        if glwe_bytes > 0:
            _gpu_send_all(sock, b"\x00" * glwe_bytes)

        resp_raw = _gpu_recv_exact(sock, struct.calcsize(SUBMIT_RESPONSE_FMT))
        (
            status_code,
            error_code,
            latency_ns,
            resp_glwe_bytes,
            golden_mismatch,
            woks_ns,
            ks_ns,
            seq_no,
            outstanding,
        ) = struct.unpack(SUBMIT_RESPONSE_FMT, resp_raw)
        if int(status_code) != 0:
            raise RuntimeError(
                f"gpu_runtime_service failed status_code={status_code} error_code={error_code}"
            )
        if int(resp_glwe_bytes) > glwe_bytes:
            raise RuntimeError(
                f"gpu_runtime_service glwe_bytes too large: got={resp_glwe_bytes} expect<={glwe_bytes}"
            )

        payload = b""
        if int(resp_glwe_bytes) > 0:
            payload = _gpu_recv_exact(sock, int(resp_glwe_bytes))

    end_ns = time.time_ns()
    latency_fallback_ns = max(0, int(end_ns - start_ns))
    latency_reported_ns = int(latency_ns) if int(latency_ns) > 0 else latency_fallback_ns

    if len(payload) < glwe_bytes:
        payload = payload.ljust(glwe_bytes, b"\x00")
    elif len(payload) > glwe_bytes:
        payload = payload[:glwe_bytes]

    return GpuServiceResult(
        payload=payload,
        latency_ns=int(latency_reported_ns),
        error_code=int(error_code),
        golden_mismatch=int(golden_mismatch),
        resp_glwe_bytes=int(resp_glwe_bytes),
        woks_ns=int(woks_ns),
        ks_ns=int(ks_ns),
        seq_no=int(seq_no),
        outstanding=int(outstanding),
    )
