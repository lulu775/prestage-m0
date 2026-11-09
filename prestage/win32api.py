"""所有 Win32 / ctypes 调用集中在这里，别处不许出现 ctypes。

集中有两个理由：
1. 安全审计只需要看一个文件——它决定了这个系统能"看见"什么。
2. 平台相关代码出错时只有一处要修。

这里**没有**、也永远不会有：
  - 屏幕捕获（BitBlt / DXGI / PrintWindow）
  - 键盘内容读取（低级钩子只用来计数，且不在本模块）
  - 剪贴板内容读取（只查格式是否存在）
  - 任何网络调用
"""

from __future__ import annotations

import ctypes
import hashlib
import struct
from ctypes import wintypes

IS_WINDOWS = hasattr(ctypes, "windll")

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DESKTOP_READOBJECTS = 0x0001
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
ERROR_ACCESS_DENIED = 5
ERROR_INSUFFICIENT_BUFFER = 122

class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


if IS_WINDOWS:  # pragma: no branch
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)

    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
    ]
    _user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    _user32.OpenInputDesktop.restype = wintypes.HANDLE
    _user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _user32.CloseDesktop.argtypes = [wintypes.HANDLE]

    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.GetTickCount.restype = wintypes.DWORD
    _user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    _user32.GetLastInputInfo.restype = wintypes.BOOL


def is_elevated() -> bool:
    """当前进程是否以管理员身份运行。

    这个系统**不应该**要管理员权限。要到了就是在扩大爆炸半径。
    """
    if not IS_WINDOWS:
        return False
    try:
        token = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(
            _kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
        ):
            return False
        try:
            elevation = wintypes.DWORD(0)
            size = wintypes.DWORD(0)
            ok = _advapi32.GetTokenInformation(
                token, TOKEN_ELEVATION, ctypes.byref(elevation),
                ctypes.sizeof(elevation), ctypes.byref(size),
            )
            return bool(ok and elevation.value)
        finally:
            _kernel32.CloseHandle(token)
    except Exception:
        return False


def process_path(pid: int) -> str | None:
    """PID -> 可执行文件完整路径。拿不到就返回 None（受保护进程等）。"""
    if not IS_WINDOWS or pid <= 0:
        return None
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(32768)
        if not _kernel32.QueryFullProcessImageNameW(
            handle, 0, buf, ctypes.byref(size)
        ):
            return None
        return buf.value or None
    except Exception:
        return None
    finally:
        _kernel32.CloseHandle(handle)


def foreground_process() -> tuple[int, str] | None:
    """当前前台窗口的 (pid, exe 路径)。只取进程，不取标题。"""
    if not IS_WINDOWS:
        return None
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        path = process_path(pid.value)
        if not path:
            return None
        return (pid.value, path)
    except Exception:
        return None


def foreground_title_digest(salt: bytes) -> str | None:
    """前台窗口标题的加盐哈希。

    明文标题**从不**离开这个函数。即使调用方想存标题，也只能拿到哈希。
    这是刻意的接口设计：让"存明文标题"在代码层面做不到。
    """
    if not IS_WINDOWS:
        return None
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return None
        buf = ctypes.create_unicode_buffer(512)
        n = _user32.GetWindowTextW(hwnd, buf, 512)
        if n <= 0:
            return None
        h = hashlib.sha256()
        h.update(salt)
        h.update(buf.value.encode("utf-8", "surrogatepass"))
        return h.hexdigest()[:32]
    except Exception:
        return None


def last_input_age_s() -> float:
    """距离最后一次键鼠输入过了多少秒。

    只读系统计数器，不关心按了什么——这是"人在不在"的最小信号。
    """
    if not IS_WINDOWS:
        return 0.0
    try:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not _user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        tick = _kernel32.GetTickCount()
        delta = (tick - info.dwTime) & 0xFFFFFFFF
        return delta / 1000.0
    except Exception:
        return 0.0


def is_desktop_locked() -> bool:
    """屏幕是否已锁定。

    用 OpenInputDesktop 的失败来判断：锁屏时输入桌面是 Winlogon，
    普通权限拿不到句柄，返回 NULL + ERROR_ACCESS_DENIED。
    这不是官方 API，但比解析 WTSINFOEX 稳；失败一律当作"未锁"，
    宁可多算一个 episode，也不要漏记。
    """
    if not IS_WINDOWS:
        return False
    try:
        ctypes.set_last_error(0)
        h = _user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if h:
            _user32.CloseDesktop(h)
            return False
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    except Exception:
        return False


