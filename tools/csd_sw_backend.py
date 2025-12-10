#!/usr/bin/env python3
"""
Software backend for nvmevirt CSD (vendor opcode 0xC0).

It speaks the same JSON line protocol as wop_host_ctrl.* and executes
TFHE WoPBS on the host CPU using `cpu_reference_runner`, reading TLWE
from PRP1 physical address and writing GLWE back to PRP2 physical
address via /dev/mem.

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
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Dict, List, Optional, Tuple

# Mirror RTL/TB addresses
TB_DESC_BASE_ADDR = 0x0020
TB_STATUS_BASE_ADDR = 0x0040
TB_ENTRY_STRIDE_BYTES = 0x20
TB_CTRL_CMD_ADDR = 0x0000
TB_CTRL_DESC_PTR_LO_ADDR = 0x0008
TB_CTRL_DESC_PTR_HI_ADDR = 0x000C

WOP_CTRL_CMD_MODE_SHIFT = 16
WOP_CTRL_CMD_DOORBELL_MASK = 0x8000_0000

WOP_STATUS_PENDING = 0x0000_0001
WOP_STATUS_COMPLETE = 0x0000_0002
WOP_STATUS_ERROR = 0x8000_0000

WORD_BYTES = 8  # torus64


def _qwords_to_bytes(qwords: List[int]) -> bytes:
    return b"".join(struct.pack("<Q", q & 0xFFFF_FFFF_FFFF_FFFF) for q in qwords)


def _bytes_to_qwords(buf: bytes) -> List[int]:
    assert len(buf) % 8 == 0
    return list(struct.unpack("<" + "Q" * (len(buf) // 8), buf))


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


class CsdBackend:
    def __init__(self, args: argparse.Namespace):
        self.socket_path = args.socket
        self.keyset = Path(args.keyset).resolve()
        self.cpu_runner = Path(args.cpu_runner).resolve()
        self.keep_temp = args.keep_temp
        self.keep_outputs = args.keep_outputs
        self.timeout = args.runner_timeout
        self.prewarm = args.prewarm
        self.mem_fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
        self.mem_page = mmap.PAGESIZE
        self.desc_slots: Dict[int, bytes] = {}
        self.status_slots: Dict[int, bytes] = {}
        self.slot_cmd_id: Dict[int, int] = {}
        self._listen_sock: Optional[socket.socket] = None
        self._client_sock: Optional[socket.socket] = None
        self._prewarmed = False

    # --- JSON protocol handlers ---
    def handle_ping(self) -> dict:
        return {"status": "ok"}

    def handle_axil_write(self, payload: dict) -> dict:
        addr = int(payload["addr"])
        data = int(payload["data"])
        if addr == TB_CTRL_CMD_ADDR and (data & WOP_CTRL_CMD_DOORBELL_MASK):
            cmd_id = data & 0xFFFF
            mode = (data >> WOP_CTRL_CMD_MODE_SHIFT) & 0x3
            # Run compute asynchronously to keep socket reply within 1s timeout
            threading.Thread(
                target=self._on_doorbell, args=(cmd_id, mode), daemon=True
            ).start()
        return {"status": "ok"}

    def handle_mem_write(self, payload: dict) -> dict:
        addr = int(payload["addr"])
        qwords = [int(payload[f"data{i}"], 0) for i in range(4)]
        buf = _qwords_to_bytes(qwords)
        slot = (addr - TB_DESC_BASE_ADDR) // TB_ENTRY_STRIDE_BYTES
        if TB_DESC_BASE_ADDR <= addr < TB_DESC_BASE_ADDR + TB_ENTRY_STRIDE_BYTES * 16:
            slot = (addr - TB_DESC_BASE_ADDR) // TB_ENTRY_STRIDE_BYTES
            self.desc_slots[slot] = buf
        elif TB_STATUS_BASE_ADDR <= addr < TB_STATUS_BASE_ADDR + TB_ENTRY_STRIDE_BYTES * 16:
            slot = (addr - TB_STATUS_BASE_ADDR) // TB_ENTRY_STRIDE_BYTES
            self.status_slots[slot] = buf
        else:
            logging.error("mem_write addr 0x%x out of range", addr)
            return {"status": "error", "reason": "addr_range"}
        return {"status": "ok"}

    def handle_mem_read(self, payload: dict) -> dict:
        addr = int(payload["addr"])
        if addr >= TB_STATUS_BASE_ADDR:
            slot = (addr - TB_STATUS_BASE_ADDR) // TB_ENTRY_STRIDE_BYTES
            buf = self.status_slots.get(slot, b"\x00" * 32)
        else:
            slot = (addr - TB_DESC_BASE_ADDR) // TB_ENTRY_STRIDE_BYTES
            buf = self.desc_slots.get(slot, b"\x00" * 32)
        q = _bytes_to_qwords(buf.ljust(32, b"\x00"))
        resp = {
            "status": "ok",
            "data0": f"0x{q[0]:016x}",
            "data1": f"0x{q[1]:016x}",
            "data2": f"0x{q[2]:016x}",
            "data3": f"0x{q[3]:016x}",
        }
        logging.info("mem_read slot=%d addr=0x%x resp=%s", slot, addr, resp)
        return resp

    def handle_set_status(self, payload: dict) -> dict:
        return {"status": "ok"}

    def handle_notify_cmd(self, payload: dict) -> dict:
        return {"status": "ok"}

    # --- Doorbell compute path ---
    def _parse_descriptor(self, slot: int) -> Optional[Descriptor]:
        buf = self.desc_slots.get(slot)
        if not buf:
            return None
        # Matches struct wop_descriptor_host packed layout
        fields = struct.unpack("<HBBQQQHH", buf[:32])
        return Descriptor(
            cmd_id=fields[0],
            mode=fields[1],
            flags=fields[2],
            tlwe_src_addr=fields[3],
            glwe_dst_addr=fields[4],
            gpu_shared_addr=fields[5],
            tlwe_words=fields[6],
            glwe_words=fields[7],
        )

    def _run_cpu_reference(self, desc: Descriptor) -> Tuple[Path, Path, float]:
        tmp_tlwe = Path(f"/tmp/csd_tlwe_{desc.cmd_id}.bin")
        tmp_glwe = Path(f"/tmp/csd_glwe_{desc.cmd_id}.bin")

        tlwe_bytes = desc.tlwe_words * WORD_BYTES
        tlwe_data = self._read_phys(desc.tlwe_src_addr, tlwe_bytes)
        tmp_tlwe.write_bytes(tlwe_data)

        start = time.time()
        cmd = [
            str(self.cpu_runner),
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
            str(self.keyset),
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

    def _ensure_prewarm(self) -> None:
        if self._prewarmed or not self.prewarm:
            return
        # minimal prewarm: run once with 1-word TLWE/GLWE to build key caches
        dummy = Descriptor(cmd_id=0, mode=1, flags=0,
                           tlwe_src_addr=0, glwe_dst_addr=0, gpu_shared_addr=0,
                           tlwe_words=1, glwe_words=1)
        try:
            self._run_cpu_reference(dummy)
            logging.info("Prewarm done")
        except Exception as exc:  # noqa: BLE001
            logging.warning("Prewarm failed: %s", exc)
        self._prewarmed = True

    def _read_phys(self, phys_addr: int, length: int) -> bytes:
        page_off = phys_addr % self.mem_page
        base = phys_addr - page_off
        span = page_off + length
        with mmap.mmap(self.mem_fd, span, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ, offset=base) as mm:  # type: ignore[arg-type]
            mm.seek(page_off)
            return mm.read(length)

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
        slot = cmd_id & 0xF  # ring capacity 16
        desc = self._parse_descriptor(slot)
        if not desc:
            logging.error("doorbell cmd_id=%d but no descriptor; slots=%s", cmd_id, list(self.desc_slots.keys()))
            return
        logging.info("doorbell cmd_id=%d slot=%d mode=%d tlwe=%d glwe=%d tlwe_addr=0x%x glwe_addr=0x%x",
                     cmd_id, slot, desc.mode, desc.tlwe_words, desc.glwe_words,
                     desc.tlwe_src_addr, desc.glwe_dst_addr)
        self.slot_cmd_id[slot] = desc.cmd_id
        # Mark PENDING immediately so kernel can poll
        pending = struct.pack(
            "<QQIIHHi",
            int(time.time() * 1e9),
            0,
            0,
            WOP_STATUS_PENDING,
            desc.cmd_id,
            0,
            0,
        )
        self.status_slots[slot] = pending.ljust(32, b"\x00")
        try:
            tmp_tlwe, tmp_glwe, elapsed_ns = self._run_cpu_reference(desc)
            glwe_data = tmp_glwe.read_bytes()
            self._write_phys(desc.glwe_dst_addr, glwe_data[: desc.glwe_words * WORD_BYTES])
            if self.slot_cmd_id.get(slot) != desc.cmd_id:
                logging.warning("slot %d cmd_id=%d stale complete (current=%s), skip status update",
                                slot, desc.cmd_id, self.slot_cmd_id.get(slot))
                return
            status = struct.pack(
                "<QQIIHHi",
                int(time.time() * 1e9),  # timestamp
                int(elapsed_ns),
                0,  # error_code
                WOP_STATUS_COMPLETE,
                desc.cmd_id,
                0,
                0,
            )
            self.status_slots[slot] = status.ljust(32, b"\x00")
            logging.info(
                "cmd=%d mode=%d tlwe=%d glwe=%d latency_ns=%.0f OK",
                desc.cmd_id,
                desc.mode,
                desc.tlwe_words,
                desc.glwe_words,
                elapsed_ns,
            )
            if self.keep_outputs:
                logging.info("kept TLWE=%s GLWE=%s", tmp_tlwe, tmp_glwe)
        except Exception as exc:  # noqa: BLE001
            logging.exception("doorbell cmd_id=%d failed: %s", cmd_id, exc)
            status = struct.pack(
                "<QQIIHHi",
                int(time.time() * 1e9),
                0,
                1,
                WOP_STATUS_ERROR,
                desc.cmd_id,
                0,
                0,
            )
            self.status_slots[slot] = status.ljust(32, b"\x00")

    # --- Server loop ---
    def serve(self) -> None:
        if os.path.exists(self.socket_path):
            os.remove(self.socket_path)
        self._listen_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listen_sock.bind(self.socket_path)
        self._listen_sock.listen(1)
        logging.info("Prewarm=%s", self.prewarm)
        self._ensure_prewarm()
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
        self._ensure_prewarm()
        for line in file:
            try:
                payload = json.loads(line)
                op = payload.get("op")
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
        "--cpu-runner",
        default="../hpu_fpga_fin/sw/gpu_runtime_service/build/cpu_reference_runner",
        help="cpu_reference_runner binary",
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
        if backend._listen_sock:
            backend._listen_sock.close()
        if backend._client_sock:
            backend._client_sock.close()
        os.close(backend.mem_fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
