"""Reproduce the ProactorEventLoop.add_reader() busy loop on Windows.

On Windows 11 26H2, IOCTL_AFD_POLL can succeed with NumberOfHandles == 0 while
Handles[0].Events holds a pending event.  asyncio then drops the event and
re-arms the poll, which completes again at once: the reader is never called
and one core spins.  See https://github.com/tokio-rs/mio/issues/2082

    python demo.py              try to trigger it for real: needs an affected
                                Windows build (reported on 26300.10251)
    python demo.py --simulate   make every poll report NumberOfHandles == 0,
                                which works on any Windows version

Needs a CPython main (3.16) build with ProactorEventLoop.add_reader().
Exit status: 0 = not reproduced, 1 = reproduced, 2 = cannot run.
"""

import argparse
import asyncio
import collections
import socket
import struct
import sys
import time

MDNS_GROUP = "224.0.0.251"
# A minimal mDNS query: _demo._udp.local. PTR IN
QUERY = (struct.pack("!6H", 0, 0, 1, 0, 0, 0)
         + b"\x05_demo\x04_udp\x05local\x00" + struct.pack("!2H", 12, 1))


def instrument(stats, simulate):
    """Count poll completions, and fake NumberOfHandles == 0 if asked to."""
    from asyncio import windows_events

    if hasattr(windows_events, "_afd_poll_events"):
        # With the fix: the handle count reaches Python.
        original = windows_events._afd_poll_events

        def afd_poll_events(mask, number_of_handles, events):
            if simulate:
                number_of_handles = 0
            stats["polls"] += 1
            stats["zero_handles"] += not number_of_handles
            return original(mask, number_of_handles, events)

        windows_events._afd_poll_events = afd_poll_events
        return "with the fix"

    if hasattr(windows_events, "_finish_afd_poll"):
        # Without the fix: getresult() returns 0 if NumberOfHandles is 0,
        # whatever Handles[0].Events is.
        original = windows_events._finish_afd_poll

        def finish_afd_poll(trans, key, ov):
            events = original(trans, key, ov)
            if simulate:
                events = 0
            stats["polls"] += 1
            stats["zero_handles"] += not events
            return events

        windows_events._finish_afd_poll = finish_afd_poll
        return "without the fix"

    return None


def open_sockets(port):
    """Bind several UDP sockets to one port, like the mDNS receiver in the
    mio report: IPv4 wildcard, IPv6 wildcard and the interface addresses."""
    addresses = [(socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")]
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    hosts = dict.fromkeys(["127.0.0.1", *(info[4][0] for info in infos)])
    addresses += [(socket.AF_INET, host) for host in hosts]

    socks = []
    for family, host in addresses:
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            if family == socket.AF_INET:
                interface = socket.inet_aton(host)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                socket.inet_aton(MDNS_GROUP) + interface)
        except OSError as exc:
            if sock.getsockname()[1] != port:
                print(f"  skipping {host}: {exc}")
                sock.close()
                continue
            print(f"  {host}: no multicast ({exc})")
        sock.setblocking(False)
        socks.append(sock)
    return socks


async def run(port, seconds, stats):
    loop = asyncio.get_running_loop()
    socks = open_sockets(port)
    if not socks:
        raise SystemExit("could not bind any socket")

    def reader(sock):
        stats["reader_calls"] += 1
        try:
            sock.recvfrom(65536)
        except BlockingIOError:
            stats["spurious"] += 1
        except ConnectionResetError:
            pass  # ICMP port unreachable

    for sock in socks:
        print(f"  listening on {sock.getsockname()[:2]}")
        loop.add_reader(sock, reader, sock)

    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # Keep the multicast query on this machine
    sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 0)
    sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    try:
        await asyncio.sleep(0.1)  # let the polls start first
        for _ in range(5):
            for target in (MDNS_GROUP, "127.0.0.1"):
                try:
                    sender.sendto(QUERY, (target, port))
                    stats["sent"] += 1
                except OSError as exc:
                    print(f"  cannot send to {target}: {exc}")
            await asyncio.sleep(0.05)

        # Everything sent was delivered by now, so the loop should be idle.
        before = stats.copy()
        cpu, wall = time.process_time(), time.perf_counter()
        await asyncio.sleep(seconds)
        cpu = time.process_time() - cpu
        wall = time.perf_counter() - wall
    finally:
        sender.close()
        for sock in socks:
            loop.remove_reader(sock)
            sock.close()
    idle_rate = (stats["zero_handles"] - before["zero_handles"]) / wall
    return idle_rate, 100 * cpu / wall


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--simulate", action="store_true",
                        help="fake NumberOfHandles == 0 on every poll")
    parser.add_argument("--port", type=int, default=5353)
    parser.add_argument("--seconds", type=float, default=3.0,
                        help="how long to measure for (default: 3)")
    args = parser.parse_args()

    if sys.platform != "win32":
        print("This demo only runs on Windows.")
        return 2
    stats = collections.Counter()
    build = instrument(stats, args.simulate)
    if build is None:
        print("This Python has no ProactorEventLoop.add_reader(): "
              "use a build of CPython main.")
        return 2

    windows = sys.getwindowsversion()
    print(f"Python {sys.version.split()[0]} ({build}), "
          f"Windows build {windows.build}, "
          f"{'simulated' if args.simulate else 'real'} completions")

    with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:
        idle_rate, cpu = runner.run(run(args.port, args.seconds, stats))

    print(f"datagrams sent:                {stats['sent']}")
    print(f"reader calls:                  {stats['reader_calls']}"
          f" ({stats['spurious']} spurious)")
    print(f"poll completions:              {stats['polls']}")
    print(f"  with no handles reported:    {stats['zero_handles']}")
    print(f"while the loop should be idle: {idle_rate:,.0f} of those/s, "
          f"{cpu:.0f}% of a core")

    if idle_rate > 1000:
        print("REPRODUCED: the poll is re-armed in a busy loop")
        return 1
    if stats["zero_handles"]:
        print("NOT REPRODUCED: polls completed with no handles, "
              "but did not spin")
    else:
        print("NOT REPRODUCED: every poll reported its handle")
    return 0


if __name__ == "__main__":
    sys.exit(main())
