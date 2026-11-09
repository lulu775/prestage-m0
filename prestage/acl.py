"""DACL 收紧：让数据目录只有当前用户能读。

为什么需要这个：
`%LOCALAPPDATA%` 默认继承的 ACL 允许 Administrators、SYSTEM，
在某些域环境里还可能允许其他组。库文件内容是密文，但**文件名本身就是情报**
（"离婚协议_final_v3.docx" 比内容更说明问题）——所以文件系统这一层也要堵。

做法：
  数据目录改成 **受保护的 DACL**（切断继承），只放一个 ACE：
  当前用户 GENERIC_ALL，带 OI|CI 继承标志，让之后新建的 db / wal 自动继承。

失败策略：verify 失败就抛 SecurityViolation，不静默放行。

⚠️ 内存所有权：所有缓冲区都由 Python 持有（`create_string_buffer`），
**绝不 LocalFree**——那是 LocalAlloc 的配对函数，混用会直接毁掉堆
（第一次写这版就是这么炸的，0xc0000374）。
只有 ConvertSidToStringSidW 返回的字符串是 LocalAlloc 的，那个必须 LocalFree。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from .errors import SecurityViolation, Win32Unavailable

IS_WINDOWS = hasattr(ctypes, "windll")

GENERIC_ALL = 0x10000000
DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
ACL_REVISION = 2
SECURITY_DESCRIPTOR_REVISION = 1
OBJECT_INHERIT_ACE = 0x01
CONTAINER_INHERIT_ACE = 0x02
SE_DACL_PROTECTED = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
ACL_SIZE_INFORMATION_CLASS = 2


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", wintypes.WORD),
    ]


class _ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [
        ("Header", _ACE_HEADER),
        ("Mask", wintypes.DWORD),
        ("SidStart", wintypes.DWORD),
    ]


if IS_WINDOWS:  # pragma: no branch
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _advapi32.InitializeSecurityDescriptor.restype = wintypes.BOOL
    _advapi32.InitializeSecurityDescriptor.argtypes = [ctypes.c_void_p,
                                                       wintypes.DWORD]
    _advapi32.InitializeAcl.restype = wintypes.BOOL
    _advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                        wintypes.DWORD]
    _advapi32.AddAccessAllowedAceEx.restype = wintypes.BOOL
    _advapi32.AddAccessAllowedAceEx.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.c_void_p,
    ]
    _advapi32.SetSecurityDescriptorDacl.restype = wintypes.BOOL
    _advapi32.SetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, wintypes.BOOL, ctypes.c_void_p, wintypes.BOOL
    ]
    _advapi32.SetSecurityDescriptorControl.restype = wintypes.BOOL
    _advapi32.SetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, wintypes.WORD, wintypes.WORD
    ]
    _advapi32.SetFileSecurityW.restype = wintypes.BOOL
    _advapi32.SetFileSecurityW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p
    ]
    _advapi32.GetFileSecurityW.restype = wintypes.BOOL
    _advapi32.GetFileSecurityW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    _advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    _advapi32.GetAclInformation.restype = wintypes.BOOL
    _advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD
    ]
    _advapi32.GetAce.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
    ]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)
    ]
    _advapi32.GetLengthSid.restype = wintypes.DWORD
    _advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    _advapi32.CopySid.restype = wintypes.BOOL
    _advapi32.CopySid.argtypes = [wintypes.DWORD, ctypes.c_void_p,
                                  ctypes.c_void_p]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.LocalFree.restype = wintypes.HLOCAL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]


def _ptr(buf) -> ctypes.c_void_p:
    return ctypes.cast(buf, ctypes.c_void_p)


def current_user_sid() -> ctypes.Array:
    """当前进程用户的 SID 副本（Python 持有的缓冲区，调用方不要 free）。"""
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(
        _kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        raise Win32Unavailable("OpenProcessToken 失败")
    try:
        size = wintypes.DWORD(0)
        _advapi32.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0,
                                      ctypes.byref(size))
        if size.value == 0:
            raise Win32Unavailable("拿不到 TOKEN_USER 大小")
        token_buf = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(
            token, TOKEN_USER_CLASS, token_buf, size.value, ctypes.byref(size)
        ):
            raise Win32Unavailable("GetTokenInformation 失败")
        sid_ptr = ctypes.cast(token_buf, ctypes.POINTER(ctypes.c_void_p))[0]
        n = _advapi32.GetLengthSid(sid_ptr)
        if n == 0:
            raise Win32Unavailable("GetLengthSid 失败")
        sid_buf = ctypes.create_string_buffer(n)
        if not _advapi32.CopySid(n, sid_buf, sid_ptr):
            raise Win32Unavailable("CopySid 失败")
        return sid_buf
    finally:
        _kernel32.CloseHandle(token)


def harden(path: str) -> None:
    """把 path 的 DACL 换成"仅当前用户 + 可继承"，并切断继承。"""
    if not IS_WINDOWS:
        raise Win32Unavailable("DACL 加固只在 Windows 上可用")

    sid_buf = current_user_sid()
    sd_buf = ctypes.create_string_buffer(512)
    acl_buf = ctypes.create_string_buffer(512)

    if not _advapi32.InitializeSecurityDescriptor(
        _ptr(sd_buf), SECURITY_DESCRIPTOR_REVISION
    ):
        raise Win32Unavailable("InitializeSecurityDescriptor 失败")
    if not _advapi32.InitializeAcl(_ptr(acl_buf), len(acl_buf), ACL_REVISION):
        raise Win32Unavailable("InitializeAcl 失败")
    if not _advapi32.AddAccessAllowedAceEx(
        _ptr(acl_buf), ACL_REVISION,
        OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE,
        GENERIC_ALL, _ptr(sid_buf),
    ):
        raise Win32Unavailable("AddAccessAllowedAceEx 失败")
    if not _advapi32.SetSecurityDescriptorDacl(_ptr(sd_buf), True,
                                               _ptr(acl_buf), False):
        raise Win32Unavailable("SetSecurityDescriptorDacl 失败")
    # SetFileSecurityW 会忽略 PROTECTED_DACL_SECURITY_INFORMATION，
    # 所以必须在 SD 自身上把 SE_DACL_PROTECTED 打上，否则继承不会断。
    if not _advapi32.SetSecurityDescriptorControl(
        _ptr(sd_buf), SE_DACL_PROTECTED, SE_DACL_PROTECTED
    ):
        raise Win32Unavailable("SetSecurityDescriptorControl 失败")

    info = DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
    if not _advapi32.SetFileSecurityW(str(path), info, _ptr(sd_buf)):
        err = ctypes.get_last_error()
        raise SecurityViolation(
            f"SetFileSecurity 失败（Win32 错误 {err}）：{path}"
        )


def describe(path: str) -> dict:
    """读回 DACL：是否受保护、几个 ACE、分别是哪个 SID。"""
    if not IS_WINDOWS:
        raise Win32Unavailable("只能在 Windows 上读 DACL")
    needed = wintypes.DWORD(0)
    _advapi32.GetFileSecurityW(
        str(path), DACL_SECURITY_INFORMATION, None, 0, ctypes.byref(needed)
    )
    if needed.value == 0:
        raise SecurityViolation(f"读不到安全描述符：{path}")
    buf = ctypes.create_string_buffer(needed.value)
    if not _advapi32.GetFileSecurityW(
        str(path), DACL_SECURITY_INFORMATION, _ptr(buf), needed.value,
        ctypes.byref(needed),
    ):
        raise SecurityViolation(f"GetFileSecurity 失败：{path}")

    control = wintypes.WORD(0)
    revision = wintypes.DWORD(0)
    _advapi32.GetSecurityDescriptorControl(
        _ptr(buf), ctypes.byref(control), ctypes.byref(revision)
    )

    present = wintypes.BOOL(False)
    acl = ctypes.c_void_p()
    defaulted = wintypes.BOOL(False)
    _advapi32.GetSecurityDescriptorDacl(
        _ptr(buf), ctypes.byref(present), ctypes.byref(acl),
        ctypes.byref(defaulted),
    )

    sids: list[str] = []
    ace_count = 0
    if present and acl:
        info = _ACL_SIZE_INFORMATION()
        if _advapi32.GetAclInformation(
            acl, ctypes.byref(info), ctypes.sizeof(info),
            ACL_SIZE_INFORMATION_CLASS,
        ):
            ace_count = int(info.AceCount)
            base = ctypes.cast(buf, ctypes.c_void_p).value or 0
            for i in range(ace_count):
                p_ace = ctypes.c_void_p()
                if not _advapi32.GetAce(acl, i, ctypes.byref(p_ace)):
                    continue
                sid_addr = (p_ace.value or 0) + _ACCESS_ALLOWED_ACE.SidStart.offset
                if not sid_addr or not base:
                    continue
                sids.append(_sid_to_string(ctypes.c_void_p(sid_addr)))

    return {
        "protected": bool(control.value & SE_DACL_PROTECTED),
        "ace_count": ace_count,
        "sids": sids,
    }


def _sid_to_string(sid_ptr: ctypes.c_void_p) -> str:
    out = wintypes.LPWSTR()
    if _advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(out)):
        try:
            return out.value or "?"
        finally:
            # 这个字符串是 LocalAlloc 出来的，必须还回去
            _kernel32.LocalFree(out)
    return "?"


def current_user_string() -> str | None:
    try:
        return _sid_to_string(_ptr(current_user_sid()))
    except Exception:
        return None


def verify(path: str, require_protected: bool = True) -> tuple[bool, str]:
    """确认 path 已经是"仅当前用户"。

    目录要求 `require_protected=True`（自己的 DACL 必须切断继承）；
    子文件/子目录继承下来之后 protected 位本来就是 False，
    但对它们的**有效权限**仍然只有当前用户，所以那边用 False。
    """
    if not IS_WINDOWS:
        return False, "非 Windows"
    try:
        info = describe(path)
    except (SecurityViolation, Win32Unavailable) as exc:
        return False, str(exc)

    if require_protected and not info["protected"]:
        return False, "DACL 仍在继承（未切断）"
    if info["ace_count"] != 1:
        return False, f"DACL 里有 {info['ace_count']} 个 ACE，期望 1 个"

    me = current_user_string()
    if not me or me == "?":
        # 拿不到当前用户 SID 就无法证明"只有我能读"——这里必须 fail closed，
        # 否则 describe() 的 SID 转换失败会变成一次静默放行。
        return False, "拿不到当前用户 SID，无法校验 DACL"
    if len(info["sids"]) != 1 or info["sids"][0] in ("", "?"):
        return False, "读不出 DACL 里唯一的 SID"
    if info["sids"][0] != me:
        return False, f"DACL 属主不是当前用户（{info['sids'][0]}）"
    return True, "仅当前用户，继承已切断" if require_protected else "仅当前用户"
