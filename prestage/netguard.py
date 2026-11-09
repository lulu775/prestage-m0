"""出网守卫。

"不上云"在文档里是一句话，在代码里必须是**不可能**，不是**没写**。

做法：进程一启动就把 socket 的出网入口全部换成抛异常。
这样即使将来某个依赖偷偷联网，也会当场炸掉而不是悄悄上传。
（DNS 也拦——域名本身就能泄漏"你在查什么"。）

注意：这里只拦"往外连"，不拦本地回环之外的任何东西——因为它什么都不放行。
"""

from __future__ import annotations

import socket
from typing import Any

from .errors import SecurityViolation

_installed = False
_attempts: list[str] = []
_orig: list[tuple[Any, str, Any]] = []


class NetworkBlocked(SecurityViolation):
    pass


def _deny(what: str):
    def _inner(*args: Any, **kwargs: Any):
        _attempts.append(what)
        raise NetworkBlocked(
            f"预置层不允许出网（尝试：{what}）。"
            "如果这是误伤，请显式关闭 netguard。"
        )

    return _inner


def install() -> None:
    """把 socket 的出网入口全部换掉。可重复调用。"""
    global _installed
    if _installed:
        return
    targets = [
        (socket.socket, "connect", "socket.connect"),
        (socket.socket, "connect_ex", "socket.connect_ex"),
        (socket, "create_connection", "socket.create_connection"),
        (socket, "getaddrinfo", "socket.getaddrinfo"),
        (socket, "gethostbyname", "socket.gethostbyname"),
    ]
    for obj, attr, label in targets:
        try:
            _orig.append((obj, attr, getattr(obj, attr)))
            setattr(obj, attr, _deny(label))
        except (AttributeError, TypeError):
            continue
    _installed = True


def uninstall() -> None:
    """恢复原始实现。只在测试里用。"""
    global _installed
    for obj, attr, value in reversed(_orig):
        try:
            setattr(obj, attr, value)
        except (AttributeError, TypeError):
            continue
    _orig.clear()
    _installed = False


def installed() -> bool:
    return _installed


def attempts() -> list[str]:
    return list(_attempts)


def reset_attempts() -> None:
    _attempts.clear()
