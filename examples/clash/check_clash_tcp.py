"""Check established IPv4 TCP connections to one node on Linux without ss."""
import argparse
from collections import Counter
from ipaddress import IPv4Address
import socket
import struct
import sys
import time


# linux/inet_diag.h: inet_diag_req_v2, inet_diag_msg and INET_DIAG_CONG.
SOCK_DIAG_BY_FAMILY = 20
INET_DIAG_CONG = 4


def connections(target, port):
    result = {}
    for family in (socket.AF_INET, socket.AF_INET6):
        if family == socket.AF_INET6 and not socket.has_ipv6:
            continue
        dst = target.packed if family == socket.AF_INET else bytes(10) + b"\xff\xff" + target.packed
        req = struct.pack("=BBBBI", family, socket.IPPROTO_TCP, 1 << (INET_DIAG_CONG - 1), 0, 2)
        req += bytes(48)  # sockid is unspecified for a dump of established connections
        header = struct.pack("=IHHII", 16 + len(req), SOCK_DIAG_BY_FAMILY, 0x301, 1, 0)
        with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 4) as diag:
            diag.settimeout(5)
            diag.sendto(header + req, (0, 0))
            for msg in responses(diag):
                if msg[6:8] != struct.pack("!H", port) or msg[24:24 + len(dst)] != dst:
                    continue
                algorithm = "unknown"
                offset = 72
                while offset + 4 <= len(msg):
                    size, kind = struct.unpack_from("=HH", msg, offset)
                    if size < 4 or offset + size > len(msg):
                        raise RuntimeError("Invalid socket diagnostic attribute")
                    if kind == INET_DIAG_CONG:
                        algorithm = msg[offset + 4:offset + size].rstrip(b"\0").decode("ascii")
                    offset += (size + 3) & ~3
                result[msg[4:52]] = algorithm  # tuple including the kernel socket cookie
    return result


def responses(diag):
    while True:
        data = diag.recv(262144)
        offset = 0
        while offset + 16 <= len(data):
            size, kind, flags = struct.unpack_from("=IHH", data, offset)
            if size < 16 or offset + size > len(data) or flags & 0x10:
                raise RuntimeError("Incomplete socket dump, retry")
            msg = data[offset + 16:offset + size]
            if kind == 3:  # NLMSG_DONE
                if len(msg) >= 4 and struct.unpack_from("=i", msg)[0]:
                    raise RuntimeError("Socket dump failed")
                return
            if kind == 2:  # NLMSG_ERROR
                raise RuntimeError("Socket diagnostics failed: %d" % struct.unpack_from("=i", msg)[0])
            if kind == SOCK_DIAG_BY_FAMILY:
                yield msg
            offset += (size + 3) & ~3


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("node", type=IPv4Address)
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--wait", type=int, default=0, help="only count new sockets still open after N seconds")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("Run this check on the Linux host that opens the TCP connection")
    if not 1 <= args.port <= 65535 or args.wait < 0:
        parser.error("Invalid port or wait time")
    before = {}
    if args.wait:
        before = connections(args.node, args.port)
        print("Start a new transfer now", flush=True)
        time.sleep(args.wait)
    counts = Counter(cc for key, cc in connections(args.node, args.port).items() if key not in before)
    print("matched=%d" % sum(counts.values()), dict(counts))
    return 0 if set(counts) == {"bbr"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
