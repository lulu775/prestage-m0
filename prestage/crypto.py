"""静态加密：DPAPI。

为什么不是"整个数据库加密"：SQLCipher 是第三方依赖，M0 不想引入。
退一步的做法是**只加密载荷**——事件 payload、资源 key、标签全走 DPAPI，
库里只留时间戳、事件类型、和不可逆哈希。即使有人拿到 db 文件，
拿到的是一堆时间戳和 blob，看不到任何文件名。

DPAPI 绑定当前 Windows 用户（无 entropy 时也绑定机器），
所以拷走到别的机器上解不开——这正是我们要的。

失败策略是 **fail closed**：要求加密但拿不到 DPAPI 时，直接拒绝启动。
不允许"静默降级成明文"。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from .errors import Win32Unavailable


class Vault:
    """加密/解密接口。实现必须是无状态且幂等的。"""

    name = "base"
    secure = True

    def protect(self, data: bytes) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    def unprotect(self, data: bytes) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError


class NullVault(Vault):
    """明文。只能显式开启，并且会在库里留下 insecure 标记。"""

    name = "null"
    secure = False

    def protect(self, data: bytes) -> bytes:
        return b"\x00NULL\x00" + data

    def unprotect(self, data: bytes) -> bytes:
        prefix = b"\x00NULL\x00"
        if not data.startswith(prefix):
            raise ValueError("不是 NullVault 数据")
        return data[len(prefix):]


# --------------------------------------------------------------------------
# DPAPI
# --------------------------------------------------------------------------
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


class DpapiVault(Vault):
    name = "dpapi"
    secure = True

    # CRYPTPROTECT_UI_FORBIDDEN：绝不允许弹窗（后台服务里弹窗等于卡死）
    _UI_FORBIDDEN = 0x01
    _PREFIX = b"\x00DPAPI\x00"

    def __init__(self) -> None:
        if not hasattr(ctypes, "windll"):
            raise Win32Unavailable("DPAPI 只在 Windows 上可用")
        try:
            self._crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except OSError as exc:  # pragma: no cover - 只在异常环境触发
            raise Win32Unavailable(f"无法加载 crypt32: {exc}") from exc

        self._crypt32.CryptProtectData.restype = wintypes.BOOL
        self._crypt32.CryptUnprotectData.restype = wintypes.BOOL
        self._kernel32.LocalFree.restype = wintypes.HLOCAL

    # -- 内部 --
    @staticmethod
    def _blob(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array]:
        buf = ctypes.create_string_buffer(data, len(data))
        return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _protect_raw(self, data: bytes) -> bytes:
        in_blob, _keep = self._blob(data)
        out_blob = _DATA_BLOB()
        ok = self._crypt32.CryptProtectData(
            ctypes.byref(in_blob), None, None, None, None,
            self._UI_FORBIDDEN, ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "CryptProtectData 失败")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            self._kernel32.LocalFree(out_blob.pbData)

    def _unprotect_raw(self, data: bytes) -> bytes:
        in_blob, _keep = self._blob(data)
        out_blob = _DATA_BLOB()
        ok = self._crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None,
            self._UI_FORBIDDEN, ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "CryptUnprotectData 失败")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            self._kernel32.LocalFree(out_blob.pbData)

    # -- 接口 --
    def protect(self, data: bytes) -> bytes:
        return self._PREFIX + self._protect_raw(data)

    def unprotect(self, data: bytes) -> bytes:
        if not data.startswith(self._PREFIX):
            raise ValueError("不是 DpapiVault 数据")
        return self._unprotect_raw(data[len(self._PREFIX):])


def make_vault(secure: bool) -> Vault:
    """工厂。

    secure=True 时必须拿到 DPAPI，否则抛 Win32Unavailable（fail closed）。
    secure=False 时返回 NullVault，调用方负责把它记进库并大声警告。
    """
    if secure:
        return DpapiVault()
    return NullVault()


def selftest(vault: Vault) -> bool:
    """启动自检：加解密一个随机串，必须原样回来。"""
    import os

    probe = b"selftest:" + os.urandom(24)
    try:
        return vault.unprotect(vault.protect(probe)) == probe
    except Exception:
        return False
