"""共用异常类型。"""

from __future__ import annotations


class Win32Unavailable(RuntimeError):
    """当前平台拿不到所需的 Win32 能力。"""


class SecurityViolation(RuntimeError):
    """触发了硬性安全约束（网络、权限、明文落盘等）。"""


class VolumeCapExceeded(RuntimeError):
    """当日事件量超过硬上限。"""
