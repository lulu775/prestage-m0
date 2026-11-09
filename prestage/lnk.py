"""解析 Windows 快捷方式（.lnk），拿到目标的**完整路径**。

为什么自己写而不用 COM：
`IShellLink` 需要完整的 COM 初始化 + 三个接口 + 引用计数，在常驻后台进程里
是稳定的噩梦。而 shell 生成的 .lnk 绝大多数带 `LinkInfo` 结构，里面有
`LocalBasePath` + `CommonPathSuffix`，拼起来就是完整路径。
MS-SHLLINK 的这部分结构很小，手写解析器 60 行，还能单元测试。

拿不到完整路径时返回 None，调用方回退到文件名——不猜。
"""

from __future__ import annotations

import os
import struct

HEADER_SIZE = 0x4C
MIN_HEADER_SIZE_FOR_UNICODE = 0x24

# ShellLinkHeader 里的 LinkFlags
HAS_LINK_TARGET_ID_LIST = 0x00000001
HAS_LINK_INFO = 0x00000002

# LinkInfo 里的 LinkInfoFlags
VOLUME_ID_AND_LOCAL_BASE_PATH = 0x00000001


def parse(data: bytes) -> str | None:
    """从 .lnk 的字节里解析出目标路径。解析不了就返回 None。"""
    if len(data) < HEADER_SIZE:
        return None
    if struct.unpack_from("<I", data, 0)[0] != HEADER_SIZE:
        return None

    flags = struct.unpack_from("<I", data, 0x14)[0]

    pos = HEADER_SIZE
    if flags & HAS_LINK_TARGET_ID_LIST:
        if pos + 2 > len(data):
            return None
        id_list_size = struct.unpack_from("<H", data, pos)[0]
        pos += 2 + id_list_size

    if not (flags & HAS_LINK_INFO):
        return None
    if pos + 0x1C > len(data):
        return None

    li = pos
    link_info_size = struct.unpack_from("<I", data, li)[0]
    link_info_header = struct.unpack_from("<I", data, li + 4)[0]
    link_info_flags = struct.unpack_from("<I", data, li + 8)[0]

    if link_info_header < 0x1C or link_info_size < link_info_header:
        return None
    # 结构必须完整落在文件里，否则是截断/伪造
    if link_info_size > len(data) - li:
        return None
    if not (link_info_flags & VOLUME_ID_AND_LOCAL_BASE_PATH):
        return None

    limit = li + link_info_size
    base_off = struct.unpack_from("<I", data, li + 16)[0]
    suffix_off = struct.unpack_from("<I", data, li + 24)[0]

    base = suffix = ""
    if link_info_header >= MIN_HEADER_SIZE_FOR_UNICODE:
        base_uni_off = struct.unpack_from("<I", data, li + 28)[0]
        suffix_uni_off = struct.unpack_from("<I", data, li + 32)[0]
        if base_uni_off:
            base = _read_utf16(data, li + base_uni_off, limit) or ""
        if suffix_uni_off:
            suffix = _read_utf16(data, li + suffix_uni_off, limit) or ""

    if not base and base_off:
        base = _read_ansi(data, li + base_off, limit) or ""
    if not suffix and suffix_off:
        suffix = _read_ansi(data, li + suffix_off, limit) or ""

    if not base:
        return None
    # LocalBasePath 是目录部分（通常带尾反斜杠），CommonPathSuffix 是文件名部分
    if suffix:
        sep = "" if base.endswith("\\") else "\\"
        return base + sep + suffix
    return base.rstrip("\\")


def _read_ansi(data: bytes, start: int, limit: int) -> str | None:
    if start <= 0 or start >= limit:
        return None
    end = data.find(b"\x00", start)
    if end < 0 or end >= limit:
        return None
    raw = data[start:end]
    for enc in ("gbk", "mbcs", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return None


def _read_utf16(data: bytes, start: int, limit: int) -> str | None:
    if start <= 0 or start + 1 >= limit:
        return None
    end = start
    while end + 1 < limit:
        if data[end] == 0 and data[end + 1] == 0:
            break
        end += 2
    else:
        return None
    try:
        return data[start:end].decode("utf-16-le")
    except UnicodeDecodeError:
        return None


def read(lnk_path: str) -> str | None:
    """读一个 .lnk 文件并解析目标路径。"""
    try:
        with open(lnk_path, "rb") as fh:
            data = fh.read(64 * 1024)      # 没有哪个合法的 .lnk 需要更大
    except OSError:
        return None
    path = parse(data)
    if not path:
        return None
    path = path.replace("/", "\\")
    if len(path) < 3 or path[1] != ":":
        return None                        # 不是本地绝对路径（UNC/相对）
    return path


def read_dir(directory: str) -> dict[str, str]:
    """把目录下的 .lnk 一次性解析成 {文件名: 目标路径}。调试用。"""
    out: dict[str, str] = {}
    try:
        with os.scandir(directory) as it:
            for e in it:
                if not e.name.lower().endswith(".lnk"):
                    continue
                target = read(e.path)
                if target:
                    out[e.name[:-4]] = target
    except OSError:
        pass
    return out
