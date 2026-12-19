"""Linux-only syscalls for already selected descriptors. No node discovery here."""

import errno
import os
import select
import struct
import sys
from dataclasses import dataclass
from time import monotonic_ns, sleep
from typing import Any

if sys.platform == "linux":
    import fcntl
    import termios
    import tty


class LinuxClock:
    clock_id = "linux.monotonic"

    @property
    def now_ns(self) -> int:
        return monotonic_ns()

    def wait_until(self, deadline_ns: int) -> None:
        while (remaining := deadline_ns - monotonic_ns()) > 0:
            sleep(remaining / 1_000_000_000)


def _ready(fd: int, deadline: int, *, writing: bool = False) -> bool:
    if sys.platform != "linux":
        raise OSError("Unsupported system")
    poll = select.poll()
    poll.register(fd, select.POLLOUT if writing else select.POLLIN)
    timeout = max(0, deadline - monotonic_ns())
    events = poll.poll((timeout + 999_999) // 1_000_000)
    if any(mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL) for _, mask in events):
        raise OSError("Device disconnected")
    return bool(events)


class Terminal:
    """Own a dedicated, nonblocking fd. No modem-line ioctls or unbounded tcdrain."""

    def __init__(self, fd: int):
        self.fd = fd
        self.original: list[Any] | None = None
        if sys.platform != "linux":
            raise OSError("Unsupported system")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.ioctl(fd, termios.TIOCEXCL)
        os.set_blocking(fd, False)

    def configure(self) -> None:
        if sys.platform != "linux":
            raise OSError("Unsupported system")
        try:
            if self.original is None:
                self.original = termios.tcgetattr(self.fd)
            settings = termios.tcgetattr(self.fd)
            tty.cfmakeraw(settings)
            settings[0] = settings[1] = settings[3] = 0
            settings[2] = termios.CS8 | termios.CLOCAL | termios.CREAD
            settings[4] = settings[5] = termios.B115200
            termios.tcsetattr(self.fd, termios.TCSANOW, settings)
            actual = termios.tcgetattr(self.fd)
            if (
                actual[0:2] != [0, 0]
                or actual[3] != 0
                or actual[4:6] != settings[4:6]
                or (actual[2] & ~termios.CBAUD != settings[2])
            ):
                raise OSError("UART configuration rejected")
        except termios.error as exc:
            raise OSError("UART configuration failed") from exc

    def close(self) -> None:
        if self.fd < 0 or sys.platform != "linux":
            return
        fd, self.fd = self.fd, -1
        try:
            if self.original is not None:
                try:
                    termios.tcflush(fd, termios.TCOFLUSH)
                finally:
                    termios.tcsetattr(fd, termios.TCSANOW, self.original)
        except termios.error as exc:
            raise OSError("UART restoration failed") from exc
        finally:
            os.close(fd)

    def read(self, deadline: int) -> bytes:
        if not _ready(self.fd, deadline):
            return b""
        try:
            data = os.read(self.fd, 4096)
        except BlockingIOError:
            return b""
        if not data:
            raise OSError("UART detached")
        return data

    def write(self, data: bytes, deadline: int) -> int:
        if not _ready(self.fd, deadline, writing=True) or monotonic_ns() >= deadline:
            return 0
        try:
            return os.write(self.fd, data)
        except BlockingIOError:
            return 0

    def pending(self) -> int:
        if sys.platform != "linux":
            raise OSError("Unsupported system")
        return int(struct.unpack("=i", fcntl.ioctl(self.fd, termios.TIOCOUTQ, bytes(4)))[0])

    def errors(self) -> tuple[int, ...] | None:
        if sys.platform != "linux":
            raise OSError("Unsupported system")
        # linux/serial.h: frame, overrun, parity, break and buffer overrun.
        try:
            data = fcntl.ioctl(self.fd, 0x545D, bytes(80))  # TIOCGICOUNT
        except OSError as exc:
            if exc.errno in (errno.ENOTTY, errno.EINVAL, errno.EOPNOTSUPP):
                return None
            raise
        return struct.unpack("=20I", data)[6:11]


@dataclass(frozen=True)
class LineEvent:
    at_ns: int
    rising: bool
    sequence: int


# linux/gpio.h, v2 ABI. One pin, both edges, default monotonic event clock.
REQUEST = struct.Struct("=I252x32sQ264xII20xi")
EVENT = struct.Struct("=QIIII24x")
INPUT_BOTH = (1 << 2) | (1 << 4) | (1 << 5)
GET_LINE = 0xC250B407
GET_VALUES = 0xC010B40E


def decode_events(data: bytes) -> list[LineEvent]:
    if not data or len(data) % EVENT.size:
        raise OSError("Malformed GPIO event batch")
    batch: list[LineEvent] = []
    for at, direction, offset, seq, local in EVENT.iter_unpack(data):
        if offset != 27 or direction not in (1, 2) or local != seq:
            raise OSError("Unexpected GPIO event")
        batch.append(LineEvent(at, direction == 1, seq))
    return batch


class InputLine:
    """The request fd outlives the chip fd. No output, pull, or debounce flags."""

    def __init__(self, chip_fd: int):
        if sys.platform != "linux":
            raise OSError("Unsupported system")
        request = REQUEST.pack(27, b"crat-pa5", INPUT_BOTH, 1, 1024, -1)
        self.fd: int = REQUEST.unpack(fcntl.ioctl(chip_fd, GET_LINE, request))[-1]
        if self.fd < 0:
            raise OSError("Missing GPIO request")
        try:
            os.set_inheritable(self.fd, False)
            os.set_blocking(self.fd, False)
        except BaseException:
            os.close(self.fd)
            raise

    def close(self) -> None:
        if self.fd >= 0:
            fd, self.fd = self.fd, -1
            os.close(fd)

    def value(self) -> bool:
        if sys.platform != "linux":
            raise OSError("Unsupported system")
        bits, mask = struct.unpack(
            "=QQ", fcntl.ioctl(self.fd, GET_VALUES, struct.pack("=QQ", 0, 1))
        )
        if mask != 1 or bits not in (0, 1):
            raise OSError("Invalid GPIO sample")
        return bool(bits)

    def events(self, deadline: int) -> list[LineEvent]:
        if not _ready(self.fd, deadline):
            return []
        try:
            data = os.read(self.fd, 128 * EVENT.size)
        except BlockingIOError:
            return []
        return decode_events(data)
