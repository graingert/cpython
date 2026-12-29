import sys, unittest
from asyncio import windows_events as w
orig = w._afd_poll_events
if sys.argv[1] == 'fixed':
    w._afd_poll_events = lambda mask, n, events: orig(mask, 0, events)
else:  # before the fix: zero handles means no events
    w._afd_poll_events = lambda mask, n, events: 0
unittest.main(module='test.test_asyncio.test_events', argv=['x', '-v', '-k', 'test_udp_socket'])
