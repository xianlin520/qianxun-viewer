# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""可用物理内存查询，给「放大后重新解码」这类按需操作做判断。

只回答一个问题：这张图按目标像素解到内存里，会不会把机器压垮。
判据刻意保守：估算峰值不超过可用物理内存的 40% 才放行。

拿不到系统信息时返回 None，调用方据此退回默认上限，不冒险。
"""
from __future__ import annotations

import sys

#: 估算峰值占可用物理内存的比例上限。
SAFE_FRACTION = 0.40

#: 解码一张图的工作集系数：RGB 三通道，加上 PIL 内部中间缓冲，
#: 按 4 字节/像素估（3 字节数据 + 1 字节余量）。
BYTES_PER_PIXEL = 4


def free_bytes() -> int | None:
    """当前可用物理内存（字节）。拿不到返回 None。"""
    if sys.platform != "win32":
        return _free_bytes_posix()
    try:
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", wintypes.DWORD),
                        ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return None
        return int(stat.ullAvailPhys)
    except Exception:
        return None


def _free_bytes_posix() -> int | None:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        return None
    return None


def decode_fits(pixels: int, free: int | None = None) -> bool:
    """按目标像素解码是否安全。

    free 可注入，便于用例不依赖真机内存。
    """
    if pixels <= 0:
        return False
    if free is None:
        free = free_bytes()
    if free is None:
        return False
    return pixels * BYTES_PER_PIXEL <= free * SAFE_FRACTION
