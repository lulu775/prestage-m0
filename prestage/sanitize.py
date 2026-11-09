"""归一化、脱敏、排除判断。

这一层是隐私的第一道闸门。原则：
1. 任何要落盘的用户数据，都先经过这里。
2. 窗口标题不落盘：全库只有 win32api 里一个摘要函数，且没有任何调用方。
3. 排除路径在"产生事件"之前就被拦下，而不是入库之后再过滤。
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import PureWindowsPath

_WS = re.compile(r"\s+")
_SCHEME = re.compile(r"^https?://", re.IGNORECASE)


# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
def normalize_path(raw: str) -> str:
    """把任意写法的路径收敛成唯一形式，用于哈希与去重。

    只做字符串层面的规范化，不访问文件系统（避免触发 IO、避免 TOCTOU）。
    URL 走另一条分支——把 `https://a/b` 折叠成 `https:\\a\\b` 是错的。
    """
    if not raw:
        return ""
    p = os.path.expandvars(raw.strip().strip('"').strip("'"))
    if _SCHEME.match(p):
        return p.rstrip()
    p = p.replace("/", "\\")
    p = re.sub(r"\\{2,}", r"\\", p)
    if len(p) > 3:
        p = p.rstrip("\\")
    return p


def path_key(raw: str) -> str:
    """用于去重/比较的键：规范化 + 大小写折叠（Windows 不区分大小写）。"""
    return normalize_path(raw).casefold()


def hash_text(text: str, salt: bytes) -> str:
    """加盐哈希。盐是 per-install 的，跨机器不可比对。"""
    h = hashlib.sha256()
    h.update(salt)
    h.update(text.encode("utf-8", "surrogatepass"))
    return h.hexdigest()


def is_excluded(raw: str, excludes: tuple[str, ...]) -> bool:
    """路径是否落在排除前缀里。

    用 normcase 之后做前缀比较，避免大小写和分隔符差异造成的漏网。
    """
    if not raw:
        return True
    p = os.path.normcase(normalize_path(raw))
    for ex in excludes:
        if not ex:
            continue
        e = os.path.normcase(ex)
        if p == e or p.startswith(e + "\\"):
            return True
    return False


def display_label(raw: str, max_len: int = 48) -> str:
    """给账本用的短标签：只保留最后一段，绝不输出完整路径。

    完整路径在库里有（加密的），但账本页面是给眼睛看的，
    屏幕上出现一整个路径本身就是泄漏面（截屏、共享窗口、旁人）。
    """
    p = normalize_path(raw)
    if not p:
        return ""
    if _SCHEME.match(p):
        u = _strip_url_query(p)
        return u if len(u) <= max_len else u[: max_len - 1] + "…"
    parts = [x for x in PureWindowsPath(p).parts if x not in ("\\", "/")]
    tail = parts[-1] if parts else p
    if len(tail) > max_len:
        tail = tail[: max_len - 1] + "…"
    return tail


def clean_text(raw: str, max_len: int = 256) -> str:
    """把任意字符串压成单行、限长、无控制字符的形式。"""
    if not raw:
        return ""
    s = _WS.sub(" ", raw.replace("\x00", " ")).strip()
    if len(s) > max_len:
        s = s[:max_len]
    return s


# --------------------------------------------------------------------------
# 资源标识
# --------------------------------------------------------------------------
def resource_key(rtype: str, raw: str) -> str:
    """资源的稳定标识（明文形式，落盘前会被加密）。

    app  -> 小写 exe 名
    file -> 规范化路径
    url  -> 小写 host + path（去查询串里可能含敏感内容的部分）
    dir  -> 规范化目录
    """
    if rtype == "app":
        return os.path.basename(normalize_path(raw)).casefold()
    if rtype == "url":
        return _strip_url_query(normalize_path(raw)).casefold()
    return path_key(raw)


def _strip_url_query(url: str) -> str:
    """URL 去掉 query 与 fragment。

    查询串经常带 token、邮箱、搜索词——这些是用户没打算交给我们的东西。
    M0 只保留 host + path。
    """
    u = url.split("#", 1)[0]
    u = u.split("?", 1)[0]
    for scheme in ("https://", "http://"):
        if u.lower().startswith(scheme):
            u = u[len(scheme):]
            break
    return u.rstrip("/")


def route_resource(raw: str) -> tuple[str, str] | None:
    """猜一个路径属于哪类资源。拿不准就返回 None（宁可不记）。"""
    p = normalize_path(raw)
    if not p:
        return None
    low = p.casefold()
    if low.startswith(("http://", "https://")):
        return ("url", p)
    ext = os.path.splitext(low)[1]
    if ext in (".exe", ".msi", ".lnk"):
        return ("app", p)
    if ext in (".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".pdf",
               ".md", ".txt", ".py", ".js", ".ts", ".json", ".csv", ".ps1"):
        return ("file", p)
    if os.path.splitext(low)[1] == "":
        return ("dir", p)
    return ("file", p)
