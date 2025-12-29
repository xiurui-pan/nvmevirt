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
from dataclasses import dataclass, replace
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
FLAG_STEP5_ONLY = 0x80
FLAG_STEP4_ONLY = 0x40
# CircuitBootstrap Step4 output is LWE(lvl2): (n_lvl2 + 1) torus64 words.
CB_STEP4_WORDS = 2049


def _pad_payload(payload: bytes, target_bytes: int) -> bytes:
    if len(payload) >= target_bytes:
        return payload[:target_bytes]
    return payload + (b"\x00" * (target_bytes - len(payload)))

# gpu_runtime_service IPC (see sw/gpu_runtime_service/include/gpu_runtime/ipc.hpp)
GPU_CMD_SUBMIT_DESCRIPTOR = 0x5750_4F30  # 'WPO0'
SUBMIT_REQUEST_FMT = "<IIHBBIIIQQQIIII"  # 64 bytes, matches alignas(8) SubmitRequest
SUBMIT_RESPONSE_FMT = "<IIQIIQQII"       # 48 bytes, matches alignas(8) SubmitResponse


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
        self._listen_sock: Optional[socket.socket] = None
        self._client_sock: Optional[socket.socket] = None
        self._prewarmed = False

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

    def _run_privks_step4(self, desc: Descriptor, step4_payload: bytes) -> Tuple[bytes, float]:
        tmp_in = Path(f"/tmp/csd_step4_{desc.cmd_id}.bin")
        tmp_out = Path(f"/tmp/csd_step5_{desc.cmd_id}.bin")
        tmp_in.write_bytes(step4_payload)

        cmd = [
            str(self.cpu_runner),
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
            str(self.keyset),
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

    def _gpu_send_all(self, sock: socket.socket, data: bytes) -> None:
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            chunk = sock.send(view[sent:])
            if chunk <= 0:
                raise RuntimeError("gpu_runtime_service send failed")
            sent += chunk

    def _gpu_recv_exact(self, sock: socket.socket, size: int) -> bytes:
        buf = bytearray(size)
        view = memoryview(buf)
        recvd = 0
        while recvd < size:
            chunk = sock.recv(size - recvd)
            if not chunk:
                raise RuntimeError("gpu_runtime_service recv failed")
            view[recvd:recvd + len(chunk)] = chunk
            recvd += len(chunk)
        return bytes(buf)

    def _run_gpu_service(self, desc: Descriptor, tlwe_data: bytes) -> Tuple[bytes, int, int, int]:
        tlwe_bytes = desc.tlwe_words * WORD_BYTES
        glwe_bytes = desc.glwe_words * WORD_BYTES
        if len(tlwe_data) < tlwe_bytes:
            raise RuntimeError(f"TLWE payload too short: got={len(tlwe_data)} need={tlwe_bytes}")

        req = struct.pack(
            SUBMIT_REQUEST_FMT,
            GPU_CMD_SUBMIT_DESCRIPTOR,
            0,  # padding for 8B alignment
            desc.cmd_id & 0xFFFF,
            desc.mode & 0xFF,
            desc.flags & 0xFF,
            int(desc.tlwe_words) & 0xFFFF_FFFF,
            int(desc.glwe_words) & 0xFFFF_FFFF,
            0,
            int(desc.tlwe_src_addr) & 0xFFFF_FFFF_FFFF_FFFF,
            int(desc.glwe_dst_addr) & 0xFFFF_FFFF_FFFF_FFFF,
            int(desc.gpu_shared_addr) & 0xFFFF_FFFF_FFFF_FFFF,
            int(tlwe_bytes) & 0xFFFF_FFFF,
            int(glwe_bytes) & 0xFFFF_FFFF,
            0,
            0,
        )

        start_ns = int(time.time() * 1e9)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(float(self.gpu_timeout))
            sock.connect(self.gpu_socket)
            self._gpu_send_all(sock, req)
            self._gpu_send_all(sock, tlwe_data[:tlwe_bytes])
            if glwe_bytes > 0:
                self._gpu_send_all(sock, b"\x00" * glwe_bytes)

            resp_raw = self._gpu_recv_exact(sock, struct.calcsize(SUBMIT_RESPONSE_FMT))
            status_code, error_code, latency_ns, resp_glwe_bytes, golden_mismatch, woks_ns, ks_ns, seq_no, outstanding = struct.unpack(
                SUBMIT_RESPONSE_FMT, resp_raw
            )
            if status_code != 0:
                raise RuntimeError(f"gpu_runtime_service failed status_code={status_code} error_code={error_code}")
            if resp_glwe_bytes > glwe_bytes:
                raise RuntimeError(f"gpu_runtime_service glwe_bytes too large: got={resp_glwe_bytes} expect<={glwe_bytes}")

            glwe_payload = b""
            if resp_glwe_bytes > 0:
                glwe_payload = self._gpu_recv_exact(sock, resp_glwe_bytes)

        end_ns = int(time.time() * 1e9)
        latency_fallback_ns = max(0, end_ns - start_ns)
        latency_reported_ns = int(latency_ns) if int(latency_ns) > 0 else latency_fallback_ns

        if int(golden_mismatch) != 0:
            logging.warning(
                "gpu_runtime_service golden_mismatch=%d cmd=%d mode=%d tlwe=%d glwe=%d",
                int(golden_mismatch),
                desc.cmd_id,
                desc.mode,
                desc.tlwe_words,
                desc.glwe_words,
            )

        if len(glwe_payload) < glwe_bytes:
            glwe_payload = glwe_payload.ljust(glwe_bytes, b"\x00")
        elif len(glwe_payload) > glwe_bytes:
            glwe_payload = glwe_payload[:glwe_bytes]

        return glwe_payload, latency_reported_ns, int(error_code), int(golden_mismatch)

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
        slot = cmd_id & 0xF  # ring capacity 16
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

        logging.info("doorbell cmd_id=%d slot=%d mode=%d tlwe=%d glwe=%d tlwe_addr=0x%x glwe_addr=0x%x",
                     cmd_id, slot, desc.mode, desc.tlwe_words, desc.glwe_words,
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
        try:
            elapsed_ns = 0
            golden_mismatch = 0
            error_code = 0
            if self.engine == "gpu":
                tlwe_bytes = desc.tlwe_words * WORD_BYTES
                tlwe_data = self._read_phys(desc.tlwe_src_addr, tlwe_bytes)
                if desc.mode == 2 and (desc.flags & FLAG_STEP4_ONLY) != 0:
                    logging.info(
                        "step4_only flag set; run GPU Step4 (glwe_words=%d) then CPU PrivKS (out_words=%d)",
                        CB_STEP4_WORDS,
                        desc.glwe_words,
                    )
                    step4_desc = replace(desc, glwe_words=CB_STEP4_WORDS)
                    step4_payload, elapsed_ns, error_code, golden_mismatch = self._run_gpu_service(
                        step4_desc, tlwe_data
                    )
                    step5_payload, step5_ns = self._run_privks_step4(desc, step4_payload)
                    glwe_data = step5_payload
                    elapsed_ns += step5_ns
                else:
                    glwe_data, elapsed_ns, error_code, golden_mismatch = self._run_gpu_service(desc, tlwe_data)
                if self.keep_outputs:
                    Path(f"/tmp/csd_tlwe_{desc.cmd_id}.bin").write_bytes(tlwe_data)
                    Path(f"/tmp/csd_glwe_{desc.cmd_id}.bin").write_bytes(glwe_data)
            else:
                tmp_tlwe, tmp_glwe, elapsed_ns = self._run_cpu_reference(desc)
                glwe_data = tmp_glwe.read_bytes()
            self._write_phys(
                desc.glwe_dst_addr,
                _pad_payload(glwe_data, desc.glwe_words * WORD_BYTES),
            )
            if self.slot_cmd_id.get(slot) != desc.cmd_id:
                logging.warning("slot %d cmd_id=%d stale complete (current=%s), skip status update",
                                slot, desc.cmd_id, self.slot_cmd_id.get(slot))
                return
            status_word = WOP_STATUS_COMPLETE
            if golden_mismatch != 0:
                status_word = WOP_STATUS_ERROR
                error_code = golden_mismatch & 0xFFFF_FFFF
            if error_code != 0:
                status_word = WOP_STATUS_ERROR
            status_qwords = [
                (int(desc.cmd_id) & 0xFFFF) << 48,
                ((int(error_code) & 0xFFFF_FFFF) << 32) | (int(status_word) & 0xFFFF_FFFF),
                int(elapsed_ns) & 0xFFFF_FFFF_FFFF_FFFF,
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
                int(elapsed_ns),
                int(golden_mismatch),
                status_word,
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