def clipboard_sequence() -> int:
    """剪贴板序号。变化 = 有东西被复制，但我们不知道是什么，也不需要知道。"""
    if not IS_WINDOWS:
        return 0
    try:
        return int(_user32.GetClipboardSequenceNumber())
    except Exception:
        return 0


# 只问"有没有这类数据"，从不把数据读出来
_CF_UNICODETEXT = 13
_CF_BITMAP = 2
_CF_HDROP = 15

CF_ENUM = (("text", _CF_UNICODETEXT), ("image", _CF_BITMAP), ("files", _CF_HDROP))


def clipboard_kind(timeout_guard=None) -> str | None:
    """剪贴板内容的**类别**，例如 'text' / 'image' / 'files' / 'other'。

    ⚠️ 只调用 IsClipboardFormatAvailable（返回布尔），
    从不调用 GetClipboardData。这条边界由 test_security 里的 canary 用例守着。
    """
    if not IS_WINDOWS:
        return None
    try:
        if not _user32.OpenClipboard(None):
            return None
        try:
            for name, fmt in CF_ENUM:
                if _user32.IsClipboardFormatAvailable(fmt):
                    return name
            return "other"
        finally:
            _user32.CloseClipboard()
    except Exception:
        return None


# --------------------------------------------------------------------------
# 网络身份（只用来区分"在哪个网里"，不上报任何东西）
# --------------------------------------------------------------------------
class MIB_IPADDRROW(ctypes.Structure):
    _fields_ = [
        ("dwAddr", wintypes.DWORD),
        ("dwIndex", wintypes.DWORD),
        ("dwMask", wintypes.DWORD),
        ("dwBCastAddr", wintypes.DWORD),
        ("dwReasmSize", wintypes.DWORD),
        ("unused1", wintypes.USHORT),
        ("unused2", wintypes.USHORT),
    ]


def _ipv4_str(addr: int) -> str:
    return ".".join(str((addr >> s) & 0xFF) for s in (0, 8, 16, 24))


def local_ipv4_prefixes(only_if_index: int | None = None) -> list[str]:
    """本机 IPv4 地址的 /24 前缀，排序去重。

    作为"这是哪个网络"的指纹。它不含 SSID，也不含公网出口，
    换一个路由器会变，同一栋楼的同一个 WiFi 不会变——正是我们要的粒度。
    """
    if not IS_WINDOWS:
        return []
    try:
        size = wintypes.ULONG(0)
        _iphlpapi.GetIpAddrTable(None, ctypes.byref(size), False)
        if size.value == 0:
            return []
        buf = ctypes.create_string_buffer(size.value)
        if _iphlpapi.GetIpAddrTable(buf, ctypes.byref(size), False) != 0:
            return []
        count = struct.unpack_from("<I", buf, 0)[0]
        # 每行 24 字节，从偏移 4 开始
        prefix_len = ctypes.sizeof(MIB_IPADDRROW)
        out = set()
        for i in range(count):
            off = 4 + i * prefix_len
            if off + prefix_len > len(buf):
                break
            row = MIB_IPADDRROW.from_buffer_copy(buf[off: off + prefix_len])
            addr = int(row.dwAddr)
            if addr == 0:
                continue
            if only_if_index is not None and int(row.dwIndex) != only_if_index:
                continue
            octets = [str((addr >> s) & 0xFF) for s in (0, 8, 16, 24)]
            # 跳过回环与链路本地
            if octets[0] in ("127", "169"):
                continue
            out.add(".".join(octets[:3]))
        return sorted(out)
    except Exception:
        return []


def default_interface_index() -> int | None:
    """走默认路由的那块网卡的接口索引。

    不加这个过滤的话，VMware / Hyper-V 的虚拟网卡会给出永不变化的
    192.168.x 前缀，把"换网络"这个信号彻底淹没。
    """
    if not IS_WINDOWS:
        return None
    try:
        idx = wintypes.ULONG(0)
        # dwDestAddr 用网络字节序；8.8.8.8 恰好是 0x08080808，写起来不会错
        rc = _iphlpapi.GetBestInterface(wintypes.ULONG(0x08080808), ctypes.byref(idx))
        if rc != 0 or idx.value == 0:
            return None
        return int(idx.value)
    except Exception:
        return None


def network_id() -> str:
    """网络指纹的稳定短串。

    优先只看默认路由那块网卡；拿不到就退回全部网卡。
    """
    ifidx = default_interface_index()
    prefixes = local_ipv4_prefixes(only_if_index=ifidx) if ifidx else []
    if not prefixes:
        prefixes = local_ipv4_prefixes()
    if not prefixes:
        return "offline"
    h = hashlib.sha256("|".join(prefixes).encode()).hexdigest()
    return "net:" + h[:12]
