"""MS-SHLLINK 解析器测试。

两条腿走路：
  1. 合成字节 —— 覆盖 ANSI / Unicode / 带 IDList / 各种残缺情况
  2. 真实 .lnk —— 拿这台机器上 shell 真生成的快捷方式验证，
     有就测，没有就跳过（不让测试依赖机器状态）
"""

from __future__ import annotations

import os
import struct
import unittest

from prestage import lnk

CLSID = struct.pack("<IHH8s", 0x00021401, 0x0000, 0x0000,
                    b"\xC0\x00\x00\x00\x00\x00\x00\x46")


def build_lnk(
    local_base: str,
    suffix: str = "",
    unicode_too: bool = True,
    with_idlist: bool = False,
    has_link_info: bool = True,
) -> bytes:
    flags = 0
    idlist = b""
    if with_idlist:
        flags |= lnk.HAS_LINK_TARGET_ID_LIST
        idlist = struct.pack("<H", 4) + b"\x00\x00\x00\x00"
    if has_link_info:
        flags |= lnk.HAS_LINK_INFO

    header = (
        struct.pack("<I", lnk.HEADER_SIZE)
        + CLSID
        + struct.pack("<I", flags)
        + b"\x00" * (lnk.HEADER_SIZE - 0x18)
    )

    if not has_link_info:
        return header + idlist

    header_size = 0x24 if unicode_too else 0x1C
    base_a = local_base.encode("latin-1") + b"\x00"
    suf_a = suffix.encode("latin-1") + b"\x00" if suffix else b""

    o_base_a = header_size
    o_suf_a = o_base_a + len(base_a) if suf_a else 0
    parts = [base_a, suf_a]
    cursor = o_base_a + len(base_a) + len(suf_a)

    extra = b""
    base_uni_off = suf_uni_off = 0
    if unicode_too:
        base_u = local_base.encode("utf-16-le") + b"\x00\x00"
        suf_u = suffix.encode("utf-16-le") + b"\x00\x00" if suffix else b""
        base_uni_off = cursor
        parts.append(base_u)
        cursor += len(base_u)
        if suf_u:
            suf_uni_off = cursor
            parts.append(suf_u)
            cursor += len(suf_u)
        extra = struct.pack("<II", base_uni_off, suf_uni_off)

    body = b"".join(parts)
    # header_size 已经包含 extra（0x24 = 7 个 DWORD + 2 个 Unicode 偏移）
    total = header_size + len(body)
    link_info = (
        struct.pack("<IIIIIII", total, header_size, 1, 0, o_base_a, 0, o_suf_a)
        + extra
        + body
    )
    return header + idlist + link_info


class TestParse(unittest.TestCase):
    def test_plain_path(self):
        data = build_lnk("C:\\Users\\bob\\Documents\\report.docx")
        self.assertEqual(lnk.parse(data), "C:\\Users\\bob\\Documents\\report.docx")

    def test_base_plus_suffix(self):
        data = build_lnk("C:\\Users\\bob\\Documents\\", "report.docx")
        self.assertEqual(lnk.parse(data), "C:\\Users\\bob\\Documents\\report.docx")

    def test_with_idlist(self):
        data = build_lnk("D:\\proj\\a.py", with_idlist=True)
        self.assertEqual(lnk.parse(data), "D:\\proj\\a.py")

    def test_ansi_only(self):
        data = build_lnk("C:\\Temp\\x.txt", unicode_too=False)
        self.assertEqual(lnk.parse(data), "C:\\Temp\\x.txt")

    def test_unicode_preferred(self):
        # ANSI 段放个假路径，Unicode 段放真路径，必须取 Unicode
        data = bytearray(build_lnk("C:\\real\\target.txt"))
        idx = data.find("C:\\real\\target.txt".encode("latin-1"))
        data[idx:idx + 8] = b"X:\\fake\\"
        self.assertEqual(lnk.parse(bytes(data)), "C:\\real\\target.txt")

    def test_no_link_info(self):
        self.assertIsNone(lnk.parse(build_lnk("C:\\a", has_link_info=False)))

    def test_truncated(self):
        data = build_lnk("C:\\Users\\bob\\Documents\\report.docx")
        for cut in (10, 0x30, 0x50, len(data) - 5):
            self.assertIsNone(lnk.parse(data[:cut]), f"cut={cut}")

    def test_empty(self):
        self.assertIsNone(lnk.parse(b""))

    def test_garbage(self):
        self.assertIsNone(lnk.parse(b"\xff" * 200))


class TestRealShortcuts(unittest.TestCase):
    """真实 .lnk。拿不到就跳过。"""

    @classmethod
    def setUpClass(cls):
        base = os.path.join(os.environ.get("APPDATA", ""), "Microsoft",
                            "Windows", "Recent")
        cls.dir = base
        cls.files = []
        try:
            with os.scandir(base) as it:
                cls.files = [e.path for e in it if e.name.lower().endswith(".lnk")][:80]
        except OSError:
            cls.files = []

    def test_resolves_some_and_they_are_absolute(self):
        if not self.files:
            self.skipTest("这台机器上没有 Recent 快捷方式")
        resolved = [lnk.read(p) for p in self.files]
        good = [p for p in resolved if p]
        self.assertTrue(good, "一个都没解析出来，解析器可能坏了")
        for p in good:
            self.assertTrue(len(p) > 3 and p[1] == ":", f"不是绝对路径：{p!r}")


if __name__ == "__main__":
    unittest.main()
