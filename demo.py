"""Reproduce the ProactorEventLoop.add_reader() busy loop on Windows 11 26H2.

UDP sockets sharing the mDNS port are registered with add_reader(), then sent
a few datagrams.  On an affected system the reader is never called for some of
them, and the event loop uses a whole core while it should be idle.
See https://github.com/tokio-rs/mio/issues/2082 (reported on 26300.10251).

    python demo.py              ProactorEventLoop: needs CPython 3.16 (main)
    python demo.py --selector   SelectorEventLoop, for comparison

Exit status: 0 = not reproduced, 1 = reproduced, 2 = cannot run.
"""

import argparse
import asyncio
import platform
import socket
import struct
import sys
import time

MDNS_GROUP = "224.0.0.251"
# A minimal mDNS query: _demo._udp.local. PTR IN
QUERY = (struct.pack("!6H", 0, 0, 1, 0, 0, 0)
         + b"\x05_demo\x04_udp\x05local\x00" + struct.pack("!2H", 12, 1))


def open_sockets(port):
    """Bind the IPv4 and IPv6 wildcards and each IPv4 interface to port."""
    addresses = [(socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")]
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    hosts = dict.fromkeys(["127.0.0.1", *(info[4][0] for info in infos)])
    addresses += [(socket.AF_INET, host) for host in hosts]

    socks = []
    for family, host in addresses:
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
        except OSError as exc:
            print(f"  skipping {host}: {exc}")
            continue
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.bind((host, port))
        except OSError as exc:
            print(f"  skipping {host}: {exc}")
            sock.close()
            continue
        if family == socket.AF_INET:
            try:
                sock.setsockopt(
                    socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                    socket.inet_aton(MDNS_GROUP) + socket.inet_aton(host))
            except OSError as exc:
                print(f"  {host}: no multicast: {exc}")
        sock.setblocking(False)
        print(f"  listening on {host} port {port}")
        socks.append(sock)
    return socks


def recv(sock):
    """Receive a datagram; return False if there is none."""
    try:
        sock.recv(65536)
    except BlockingIOError:
        return False
    except ConnectionResetError:
        pass  # ICMP port unreachable, on Windows
    return True


async def run(port, seconds):
    loop = asyncio.get_running_loop()
    socks = open_sockets(port)
    if not socks:
        raise SystemExit("could not bind any socket")
    calls = 0

    def reader(sock):
        nonlocal calls
        calls += 1
        recv(sock)

    for sock in socks:
        loop.add_reader(sock, reader, sock)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        # Keep the multicast queries on this machine
        sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 0)
        sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        await asyncio.sleep(0.1)
        for _ in range(5):
            for target in MDNS_GROUP, "127.0.0.1":
                try:
                    sender.sendto(QUERY, (target, port))
                except OSError as exc:
                    print(f"  cannot send to {target}: {exc}")
            await asyncio.sleep(0.05)

    # The datagrams were delivered by now, so the loop should be idle
    await asyncio.sleep(0.2)
    cpu, wall = time.process_time(), time.perf_counter()
    await asyncio.sleep(seconds)
    cpu = time.process_time() - cpu
    wall = time.perf_counter() - wall

    # Anything still there should have been given to the reader
    unread = 0
    for sock in socks:
        loop.remove_reader(sock)
        while recv(sock):
            unread += 1
        sock.close()
    return calls, unread, 100 * cpu / wall


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--selector", action="store_true",
                        help="use SelectorEventLoop")
    parser.add_argument("--port", type=int, default=5353)
    parser.add_argument("--seconds", type=float, default=3.0,
                        help="how long to measure for (default: 3)")
    args = parser.parse_args()

    factory = (asyncio.SelectorEventLoop if args.selector
               else getattr(asyncio, "ProactorEventLoop", None))
    if factory is None:
        print("ProactorEventLoop is only available on Windows")
        return 2
    print(f"Python {platform.python_version()}, {platform.platform()}, "
          f"{factory.__name__}")
    try:
        with asyncio.Runner(loop_factory=factory) as runner:
            calls, unread, cpu = runner.run(run(args.port, args.seconds))
    except NotImplementedError:
        print("This Python has no ProactorEventLoop.add_reader(): "
              "use CPython main")
        return 2

    print(f"reader calls:         {calls}")
    print(f"datagrams not read:   {unread}")
    print(f"CPU use while idle:   {cpu:.0f}% of a core")
    if unread and cpu > 50:
        print("REPRODUCED: the reader is not called and the loop spins")
        return 1
    if not calls:
        print("INCONCLUSIVE: no datagram was received")
        return 2
    print("NOT REPRODUCED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
