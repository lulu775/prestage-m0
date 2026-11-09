"""冒烟：常用的出网入口都被拦（护栏，不是沙箱；ctypes 直调 ws2_32 可绕过）。"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from prestage import netguard


def _try(name: str, fn, failures: list[str]) -> None:
    try:
        fn()
        failures.append(f"{name} 没拦住")
    except netguard.NetworkBlocked:
        pass


def _connect_tcp() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.connect(("1.1.1.1", 80))
    finally:
        sock.close()


def _sendto_udp() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.sendto(b"x", ("1.1.1.1", 53))
    finally:
        sock.close()


def main() -> int:
    netguard.install()
    failures: list[str] = []

    _try("create_connection", lambda: socket.create_connection(
        ("example.com", 80), timeout=1), failures)
    _try("getaddrinfo", lambda: socket.getaddrinfo("example.com", 443), failures)
    _try("connect", _connect_tcp, failures)
    _try("sendto", _sendto_udp, failures)
    _try("gethostbyaddr", lambda: socket.gethostbyaddr("1.1.1.1"), failures)
    _try("getnameinfo", lambda: socket.getnameinfo(("1.1.1.1", 53), 0), failures)

    if failures:
        print("FAIL: " + "; ".join(failures))
        return 1
    print(f"OK: 出网被拦（{len(netguard.attempts())}/6）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
