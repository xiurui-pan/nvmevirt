#!/usr/bin/env python3
"""WoP Host Control bridge for nvmevirt simulation.

This module mirrors the testbench doorbell stub protocol so that the
nvmevirt user-mode simulator can program descriptors via the AXI-Lite
DPI socket (`tb_host_axil_dpi`). It is intentionally lightweight: the
descriptor fields map to the default addresses used in the CB testbench
and can be extended once the NVMe command format is finalized.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional

from csd_protocol import (
    TB_CTRL_CMD_ADDR,
    TB_CTRL_DESC_PTR_HI_ADDR,
    TB_CTRL_DESC_PTR_LO_ADDR,
    TB_DESC_BASE_ADDR,
    TB_ENTRY_STRIDE_BYTES,
    TB_RING_CTRL_ADDR,
    TB_STATUS_BASE_ADDR,
    WOP_STATUS_COMPLETE,
    WOP_STATUS_PENDING,
    pack_desc_qwords,
    pack_status_qwords,
    unpack_status_qwords,
)

CTRL_CMD_ADDR = TB_CTRL_CMD_ADDR
CTRL_DESC_PTR_LO_ADDR = TB_CTRL_DESC_PTR_LO_ADDR
CTRL_DESC_PTR_HI_ADDR = TB_CTRL_DESC_PTR_HI_ADDR
RING_CTRL_ADDR = TB_RING_CTRL_ADDR
DESC_BASE_ADDR = TB_DESC_BASE_ADDR
STATUS_BASE_ADDR = TB_STATUS_BASE_ADDR

WOP_FLAG_GPU_WOKS = 0x01
WOP_FLAG_FORCE_STEP5 = 0x80


def _split_qwords(value: int) -> List[int]:
    return [(value >> (64 * idx)) & 0xFFFF_FFFF_FFFF_FFFF for idx in range(4)]


def _join_qwords(words: Iterable[int]) -> int:
    total = 0
    for idx, word in enumerate(words):
        total |= (int(word) & 0xFFFF_FFFF_FFFF_FFFF) << (64 * idx)
    return total


def _pack_descriptor(cmd_id: int,
                     mode_bits: int,
                     tlwe_addr: int,
                     glwe_addr: int,
                     shared_addr: int,
                     tlwe_words: int,
                     glwe_words: int,
                     flags: int) -> int:
    return _join_qwords(
        pack_desc_qwords(
            cmd_id=int(cmd_id),
            mode=int(mode_bits),
            flags=int(flags),
            tlwe_src_addr=int(tlwe_addr),
            glwe_dst_addr=int(glwe_addr),
            gpu_shared_addr=int(shared_addr),
            tlwe_words=int(tlwe_words),
            glwe_words=int(glwe_words),
        )
    )


def _pack_result_status(cmd_id: int, status_code: int) -> int:
    return _join_qwords(
        pack_status_qwords(
            cmd_id=int(cmd_id),
            status=int(status_code),
            error_code=0,
            latency_ns=0,
            timestamp_ns=0,
        )
    )


def _unpack_result_status(value: int) -> dict:
    status = unpack_status_qwords(_split_qwords(int(value)))
    return {
        "reserved1": int(status.reserved1),
        "reserved0": int(status.reserved0),
        "cmd_id": int(status.cmd_id),
        "status": int(status.status),
        "error_code": int(status.error_code),
        "latency_ns": int(status.latency_ns),
        "timestamp_ns": int(status.timestamp_ns),
    }


@dataclass
class WoPDescriptor:
    cmd_id: int
    mode_bits: int
    tlwe_words: int
    glwe_words: int
    tlwe_addr: int = 0x20000
    glwe_addr: int = 0x40000
    status_addr: Optional[int] = None
    flags: int = WOP_FLAG_FORCE_STEP5


class _HostClient:
    """Minimal JSON socket client mirroring the DPI protocol."""

    def __init__(self, path: str, connect_timeout: float, retry_interval: float):
        deadline = time.monotonic() + connect_timeout
        self.sock: Optional[socket.socket] = None
        while True:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(path)
                self.sock = sock
                logging.info("Connected to host control socket %s", path)
                break
            except OSError as err:
                sock.close()
                if time.monotonic() >= deadline:
                    raise ConnectionError(f"Failed to connect to {path}: {err}") from err
                time.sleep(max(retry_interval, 0.05))

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _recv_line(self) -> str:
        assert self.sock is not None
        chunks = []
        while True:
            data = self.sock.recv(1)
            if not data:
                raise ConnectionError("Host control socket closed")
            if data == b"\n":
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8")

    def _command(self, op: str, **payload) -> dict:
        assert self.sock is not None
        message = {"op": op}
        message.update(payload)
        raw = json.dumps(message)
        self.sock.sendall(raw.encode("utf-8") + b"\n")
        response = json.loads(self._recv_line())
        if response.get("status") != "ok":
            raise RuntimeError(f"Command {op} failed: {response}")
        return response

    def axil_write(self, addr: int, data: int, strb: int = 0xF) -> None:
        self._command("axil_write", addr=addr, data=data & 0xFFFF_FFFF, strb=strb & 0xF)

    def mem_write_qwords(self, addr: int, qwords: Iterable[int]) -> None:
        data = list(qwords)
        if len(data) != 4:
            raise ValueError("mem_write expects exactly four qwords")
        payload = {
            "addr": addr,
            "data0": f"0x{data[0]:016x}",
            "data1": f"0x{data[1]:016x}",
            "data2": f"0x{data[2]:016x}",
            "data3": f"0x{data[3]:016x}",
        }
        self._command("mem_write", **payload)

    def mem_read_qwords(self, addr: int) -> List[int]:
        resp = self._command("mem_read", addr=addr)
        return [int(resp[f"data{i}"], 0) for i in range(4)]

    def set_status(self, status: str, reason: str) -> None:
        self._command("set_status", status=status, reason=reason)


class _DescriptorRing:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self.head = 0
        self.tail = 0
        self.pending = 0
        self.busy_mask = 0
        self.slot_busy_mask = 0
        self.doorbell_count = 0
        self.release_count = 0
        self.last_cmd_id = 0

    def slot(self, cmd_id: int) -> int:
        return cmd_id % self.capacity

    def mark_busy(self, cmd_id: int) -> None:
        if self.pending >= self.capacity:
            raise RuntimeError("Descriptor ring overflow")
        slot = self.slot(cmd_id)
        mask = 1 << slot
        self.slot_busy_mask |= mask
        self.busy_mask |= mask
        self.pending += 1
        self.tail = (slot + 1) % self.capacity
        if self.pending == 1:
            self.head = slot
        self.last_cmd_id = cmd_id
        self.doorbell_count += 1

    def release(self, cmd_id: int) -> None:
        slot = self.slot(cmd_id)
        mask = 1 << slot
        self.busy_mask &= ~mask
        self.slot_busy_mask &= ~mask
        if self.pending > 0:
            self.pending -= 1
        self.release_count += 1
        self.last_cmd_id = cmd_id
        if self.head == slot:
            for _ in range(self.capacity):
                slot = (slot + 1) % self.capacity
                if self.busy_mask & (1 << slot):
                    self.head = slot
                    return
            self.head = self.tail

    def to_value(self) -> int:
        words = [
            (32, 0),
            (32, self.slot_busy_mask & 0xFFFF_FFFF),
            (16, 0),
            (16, self.last_cmd_id & 0xFFFF),
            (32, self.release_count & 0xFFFF_FFFF),
            (32, self.doorbell_count & 0xFFFF_FFFF),
            (32, self.busy_mask & 0xFFFF_FFFF),
            (16, self.capacity & 0xFFFF),
            (16, self.pending & 0xFFFF),
            (16, self.tail & 0xFFFF),
            (16, self.head & 0xFFFF),
        ]
        value = 0
        for width, data in words:
            mask = (1 << width) - 1
            value = (value << width) | (data & mask)
        return value


class HostControlBridge:
    """High-level helper that mirrors doorbell_stub for nvmevirt."""

    def __init__(self,
                 socket_path: str,
                 ring_capacity: int = 16,
                 connect_timeout: float = 10.0,
                 retry_interval: float = 0.2):
        self.socket_path = socket_path
        self.client = _HostClient(socket_path, connect_timeout, retry_interval)
        self.ring = _DescriptorRing(ring_capacity)

    def close(self) -> None:
        self.client.close()

    def submit_descriptor(self,
                          desc: WoPDescriptor,
                          timeout_s: float = 30.0,
                          poll_interval: float = 0.01) -> dict:
        slot = self.ring.slot(desc.cmd_id)
        desc_addr = DESC_BASE_ADDR + slot * TB_ENTRY_STRIDE_BYTES
        status_addr = (
            desc.status_addr if desc.status_addr is not None else STATUS_BASE_ADDR + slot * TB_ENTRY_STRIDE_BYTES
        )

        self.ring.mark_busy(desc.cmd_id)
        self.client.mem_write_qwords(RING_CTRL_ADDR, _split_qwords(self.ring.to_value()))

        flags = desc.flags
        descriptor_value = _pack_descriptor(desc.cmd_id,
                                            desc.mode_bits,
                                            desc.tlwe_addr,
                                            desc.glwe_addr,
                                            status_addr,
                                            desc.tlwe_words,
                                            desc.glwe_words,
                                            flags)
        self.client.mem_write_qwords(desc_addr, _split_qwords(descriptor_value))
        pending_status = _pack_result_status(desc.cmd_id, WOP_STATUS_PENDING)
        self.client.mem_write_qwords(status_addr, _split_qwords(pending_status))

        self.client.axil_write(CTRL_DESC_PTR_LO_ADDR, desc_addr & 0xFFFF_FFFF)
        self.client.axil_write(CTRL_DESC_PTR_HI_ADDR, (desc_addr >> 32) & 0xFFFF_FFFF)

        mode_word = (desc.mode_bits & 0x3) << 16
        pre_cmd = mode_word | (desc.cmd_id & 0xFFFF)
        fire_cmd = 0x8000_0000 | pre_cmd
        ack_cmd = 0x4000_0000 | pre_cmd

        self.client.axil_write(CTRL_CMD_ADDR, pre_cmd)
        self.client.axil_write(CTRL_CMD_ADDR, fire_cmd)

        deadline = time.monotonic() + timeout_s
        status_info = None
        while True:
            words = self.client.mem_read_qwords(status_addr)
            status_info = _unpack_result_status(_join_qwords(words))
            if status_info["status"] == WOP_STATUS_COMPLETE:
                break
            if status_info["status"] & WOP_STATUS_PENDING == 0 and status_info["status"] != 0:
                raise RuntimeError(f"Descriptor {desc.cmd_id:04X} returned error status 0x{status_info['status']:08X}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"Timeout waiting for descriptor 0x{desc.cmd_id:04X}")
            time.sleep(poll_interval)

        self.client.axil_write(CTRL_CMD_ADDR, ack_cmd)
        self.ring.release(desc.cmd_id)
        self.client.mem_write_qwords(RING_CTRL_ADDR, _split_qwords(self.ring.to_value()))
        return status_info


def maybe_create_bridge() -> Optional[HostControlBridge]:
    socket_path = os.environ.get("NVMEVIRT_HOST_CTRL_SOCKET")
    if not socket_path:
        return None
    timeout = float(os.environ.get("NVMEVIRT_HOST_CTRL_TIMEOUT", "10"))
    retry = float(os.environ.get("NVMEVIRT_HOST_CTRL_RETRY", "0.2"))
    ring_capacity = int(os.environ.get("NVMEVIRT_HOST_CTRL_RING", "16"))
    logging.info("Initializing HostControlBridge socket=%s", socket_path)
    return HostControlBridge(socket_path,
                             ring_capacity=ring_capacity,
                             connect_timeout=timeout,
                             retry_interval=retry)
