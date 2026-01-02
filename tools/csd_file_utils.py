#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import os
import stat
import struct


# Linux ioctl number for BLKGETSIZE64:
#   _IOR(0x12, 114, size_t) => 0x80081272
_BLKGETSIZE64 = 0x80081272


def fd_size_bytes(fd: int) -> int:
    """
    Return the size of an open file descriptor in bytes.

    Notes:
    - For regular files, os.fstat(fd).st_size is reliable.
    - For block devices (e.g. /dev/loopX), st_size can be 0; use BLKGETSIZE64.
    - Fallback to lseek(END) when possible.
    """
    st = os.fstat(fd)
    size = int(st.st_size)
    if size > 0:
        return size

    if stat.S_ISBLK(st.st_mode):
        try:
            buf = fcntl.ioctl(fd, _BLKGETSIZE64, b"\x00" * 8)
            size64 = struct.unpack("Q", buf)[0]
            if size64 > 0:
                return int(size64)
        except (OSError, struct.error):
            pass

        # Fallback: sysfs reports size in 512B sectors for block devices.
        try:
            dev_path = os.readlink(f"/proc/self/fd/{fd}")
            dev = os.path.basename(dev_path)
            with open(f"/sys/class/block/{dev}/size", "r", encoding="utf-8") as f:
                sectors = int(f.read().strip())
            if sectors > 0:
                return int(sectors) * 512
        except (OSError, ValueError):
            pass

    try:
        cur = os.lseek(fd, 0, os.SEEK_CUR)
    except OSError:
        cur = None

    try:
        end = os.lseek(fd, 0, os.SEEK_END)
        if cur is not None:
            os.lseek(fd, cur, os.SEEK_SET)
        if end > 0:
            return int(end)
    except OSError:
        pass

    return size
