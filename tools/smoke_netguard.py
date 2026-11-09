"""冒烟：守卫装上之后，任何出网都必须当场炸。"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from prestage import netguard


def main() -> int:
    netguard.install()
    failures = []

    try:
        socket.create_connection(("example.com", 80), timeout=1)
        failures.append("create_connection 没拦住")
    except netguard.NetworkBlocked:
        pass

    try:
        socket.getaddrinfo("example.com", 443)
        failures.append("getaddrinfo 没拦住")
    except netguard.NetworkBlocked:
        pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.connect(("1.1.1.1", 80))
        failures.append("connect 没拦住")
    except netguard.NetworkBlocked:
        pass
    finally:
        sock.close()

    if failures:
        print("FAIL: " + "; ".join(failures))
        return 1
    print("OK: 出网被拦（3/3）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
