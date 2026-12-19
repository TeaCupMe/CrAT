"""Linux transport tests use only anonymous pseudo-terminals and synthetic bytes."""

import os
import sys
import unittest
from contextlib import ExitStack

from crat_runner.linux_transport import (
    EVENT,
    INPUT_BOTH,
    REQUEST,
    LinuxClock,
    Terminal,
    decode_events,
)


class KernelTests(unittest.TestCase):
    def test_linux_uapi(self) -> None:
        self.assertEqual((REQUEST.size, EVENT.size), (592, 48))
        self.assertEqual(INPUT_BOTH, 52)
        event = EVENT.pack(42, 1, 27, 5, 5)
        self.assertEqual(decode_events(event)[0].at_ns, 42)
        for invalid in (event[:-1], b"", EVENT.pack(42, 1, 27, 5, 6), EVENT.pack(42, 2, 26, 5, 5)):
            with self.assertRaises(OSError):
                decode_events(invalid)

    def test_binary_pty_and_restoration(self) -> None:
        if sys.platform != "linux":
            self.skipTest("Linux PTY")
        else:
            import termios

            clock = LinuxClock()
            with ExitStack() as close:
                master, slave = os.openpty()
                close.callback(os.close, master)
                close.callback(os.close, slave)
                prior = termios.tcgetattr(slave)
                port = Terminal(os.dup(slave))
                close.callback(port.close)
                port.configure()
                payload = b"\xff\x00\x03\x11\x13\r\n"
                self.assertEqual(os.write(master, payload), len(payload))
                self.assertEqual(port.read(clock.now_ns + 500_000_000), payload)
                self.assertEqual(port.write(payload, clock.now_ns + 500_000_000), len(payload))
                self.assertEqual(port.pending(), 0)
                os.set_blocking(master, False)
                self.assertEqual(os.read(master, 128), payload)
                self.assertIsNone(port.errors())
                end = clock.now_ns + 2_000_000
                self.assertEqual(port.read(end), b"")
                self.assertGreaterEqual(clock.now_ns, end)
                self.assertEqual(port.write(payload, end), 0)
                port.close()
                self.assertEqual(termios.tcgetattr(slave), prior)
                port.close()

    def test_disconnected_is_not_silence(self) -> None:
        if sys.platform != "linux":
            self.skipTest("Linux PTY")
        else:
            master, slave = os.openpty()
            port = Terminal(slave)
            os.close(master)
            try:
                with self.assertRaises(OSError):
                    port.read(LinuxClock().now_ns + 100_000_000)
            finally:
                port.close()


if __name__ == "__main__":
    unittest.main()
