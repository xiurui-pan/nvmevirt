#!/usr/bin/env python3
"""
Minimal OpenSSD-style FTL staging emulator for NVMeVirt WoP experiments.

This is a *software model* intended to replace unavailable OpenSSD hardware:
- Tracks a small page cache (window) to model hit/miss.
- Models per-channel service by serializing page reads/writes on each channel.
- Outputs deterministic, evidence-friendly metrics.

It is intentionally lightweight (no numpy dependency).
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class FtlEmuConfig:
    enabled: bool = False
    profile: str = "off"
    channels: int = 8
    page_words: int = 256
    window_bytes: int = 4096
    cycle_ns: int = 5

    tlwe_base_cycles: int = 2000
    tlwe_miss_penalty: int = 5200
    glwe_base_cycles: int = 4800
    glwe_miss_penalty: int = 5200

    hit_bonus_cycles: int = 0
    conflict_cycles: int = 0

    delay: bool = False
    delay_scale: float = 1.0

    # Flash/FTL geometry + latency model (OpenSSD-like)
    flash_page_words: int = 256
    flash_block_pages: int = 256
    flash_blocks_per_plane: int = 1024
    flash_planes_per_lun: int = 2
    flash_luns_per_ch: int = 8

    flash_read_cycles: int = 6000
    flash_prog_cycles: int = 12000
    flash_erase_cycles: int = 30000

    gc_threshold: float = 0.70
    gc_high_threshold: float = 0.85
    waf_target: float = 1.20


@dataclass
class FlashStats:
    host_write_pages: int = 0
    flash_write_pages: int = 0
    flash_read_pages: int = 0
    gc_pages: int = 0
    gc_blocks: int = 0
    gc_events: int = 0
    queue_depth_peak: int = 0


@dataclass
class FtlStageResult:
    kind: str
    bytes: int
    pages: int
    hits: int
    misses: int
    channel_mask: int
    latency_ns: int
    flash_latency_ns: int
    gc_pages: int
    gc_blocks: int
    queue_depth: int
    waf: float


class FtlEmu:
    def __init__(self, cfg: FtlEmuConfig, word_bytes: int = 8):
        if cfg.channels <= 0:
            raise ValueError("channels must be > 0")
        if cfg.page_words <= 0:
            raise ValueError("page_words must be > 0")
        if word_bytes <= 0:
            raise ValueError("word_bytes must be > 0")
        if cfg.cycle_ns <= 0:
            raise ValueError("cycle_ns must be > 0")
        if cfg.delay_scale <= 0:
            raise ValueError("delay_scale must be > 0")

        self.cfg = cfg
        self.word_bytes = int(word_bytes)
        self.page_bytes = int(cfg.page_words) * int(word_bytes)
        self.window_pages = max(1, int(cfg.window_bytes) // self.page_bytes) if cfg.window_bytes > 0 else 1

        self.flash_page_bytes = int(cfg.flash_page_words) * int(word_bytes)
        self.flash_block_pages = max(1, int(cfg.flash_block_pages))
        self.flash_blocks_per_plane = max(1, int(cfg.flash_blocks_per_plane))
        self.flash_planes_per_lun = max(1, int(cfg.flash_planes_per_lun))
        self.flash_luns_per_ch = max(1, int(cfg.flash_luns_per_ch))
        self.flash_total_pages = (
            int(cfg.channels)
            * self.flash_luns_per_ch
            * self.flash_planes_per_lun
            * self.flash_blocks_per_plane
            * self.flash_block_pages
        )
        self._used_pages = 0
        self._gc_trigger_pages = int(self.flash_total_pages * float(cfg.gc_threshold))
        self._gc_release_pages = int(self.flash_total_pages * float(cfg.gc_high_threshold))

        self.stats = FlashStats()

        # Per-channel next idle timestamp for serialization.
        now = time.time_ns()
        self._ch_next_idle_ns: List[int] = [now for _ in range(int(cfg.channels))]

        # LRU cache of recently staged pages (by page index).
        self._cache: "OrderedDict[int, None]" = OrderedDict()

        # Global stats.
        self.total_pages = 0
        self.total_hits = 0
        self.total_misses = 0

    def _cycles_for_kind(self, kind: str, hit: bool) -> int:
        if kind == "tlwe":
            base = int(self.cfg.tlwe_base_cycles)
            miss = int(self.cfg.tlwe_miss_penalty)
        elif kind == "glwe":
            base = int(self.cfg.glwe_base_cycles)
            miss = int(self.cfg.glwe_miss_penalty)
        else:
            base = int(self.cfg.tlwe_base_cycles)
            miss = int(self.cfg.tlwe_miss_penalty)

        cycles = base
        if not hit:
            cycles += miss
        if hit and int(self.cfg.hit_bonus_cycles) > 0:
            cycles = max(0, cycles - int(self.cfg.hit_bonus_cycles))
        return cycles

    def _flash_stage(self, *, kind: str, pages: int, now_ns: int) -> tuple[int, int, int, int]:
        queue_depth = sum(1 for t in self._ch_next_idle_ns if int(t) > int(now_ns))
        if queue_depth > self.stats.queue_depth_peak:
            self.stats.queue_depth_peak = queue_depth

        flash_latency_ns = 0
        gc_pages = 0
        gc_blocks = 0
        if pages <= 0:
            return flash_latency_ns, gc_pages, gc_blocks, queue_depth

        cycle_ns = int(self.cfg.cycle_ns)
        if kind == "tlwe":
            self.stats.flash_read_pages += int(pages)
            flash_latency_ns += int(pages) * int(self.cfg.flash_read_cycles) * cycle_ns
        elif kind == "glwe":
            self.stats.host_write_pages += int(pages)
            self.stats.flash_write_pages += int(pages)
            flash_latency_ns += int(pages) * int(self.cfg.flash_prog_cycles) * cycle_ns
            self._used_pages += int(pages)
            if self._used_pages > self._gc_trigger_pages:
                target_used = self._gc_release_pages
                if target_used <= 0:
                    target_used = int(self.flash_total_pages * 0.5)
                excess = max(0, int(self._used_pages) - int(target_used))
                if excess > 0:
                    gc_blocks = int(math.ceil(excess / float(self.flash_block_pages)))
                    gc_pages = int(gc_blocks) * int(self.flash_block_pages)
                    self._used_pages = max(0, int(self._used_pages) - gc_pages)
                    self.stats.gc_pages += int(gc_pages)
                    self.stats.gc_blocks += int(gc_blocks)
                    self.stats.gc_events += 1
                    self.stats.flash_write_pages += int(gc_pages)
                    flash_latency_ns += int(gc_blocks) * int(self.cfg.flash_erase_cycles) * cycle_ns

        return flash_latency_ns, gc_pages, gc_blocks, queue_depth

    def stage(self, *, kind: str, phys_addr: int, size_bytes: int) -> FtlStageResult:
        now_ns = time.time_ns()
        if size_bytes <= 0:
            return FtlStageResult(
                kind=kind,
                bytes=0,
                pages=0,
                hits=0,
                misses=0,
                channel_mask=0,
                latency_ns=0,
                flash_latency_ns=0,
                gc_pages=0,
                gc_blocks=0,
                queue_depth=0,
                waf=1.0,
            )

        pages = int(math.ceil(size_bytes / float(self.page_bytes)))
        first_page = int(phys_addr) // int(self.page_bytes)

        hits = 0
        misses = 0
        channel_mask = 0
        finish_max = now_ns

        for i in range(pages):
            page_idx = first_page + i
            hit = page_idx in self._cache
            if hit:
                hits += 1
                # Touch: move to MRU.
                self._cache.move_to_end(page_idx, last=True)
            else:
                misses += 1
            cycles = self._cycles_for_kind(kind, hit)

            ch = page_idx % int(self.cfg.channels)
            channel_mask |= 1 << ch
            start = max(now_ns, int(self._ch_next_idle_ns[ch]))
            conflict = 1 if self._ch_next_idle_ns[ch] > now_ns else 0
            if conflict and int(self.cfg.conflict_cycles) > 0:
                cycles += int(self.cfg.conflict_cycles)
            finish = start + int(cycles) * int(self.cfg.cycle_ns)
            self._ch_next_idle_ns[ch] = finish
            finish_max = max(finish_max, finish)

            if not hit:
                # Insert into cache and enforce window size.
                self._cache[page_idx] = None
                self._cache.move_to_end(page_idx, last=True)
                while len(self._cache) > self.window_pages:
                    self._cache.popitem(last=False)

        flash_latency_ns, gc_pages, gc_blocks, queue_depth = self._flash_stage(
            kind=kind,
            pages=pages,
            now_ns=now_ns,
        )
        latency_ns = max(0, int(finish_max - now_ns)) + int(flash_latency_ns)
        self.total_pages += pages
        self.total_hits += hits
        self.total_misses += misses

        waf = 1.0
        if self.stats.host_write_pages > 0:
            waf = float(self.stats.flash_write_pages) / float(self.stats.host_write_pages)

        return FtlStageResult(
            kind=kind,
            bytes=int(size_bytes),
            pages=int(pages),
            hits=int(hits),
            misses=int(misses),
            channel_mask=int(channel_mask),
            latency_ns=int(latency_ns),
            flash_latency_ns=int(flash_latency_ns),
            gc_pages=int(gc_pages),
            gc_blocks=int(gc_blocks),
            queue_depth=int(queue_depth),
            waf=float(waf),
        )

    def maybe_sleep(self, latency_ns: int) -> None:
        if not self.cfg.delay:
            return
        if latency_ns <= 0:
            return
        delay_s = (float(latency_ns) * float(self.cfg.delay_scale)) * 1e-9
        if delay_s <= 0:
            return
        time.sleep(delay_s)
