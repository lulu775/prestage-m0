"""日志与异常里的脱敏。

问题不是"我们会不会主动打印路径"，是"某天某个异常消息里会不会带出来"。
日志、异常、断言失败信息，都是明文路径最常见的泄漏口——比数据库危险得多，
因为它们会落到控制台、终端回滚缓冲、崩溃报告里。

三层防御：
  1. 异常消息只带**类型名**，不带数据（在 collector 里做）
  2. 日志统一过 RedactingFilter，路径/URL/长哈希一律替换成占位符
  3. 兜底的正则：宁可多抹，不可漏抹（含 exc_info / stack_info / 正斜杠路径）
"""

from __future__ import annotations

import logging
import re

# 盘符路径（C:\ 或 C:/）、UNC 路径（\\server\share）、以及裸反斜杠路径。
# 尾部一路吃到行尾、引号或分隔符：宁可抹掉半句话，也不漏半个目录名。
# 正斜杠路径也必须认：Python 在 Windows 上打印异常时经常给 C:/... 形式。
_PATH_RE = re.compile(r'(?:[A-Za-z]:[\\/]|\\\\[^\\\s]+[\\/]|\\)[^\r\n"\'|,;]*')
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")

_PLACEHOLDERS = {"path": "<path>", "url": "<url>", "hex": "<hash>"}

# 宿主程序可能只是 import 这个包，从没调过 setup()。没有 handler 的 logger
# 会把 WARNING 交给 logging.lastResort，直接打到 stderr——也就是"一 import
# 就开始往用户终端吐日志"。NullHandler 让默认行为是安静的；要看日志必须
# 显式调用 setup()。
def _ensure_default_handler() -> None:
    base = logging.getLogger("prestage")
    if not base.handlers:
        base.addHandler(logging.NullHandler())


_ensure_default_handler()


def redact(text: object) -> str:
    """把可能含身份信息的东西替换掉。非字符串先转成字符串。"""
    s = text if isinstance(text, str) else repr(text)
    s = _URL_RE.sub(_PLACEHOLDERS["url"], s)
    s = _PATH_RE.sub(_PLACEHOLDERS["path"], s)
    s = _HEX_RE.sub(_PLACEHOLDERS["hex"], s)
    return s


class RedactingFilter(logging.Filter):
    """挂在 handler 上，保证无论谁写了什么，出去的都是脱敏后的。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = redact(message)
        record.args = ()

        # exc_info 是独立的泄漏口：只改 msg 的时候，logger.exception(...)
        # 仍会把异常消息与栈里的路径原样写出去。这里先渲染成文本再脱敏，
        # 然后清掉 exc_info，避免下游 Formatter 用原始元组重新渲染一遍。
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        record.exc_info = None
        return True


def setup(verbose: bool = False, sink=None) -> logging.Logger:
    """配置 prestage 的 logger。

    `sink` 只在测试里用（传一个 io.StringIO 进来）。
    """
    logger = logging.getLogger("prestage")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    if sink is not None:
        handler: logging.Handler = logging.StreamHandler(sink)
    else:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-5s %(name)s: %(message)s",
                              datefmt="%H:%M:%S")
        )
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    return logger


def get(name: str) -> logging.Logger:
    _ensure_default_handler()
    return logging.getLogger(f"prestage.{name}")
