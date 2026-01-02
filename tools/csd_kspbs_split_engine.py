#!/usr/bin/env python3
"""
Reusable KSPBS split engine (backend/CSD oriented).

Implements:
  split(KeySwitch_lv10 -> GPU bootstrap-only -> Extract lvl1)

This is meant to be imported by nvmevirt/tools/csd_sw_backend.py so that
micro-flow split logic is not duplicated.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

from csd_gpu_ipc import Descriptor as GpuIpcDescriptor
from csd_gpu_ipc import run_gpu_service
from csd_kspbs_split_common import PreksLv10, extract_lvl1_from_tlwe32_bytes, first_mismatch


def pack_pbs_param(*, lut_id: int, torus_size: int) -> int:
    lut_u8 = int(lut_id) & 0xFF
    torus_u16 = int(torus_size) & 0xFFFF
    if torus_u16 == 0:
        torus_u16 = 32
    return int(lut_u8 | (torus_u16 << 8))


class KspbsSplitEngine:
    def __init__(
        self,
        *,
        keyset: Path,
        gpu_socket: str,
        gpu_timeout_s: float,
        word_bytes: int = 8,
        is_gpbs: bool = True,
    ):
        self.keyset = Path(keyset).resolve()
        self.gpu_socket = str(gpu_socket)
        self.gpu_timeout_s = float(gpu_timeout_s)
        self.word_bytes = int(word_bytes)
        if self.word_bytes != 8:
            raise ValueError("KspbsSplitEngine currently supports word_bytes=8 only")
        self._preks = PreksLv10(self.keyset, is_gpbs=bool(is_gpbs))

    @property
    def n_lvl0(self) -> int:
        return int(self._preks.n_lvl0)

    @property
    def n_lvl1(self) -> int:
        return int(self._preks.n_lvl1)

    @property
    def lvl0_words(self) -> int:
        return int(self.n_lvl0) + 1

    @property
    def lvl1_words(self) -> int:
        return int(self.n_lvl1) + 1

    def close(self) -> None:
        self._preks.close()

    def _parse_batch_lvl1_payload(self, lwe_lvl1_payload: bytes) -> int:
        lvl1_words = self.lvl1_words
        base_bytes = lvl1_words * self.word_bytes
        if len(lwe_lvl1_payload) == 0 or len(lwe_lvl1_payload) % base_bytes != 0:
            raise ValueError(
                f"lvl1 payload size mismatch: bytes={len(lwe_lvl1_payload)} expect_multiple_of={base_bytes}"
            )
        return len(lwe_lvl1_payload) // base_bytes

    def run_split_single_lut(
        self,
        *,
        cmd_id: int,
        lwe_lvl1_payload: bytes,
        lut_id: int,
        torus_size: int,
        validate_full: bool = True,
    ) -> Tuple[bytes, Dict[str, int], Optional[Tuple[int, int, int]]]:
        """
        Returns: (lvl1_out_bytes, metrics_dict, mismatch)
          mismatch format:
            - None: match
            - (idx, got_u64, ref_u64): first mismatch at word[idx]
            - (-1, len(out_bytes), len(ref_bytes)): size mismatch
        """
        expected_words = self.lvl1_words
        expected_bytes = expected_words * self.word_bytes
        if len(lwe_lvl1_payload) < expected_bytes:
            raise ValueError(
                f"lvl1 payload too short: got={len(lwe_lvl1_payload)} need={expected_bytes}"
            )

        param = pack_pbs_param(lut_id=int(lut_id), torus_size=int(torus_size))

        t0 = time.time()
        lvl0_bytes = self._preks.run_batch_bytes(
            lwe_lvl1_payload[:expected_bytes], word_bytes=self.word_bytes
        )
        t1 = time.time()

        boot_desc = GpuIpcDescriptor(
            cmd_id=int(cmd_id) & 0xFFFF,
            mode=4,
            flags=1,  # kOpKspbsBootstrapOnly
            tlwe_words=int(self.lvl0_words),
            glwe_words=2 * int(self.n_lvl1),
            status_addr=int(param),
        )
        boot_res = run_gpu_service(
            socket_path=self.gpu_socket,
            desc=boot_desc,
            tlwe_data=lvl0_bytes,
            tlwe_word_bytes=self.word_bytes,
            glwe_word_bytes=self.word_bytes,
            timeout_s=self.gpu_timeout_s,
        )
        t2 = time.time()

        out_bytes = extract_lvl1_from_tlwe32_bytes(boot_res.payload, word_bytes=self.word_bytes)
        t3 = time.time()

        ks_ns = int((t1 - t0) * 1e9)
        extract_ns = int((t3 - t2) * 1e9)
        total_ns = int((t3 - t0) * 1e9)
        metrics: Dict[str, int] = {
            "ks_ns": int(ks_ns),
            "gpu_bootstrap_ns": int(boot_res.latency_ns),
            "extract_ns": int(extract_ns),
            "split_total_ns": int(total_ns),
            "gpu_full_ns": 0,
        }

        mismatch: Optional[Tuple[int, int, int]] = None
        if validate_full:
            golden_desc = GpuIpcDescriptor(
                cmd_id=int(cmd_id) & 0xFFFF,
                mode=4,
                flags=2,  # kOpKspbsFull
                tlwe_words=int(expected_words),
                glwe_words=int(expected_words),
                status_addr=int(param),
            )
            golden_res = run_gpu_service(
                socket_path=self.gpu_socket,
                desc=golden_desc,
                tlwe_data=lwe_lvl1_payload[:expected_bytes],
                tlwe_word_bytes=self.word_bytes,
                glwe_word_bytes=self.word_bytes,
                timeout_s=self.gpu_timeout_s,
            )
            metrics["gpu_full_ns"] = int(golden_res.latency_ns)
            if len(out_bytes) != len(golden_res.payload):
                mismatch = (-1, len(out_bytes), len(golden_res.payload))
            else:
                mismatch = first_mismatch(out_bytes, golden_res.payload, word_bytes=self.word_bytes)

        return out_bytes, metrics, mismatch

    def run_split_batch_per_sample_lut_grouped(
        self,
        *,
        cmd_id: int,
        lwe_lvl1_payload: bytes,
        lut_ids: Sequence[int] | bytes,
        torus_size: int,
        validate_full: bool = True,
    ) -> Tuple[bytes, Dict[str, int], Optional[Tuple[int, int, int]]]:
        """
        Batch KSPBS micro-flow split for per-sample LUT cases (no GPU service changes):
          - Backend: KeySwitch_lv10 for all samples
          - GPU: bootstrap-only, grouped by lut_id to emulate per-sample LUT
          - Backend: Extract per sample, then reorder to original indices
        """
        batch = self._parse_batch_lvl1_payload(lwe_lvl1_payload)
        lvl1_words = self.lvl1_words
        lvl1_bytes = batch * lvl1_words * self.word_bytes
        lvl0_words = self.lvl0_words
        lvl0_chunk_bytes = lvl0_words * self.word_bytes
        tlwe32_words_per_sample = 2 * self.n_lvl1
        tlwe32_chunk_bytes = tlwe32_words_per_sample * self.word_bytes

        if isinstance(lut_ids, (bytes, bytearray)):
            lut_ids_bytes = bytes(lut_ids)
        else:
            lut_ids_bytes = bytes(int(x) & 0xFF for x in lut_ids)
        if len(lut_ids_bytes) != batch:
            raise ValueError(f"lut_ids length mismatch: got={len(lut_ids_bytes)} expect={batch}")

        t0 = time.time()
        lvl0_all = self._preks.run_batch_bytes(lwe_lvl1_payload[:lvl1_bytes], word_bytes=self.word_bytes)
        t1 = time.time()

        if len(lvl0_all) != batch * lvl0_chunk_bytes:
            raise RuntimeError(
                f"KeySwitch output bytes mismatch: got={len(lvl0_all)} expect={batch * lvl0_chunk_bytes}"
            )

        indices_by_lut: Dict[int, list[int]] = {}
        for idx, lut in enumerate(lut_ids_bytes):
            indices_by_lut.setdefault(int(lut), []).append(int(idx))

        out_chunks: list[bytes] = [b""] * batch
        gpu_bootstrap_ns = 0
        extract_ns = 0
        for group_no, (lut, indices) in enumerate(sorted(indices_by_lut.items(), key=lambda kv: kv[0])):
            group_batch = len(indices)
            group_lvl0 = b"".join(
                lvl0_all[i * lvl0_chunk_bytes : (i + 1) * lvl0_chunk_bytes] for i in indices
            )
            boot_desc = GpuIpcDescriptor(
                cmd_id=(int(cmd_id) + int(group_no)) & 0xFFFF,
                mode=4,
                flags=1,  # kOpKspbsBootstrapOnly
                tlwe_words=int(group_batch * lvl0_words),
                glwe_words=int(group_batch * tlwe32_words_per_sample),
                status_addr=int(pack_pbs_param(lut_id=int(lut), torus_size=int(torus_size))),
            )
            boot_res = run_gpu_service(
                socket_path=self.gpu_socket,
                desc=boot_desc,
                tlwe_data=group_lvl0,
                tlwe_word_bytes=self.word_bytes,
                glwe_word_bytes=self.word_bytes,
                timeout_s=self.gpu_timeout_s,
            )
            gpu_bootstrap_ns += int(boot_res.latency_ns)

            t_ex0 = time.time()
            for j, orig_idx in enumerate(indices):
                off = j * tlwe32_chunk_bytes
                tlwe_one = boot_res.payload[off : off + tlwe32_chunk_bytes]
                out_chunks[orig_idx] = extract_lvl1_from_tlwe32_bytes(
                    tlwe_one, word_bytes=self.word_bytes
                )
            t_ex1 = time.time()
            extract_ns += int((t_ex1 - t_ex0) * 1e9)

        out_bytes = b"".join(out_chunks)
        t3 = time.time()

        ks_ns = int((t1 - t0) * 1e9)
        total_ns = int((t3 - t0) * 1e9)
        metrics: Dict[str, int] = {
            "batch": int(batch),
            "groups": int(len(indices_by_lut)),
            "ks_ns": int(ks_ns),
            "gpu_bootstrap_ns": int(gpu_bootstrap_ns),
            "extract_ns": int(extract_ns),
            "split_total_ns": int(total_ns),
            "gpu_full_ns": 0,
        }

        mismatch: Optional[Tuple[int, int, int]] = None
        if validate_full:
            golden_desc = GpuIpcDescriptor(
                cmd_id=int(cmd_id) & 0xFFFF,
                mode=4,
                flags=3,  # kOpKspbsFullPerSampleLut
                tlwe_words=int(batch * lvl1_words),
                glwe_words=int(batch * lvl1_words),
                status_addr=int(pack_pbs_param(lut_id=0, torus_size=int(torus_size))),
            )
            golden_res = run_gpu_service(
                socket_path=self.gpu_socket,
                desc=golden_desc,
                tlwe_data=lwe_lvl1_payload[:lvl1_bytes],
                tlwe_word_bytes=self.word_bytes,
                glwe_word_bytes=self.word_bytes,
                timeout_s=self.gpu_timeout_s,
                tlwe_tail=lut_ids_bytes,
            )
            metrics["gpu_full_ns"] = int(golden_res.latency_ns)
            if len(out_bytes) != len(golden_res.payload):
                mismatch = (-1, len(out_bytes), len(golden_res.payload))
            else:
                mismatch = first_mismatch(out_bytes, golden_res.payload, word_bytes=self.word_bytes)

        return out_bytes, metrics, mismatch

    def run_split_batch_single_lut(
        self,
        *,
        cmd_id: int,
        lwe_lvl1_payload: bytes,
        lut_id: int,
        torus_size: int,
        validate_full: bool = True,
    ) -> Tuple[bytes, Dict[str, int], Optional[Tuple[int, int, int]]]:
        """
        Batch KSPBS micro-flow split for a single shared LUT:
          - Backend: KeySwitch_lv10 for all samples
          - GPU: one bootstrap-only call for the whole batch
          - Backend: Extract per sample, then concatenate
        """
        batch = self._parse_batch_lvl1_payload(lwe_lvl1_payload)
        lvl1_words = self.lvl1_words
        lvl1_bytes = batch * lvl1_words * self.word_bytes
        lvl0_words = self.lvl0_words
        lvl0_bytes = batch * lvl0_words * self.word_bytes
        tlwe32_words_per_sample = 2 * self.n_lvl1
        tlwe32_bytes = batch * tlwe32_words_per_sample * self.word_bytes

        param = pack_pbs_param(lut_id=int(lut_id), torus_size=int(torus_size))

        t0 = time.time()
        lvl0_all = self._preks.run_batch_bytes(lwe_lvl1_payload[:lvl1_bytes], word_bytes=self.word_bytes)
        t1 = time.time()
        if len(lvl0_all) != lvl0_bytes:
            raise RuntimeError(f"KeySwitch output bytes mismatch: got={len(lvl0_all)} expect={lvl0_bytes}")

        boot_desc = GpuIpcDescriptor(
            cmd_id=int(cmd_id) & 0xFFFF,
            mode=4,
            flags=1,  # kOpKspbsBootstrapOnly
            tlwe_words=int(batch * lvl0_words),
            glwe_words=int(batch * tlwe32_words_per_sample),
            status_addr=int(param),
        )
        boot_res = run_gpu_service(
            socket_path=self.gpu_socket,
            desc=boot_desc,
            tlwe_data=lvl0_all,
            tlwe_word_bytes=self.word_bytes,
            glwe_word_bytes=self.word_bytes,
            timeout_s=self.gpu_timeout_s,
        )
        t2 = time.time()
        if len(boot_res.payload) < tlwe32_bytes:
            raise RuntimeError(
                f"bootstrap-only payload too short: got={len(boot_res.payload)} expect>={tlwe32_bytes}"
            )

        out_chunks: list[bytes] = []
        for b in range(batch):
            off = b * tlwe32_words_per_sample * self.word_bytes
            tlwe_one = boot_res.payload[off : off + tlwe32_words_per_sample * self.word_bytes]
            out_chunks.append(extract_lvl1_from_tlwe32_bytes(tlwe_one, word_bytes=self.word_bytes))
        out_bytes = b"".join(out_chunks)
        t3 = time.time()

        ks_ns = int((t1 - t0) * 1e9)
        extract_ns = int((t3 - t2) * 1e9)
        total_ns = int((t3 - t0) * 1e9)
        metrics: Dict[str, int] = {
            "batch": int(batch),
            "ks_ns": int(ks_ns),
            "gpu_bootstrap_ns": int(boot_res.latency_ns),
            "extract_ns": int(extract_ns),
            "split_total_ns": int(total_ns),
            "gpu_full_ns": 0,
        }

        mismatch: Optional[Tuple[int, int, int]] = None
        if validate_full:
            golden_desc = GpuIpcDescriptor(
                cmd_id=int(cmd_id) & 0xFFFF,
                mode=4,
                flags=2,  # kOpKspbsFull
                tlwe_words=int(batch * lvl1_words),
                glwe_words=int(batch * lvl1_words),
                status_addr=int(param),
            )
            golden_res = run_gpu_service(
                socket_path=self.gpu_socket,
                desc=golden_desc,
                tlwe_data=lwe_lvl1_payload[:lvl1_bytes],
                tlwe_word_bytes=self.word_bytes,
                glwe_word_bytes=self.word_bytes,
                timeout_s=self.gpu_timeout_s,
            )
            metrics["gpu_full_ns"] = int(golden_res.latency_ns)
            if len(out_bytes) != len(golden_res.payload):
                mismatch = (-1, len(out_bytes), len(golden_res.payload))
            else:
                mismatch = first_mismatch(out_bytes, golden_res.payload, word_bytes=self.word_bytes)

        return out_bytes, metrics, mismatch
